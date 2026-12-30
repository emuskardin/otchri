"""The project's learning experiments: start them (one at a time, or a batch over several input mappers), find them
again,
and restore those of earlier sessions from the event log."""

from __future__ import annotations

import logging
from itertools import count
from pathlib import Path
from typing import Any

from otchri.analysis.model import labels_for_snapshot
from otchri.analysis.properties import parse as parse_properties
from otchri.core.bounds import Bounds
from otchri.core.inputs import InputAbstraction, Scenario, unknown_inputs
from otchri.core.project.current import require_output_mapper
from otchri.core.project.project import Project
from otchri.learning.checks.hypothesis import DEFAULT_COUNTER_ROUNDS
from otchri.learning.experiments.batch import Batch, InputMapperBatch, VerifyBatch
from otchri.learning.experiments.experiment import ALGORITHMS, DEFAULT_MAX_OUTPUTS, DEFAULT_MAX_STATES, Experiment
from otchri.learning.experiments.progress import DEFAULT_LIKELY_FINAL_FACTOR, DEFAULT_LIKELY_FINAL_MIN_TESTS
from otchri.learning.growth import counter_check
from otchri.learning.system import oracles, parallel
from otchri.learning.system.sul import DEFAULT_TERMINAL_AUDIT_EVERY

DEFAULT_SEED = 1
log = logging.getLogger("otchri")


def differences(project: Project, experiment: Experiment, *, input_mapper: bool = True,
                version: str | None = None) -> list[str]:
    """What the project answers differently now than for an experiment, each with the call that restores it.

    Input groups count only for the experiment's own inputs: a query maps each of them to the same classes, or not.

    :param project: The project.
    :param experiment: The experiment.
    :param input_mapper: Whether the input mapper version must be the experiment's too.
    :param version: Input mapper version to answer with, which need not be loaded; default the current one.
    :return: One line per difference; empty when the project answers as it did.
    """
    out = []
    version = version or project.input_mapper_id
    p = experiment.params
    if input_mapper and p["input_mapper_id"] != version:
        out.append(
            f"input mapper: {experiment.id} used {p['input_mapper_id']}; "
            f"{project.call_to_load(p['input_mapper_id'])} loads it "
            "again"
        )
    if p["output_mapper_id"] != project.output_mapper_id:
        out.append(f"output mapper: {experiment.id} used {p['output_mapper_id']}; set_output_mapper(path="
                   f"{project.store.output_mapper_origin(p['output_mapper_id'])!r}) installs it again")
    if version is not None and "input_partition" in p:  # older experiments did not keep their groups
        now = project.groups.abstraction(version)
        then = InputAbstraction(now.docs, now.params, p["input_partition"])
        changed = [sym for sym in p["alphabet"] if _classes(then, sym) != _classes(now, sym)]
        if changed:
            first = "" if version == project.input_mapper_id else f"after {project.call_to_load(version)}, "
            out.append(f"input groups: {experiment.id}'s inputs {changed} stand for other classes now (current inputs: "
                       f"{sorted(now.symbols())}); {first}input_partitioning(split=...) or (merge=...) restores them")
    return out


def _classes(ab: InputAbstraction, symbol: str) -> list[tuple] | None:
    """The class combinations an input stands for, or None if the abstraction has no such input."""
    try:
        _, combos = ab.resolve(symbol)
    except ValueError:
        return None
    return sorted(tuple(sorted(c.items())) for c in combos)


def _scenarios_over(project: Project, alphabet: list[str], version: str | None = None) -> list[Scenario]:
    """The proposed scenarios that an experiment can run.

    :param project: The project.
    :param alphabet: The inputs of the experiment.
    :param version: Its input mapper version, which need not be loaded; default the current one.
    :return: Those that use only these inputs.
    """
    return [scenario["test"] for scenario in project.scenarios(for_learning=True, input_mapper_id=version)
            if all(symbol in alphabet for symbol in scenario["inputs"])]


