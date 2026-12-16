"""Active learning over a project with AALpy KV or L# and configurable equivalence tests.

Live queries go through the project's adapter and mapper and persist concrete traces. The observation tree starts
from stored evidence for the selected alphabet and current mapper. Learning reports conflicts, too many distinct
outputs, or a hypothesis over the state budget.

A job can also be given a time limit. The last equivalence check usually takes longest (it searches its whole budget
for a counterexample that is not there), so a job that runs out of time while checking a hypothesis reports that
hypothesis, and whether it has already passed more tests than any earlier check needed to refute one.

Jobs outlive the session: every job's events (parameters, hypotheses, final model, report) are in the project's
event log, and a new session restores them, so models learned earlier can still be read, compared and checked
without learning them again. The checks a job runs, and when, are in ``otchri.learning.checks.pipeline``.
"""

from __future__ import annotations

import logging
import random
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

from aalpy.base import Oracle
from aalpy.learning_algs import run_KV, run_Lsharp

from otchri.adapter.host import AdapterError, AdapterTimeout
from otchri.analysis import replay
from otchri.analysis.model import model_from_dict, model_to_dict
from otchri.core.inputs import InputAbstraction, Scenario
from otchri.core.obstree import Conflict
from otchri.core.project import BudgetExceeded, Project, View
from otchri.learning.checks import equivalence, evidence, hypothesis
from otchri.learning.checks.pipeline import CheckPipeline, Counterexample, Stop
from otchri.learning.heuristics import determinism, growth
from otchri.learning.heuristics.bounds import Bounds
from otchri.learning.heuristics.refinement import conflict_report, terminal_report, unbounded_report, variety_report
from otchri.learning.jobs.progress import JobProgress, event_cause
from otchri.learning.system import oracles, parallel
from otchri.learning.system.sul import DEFAULT_TERMINAL_AUDIT_EVERY, ProjectSUL, check_running

ALGORITHMS = {"kv": run_KV, "lsharp": run_Lsharp}
DEFAULT_MAX_STATES = 200  # stops a model that keeps growing; counters and stacks stop earlier (pump chains)
DEFAULT_MAX_OUTPUTS = 40  # stops a mapper that lets per-request values into the symbols
# the status a job ends with, by the type of its last event (a job with none of these was cut off by the session's end)
END_STATUS = {"final": "done", "time_limit": "time_limit", "refinement": "needs_refinement", "stopped": "stopped",
              "failed": "failed", "verified": "verified", "refuted": "refuted"}
log = logging.getLogger("otchri")
PHASE_COUNTERS = {"reused_from_store": "reused", "synthetic_steps": "synthetic_steps",
                  "oracle_comparisons": "compared", "oracle_passes": "passed"}


