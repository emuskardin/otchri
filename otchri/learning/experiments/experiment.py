"""Active learning over a project with AALpy KV or L# and configurable equivalence tests.

Live queries go through the project's input mapper and output mapper and persist concrete traces. The observation
tree starts
from stored evidence for the selected alphabet and current output mapper. Learning reports conflicts, too many distinct
outputs, or a hypothesis over the state budget.

An experiment can also be given a time limit. The last equivalence check usually takes longest (it searches its whole
budget for a counterexample that is not there), so an experiment that runs out of time while checking a hypothesis
reports that hypothesis, and whether it has already passed more tests than any earlier check needed to refute one.

What an experiment did is saved as it goes (``record``). The checks it runs, and when, are in
``otchri.learning.checks.pipeline``.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from aalpy.learning_algs import run_KV, run_Lsharp

from otchri.analysis.confirming.observed import from_violation
from otchri.analysis.model import model_from_dict, model_to_dict
from otchri.core.inputs import Scenario
from otchri.core.project.budget import BudgetExceeded
from otchri.core.project.project import Project
from otchri.core.project.view import View
from otchri.input_mapper.host import InputMapperHost
from otchri.learning.checks import evidence, final_model, hypothesis
from otchri.learning.checks.pipeline import CheckPipeline, Stop
from otchri.learning.experiments.progress import ExperimentProgress
from otchri.learning.experiments.stop_reports import ConflictDiagnosis, stop_report
from otchri.learning.experiments.workers import WorkerPool
from otchri.learning.growth import counter_check, growth
from otchri.learning.system import oracles
from otchri.learning.system.sul import DEFAULT_TERMINAL_AUDIT_EVERY, RecordingSUL, check_running

ALGORITHMS = {"kv": run_KV, "lsharp": run_Lsharp}
DEFAULT_MAX_STATES = 200  # stops a model that keeps growing; counters and stacks stop earlier (pump chains)
DEFAULT_MAX_OUTPUTS = 40  # stops an output mapper that lets per-request values into the symbols


class Experiment(ExperimentProgress):
    """One run of AALpy on the project, in its own thread."""

    def __init__(self, project: Project, params: dict[str, Any], scenarios: list[Scenario] | None = None,
                 checked: dict[str, Any] | None = None, view: View | None = None):
        """Create a learning experiment and its background thread.

        :param project: Project that supplies target access and evidence.
        :param params: Validated learning options and input mapper and output mapper IDs.
        :param scenarios: Concrete restrictions for scenarios in this live experiment.
        :param checked: For a verify experiment (``params["verify"]``): the model it checks.
        :param view: The stored evidence under the experiment's alphabet and bounds, read when the experiment was
                     started; by default the experiment reads it when it runs.
        :return: None.
        """
        super().__init__(project, params)
        self.checked = checked
        self._view = view
        self.stored_conflicts = 0  # conflicts in the stored evidence when the experiment was started
        self.scenarios = scenarios or []
        self._scenarios_run = 0  # how many of them the model has been tested with
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=self.id)
        limit = params.get("time_limit_s")
        # monotonic: a machine that sleeps, or a clock that is set, does not use up the limit
        self.deadline = time.monotonic() + limit if limit else None
        self._oracle: oracles.RequiredThenRandomEqOracle | None = None
        self._stored: final_model.StoredTraces | None = None
        self._properties: final_model.Properties | None = None
        self._reported: set[tuple] = set()  # counterexamples already recorded and sent again with other classes
        self._sul: RecordingSUL | None = None
        self._pool = WorkerPool(project, params, self.id, self.bounds)
        self._diagnosis = ConflictDiagnosis(project, self.id, params, self._check_can_replay)
        # the experiment's checks; _learn adds them (otchri.learning.checks), each learning round's record becomes a
        # `checks` event
        self.pipeline = CheckPipeline(queries=self._recorded_queries,
                                      on_round=lambda ran: self._emit({"type": "checks", "round": self.round,
                                                                       "ran": ran}))

    # -- the run -----------------------------------------------------------------------------------------------------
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
            if self._diagnosis.unconfirmed or (self.report or {}).get("kind") == "interference":
                self._pool.remember({"ok": False, "workers": self.workers}, self.abstraction)
            if self.workers > 1 and not self._diagnosis.unconfirmed:
                self.project.evidence.accept_parallel(self.project.store.pending_parallel_queries(self.id))
        except Exception as exc:  # an experiment thread must always end with a status
            status = "failed"
            self.error = f"{type(exc).__name__}: {exc}"
            self._emit({"type": "failed", "error": self.error})
        finally:
            try:
                self.stats["wall_s"] = round(time.perf_counter() - started, 3)
                self._pool.stop()
            finally:
                self._sul = None
                with self.project.target.lock:
                    self.status = status
                    self.ended_at = self.ended_at or time.time()
                    self.project.target.release(self.id)

    def _setup(self) -> None:
        """Check the stored evidence, start any workers, and configure AALpy's equivalence oracle."""
        p, params = self.project, self.params
        self._set_phase("abstraction_check")
        view, self._view = self._view or self._learning_view(), None
        stored = len(view.queries)
        self.abstraction = view.abstraction
        terminal = p.terminal_outputs()
        self.pipeline.add(*evidence.evidence_checks(view, params["max_outputs"], terminal, self.bounds))
        self.pipeline.check_abstraction(view)
        random.seed(params["seed"])  # AALpy draws its tests from this module
        hosts = self._start_workers()
        if self.workers > 1:  # with new evidence from the isolation check
            view = self._learning_view()
            self.pipeline.check_abstraction(view)
        random.seed(params["seed"])  # the same tests whether or not the isolation check ran
        sul = self._sul = RecordingSUL(p, view, self.stop_event, params["max_outputs"],
                                     random.Random(params["seed"]), self.counts, terminal, experiment_id=self.id,
                                     bounds=self.bounds, pipeline=self.pipeline,
                                     terminal_audit_every=params.get("terminal_audit_every",
                                                                     DEFAULT_TERMINAL_AUDIT_EVERY))
        sul.deadline = self.deadline
        self._oracle = oracles.RequiredThenRandomEqOracle(
            params["alphabet"], sul, [sul.on_worker(host, parallel=self.workers > 1) for host in hosts],
            walks_per_state=0 if params["oracle"] == "scenarios" else params["walks_per_state"],
            walk_len=params["walk_len"], run_check=self.pipeline.run, on_cex=self._on_counterexample)
        self._stored = final_model.StoredTraces(sul.refute)
        self._properties = final_model.Properties(sul.query_exact, self.bounds, params.get("properties") or (),
                                                  self._on_violation)
        self._emit({"type": "started", "params": params, "seeded_traces": stored})

    def _start_workers(self) -> list[InputMapperHost | None]:
        """Start the input mapper workers, and check that they do not influence each other before using them.

        :return: The workers for the equivalence tests: only the project's own (None) when they are not independent.
        """
        n = self.params.get("workers", 1)
        if n == 1:
            return [None]
        self._set_phase("worker_isolation")
        hosts, self.independence = self._pool.start(
            n, self.abstraction, lambda: self._emit({"type": "independence_check", "workers": n}),
            self._check_can_replay)
        self._emit({"type": "independence", **self.independence, "result": self.independence})
        if not hosts:
            return [None]
        self.workers = n
        return hosts

    def _learning_view(self) -> View:
        """Read stored evidence reachable under the experiment's alphabet and bounds."""
        return self.project.view(self.params["alphabet"],
                                 prefix_length=self.bounds.prefix_length if self.bounds else None)

    def _learn(self) -> str:
        """Learn a model with AALpy, then check it. A word it gets wrong goes back to AALpy, which learns again.

        :return: The experiment's status.
        """
        params = self.params
        self._setup()
        if params["max_states"] is not None:
            self.pipeline.add(hypothesis.StateBudget(params["max_states"]))
        if params.get("stop_on_counter", True):
            self.pipeline.add(hypothesis.Growth(
                self._sul.observe, self._diagnosing, self._on_growth_check,
                rounds=params.get("counter_rounds", hypothesis.DEFAULT_COUNTER_ROUNDS),
                max_queries=params.get("counter_queries", counter_check.DEFAULT_MAX_QUERIES)))
        while True:
            self._set_phase("membership")
            # Always Mealy, never DFA/Moore, even for accept/reject outputs: far fewer states, and the number
            # of states drives the cost of learning. AALpy's cache is always on.
            model, info = ALGORITHMS[params["algorithm"]](
                params["alphabet"], self._sul, self._oracle, automaton_type="mealy", cache_and_non_det_check=True,
                return_data=True, print_level=0, on_hypothesis=self._on_hypothesis)
            if self._check_model(model) is None:
                break
        self.model = model_to_dict(model)
        self.stats = {k: v for k, v in info.items() if isinstance(v, int | float | str)}
        self._emit({"type": "final", "states": len(self.model["states"]), "model": self.model})
        return "done"

    def _verify(self) -> str:
        """Check another experiment's finished model without learning.

        :return: ``verified`` when the model passed, ``not_tested`` when it did without a single live query, and
            ``refuted`` with a stored counterexample otherwise.
        """
        self._setup()
        model, hypothesis = self.checked, model_from_dict(self.checked)
        self.round = 1
        self._set_phase("load_model")
        self._emit({"type": "hypothesis", "round": 1, "learner_round": 0, "states": len(model["states"]),
                    "planned": self._planned(hypothesis),
                    "model": model, "of": self.params["verify"]})
        wrong = self._check_model(hypothesis)
        if wrong is None:
            self.model = model
            # Stored traces may be older than a change of the target: agreeing with them alone verifies nothing.
            # The isolation check's queries count only when it passed: otherwise they were discarded.
            live = {purpose for purpose, row in self._live_usage().items() if row["queries"]}
            status = "verified" if live - ({"independence"} if self.workers == 1 else set()) else "not_tested"
            self._emit({"type": status, "states": len(model["states"]), "model": model})
            return status
        self._emit({"type": "refuted", "cex": list(wrong.word), "oracle": wrong.source})
        return "refuted"

    # -- checking the finished model --------------------------------------------------------------------------------
    def _check_model(self, model) -> final_model.Counterexample | None:
        """Check a finished model against the stored traces, the proposed scenarios and the properties. In a verify
        experiment AALpy's random-W tests run too; when learning, they have run already.

        :param model: AALpy model.
        :return: The first word it gets wrong, already recorded as a counterexample, or None.
        """
        self._set_phase("stored_traces")
        wrong = self.pipeline.run("stored_traces", self._find_wrong, self._stored, model)
        if wrong is None and (self.params.get("verify") or self._new_scenarios()):
            self._set_phase("equivalence")
            self._require(self._new_scenarios())
            cex = self._oracle.find_cex(model)
            wrong = final_model.Counterexample(cex, self._oracle.required[cex]) if cex else None
        if wrong is None and self.params.get("properties"):
            self._set_phase("properties")
            wrong = self.pipeline.run("properties", self._find_wrong, self._properties, model)
        self.pipeline.end_round()
        return wrong

    def _find_wrong(self, check: final_model.StoredTraces | final_model.Properties,
                    model) -> final_model.Counterexample | None:
        """Run a check of the finished model and record the word it finds."""
        wrong = check.find_cex(model)
        if wrong is not None:
            self._on_counterexample(wrong.word, wrong.source)
        return wrong

    def _new_scenarios(self) -> list[Scenario]:
        """The scenarios no hypothesis has been tested with yet. Oracle ``random_w`` runs none."""
        return [] if self.params["oracle"] == "random_w" else self.scenarios[self._scenarios_run:]

    def _planned(self, hypothesis) -> int:
        """Count the tests a hypothesis gets, with the scenarios it gets if it is the last one.

        :param hypothesis: AALpy hypothesis.
        :return: Number of tests.
        """
        return self._oracle.planned(hypothesis) + len({s.inputs for s in self._new_scenarios()}
                                                      - self._oracle.required.keys())

    def _require(self, scenarios: list[Scenario]) -> None:
        """Add scenarios to the words AALpy's oracle runs first. A scenario that names parameter classes runs with them
        here, once and past a terminal output too, and the oracle finds its answer among the stored traces. That also
        holds when its word is a counterexample already, which may have drawn other classes.

        :param scenarios: Scenarios to add.
        :return: None.
        """
        alone = self._sul.on_worker(None, parallel=False)
        for scenario in scenarios:
            if scenario.choices:
                steps = []
                for i, symbol in enumerate(scenario.inputs):
                    if i in scenario.choices:
                        steps.append(alone.rng.choice(scenario.choices[i]))
                    else:
                        steps.append(self.abstraction.parse(symbol, alone.rng))
                alone.query_live(scenario.inputs, steps, to_the_end=True)
            self._oracle.required.setdefault(scenario.inputs, f"scenario: {' '.join(scenario.inputs)}")
        self._scenarios_run += len(scenarios)

    # -- what AALpy and the checks report ---------------------------------------------------------------------------
    def _on_hypothesis(self, hypothesis, learner_round: int) -> None:
        """Snapshot a new AALpy hypothesis immediately and run the ON_HYPOTHESIS checks.

        :param hypothesis: Current AALpy hypothesis.
        :param learner_round: Learning round reported by AALpy.
        :return: None. Raises Stop when a check ends learning.
        """
        self.pipeline.end_round()  # the one before
        self.round += 1
        self._set_phase("hypothesis")
        model = model_to_dict(hypothesis)
        chains = growth.pumps(model)  # no queries: the segments whose repetition reaches the most new states
        self._emit({"type": "hypothesis", "round": self.round, "learner_round": learner_round,
                    "states": len(model["states"]), "model": model,
                    **({"planned": self._planned(hypothesis)} if self._oracle else {}),
                    "pumps": [{"segment": c["segment"], "tail": c["tail"]} for c in chains]})
        self.pipeline.on_hypothesis(model, chains)
        self._set_phase("equivalence")  # AALpy calls the oracle next

    def _on_counterexample(self, word: tuple, source: str) -> None:
        """Record a counterexample, and send it once more with other parameter classes before AALpy gets it. Every
        later hypothesis has to get it right.

        :param word: The counterexample up to its first wrong output.
        :param source: Where the word came from.
        :return: None. Raises Stop when the other classes answer differently.
        """
        self._oracle.required.setdefault(word, source)
        if self.phase == "equivalence" and self._eq_base is not None:
            self._cex_tests.append(self.counts["compared"] - self._eq_base[0])
        if word not in self._reported:
            self._reported.add(word)
            self._sul.on_worker(None, parallel=False).recheck(word)
            query_id, _ = self._sul.stored_query(word)
            self._emit({"type": "counterexample", "round": self.round, "cex": list(word), "oracle": source,
                        "query_id": query_id})
        if not self.params.get("verify"):
            self._set_phase("membership")

    def _on_violation(self, name: str, word: tuple, outputs: list[str], query_id: int | None) -> None:
        """Record a property violation that the system confirmed.

        :param name: Name of the property.
        :param word: Violating input word.
        :param outputs: Outputs the system gave.
        :param query_id: Query that holds them.
        :return: None.
        """
        suspected_bug = from_violation(self.project, self.id, self.params, name, list(word), outputs, query_id)
        self._emit({"type": "property_violation", "round": self.round, "property": name, "word": list(word),
                    "outputs": outputs, "query_id": query_id, "suspected_bug": suspected_bug})

    def _on_growth_check(self, result: dict[str, Any]) -> None:
        """Record a check of a counting segment.

        :param result: Segment, tail, cause and query count.
        :return: None.
        """
        self._emit({"type": "growth_check", "round": self.round, **result})

    @contextmanager
    def _diagnosing(self) -> Iterator[None]:
        """Check a counting segment on the system: its queries are marked, and do not count as equivalence tests.
        A stop during the check leaves the experiment in the diagnose phase, for its report."""
        sul = self._sul
        phase = self.phase
        self._set_phase("diagnose")
        purpose, sul.purpose = sul.purpose, "diagnose"
        try:
            yield
        finally:
            sul.purpose = purpose
        self._set_phase(phase)

    # -- ending early -----------------------------------------------------------------------------------------------
    def _stopped(self, stop: Stop) -> str:
        """Build and persist a report for an early stop.

        :param stop: Reason and evidence that interrupted learning.
        :return: Final experiment status.
        """
        if stop.kind == "conflict":
            try:
                self._set_phase("diagnose_conflict")
                self.report = self._diagnosis.report(stop)
            except Stop as interrupted:  # a time limit or a stop while the conflict was replayed
                stop = interrupted
        if stop.kind == "time_limit":
            return self._out_of_time(stop)
        if stop.kind != "conflict":
            self.report = stop_report(self.project, stop, self._learning_view)
        if stop.kind == "stopped":
            status = event = "stopped"
        else:
            status, event = "needs_refinement", "refinement"
        self._emit({"type": event, "report": self.report})
        return status

    def _out_of_time(self, stop: Stop) -> str:
        """Report the time limit, and keep the latest hypothesis as the model when it is likely the final one.

        :param stop: The stop at the time limit.
        :return: Final experiment status.
        """
        self.report = self._time_limit_report(self._sul.refute if self._sul else None) | stop.detail
        event = {"type": "time_limit", "states": self.report["hypothesis_states"], "report": self.report}
        if self.report["likely_final"]:
            self.model = self._latest
        if self.model:
            event["model"] = self.model
        self._emit(event)
        return "time_limit"

    def _check_can_replay(self) -> None:
        """Check experiment limits even when the conflict came from stored evidence before the SUL was created."""
        check_running(self.stop_event, self.deadline)