class ExperimentRegistry:
    """At most one running learning experiment per project: the target has one state."""

    def __init__(self, project: Project):
        """Create an experiment registry and restore historical experiments.

        :param project: Project whose target and experiment history are managed.
        :return: None.
        """
        self.project = project
        self.experiments: dict[str, Experiment] = {}
        self.batches: dict[str, Batch] = {}
        self.latest: str | None = None  # the experiment or batch started last
        self._restore()

    def _restore(self) -> None:
        """Load prior learning experiments and state labels from the project event log.

        :return: None.
        """
        events: dict[str, list[dict[str, Any]]] = {}
        for e in self.project.store.events(kind="learning"):
            events.setdefault(e["data"]["experiment"], []).append(e)
        for experiment_id, evs in events.items():
            first = next((i for i, e in enumerate(evs) if e["data"]["type"] in ("admitted", "started")), None)
            if first is not None:
                self.experiments[experiment_id] = Experiment.restore(self.project, experiment_id, evs[first:])
        label_events: dict[str, list[dict[str, Any]]] = {}
        for e in self.project.store.events(kind="labels"):
            label_events.setdefault(e["data"]["experiment"], []).append(e)
        for experiment_id, evs in label_events.items():
            experiment = self.experiments.get(experiment_id)
            if experiment is not None and experiment._model_event is not None:
                experiment.labels = labels_for_snapshot(experiment.latest_model, experiment._model_event, evs)

    def start(self, **kw: Any) -> Experiment:
        """Start learning on the current input mapper, or verify a model on the input mapper version it was learned
        with.

        :param kw: Options accepted by _start.
        :return: The started background experiment.
        """
        _check_params(**kw)
        start = self._start if kw.get("verify") is None else self._start_verifying
        with self.project.target.access():
            return start(owns_target=True, **kw)

    def _start_verifying(self, *, verify: str, **kw: Any) -> Experiment:
        """Load the input mapper version of a finished experiment, which stays current, and verify the model on it.

        :param verify: The experiment whose model to check.
        :param kw: Other options accepted by _start.
        :return: The started background experiment. When it does not start, the input mapper is the one from before.
        """
        self._check_can_verify(verify, **kw)
        saved = self.get(verify).params
        # the model has these sizes already: a default could be too small for it
        limits = {name: saved[name] for name in ("max_states", "max_outputs") if name in saved}
        before = self.project.input_mapper_id
        self.project.load_input_mapper(saved["input_mapper_id"])
        try:
            return self._start(verify=verify, **limits | kw)
        except BaseException:
            self.project.return_to_input_mapper(before)
            raise

    def start_batch(self, input_mappers: list[dict[str, Any]], **kw: Any) -> InputMapperBatch:
        """Learn the same feature on several input mappers in order.

        :param input_mappers: Input mapper paths with optional configuration and inheritance references.
        :param kw: Learning options shared by every child experiment.
        :return: The started background batch.
        """
        if not input_mappers:
            raise ValueError("input_mappers must list at least one input mapper: {'path': ..., 'config': {...}}")
        for spec in input_mappers:
            if not isinstance(spec, dict) or "path" not in spec or set(spec) - {"path", "config", "same_as"}:
                raise ValueError(
                    f"each input mapper is {{'path': ..., 'config': {{...}}, 'same_as': ...}}, got {spec!r}"
                )
            if not Path(spec["path"]).is_file():
                raise FileNotFoundError(f"no input mapper file {spec['path']}")
        _check_params(**kw)
        with self.project.target.access():
            require_output_mapper(self.project.store)
            return self._launch(InputMapperBatch(self.project, self._start, input_mappers, kw))

    def verify_batch(self, experiment_ids: list[str], **kw: Any) -> VerifyBatch:
        """Verify the models of several finished experiments, those of one input mapper version together.

        :param experiment_ids: The experiments. When one of them cannot be verified, nothing is started.
        :param kw: Options shared by every child experiment.
        :return: The started background batch.
        """
        if not experiment_ids:
            raise ValueError("verify must name at least one finished experiment")
        _check_params(**kw)
        with self.project.target.access():
            by_input_mapper: dict[str, list[str]] = {}
            for experiment_id in dict.fromkeys(experiment_ids):
                self._check_can_verify(experiment_id, **kw)
                by_input_mapper.setdefault(self.get(experiment_id).params["input_mapper_id"], []).append(experiment_id)
            ordered = [
                experiment_id for same_input_mapper in by_input_mapper.values() for experiment_id in same_input_mapper
            ]
            return self._launch(VerifyBatch(self.project, self._start_verifying, ordered, kw))

    def _launch[B: Batch](self, batch: B) -> B:
        """Reserve the target for a batch and start it.

        :param batch: The batch.
        :return: The started batch.
        """
        self.project.target.claim(batch.id, batch.stop)
        try:
            batch.thread.start()
        except BaseException:
            self.project.target.release(batch.id)
            raise
        self.batches[batch.id] = batch
        self.latest = batch.id
        return batch

    def _start(self, *, algorithm: str = "kv", oracle: str = "auto", alphabet: list[str] | None = None,
               walks_per_state: int = oracles.DEFAULT_WALKS_PER_STATE, walk_len: int = oracles.DEFAULT_WALK_LEN,
               max_states: int | None = DEFAULT_MAX_STATES, max_outputs: int = DEFAULT_MAX_OUTPUTS,
               seed: int | None = None, workers: int = 1, time_limit_s: float | None = None, owns_target: bool = False,
               bounds: list[dict[str, Any]] | None = None, stop_on_counter: bool = True,
               properties: list[dict[str, Any]] | None = None, verify: str | None = None,
               counter_rounds: int = DEFAULT_COUNTER_ROUNDS, counter_queries: int = counter_check.DEFAULT_MAX_QUERIES,
               terminal_audit_every: int = DEFAULT_TERMINAL_AUDIT_EVERY,
               likely_final_factor: float = DEFAULT_LIKELY_FINAL_FACTOR,
               likely_final_min_tests: int = DEFAULT_LIKELY_FINAL_MIN_TESTS) -> Experiment:
        """Resolve the current learning configuration and launch an experiment.

        :param algorithm: AALpy learning algorithm.
        :param oracle: Equivalence test strategy.
        :param alphabet: Abstract inputs to learn, defaulting to all current inputs.
        :param walks_per_state: Random walks allowed per state access sequence.
        :param walk_len: Maximum random-walk length.
        :param max_states: Maximum allowed hypothesis states, or None for no limit.
        :param max_outputs: Maximum allowed distinct output symbols.
        :param seed: Seed for input choices and test generation. Left out, it is 1 for learning, so a repeated
                     experiment finds its tests in the store, and one that no experiment has used for verify, which
                     needs new tests.
        :param workers: Requested number of isolated input mapper workers.
        :param time_limit_s: Optional elapsed time limit in seconds.
        :param owns_target: Whether to claim the target directly instead of using a batch's lease.
        :param bounds: Inputs not taken past a depth ({"up", "down", "max"}; see otchri.core.bounds).
        :param stop_on_counter: Stop when a growing pump chain is confirmed on the system as a counter or a stack.
        :param properties: Safety properties to check on the finished model (see otchri.analysis.properties.parse).
        :param verify: A finished experiment whose model to check instead of learning one (its alphabet and bounds).
        :param counter_rounds: Hypotheses in a row over which a pump chain must grow before it is checked.
        :param counter_queries: Most words one check of a growing pump chain runs.
        :param terminal_audit_every: One in this many queries cut at a terminal output runs to the end.
        :param likely_final_factor: At a time limit, the latest hypothesis is likely final if it passed this many
                                    times the tests any earlier learning round needed...
        :param likely_final_min_tests: ...and at least this many.
        :return: The started background experiment.
        """
        require_output_mapper(self.project.store)
        checked = None
        if verify is not None:
            source = self.get(verify)
            checked, alphabet, bounds = source.model, source.params["alphabet"], source.params.get("bounds") or []
        inputs = self.project.inputs()
        alphabet = list(alphabet) if alphabet else sorted(inputs)
        unknown = [a for a in alphabet if a not in inputs]
        if unknown:
            raise ValueError(unknown_inputs(unknown, inputs))
        # validated before the experiment starts
        prefix_length = Bounds(bounds, alphabet).prefix_length if bounds else None
        view = self.project.view(alphabet, prefix_length=prefix_length)
        scenarios = _scenarios_over(self.project, alphabet)
        if oracle == "auto":
            oracle = "combined" if scenarios else "random_w"
        if oracle != "random_w" and not scenarios:
            raise ValueError(f"oracle {oracle!r} needs scenarios over this alphabet: propose_scenarios first")
        if seed is None:
            seed = DEFAULT_SEED if verify is None else self._unused_seed()
        params = {"algorithm": algorithm, "oracle": oracle, "scenarios": [list(s.inputs) for s in scenarios],
                  "alphabet": alphabet, "walks_per_state": walks_per_state, "walk_len": walk_len,
                  "max_states": max_states, "max_outputs": max_outputs, "seed": seed, "workers": workers,
                  "time_limit_s": time_limit_s, "counter_rounds": counter_rounds,
                  "counter_queries": counter_queries, "terminal_audit_every": terminal_audit_every,
                  "likely_final_factor": likely_final_factor, "likely_final_min_tests": likely_final_min_tests}
        if bounds:
            params["bounds"] = bounds
        if not stop_on_counter:
            params["stop_on_counter"] = False
        if properties:
            params["properties"] = parse_properties(properties)
        if verify:
            params["verify"] = verify
        # the groups as fitted to this input mapper version, not as saved for an earlier one
        params |= {"input_mapper_id": self.project.input_mapper_id, "output_mapper_id": self.project.output_mapper_id,
                   "input_partition": self.project.input_abstraction().partition}
        experiment = Experiment(self.project, params, scenarios, checked=checked, view=view)
        experiment.stored_conflicts = len(view.conflicts)
        if owns_target:
            self.project.target.claim(experiment.id, experiment.stop_event.set)
        try:
            experiment.thread.start()
        except BaseException:
            self.project.target.release(experiment.id)
            raise
        self.experiments[experiment.id] = experiment
        if owns_target:
            self.latest = experiment.id
        return experiment

    def _unused_seed(self) -> int:
        """The smallest seed that no experiment of the project has used.

        The same seed draws the same tests, and stored traces answer those without asking the system.

        :return: The seed.
        """
        used = [experiment.params.get("seed") for experiment in self.experiments.values()]
        return next(seed for seed in count(1) if seed not in used)

    def _check_can_verify(self, experiment_id: str, *, alphabet: list[str] | None = None,
                          bounds: list[dict[str, Any]] | None = None, oracle: str = "auto", **_: Any) -> None:
        """Refuse to verify an experiment without a finished model, with other inputs or bounds than its own, with an
        oracle that needs scenarios when none fits its inputs, or when the output mapper or the input groups of its
        input mapper
        version have changed since.

        :param experiment_id: The experiment whose model to check. Its input mapper version need not be loaded.
        :param alphabet: The alphabet asked for, if any: it must be the experiment's.
        :param bounds: The bounds asked for, if any: they must be the experiment's.
        :param oracle: The equivalence test strategy asked for.
        :param _: Options that hold for any experiment.
        :return: None. Raises ValueError saying what is wrong.
        """
        experiment = self.get(experiment_id)
        saved = experiment.params
        if not experiment.verification_ready:
            raise ValueError(f"{experiment_id} has no finished model (status {experiment.status})")
        if alphabet and sorted(alphabet) != sorted(saved["alphabet"]):
            raise ValueError(f"verify checks {experiment_id} on its own alphabet {saved['alphabet']}: "
                             "leave alphabet out")
        if bounds is not None:
            wanted, own = (Bounds(given, saved["alphabet"]).specs for given in (bounds, saved.get("bounds") or []))
            if wanted != own:
                raise ValueError(f"verify uses {experiment_id}'s saved bounds: leave checks.bounds out")
        changed = differences(self.project, experiment, version=saved["input_mapper_id"])
        if changed:
            raise ValueError(f"verify needs the project to answer as it did for {experiment_id}: " + "; ".join(changed))
        if oracle not in ("auto", "random_w") and not _scenarios_over(self.project, saved["alphabet"],
                                                                      saved["input_mapper_id"]):
            raise ValueError(f"oracle {oracle!r} needs scenarios over the inputs of {experiment_id}, "
                             f"{saved['alphabet']}: propose_scenarios first, or leave oracle.kind out")

    def get_batch(self, batch_id: str) -> Batch:
        """Look up a batch by ID.

        :param batch_id: ID of a batch in this registry.
        :return: The matching batch.
        """
        if batch_id not in self.batches:
            raise ValueError(f"no batch {batch_id} in this session: a batch is not kept when the server restarts, its "
                             "experiments are. project_summary(section='experiments') lists them; "
                             "start_learning(input_mappers=[...]) learns the input mappers that have none")
        return self.batches[batch_id]

    def ensure_idle(self) -> None:
        """Require that the target is available at the time of the check.

        :return: None.
        """
        with self.project.target.access():
            return

    def get(self, experiment_id: str | None = None) -> Experiment:
        """Look up an experiment, defaulting to the latest one registered.

        :param experiment_id: Optional experiment ID.
        :return: The requested or latest experiment.
        """
        if experiment_id is None:
            if not self.experiments:
                raise ValueError("no learning experiment yet: start_learning first")
            return list(self.experiments.values())[-1]
        if experiment_id not in self.experiments:
            raise ValueError(f"no experiment {experiment_id}")
        return self.experiments[experiment_id]


