"""The project's learning jobs: start them (one at a time, or a batch over several adapters), find them again, and
restore those of earlier sessions from the event log."""

from __future__ import annotations

import logging
from itertools import count
from pathlib import Path
from typing import Any

from otchri.analysis.model import labels_for_snapshot
from otchri.analysis.properties import parse as parse_properties
from otchri.core.inputs import InputAbstraction, unknown_inputs
from otchri.core.project import Project
from otchri.learning.checks.hypothesis import DEFAULT_COUNTER_ROUNDS
from otchri.learning.heuristics import growth
from otchri.learning.heuristics.bounds import Bounds
from otchri.learning.jobs.batch import AdapterBatch
from otchri.learning.jobs.job import ALGORITHMS, DEFAULT_MAX_OUTPUTS, DEFAULT_MAX_STATES, LearningJob
from otchri.learning.jobs.progress import DEFAULT_LIKELY_FINAL_FACTOR, DEFAULT_LIKELY_FINAL_MIN_TESTS
from otchri.learning.system import oracles, parallel
from otchri.learning.system.sul import DEFAULT_TERMINAL_AUDIT_EVERY

DEFAULT_SEED = 1
log = logging.getLogger("otchri")


def differences(project: Project, job: LearningJob, *, adapter: bool = True) -> list[str]:
    """What the project answers differently now than for a job, each with the call that restores it.

    Input groups count only for the job's own inputs: a run maps each of them to the same classes, or not.

    :param project: The project.
    :param job: The job.
    :param adapter: Whether the adapter version must be the job's too.
    :return: One line per difference; empty when the project answers as it did.
    """
    out = []
    p = job.params
    if adapter and p["adapter_id"] != project.adapter_id:
        info = project.store.adapter(p["adapter_id"]) or {}
        out.append(f"adapter: {job.id} used {p['adapter_id']}; set_input_adapter(path={info.get('origin')!r}, "
                   f"config={info.get('config') or {}}) loads it again")
    if p["mapper_id"] != project.mapper_id:
        out.append(f"mapper: {job.id} used {p['mapper_id']}; set_output_mapper(path="
                   f"{project.store.mapper_origin(p['mapper_id'])!r}) installs it again")
    if project.adapter_id is not None and "input_partition" in p:  # older jobs did not keep their groups
        now = project.input_abstraction()
        then = InputAbstraction(now.docs, now.params, p["input_partition"])
        changed = [sym for sym in p["alphabet"] if _classes(then, sym) != _classes(now, sym)]
        if changed:
            out.append(f"input groups: {job.id}'s inputs {changed} stand for other classes now (current inputs: "
                       f"{sorted(now.symbols())}); input_partitioning(split=...) or (merge=...) restores them")
    return out


def _classes(ab: InputAbstraction, symbol: str) -> list[tuple] | None:
    """The class combinations an input stands for, or None if the abstraction has no such input."""
    try:
        _, combos = ab.resolve(symbol)
    except ValueError:
        return None
    return sorted(tuple(sorted(c.items())) for c in combos)