class LearningJob(JobProgress):
    def __init__(self, project: Project, params: dict[str, Any], scenarios: list[Scenario] | None = None,
                 checked: dict[str, Any] | None = None, view: View | None = None):
        """Create a learning job and its background thread.

        :param project: Project that supplies target access and evidence.
        :param params: Validated learning options and adapter and mapper IDs.
        :param scenarios: Concrete restrictions for scenarios in this live job.
        :param checked: For a verify job (``params["verify"]``): the model it checks.
        :param view: The stored evidence under the job's alphabet and bounds, read when the job was started; by
                     default the job reads it when it runs.
        :return: None.
        """
        self.id = "job_" + uuid.uuid4().hex[:8]
        self.project, self.params, self.checked = project, params, checked
        self._view = view
        self.stored_conflicts = 0  # conflicts in the stored evidence when the job was started
        self.scenarios = scenarios or []
        self.status = "running"
        self.events: list[dict[str, Any]] = []
        self.model: dict[str, Any] | None = None
        self.report: dict[str, Any] | None = None
        self.error: str | None = None
        self.stats: dict[str, Any] = {}
        self.labels: dict[str, str] = {}
        self._labels_lock = threading.Lock()
        self._model_event: int | None = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=self.id)
        # SUL work counters. Job-wide live usage also includes runs outside the SUL and comes from the store.
        self.counts = {"queries": 0, "steps": 0, "reused": 0, "skipped_steps": 0,
                       "synthetic_steps": 0, "compared": 0, "passed": 0}
        self.abstraction: InputAbstraction | None = None
        self.round = 0
        self._latest: dict[str, Any] | None = None  # the latest hypothesis (earlier ones are in the event log)
        self.started_at = time.time()
        self.ended_at: float | None = None  # when the job reached its final status: its duration stops there
        limit = params.get("time_limit_s")
        self.deadline = self.started_at + limit if limit else None
        self.phase = "starting"
        self._phase_started: tuple[float, int, dict[str, int]] | None = None
        self._phase_run_id = 0
        self._closed_phase_queries = 0
        self._eq_base: tuple[int, int] | None = None  # completed and passed before the latest hypothesis
        self._eq_planned = 0
        self._oracle: Oracle | None = None  # the equivalence oracle, which counts the tests it has left
        self._cex_tests: list[int] = []  # per refuted hypothesis: equivalence tests it took to find the counterexample
        self._sul: ProjectSUL | None = None
        self.workers = 1  # adapter workers in use (params["workers"] is what was asked for)
        self.independence: dict[str, Any] | None = None
        self.earlier = False  # restored from an earlier session's event log
        self.violations_reported = 0  # confirmed property violations that job_status has returned
        specs = params.get("bounds")
        self.bounds = Bounds(specs, params.get("alphabet")) if specs else None  # validated when the job started
        # the job's checks; _learn adds them (otchri.learning.checks), each round's record becomes a `checks` event
        self.pipeline = CheckPipeline(queries=self._recorded_queries,
                                      on_round=lambda ran: self._emit({"type": "checks", "round": self.round,
                                                                       "ran": ran}),
                                      recheck=lambda cex: self._sul.recheck(cex.word, cex.run_id))

    @classmethod
    def restore(cls, project: Project, job_id: str, events: list[dict[str, Any]]) -> LearningJob:
        """Rebuild a historical job from events, marking an unfinished run interrupted.

        :param project: Project that owns the event store.
        :param job_id: Persisted job ID.
        :param events: Ordered event records starting with the job's admission or start.
        :return: Historical job with its latest saved hypothesis and status.
        """
        first, last = events[0]["data"], events[-1]["data"]
        job = cls(project, first["params"])
        job.id, job.earlier, job.started_at = job_id, True, first["t"]
        job.ended_at = last["t"]  # an earlier job is never running: it ended with its last event
        job.counts.update({k: last.get(k, 0) for k in job.counts})
        for record in events:
            event = record["data"]
            if "model" in event:
                job._latest = event["model"]
                job._model_event = record["id"]
            if event["type"] == "hypothesis":
                job.round = event["round"]
                if "compared" in event and "passed" in event:
                    job._eq_base = (event["compared"], event["passed"])
                    job._eq_planned = event.get("planned", job._planned_tests(event["states"]))
            if event["type"] == "independence":
                job.independence = event.get("result")
                if job.independence is None:  # Older job events kept only the flattened isolation result.
                    job.independence = {k: v for k, v in event.items() if k not in (*job.counts, "type", "job", "t")}
                job.workers = job.params.get("workers", 1) if job.independence["ok"] else 1
            job.events.append({k: v for k, v in event.items() if k != "model"})
        job.status = job.phase = END_STATUS.get(last["type"], "interrupted")
        if last["type"] in ("final", "time_limit", "verified") and "model" in last:
            job.model = last["model"]
        job.report, job.error = last.get("report"), last.get("error")
        return job

    # -- properties ----------------------------------------------------------------------------------------------
    @property
    def violations(self) -> dict[str, dict[str, Any]]:
        """Collect the property violations confirmed on the system.

        :return: Word, outputs, run ID and candidate by property name.
        """
        return {e["property"]: {k: e[k] for k in ("word", "outputs", "run_id", "candidate") if k in e}
                for e in self.events if e["type"] == "property_violation"}

    def _on_violation(self, name: str, word: tuple, outputs: list[str], run_id: int | None) -> None:
        """Record a property violation that the system confirmed.

        :param name: Name of the property.
        :param word: Violating input word.
        :param outputs: Outputs the system gave.
        :param run_id: Run that holds them.
        :return: None.
        """
        candidate = replay.from_violation(self.project, self.id, self.params, name, list(word), outputs, run_id)
        self._emit({"type": "property_violation", "round": self.round, "property": name, "word": list(word),
                    "outputs": outputs, "run_id": run_id, "candidate": candidate})

    # -- event stream --------------------------------------------------------------------------------------------
    def _emit(self, event: dict[str, Any]) -> None:
        """Persist a learning event and update the status visible to pollers.

        :param event: Event payload before its timestamp and counters are added.
        :return: None.
        """
        kind = event["type"]
        if kind in END_STATUS:
            self._finish_phase()
        if kind == "hypothesis":
            self._eq_base = (self.counts["compared"], self.counts["passed"])
            self._eq_planned = event.get("planned", self._planned_tests(event["states"]))
        event = {"job": self.id, **event, "t": time.time(), **self.counts}
        if kind in END_STATUS:
            self.ended_at = event["t"]
        event_id = self.project.store.log_event("learning", event)
        if "model" in event:
            self._latest = event["model"]
            self._model_event = event_id
            event = {k: v for k, v in event.items() if k != "model"}  # in memory, only the latest model is kept
        self.events.append(event)
        if kind == "hypothesis":
            log.info("%s %s", self.id, self.progress(self._recorded_queries())["summary"])
        elif kind == "counterexample":
            log.info("%s round %d: counterexample from %s", self.id, self.round, event["oracle"])
        else:
            log.info("%s %s %s%s", self.id, kind, event.get("states", ""), event_cause(event))

    @property
    def latest_model(self) -> dict[str, Any] | None:
        """Read the most recent serialized hypothesis.

        :return: Final model if available, otherwise the latest hypothesis or None.
        """
        return self.model if self.model is not None else self._latest

    def label_states(self, labels: dict[str, str]) -> dict[str, str]:
        """Persist labels for the job's stable model snapshot.

        :param labels: Display names keyed by state ID.
        :return: Labels attached to this snapshot after the update.
        """
        with self._labels_lock:
            if self.status in ("running", "interrupted"):
                raise ValueError("labeling requires a learning job that has finished")
            model = self.latest_model
            if model is None or self._model_event is None:
                raise ValueError("the job has no model to label")
            known = {state["id"] for state in model["states"]}
            unknown = sorted(set(labels) - known)
            if unknown:
                raise ValueError(f"unknown states {unknown}")
            updated = self.labels | labels
            self.project.store.log_event("labels", {
                "job": self.id, "model_event": self._model_event, "labels": updated,
            })
            self.labels = updated
            return updated.copy()

    def _on_hypothesis(self, hypothesis, learner_round: int) -> None:
        """Snapshot a new AALpy hypothesis immediately and run the ON_HYPOTHESIS checks.

        :param hypothesis: Current AALpy hypothesis.
        :param learner_round: Learning round reported by AALpy.
        :return: None. Raises Stop when a check ends learning.
        """
        self.round += 1
        self._set_phase("hypothesis")
        model = model_to_dict(hypothesis)
        chains = growth.pumps(model)  # no queries: the segments whose repetition reaches the most new states
        self._emit({"type": "hypothesis", "round": self.round, "learner_round": learner_round,
                    "states": len(model["states"]), "model": model,
                    **({"planned": self._oracle.planned(hypothesis)} if self._oracle else {}),
                    "pumps": [{"segment": c["segment"], "tail": c["tail"]} for c in chains]})
        self.pipeline.on_hypothesis(model, chains)

    def _set_phase(self, phase: str) -> None:
        """Close the preceding phase and begin measuring the next one."""
        if phase == self.phase and self._phase_started is not None:
            return
        self._finish_phase()
        self.phase = phase
        round_number = self.round + 1 if phase == "membership" else self.round
        self._phase_started = (time.time(), round_number, self.counts.copy())

    def _finish_phase(self) -> None:
        """Persist a phase's boundaries and costs, including failed or diagnostic runs."""
        if self._phase_started is None:
            return
        started, round_number, before = self._phase_started
        self._phase_started = None
        self._phase_run_id, usage = self.project.store.job_run_usage(self.id, after=self._phase_run_id)
        cost = {name: self.counts[counter] - before[counter] for name, counter in PHASE_COUNTERS.items()}
        cost.update(system_queries=sum(row["queries"] for row in usage.values()),
                    system_steps=sum(row["steps"] for row in usage.values()))
        self._closed_phase_queries += cost["system_queries"]
        self._emit({"type": "phase", "phase": self.phase, "round": round_number, "started_at": started, "cost": cost})

    def _recorded_queries(self) -> int:
        """Count committed queries, scanning only the runs since the last phase boundary."""
        _, usage = self.project.store.job_run_usage(self.id, after=self._phase_run_id)
        return self._closed_phase_queries + sum(row["queries"] for row in usage.values())

    @contextmanager
    def _diagnosing(self) -> Iterator[None]:
        """Check a counting segment on the system: its queries are marked, and do not count as equivalence tests.
        A stop during the check leaves the job in the diagnose phase, for its report."""
        sul = self._sul
        phase = self.phase
        self._set_phase("diagnose")
        purpose, sul.purpose = sul.purpose, "diagnose"
        try:
            yield
        finally:
            sul.purpose = purpose
        self._set_phase(phase)

    def _on_growth_check(self, result: dict[str, Any]) -> None:
        """Record a check of a counting segment.

        :param result: Segment, tail, cause and query count.
        :return: None.
        """
        self._emit({"type": "growth_check", "round": self.round, **result})

    def _on_counterexample(self, cex: Counterexample) -> None:
        """Record a counterexample from the pipeline.

        :param cex: The word and its source.
        :return: None.
        """
        event = {"type": "counterexample", "round": self.round, "cex": list(cex.word), "oracle": cex.source}
        if cex.run_id is not None:
            event["run_id"] = cex.run_id
        if self.phase == "equivalence" and self._eq_base is not None:
            self._cex_tests.append(self.counts["compared"] - self._eq_base[0])
        self._emit(event)
        if not self.params.get("verify"):
            self._set_phase("membership")

    # -- parallel workers -------------------------------------------------------------------------------------------
    def _start_workers(self, view: View, sul: ProjectSUL) -> None:
        """Start additional workers and verify isolation before using them. The isolation check's runs made one at
        a time enter the job's evidence through ``sul.admit`` (the ON_RUN checks) as they are made.

        :param view: Observation view used to choose independence tests.
        :param sul: System adapter that will use the worker pool.
        :return: None.
        """
        p, n = self.project, self.params.get("workers", 1)
        known = p.store.get_meta("independence", {}).get(p.adapter_id)
        try:
            hosts = p.worker_hosts(n)
        except (AdapterError, AdapterTimeout) as exc:
            self.independence = {"ok": False, "workers": n, "errors": [f"starting the workers: {exc}"],
                                 "next": "Give each worker its own resources (self.worker), or use workers=1."}
            self._emit({"type": "independence", **self.independence, "result": self.independence})
            return
        sul.hosts = hosts
        scope = self._independence_scope()
        reuse_isolation = known and known["ok"] and known["workers"] >= n and known.get("scope") == scope
        if reuse_isolation:
            self.independence = {**known, "checked": "earlier, for this adapter version"}
        else:
            self._emit({"type": "independence_check", "workers": n})
            self.independence = parallel.check(p, view, hosts, self.params["alphabet"], self.params["walk_len"],
                                               self.params["seed"], sul._check_can_start, job_id=self.id,
                                               bounds=self.bounds, admit=sul.admit)
            self._remember_independence(self.independence)
        self._emit({"type": "independence", **self.independence, "result": self.independence})
        if not self.independence["ok"]:
            self._stop_workers(sul)
        else:
            self.workers = n
            sul.pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix=self.id)

    def _stop_workers(self, sul: ProjectSUL) -> None:
        """Shut down the pool and close the additional worker processes.

        :param sul: System adapter that owns the pool and workers.
        :return: None.
        """
        if sul.pool is not None:
            sul.pool.shutdown(wait=True)
            sul.pool = None
        for host in sul.hosts[1:]:
            if host is not None:
                host.close()
        sul.hosts = sul.hosts[:1]

    def _remember_independence(self, result: dict[str, Any]) -> None:
        """Persist the latest isolation result for the adapter and learning settings.

        :param result: Independence result returned by the check.
        :return: None.
        """
        record = {k: result[k] for k in ("ok", "workers") if k in result}
        known = self.project.store.get_meta("independence", {})
        record.update(scope=self._independence_scope(), t=time.time())
        self.project.store.set_meta("independence", known | {self.params["adapter_id"]: record})

    def _independence_scope(self) -> dict[str, Any]:
        """Identify the abstraction and search settings used by the isolation check.

        :return: Comparable settings saved alongside the check result.
        """
        scope = {"mapper": self.params["mapper_id"], "alphabet": sorted(self.params["alphabet"]),
                 "partition": self.abstraction.partition, "walk_len": self.params["walk_len"]}
        if self.bounds:
            scope["bounds"] = self.bounds.specs
        return scope

    def _learning_view(self) -> View:
        """Read stored evidence reachable under the job's alphabet and bounds."""
        return self.project.view(self.params["alphabet"],
                                 prefix_length=self.bounds.prefix_length if self.bounds else None)

    # -- the run ---------------------------------------------------------------------------------------------------
    def _run(self) -> None:
        """Run learning, record any failure, and release the target after cleanup.

        :return: None.
        """
        started = time.perf_counter()
        status = "failed"
        try:
            self._emit({"type": "admitted", "params": self.params})
            try:
                status = self._verify() if self.params.get("verify") else self._learn()
            except Stop as stop:  # reporting may query or map again, and fail: handled below like any failure
                status = self._stopped(stop)
            except BudgetExceeded as exc:
                status, self.error = "stopped", str(exc)
                self._emit({"type": "stopped", "error": self.error})
            pending_check = (self.report or {}).get("interference_check", {}).get("status") == "pending"
            if self.workers > 1 and not pending_check:
                self.project.accept_parallel_runs(self.project.store.pending_parallel_runs(self.id))
        except Exception as exc:  # a job thread must always end with a status
            status = "failed"
            self.error = f"{type(exc).__name__}: {exc}"
            self._emit({"type": "failed", "error": self.error})
        finally:
            try:
                self.stats["wall_s"] = round(time.perf_counter() - started, 3)
                if self._sul is not None:
                    self._stop_workers(self._sul)
            finally:
                self._sul = None
                with self.project._target:
                    self.status = status
                    self.ended_at = self.ended_at or time.time()
                    self.project.release_target(self.id)

    def _setup(self) -> tuple[ProjectSUL, Oracle]:
        """Check the stored evidence, start any workers, then build the equivalence oracle.

        :return: The system adapter and the equivalence oracle.
        """
        p, params = self.project, self.params
        self._set_phase("preflight")
        view, self._view = self._view or self._learning_view(), None
        self.abstraction = view.abstraction
        terminal = p.terminal_outputs()
        self.pipeline.add(*evidence.evidence_checks(view, params["max_outputs"], terminal, self.bounds))
        self.pipeline.preflight(view)
        sul = self._sul = ProjectSUL(p, view, self.stop_event, params["max_outputs"],
                                     random.Random(params["seed"]), self.counts, terminal, job_id=self.id,
                                     bounds=self.bounds, pipeline=self.pipeline,
                                     terminal_audit_every=params.get("terminal_audit_every",
                                                                     DEFAULT_TERMINAL_AUDIT_EVERY))
        sul.deadline = self.deadline
        if params.get("workers", 1) > 1:
            self._set_phase("worker_isolation")
            self._start_workers(view, sul)
        inner = oracles.build(params["oracle"], params["alphabet"], sul, scenarios=self.scenarios,
                              walks_per_state=params["walks_per_state"], walk_len=params["walk_len"],
                              walks_per_scenario=params.get("walks_per_scenario", oracles.DEFAULT_WALKS_PER_SCENARIO),
                              seed=params["seed"])
        self._emit({"type": "started", "params": params, "seeded_traces": len(view.runs)})
        self._oracle = inner
        return sul, inner

    def _add_equivalence_checks(self, sul: ProjectSUL, inner: Oracle) -> None:
        """Add the STORED and EQUIVALENCE checks: the stored traces, properties, the equivalence tests.

        :param sul: The system adapter.
        :param inner: The equivalence oracle.
        :return: None.
        """
        self.pipeline.add(equivalence.StoredTraces(sul.refute))
        if self.params.get("properties"):
            self.pipeline.add(equivalence.Properties(sul.run_exact, self.bounds, self.params["properties"],
                                                     self._on_violation))
        self.pipeline.add(equivalence.Equivalence(inner))

    def _learn(self) -> str:
        """Learn a model with AALpy and persist it.

        :return: The job's status.
        """
        params = self.params
        sul, inner = self._setup()
        if params["max_states"] is not None:
            self.pipeline.add(hypothesis.StateBudget(params["max_states"]))
        if params.get("stop_on_counter", True):
            self.pipeline.add(hypothesis.Growth(
                sul.observe, self._diagnosing, self._on_growth_check,
                rounds=params.get("counter_rounds", hypothesis.DEFAULT_COUNTER_ROUNDS),
                max_queries=params.get("counter_queries", growth.DEFAULT_MAX_QUERIES)))
        self._add_equivalence_checks(sul, inner)
        oracle = equivalence.CheckingOracle(self.pipeline, params["alphabet"], inner, on_cex=self._on_counterexample,
                                       set_phase=self._set_phase, set_purpose=lambda p: setattr(sul, "purpose", p))
        # AALpy's cache is always on. Behind it, Otchri's observation tree is a second cache and the
        # nondeterminism check that keeps run ids for reports, and it persists across jobs and mappers.
        # Always Mealy, never DFA/Moore, even for accept/reject outputs: far fewer states, and the number
        # of states drives the cost of learning.
        self._set_phase("membership")
        mealy, info = ALGORITHMS[params["algorithm"]](params["alphabet"], sul, oracle, automaton_type="mealy",
                                                       cache_and_non_det_check=True, return_data=True,
                                                       print_level=0, on_hypothesis=self._on_hypothesis)
        self.model = model_to_dict(mealy)
        self.stats = {k: v for k, v in info.items() if isinstance(v, int | float | str)}
        self._emit({"type": "final", "states": len(self.model["states"]), "model": self.model})
        return "done"

    def _verify(self) -> str:
        """Run common setup and check another job's finished model without rebuilding it.

        :return: ``verified`` when the model passed, ``refuted`` with a stored counterexample otherwise.
        """
        sul, inner = self._setup()
        self._add_equivalence_checks(sul, inner)
        model = self.checked
        self.round = 1
        self._set_phase("load_model")
        self._emit({"type": "hypothesis", "round": 1, "learner_round": 0, "states": len(model["states"]),
                    "model": model, "of": self.params["verify"]})
        sul.purpose = "equivalence"
        cex = self.pipeline.find_cex(model_from_dict(model), self._set_phase)
        if cex is None:
            self.model = model
            self._emit({"type": "verified", "states": len(model["states"]), "model": model})
            return "verified"
        self._on_counterexample(cex)
        self._emit({"type": "refuted", "cex": list(cex.word), "oracle": cex.source})
        return "refuted"

    def _stopped(self, stop: Stop) -> str:
        """Build and persist a report for an early stop.

        :param stop: Reason and evidence that interrupted learning.
        :return: Final job status.
        """
        p = self.project
        if stop.kind == "conflict":
            self._set_phase("diagnose_conflict")
            try:
                self.report = self._report_conflict(stop.conflict)
            except Stop as interrupted:
                stop = interrupted
            else:
                if stop.detail.get("stored"):
                    self.report["before_first_query"] = (
                        f"The stored traces already had {stop.detail['stored']} conflict(s) under this mapper and "
                        "input groups (set_mapper and input_groups list them as `conflicts`). The learner stopped "
                        "before sending a membership or equivalence query. Change the abstraction as `next` says "
                        "to re-abstract the stored traces.")
        if stop.kind == "terminal_violation":
            self.report = terminal_report(p, stop.detail)
        elif stop.kind in ("output_variety", "state_budget"):
            self.report = variety_report(self._learning_view(), stop.kind, stop.detail, p.map_raws)
        elif stop.kind == "unbounded_state":
            self.report = unbounded_report(stop.detail)
        elif stop.kind == "time_limit":
            self.report = self._time_limit_report() | stop.detail
            if self.report["likely_final"]:
                self.model = self._latest
            self._emit({"type": "time_limit", "states": self.report["hypothesis_states"],
                        "report": self.report, **({"model": self.model} if self.model else {})})
            return "time_limit"
        elif stop.kind != "conflict":
            self.report = {"kind": stop.kind, **stop.detail}
        status = "stopped" if stop.kind == "stopped" else "needs_refinement"
        self._emit({"type": "refinement" if status == "needs_refinement" else "stopped",
                    "report": self.report})
        return status

    def _report_conflict(self, conflict: Conflict) -> dict[str, Any]:
        """Report the disagreement and resolve the status of any implicated parallel evidence.

        :param conflict: First conflicting prefix and its concrete run IDs.
        :return: Conflict report with the result of any sequential interference check.
        """
        pending = self.project.store.pending_parallel_runs(self.id)
        if conflict.known_run not in pending and conflict.observed_run not in pending:
            return self._classify_conflict(conflict)
        try:
            check_running = self._sul._check_can_start if self._sul is not None else None
            report = parallel.confirm(self.project, conflict, pending, check_running)
        except (BudgetExceeded, AdapterError, AdapterTimeout, Stop) as exc:
            self._remember_independence({"ok": False, "workers": self.workers})
            return conflict_report(self.project, conflict) | {
                "cause": "parallel_confirmation_pending",
                "interference_check": {"status": "pending", "error": str(exc), "parallel_runs": len(pending)},
                "explanation": "Parallel runs disagreed and the sequential check could not finish.",
                "next": "Inspect the conflicting runs with runs(run_id). Restart learning with one worker to check the "
                        "behavior sequentially. Pending parallel runs stay out of learning evidence.",
            }
        if report is not None:
            self._remember_independence({"ok": False, "workers": self.workers})
            return report
        return self._classify_conflict(conflict)

    def _classify_conflict(self, conflict: Conflict) -> dict[str, Any]:
        """Report a conflict; when its runs used the same concrete inputs, replay them to tell modelling from the
        system's own nondeterminism (see ``determinism``).

        :param conflict: First conflicting prefix and its concrete run IDs.
        :return: Conflict report, with the replay evidence when the cause is not the input abstraction.
        """
        report = conflict_report(self.project, conflict)
        if report.get("cause") != "output_or_reset":
            return report
        try:
            out = determinism.check(self.project, conflict, report, check_running=self._check_can_replay,
                                    job_id=self.id)
        except Stop as stop:
            stop.detail["conflict"] = report
            raise
        if out.get("lean") == "system":
            out["candidate"] = replay.from_nondeterminism(self.project, self.id, self.params, out)
        return out

    def _check_can_replay(self) -> None:
        """Check job limits even when the conflict came from stored evidence before the SUL was created."""
        check_running(self.stop_event, self.deadline)