def _check_params(*, algorithm: str = "kv", oracle: str = "auto", workers: int = 1,
                  time_limit_s: float | None = None, walks_per_state: int = oracles.DEFAULT_WALKS_PER_STATE,
                  walk_len: int = oracles.DEFAULT_WALK_LEN,
                  max_states: int | None = DEFAULT_MAX_STATES, max_outputs: int = DEFAULT_MAX_OUTPUTS,
                  properties: list[dict[str, Any]] | None = None, counter_rounds: int = DEFAULT_COUNTER_ROUNDS,
                  counter_queries: int = counter_check.DEFAULT_MAX_QUERIES,
                  terminal_audit_every: int = DEFAULT_TERMINAL_AUDIT_EVERY,
                  likely_final_factor: float = DEFAULT_LIKELY_FINAL_FACTOR,
                  likely_final_min_tests: int = DEFAULT_LIKELY_FINAL_MIN_TESTS, **_: Any) -> None:
    """Reject invalid learning options before starting an experiment.

    :param algorithm: AALpy learning algorithm.
    :param oracle: Equivalence test strategy.
    :param workers: Requested worker count.
    :param time_limit_s: Optional elapsed time limit in seconds.
    :param walks_per_state: Random walks allowed per state access sequence.
    :param walk_len: Maximum random-walk length.
    :param max_states: Maximum allowed hypothesis states, or None for no limit.
    :param max_outputs: Maximum allowed distinct output symbols.
    :param properties: Safety properties to check on the finished model, if any.
    :param counter_rounds: Hypotheses in a row over which a pump chain must grow before it is checked.
    :param counter_queries: Most words one check of a growing pump chain runs.
    :param terminal_audit_every: One in this many queries cut at a terminal output runs to the end.
    :param likely_final_factor: Multiple of the longest earlier test count a likely final hypothesis passed.
    :param likely_final_min_tests: Fewest tests a likely final hypothesis passed.
    :param _: Additional options validated during experiment creation.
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
                              ("max_states", max_states, 1), ("max_outputs", max_outputs, 1),
                              ("counter_rounds", counter_rounds, 2), ("counter_queries", counter_queries, 1),
                              ("terminal_audit_every", terminal_audit_every, 1),
                              ("likely_final_factor", likely_final_factor, 0),
                              ("likely_final_min_tests", likely_final_min_tests, 0)):
        if value is None and key == "max_states":
            continue  # no state cap
        if value < least:
            raise ValueError(f"{key} must be at least {least}, got {value}")