class JobRegistry:
    """At most one running learning job per project: the target has one state."""

    def __init__(self, project: Project):
        """Create a job registry and restore historical jobs.

        :param project: Project whose target and job history are managed.
        :return: None.
        """
        self.project = project
        self.jobs: dict[str, LearningJob] = {}
        self.batches: dict[str, AdapterBatch] = {}
        self.latest: str | None = None  # the job or batch started last
        self._restore()

    def _restore(self) -> None:
        """Load prior learning jobs and state labels from the project event log.

        :return: None.
        """
        events: dict[str, list[dict[str, Any]]] = {}
        for e in self.project.store.events(kind="learning"):
            events.setdefault(e["data"]["job"], []).append(e)
        for job_id, evs in events.items():
            first = next((i for i, e in enumerate(evs) if e["data"]["type"] in ("admitted", "started")), None)
            if first is not None:
                self.jobs[job_id] = LearningJob.restore(self.project, job_id, evs[first:])
        label_events: dict[str, list[dict[str, Any]]] = {}
        for e in self.project.store.events(kind="labels"):
            label_events.setdefault(e["data"]["job"], []).append(e)
        for job_id, evs in label_events.items():
            job = self.jobs.get(job_id)
            if job is not None and job._model_event is not None:
                job.labels = labels_for_snapshot(job.latest_model, job._model_event, evs)

    def start(self, **kw: Any) -> LearningJob:
        """Start learning on the current adapter.

        :param kw: Options accepted by _start.
        :return: The started background job.
        """
        _check_params(**kw)
        with self.project.target_access():
            return self._start(owns_target=True, **kw)

    def start_batch(self, adapters: list[dict[str, Any]], **kw: Any) -> AdapterBatch:
        """Learn the same feature on several adapters in order.

        :param adapters: Adapter paths with optional configuration and inheritance references.
        :param kw: Learning options shared by every child job.
        :return: The started background batch.
        """
        if not adapters:
            raise ValueError("adapters must list at least one adapter: {'path': ..., 'config': {...}}")
        for spec in adapters:
            if not isinstance(spec, dict) or "path" not in spec or set(spec) - {"path", "config", "same_as"}:
                raise ValueError(f"each adapter is {{'path': ..., 'config': {{...}}, 'same_as': ...}}, got {spec!r}")
            if not Path(spec["path"]).is_file():
                raise FileNotFoundError(f"no adapter file {spec['path']}")
        _check_params(**kw)
        with self.project.target_access():
            self.project._require_mapper()
            batch = AdapterBatch(self.project, self._start, adapters, kw)
            self.project.claim_target(batch.id, batch.stop)
            try:
                batch.thread.start()
            except BaseException:
                self.project.release_target(batch.id)
                raise
            self.batches[batch.id] = batch
            self.latest = batch.id
        return batch

    def _start(self, *, algorithm: str = "kv", oracle: str = "auto", alphabet: list[str] | None = None,
               walks_per_state: int = oracles.DEFAULT_WALKS_PER_STATE, walk_len: int = oracles.DEFAULT_WALK_LEN,
               max_states: int | None = DEFAULT_MAX_STATES, max_outputs: int = DEFAULT_MAX_OUTPUTS,
               seed: int | None = None, workers: int = 1, time_limit_s: float | None = None, owns_target: bool = False,
               walks_per_scenario: int = oracles.DEFAULT_WALKS_PER_SCENARIO,
               bounds: list[dict[str, Any]] | None = None, stop_on_counter: bool = True,
               properties: list[dict[str, Any]] | None = None, verify: str | None = None,
               counter_rounds: int = DEFAULT_COUNTER_ROUNDS, counter_queries: int = growth.DEFAULT_MAX_QUERIES,
               terminal_audit_every: int = DEFAULT_TERMINAL_AUDIT_EVERY,
               likely_final_factor: float = DEFAULT_LIKELY_FINAL_FACTOR,
               likely_final_min_tests: int = DEFAULT_LIKELY_FINAL_MIN_TESTS) -> LearningJob:
        """Resolve the current learning configuration and launch a job.

        :param algorithm: AALpy learning algorithm.
        :param oracle: Equivalence test strategy.
        :param alphabet: Abstract inputs to learn, defaulting to all current inputs.
        :param walks_per_state: Random walks allowed per state access sequence.
        :param walk_len: Maximum random-walk length.
        :param max_states: Maximum allowed hypothesis states, or None for no limit.
        :param max_outputs: Maximum allowed distinct output symbols.
        :param seed: Seed for input choices and test generation. Left out, it is 1 for learning, so a repeated job
                     finds its tests in the store, and one that no job has used for verify, which needs new tests.
        :param workers: Requested number of isolated adapter workers.
        :param time_limit_s: Optional elapsed time limit in seconds.
        :param owns_target: Whether to claim the target directly instead of using a batch's lease.
        :param walks_per_scenario: Additional walks from each scenario in combined mode.
        :param bounds: Inputs not taken past a depth ({"up", "down", "max"}; see otchri.learning.heuristics.bounds).
        :param stop_on_counter: Stop when a growing pump chain is confirmed on the system as a counter or a stack.
        :param properties: Safety properties to check on every hypothesis (see otchri.analysis.properties.parse).
        :param verify: A finished job whose model to check instead of learning one (its alphabet and bounds).
        :param counter_rounds: Hypotheses in a row over which a pump chain must grow before it is checked.
        :param counter_queries: Most words one check of a growing pump chain runs.
        :param terminal_audit_every: One in this many queries cut at a terminal output runs to the end.
        :param likely_final_factor: At a time limit, the latest hypothesis is likely final if it passed this many
                                    times the tests any earlier round needed...
        :param likely_final_min_tests: ...and at least this many.
        :return: The started background job.
        """
        self.project._require_mapper()
        checked = None
        if verify is not None:
            checked = self._checked_model(verify, alphabet)
            source = self.get(verify).params
            alphabet = source["alphabet"]
            saved_bounds = source.get("bounds") or []
            if bounds is not None and Bounds(bounds, alphabet).specs != Bounds(saved_bounds, alphabet).specs:
                raise ValueError(f"verify uses {verify}'s saved bounds: leave checks.bounds out")
            bounds = saved_bounds
        inputs = self.project.inputs()
        alphabet = list(alphabet) if alphabet else sorted(inputs)
        unknown = [a for a in alphabet if a not in inputs]
        if unknown:
            raise ValueError(unknown_inputs(unknown, inputs))
        prefix_length = Bounds(bounds, alphabet).prefix_length if bounds else None  # validated before the job starts
        view = self.project.view(alphabet, prefix_length=prefix_length)
        scenarios = [s["test"] for s in self.project.scenarios(for_learning=True)
                     if all(a in alphabet for a in s["inputs"])]
        if oracle == "auto":
            oracle = "combined" if scenarios else "random_w"
        if oracle != "random_w" and not scenarios:
            raise ValueError(f"oracle {oracle!r} needs scenarios over this alphabet: propose_scenarios first")
        if seed is None:
            seed = DEFAULT_SEED if verify is None else self._unused_seed()
        words = [list(s.inputs) for s in scenarios]
        job = LearningJob(self.project, {"algorithm": algorithm, "oracle": oracle, "scenarios": words,
                                 "alphabet": alphabet, "walks_per_state": walks_per_state,
                                 "walks_per_scenario": walks_per_scenario,
                                 "walk_len": walk_len, "max_states": max_states, "max_outputs": max_outputs,
                                 "seed": seed, "workers": workers, "time_limit_s": time_limit_s,
                                 "counter_rounds": counter_rounds, "counter_queries": counter_queries,
                                 "terminal_audit_every": terminal_audit_every,
                                 "likely_final_factor": likely_final_factor,
                                 "likely_final_min_tests": likely_final_min_tests,
                                 **({"bounds": bounds} if bounds else {}),
                                 **({} if stop_on_counter else {"stop_on_counter": False}),
                                 **({"properties": parse_properties(properties)} if properties else {}),
                                 **({"verify": verify} if verify else {}),
                                 "adapter_id": self.project.adapter_id,
                                 "mapper_id": self.project.mapper_id,
                                 # the groups as fitted to this adapter version, not as saved for an earlier one
                                 "input_partition": self.project.input_abstraction().partition}, scenarios,
                  checked=checked, view=view)
        job.stored_conflicts = len(view.conflicts)
        if owns_target:
            self.project.claim_target(job.id, job.stop_event.set)
        try:
            job.thread.start()
        except BaseException:
            self.project.release_target(job.id)
            raise
        self.jobs[job.id] = job
        if owns_target:
            self.latest = job.id
        return job

    def _unused_seed(self) -> int:
        """The smallest seed that no job of the project has used.

        The same seed draws the same tests, and stored traces answer those without asking the system.

        :return: The seed.
        """
        used = [job.params.get("seed") for job in self.jobs.values()]
        return next(seed for seed in count(1) if seed not in used)

    def _checked_model(self, job_id: str, alphabet: list[str] | None) -> dict[str, Any]:
        """The finished model a verify job checks, once the project answers as it did for that job.

        :param job_id: The job whose model to check.
        :param alphabet: The alphabet asked for, if any: it must be the job's.
        :return: The model.
        """
        job = self.get(job_id)
        if not job.verification_ready:
            raise ValueError(f"{job_id} has no finished model (status {job.status})")
        if alphabet and sorted(alphabet) != sorted(job.params["alphabet"]):
            raise ValueError(f"verify checks {job_id} on its own alphabet {job.params['alphabet']}: leave alphabet out")
        changed = differences(self.project, job)
        if changed:
            raise ValueError(f"verify needs the project to answer as it did for {job_id}: " + "; ".join(changed))
        return job.model

    def get_batch(self, batch_id: str) -> AdapterBatch:
        """Look up a batch by ID.

        :param batch_id: ID of a batch in this registry.
        :return: The matching batch.
        """
        if batch_id not in self.batches:
            raise ValueError(f"no batch {batch_id} in this session: a batch is not kept when the server restarts, its "
                             "jobs are. project_summary(section='jobs') lists them; start_learning(adapters=[...]) "
                             "learns the adapters that have none")
        return self.batches[batch_id]

    def ensure_idle(self) -> None:
        """Require that the target is available at the time of the check.

        :return: None.
        """
        with self.project.target_access():
            return

    def get(self, job_id: str | None = None) -> LearningJob:
        """Look up a job, defaulting to the latest one registered.

        :param job_id: Optional job ID.
        :return: The requested or latest job.
        """
        if job_id is None:
            if not self.jobs:
                raise ValueError("no learning job yet: start_learning first")
            return list(self.jobs.values())[-1]
        if job_id not in self.jobs:
            raise ValueError(f"no job {job_id}")
        return self.jobs[job_id]


def _check_params(*, algorithm: str = "kv", oracle: str = "auto", workers: int = 1,
                  time_limit_s: float | None = None, walks_per_state: int = oracles.DEFAULT_WALKS_PER_STATE,
                  walk_len: int = oracles.DEFAULT_WALK_LEN,
                  walks_per_scenario: int = oracles.DEFAULT_WALKS_PER_SCENARIO,
                  max_states: int | None = DEFAULT_MAX_STATES, max_outputs: int = DEFAULT_MAX_OUTPUTS,
                  properties: list[dict[str, Any]] | None = None, counter_rounds: int = DEFAULT_COUNTER_ROUNDS,
                  counter_queries: int = growth.DEFAULT_MAX_QUERIES,
                  terminal_audit_every: int = DEFAULT_TERMINAL_AUDIT_EVERY,
                  likely_final_factor: float = DEFAULT_LIKELY_FINAL_FACTOR,
                  likely_final_min_tests: int = DEFAULT_LIKELY_FINAL_MIN_TESTS, **_: Any) -> None:
    """Reject invalid learning options before starting a job.

    :param algorithm: AALpy learning algorithm.
    :param oracle: Equivalence test strategy.
    :param workers: Requested worker count.
    :param time_limit_s: Optional elapsed time limit in seconds.
    :param walks_per_state: Random walks allowed per state access sequence.
    :param walk_len: Maximum random-walk length.
    :param walks_per_scenario: Additional walks from each scenario in combined mode.
    :param max_states: Maximum allowed hypothesis states, or None for no limit.
    :param max_outputs: Maximum allowed distinct output symbols.
    :param properties: Safety properties to check while learning, if any.
    :param counter_rounds: Hypotheses in a row over which a pump chain must grow before it is checked.
    :param counter_queries: Most words one check of a growing pump chain runs.
    :param terminal_audit_every: One in this many queries cut at a terminal output runs to the end.
    :param likely_final_factor: Multiple of the longest earlier test count a likely final hypothesis passed.
    :param likely_final_min_tests: Fewest tests a likely final hypothesis passed.
    :param _: Additional options validated during job creation.
    :return: None.
    """
    if algorithm not in ALGORITHMS:
        raise ValueError(f"algorithm must be one of {sorted(ALGORITHMS)}")
    if oracle != "auto" and oracle not in oracles.ORACLES:
        raise ValueError(f"oracle must be 'auto' or one of {oracles.ORACLES}")
    parse_properties(properties or [])
    if not 1 <= workers <= parallel.MAX_WORKERS:
        raise ValueError(f"workers must be between 1 and {parallel.MAX_WORKERS}")
    if time_limit_s is not None and time_limit_s <= 0:
        raise ValueError("time_limit_s must be positive (or left out for no limit)")
    for key, value, least in (("walks_per_state", walks_per_state, 0), ("walk_len", walk_len, 1),
                              ("walks_per_scenario", walks_per_scenario, 0),
                              ("max_states", max_states, 1), ("max_outputs", max_outputs, 1),
                              ("counter_rounds", counter_rounds, 2), ("counter_queries", counter_queries, 1),
                              ("terminal_audit_every", terminal_audit_every, 1),
                              ("likely_final_factor", likely_final_factor, 0),
                              ("likely_final_min_tests", likely_final_min_tests, 0)):
        if value is None and key == "max_states":
            continue  # no state cap
        if value < least:
            raise ValueError(f"{key} must be at least {least}, got {value}")
