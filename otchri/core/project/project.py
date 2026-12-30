"""One target, with everything the agent has set up and learned about it."""

from __future__ import annotations

import logging
import random
import threading
from collections.abc import Callable, Collection
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from otchri.core.inputs import Combo, InputAbstraction, concrete_name
from otchri.core.project import scenarios as proposed
from otchri.core.project.budget import Budget, BudgetExceeded
from otchri.core.project.current import (
    current_input_mapper,
    current_output_mapper,
    require_input_mapper,
    require_output_mapper,
)
from otchri.core.project.evidence import Evidence
from otchri.core.project.hosts import Hosts
from otchri.core.project.input_groups import InputGroups
from otchri.core.project.query import Query
from otchri.core.project.same_as import inherit
from otchri.core.project.target import TargetLease, claim_directory
from otchri.core.project.view import View
from otchri.core.store import COMPLETE, TraceStore, input_mapper_id, output_mapper_id
from otchri.core.suspected_bugs import SuspectedBugs
from otchri.input_mapper.host import InputMapperHost, WorkerError, WorkerTimeout

SAME_AS_SAMPLE = 20  # stored traces of the old version replayed on the new one before it inherits them
# what to do when stored traces are older than a change of the target; said wherever a query contradicts older ones
TARGET_CHANGED = (
    "If the target changed since (a fix, an update), its stored traces are outdated, and each experiment "
    "sets aside only one: load the input mapper as a new version instead (set_input_mapper with a changed "
    "file or config, without same_as) and learn on that."
)
log = logging.getLogger("otchri")


class Project:
    """A project directory. The parts have their own modules: who uses the ``target``, the ``budget``, the ``hosts``
    (worker processes), the input ``groups``, and the ``evidence`` (stored traces under the abstraction)."""

    def __init__(self, root: Path, *, step_timeout: float = 30.0, reset_timeout: float = 60.0):
        """Open a project directory and its trace store.

        :param root: Project directory to create or open.
        :param step_timeout: Per-step and output mapper call timeout in seconds.
        :param reset_timeout: Reset and input mapper setup timeout in seconds.
        :return: None.
        """
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._ownership = claim_directory(self.root)
        try:
            (self.root / "input_mappers").mkdir(exist_ok=True)
            self.store = TraceStore(self.root / "otchri.sqlite")
        except BaseException:
            self._ownership.close()
            raise
        self._lock = threading.RLock()  # versions, workers and trace views
        self.target = TargetLease()
        self.budget = Budget(self.store)
        self.hosts = Hosts(self.root, self.store, self._lock, step_timeout, reset_timeout)
        self.groups = InputGroups(self.store)
        self.evidence = Evidence(self.store, self.map_raws, self._lock)
        self.suspected_bugs = SuspectedBugs(self.store)
        self.rng = random.Random(0)  # parameter classes for query_sul; learning experiments use their own seed

    def close(self) -> None:
        """Stop the active owner, wait for release, and close workers and storage.

        :return: None.
        """
        self.target.close()
        with self._lock:
            if self._ownership is None:
                return
            with ExitStack() as cleanup:
                cleanup.callback(self._ownership.close)
                cleanup.callback(self.store.close)
                cleanup.callback(self.hosts.close)
                self._ownership = None

    # -- input mapper -----------------------------------------------------------------------------------------------
    @property
    def input_mapper_id(self) -> str | None:
        """The active input mapper version, or None before one is loaded."""
        return current_input_mapper(self.store)

    def set_input_mapper(self, path: str | Path, config: dict[str, Any] | None = None, *, same_as: str | None = None,
                          sample: int = SAME_AS_SAMPLE) -> dict[str, Any]:
        """Snapshot and start an input mapper, optionally checking reuse of earlier traces.

        :param path: Input mapper source path.
        :param config: Optional input mapper configuration.
        :param same_as: Earlier input mapper version whose traces may be reused.
        :param sample: Maximum number of traces to replay for comparison.
        :return: Loaded input mapper metadata and optional comparison report.
        """
        with self.target.access():
            origin = Path(path).resolve()
            source = origin.read_text()
            config = config or {}
            aid = input_mapper_id(source, config)
            if same_as is not None and sample < 1:
                raise ValueError(f"sample must be at least 1, got {sample}: it is the number of earlier traces to "
                                 "replay; nothing was loaded")
            if same_as is not None and same_as != aid and self.store.input_mapper(same_as) is None:
                raise ValueError(
                    f"no input mapper {same_as}: project_summary(section='input_mappers') shows the versions; "
                    "nothing was loaded"
                )
            info, abstraction = self._start_version(aid, source, config, origin, same_as)
            log.info("input mapper %s loaded: %d actions", aid, len(info["inputs"]))
            out = _loaded(aid, info, abstraction)
            if same_as is not None:
                out["same_as"] = self._reuse_traces(aid, same_as, sample)
            return out

    def load_input_mapper(self, aid: str) -> None:
        """Make a saved input mapper version the current one again, from its saved source and with its input groups.

        :param aid: Input mapper version.
        :return: None. When it does not start, the current one stays.
        """
        with self.target.access():
            if aid == self.input_mapper_id:
                return
            saved = self.store.input_mapper(aid)
            if saved is None:
                raise ValueError(f"no input mapper {aid}: project_summary(section='input_mappers') shows the versions")
            self._start_version(aid, saved["source"], saved["config"], Path(saved["origin"]), None)
            log.info("input mapper %s loaded again", aid)

    def return_to_input_mapper(self, aid: str) -> None:
        """Make the input mapper version from before the current one again. It is not started, so this works while
        its target
        is down: its next use starts it, as after a restart of the server.

        :param aid: Input mapper version that was current before.
        :return: None.
        """
        with self.target.access(), self._lock:
            if aid == self.input_mapper_id:
                return
            saved = self.store.input_mapper(aid)
            self.hosts.stop_input_mapper()
            self.store.set_meta("current_input_mapper", aid)
            self.store.log_event(
                "input_mapper",
                {"input_mapper_id": aid, "path": saved["origin"], "source": saved["source"], "inputs": saved["inputs"]},
            )
            log.info("input mapper %s is current again", aid)

    def loaded_instead_of(self, before: str) -> str | None:
        """Say that another input mapper version is current than before a call that loads one on its own.

        :param before: Input mapper version that was current then.
        :return: Which one is loaded now, and how to load the other one; None when it is the same.
        """
        now = self.input_mapper_id
        if now == before:
            return None
        name = Path(self.store.input_mapper(now)["origin"]).name
        return f"{now} ({name}) is loaded now and stays current. {self.call_to_load(before)} loads {before} again"

    def call_to_load(self, aid: str) -> str:
        """Spell the tool call that loads an input mapper version again. An agent often edits one file from version to
        version, so the call names the copy in the project when the file no longer holds this version.

        :param aid: Input mapper version.
        :return: The call.
        """
        saved = self.store.input_mapper(aid)
        path = Path(saved["origin"])
        try:
            unchanged = input_mapper_id(path.read_text(), saved["config"]) == aid
        except (OSError, UnicodeDecodeError):  # moved, deleted, or something else by now
            unchanged = False
        if not unchanged:
            path = self.hosts.input_mapper_path(aid).resolve()
        return f"set_input_mapper(path={str(path)!r}, config={saved['config']})"

    def _start_version(self, aid: str, source: str, config: dict[str, Any], origin: Path, same_as: str | None
                       ) -> tuple[dict[str, Any], InputAbstraction]:
        """Start an input mapper version, save it and make it the current one.

        :param aid: Its ID.
        :param source: Its source.
        :param config: Its configuration.
        :param origin: Where the source is from.
        :param same_as: Earlier version whose input groups it takes over, instead of those of the current one.
        :return: What the worker says about it, and its input groups.
        """
        with self._lock:
            previous = self.input_mapper_id
            known = self.store.input_mapper(aid) is not None
            info = self.hosts.switch_input_mapper(aid, source, config)
            self.store.add_input_mapper(source, config, str(origin), info["inputs"], info.get("params"))
            self.store.set_meta("current_input_mapper", aid)
            self.store.log_event("input_mapper", {"input_mapper_id": aid, "path": str(origin), "source": source,
                                             "inputs": info["inputs"]})
            # Previously loaded versions without a per-version partition still use the legacy groups.
            return info, self.groups.take_over(aid, aid if known else same_as or previous)

    def _reuse_traces(self, aid: str, same_as: str, sample: int) -> dict[str, Any]:
        """Let a version that was just loaded reuse the traces of an earlier one, if it answers like it.

        :param aid: The current version.
        :param same_as: The earlier version.
        :param sample: Maximum number of traces to replay.
        :return: The comparison report. Whatever it says, the current version stays loaded.
        """
        try:
            with self._lock:
                result = inherit(
                    self.store,
                    self.hosts.input_mapper(),
                    self.execute,
                    self.map_raws,
                    aid=aid,
                    old=same_as,
                    output_mapper_id=self.output_mapper_id,
                    sample=sample,
                )
                self.evidence.forget_traces()
        except (WorkerError, WorkerTimeout, BudgetExceeded) as exc:  # what it reused before stays as it is
            return {"ok": False, "inherited_traces": 0, "reason": f"the comparison did not finish: {exc}",
                    "next": f"{aid} is loaded and current. Solve the reason, then load it with "
                            "same_as again to reuse the earlier traces"}
        if not result["ok"]:
            self.store.revoke_inheritance(aid, same_as, self.output_mapper_id)
            self.evidence.forget_traces()
            result["next"] = (f"{aid} is loaded and current, without the traces of {same_as} (they stay "
                              "with it): start_learning collects new ones")
        return result

    def input_mappers(self) -> list[dict[str, Any]]:
        """List input mapper versions and their eligible evidence counts under the current output mapper.

        :return: Input mapper metadata and trace counts.
        """
        versions = self.store.input_mappers()
        mid, current = self.output_mapper_id, self.input_mapper_id
        for a in versions:
            a["traces"] = self.store.trace_count(a["id"], mid)
            a["current"] = a["id"] == current
        return versions

    def sample_value(self, action: str, param: str, cls: str) -> dict[str, Any]:
        """Draw one concrete value of a parameter class from the input mapper (its factory runs if it has one).

        :param action: Input mapper action name.
        :param param: Parameter of that action.
        :param cls: Class of that parameter.
        :return: ``{"value": ..., "fresh": bool}``.
        """
        return self.hosts.input_mapper().sample(action, param, cls)

    def validate_input_mapper(self) -> dict[str, Any]:
        """Try every parameter combination of every action after reset, as far as the budget goes.

        :return: Validation status and observations per concrete input, with ``not_run`` (the inputs left and why)
            when the budget ran out.
        """
        with self.target.access():
            report: dict[str, Any] = {}
            ab = self.input_abstraction()
            todo = [(action, combo) for action in ab.docs for combo in ab.all_combos(action)]
            out: dict[str, Any] = {"input_mapper_id": self.input_mapper_id, "inputs": report}
            for i, (action, combo) in enumerate(todo):
                try:
                    res = self.execute([(action, combo)], purpose="validate", abstraction=ab)
                except BudgetExceeded as exc:
                    out["not_run"] = {"inputs": [concrete_name(*step) for step in todo[i:]], "reason": str(exc)}
                    break
                report[concrete_name(action, combo)] = (
                    {"ok": True, "raw": res["steps"][0]["raw"], "query_id": res["query_id"]}
                    if res["status"] == COMPLETE else {"ok": False, "error": res["error"], "query_id": res["query_id"]})
            return out | {"all_ok": "not_run" not in out and all(r["ok"] for r in report.values())}

    # -- output mapper ------------------------------------------------------------------------------------------------
    @property
    def output_mapper_id(self) -> str | None:
        """The active output mapper version, or None before one is loaded."""
        return current_output_mapper(self.store)

    def set_output_mapper(self, path: str | Path) -> dict[str, Any]:
        """Activate an output mapper and re-abstract eligible stored observations.

        :param path: Output mapper source path.
        :return: A summary of the new observation view or a mapping error.
        """
        with self.target.access():
            origin = Path(path).resolve()
            source = origin.read_text()
            mid = output_mapper_id(source)
            host = self.hosts.new_output_mapper(mid, source)
            with self._lock:
                self.hosts.switch_output_mapper(host)
                self.store.add_output_mapper(source, str(origin))
                self.store.set_meta("current_output_mapper", mid)
                self.store.log_event("output_mapper", {"output_mapper_id": mid, "path": str(origin), "source": source})
            try:
                summary = (self.view().summary(terminal=host.terminal) if self.input_mapper_id
                           else {"output_mapper_id": mid, "traces": 0})
            except (WorkerError, WorkerTimeout) as exc:  # it fails on a stored observation: report, keep it installed
                summary = {"output_mapper_id": mid, "error": str(exc)}
            self.store.log_event("view", summary)
            log.info("output mapper %s: %s traces re-abstracted, %s distinct outputs, %s conflicts", mid,
                     summary.get("traces"), summary.get("distinct_outputs"), summary.get("conflicts"))
            return summary

    def map_raws(self, raws: list[Any]) -> list[str]:
        """Map a batch of concrete observations through the active output mapper.

        :param raws: Raw observations in step order.
        :return: Output symbols in the same order.
        """
        with self._lock:
            return self.hosts.output_mapper().map(raws) if raws else []

    def terminal_outputs(self) -> frozenset[str]:
        """Read the active output mapper's terminal declaration.

        :return: Output symbols declared absorbing.
        """
        return self.hosts.output_mapper().terminal

    def view(self, alphabet: Collection[str] | None = None, *,
             prefix_length: Callable[[tuple[str, ...]], int] | None = None) -> View:
        """Build an abstract view of complete, eligible traces, optionally truncated at the first out-of-alphabet input.

        :param alphabet: Optional allowlist of abstract inputs.
        :param prefix_length: Optional further limit on each trace's reusable prefix.
        :return: Abstract queries and their observation tree.
        """
        with self._lock:
            aid, mid = require_input_mapper(self.store), require_output_mapper(self.store)
            return self.evidence.view(aid, mid, self.input_abstraction(), alphabet, prefix_length)

    # -- inputs ------------------------------------------------------------------------------------------------
    def inputs(self) -> dict[str, str]:
        """Describe the current abstract input alphabet.

        :return: Descriptions keyed by input symbol.
        """
        return self.input_abstraction().symbols()

    def input_abstraction(self) -> InputAbstraction:
        """:return: The active input mapper's input abstraction, from its saved groups."""
        return self.groups.abstraction(require_input_mapper(self.store))

    def set_partition(self, partition: dict[str, Any], *, reason: str) -> dict[str, Any]:
        """Save a partition and re-abstract the eligible evidence.

        :param partition: Groups by action.
        :param reason: Explanation recorded in the project log.
        :return: The new alphabet and, when an output mapper is active, its view summary.
        """
        with self.target.access():
            with self._lock:
                aid = require_input_mapper(self.store)
                self.groups.save(aid, partition)
                inputs = self.inputs()
                self.store.log_event("inputs", {"input_mapper_id": aid, "partition": partition, "reason": reason,
                                                "inputs": sorted(inputs)})
            out: dict[str, Any] = {"inputs": inputs}
            if self.output_mapper_id:
                try:
                    out["view"] = self.view().summary(terminal=self.terminal_outputs())
                except (WorkerError, WorkerTimeout) as exc:  # as in set_output_mapper: the groups are saved
                    out["view"] = {"output_mapper_id": self.output_mapper_id, "error": str(exc)}
            log.info("inputs (%s): %s", reason, ", ".join(sorted(inputs)))
            return out

    def scenarios(self, *, for_learning: bool = False, input_mapper_id: str | None = None) -> list[dict[str, Any]]:
        """Spell the saved scenarios in the input groups of an input mapper version.

        :param for_learning: Whether to include a test word that preserves concrete class choices.
        :param input_mapper_id: Input mapper version, which need not be loaded; default the current one.
        :return: Scenario words and their rationales.
        """
        stored = self.store.get_meta("scenarios", [])
        if not stored:  # scenarios are only added once there is an input mapper
            return []
        groups = self.groups.abstraction(input_mapper_id or require_input_mapper(self.store))
        return proposed.in_groups(stored, groups, for_learning=for_learning)

    def add_scenarios(self, scenarios: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Resolve input words and save their concrete choices for future experiments.

        :param scenarios: Scenario dictionaries with inputs and optional rationales.
        :return: Current deduplicated scenarios.
        """
        with self._lock:
            stored = self.store.get_meta("scenarios", [])
            self.store.set_meta("scenarios", proposed.with_new(stored, scenarios, self.input_abstraction()))
            current = self.scenarios()
            self.store.log_event("scenarios", {"scenarios": current})
            return current

    # -- queries -----------------------------------------------------------------------------------------------
    def new_query(self, purpose: str, host: InputMapperHost | None = None, *, experiment_id: str | None = None,
                  worker: int | None = None, evidence: bool = True, input_mapper_id: str | None = None) -> Query:
        """Prepare a query on the target. Every query is made here, so each is charged and recorded the same way.

        :param purpose: Reason for running it.
        :param host: Input mapper worker to run it on; by default the project's own.
        :param experiment_id: Learning experiment that schedules it, if any.
        :param worker: Worker index when it runs next to other workers.
        :param evidence: False for queries outside the abstraction (fuzzing): stored, never learning evidence.
        :param input_mapper_id: Input mapper version ``host`` runs, when it is not the current one.
        :return: The query, not started.
        """
        return Query(
            self.store,
            self.budget,
            self.hosts.input_mapper if host is None else lambda: host,
            input_mapper_id or require_input_mapper(self.store),
            purpose,
            experiment_id=experiment_id,
            worker=worker,
            evidence=evidence,
        )

    def query_sul(self, inputs: list[str], *, purpose: str = "explore") -> dict[str, Any]:
        """Reset the target, concretize an input word, and record the query.

        :param inputs: Abstract or concrete input spellings in step order.
        :param purpose: Reason for executing the query.
        :return: Query status, observations, and record ID.
        """
        with self.target.access():
            ab = self.input_abstraction()
            return self.execute([ab.parse(a, self.rng) for a in inputs], purpose=purpose, abstraction=ab)

    def execute(
        self,
        steps: list[tuple[str, Combo]],
        *,
        purpose: str,
        abstraction: InputAbstraction | None = None,
        values: list[dict[str, Any] | None] | None = None,
        input_mapper_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a concrete query and record input mapper errors with the observed prefix.

        :param steps: Action and parameter class pairs in step order.
        :param purpose: Reason for executing the query.
        :param abstraction: Optional input abstraction for labeling the returned steps.
        :param values: Concrete values to send instead of their class's value, by step. A query with any is a fuzz
                       run: stored with status ``fuzz`` and never used as evidence.
        :param input_mapper_id: Stored input mapper version to run it on, if not the current one.
        :return: Query status, observations, and record ID.
        """
        values = values or [None] * len(steps)
        with (
            self.target.access(),
            self.hosts.input_mapper_for(input_mapper_id or require_input_mapper(self.store)) as host,
        ):
            ab = abstraction or self.input_abstraction()
            with self.new_query(purpose, host, evidence=not any(values), input_mapper_id=input_mapper_id) as query:
                error = None
                try:
                    query.reset(required_steps=len(steps))
                    for (action, combo), vals in zip(steps, values, strict=True):
                        query.step(action, combo, vals)
                except (WorkerError, WorkerTimeout) as exc:
                    error = exc
                query_id = query.finish(error)
        if error is not None:
            log.info("query %d (%s) failed: %s", query_id, purpose, str(error).splitlines()[0][:200])
        out_steps = []
        for action, combo, vals, raw in zip(query.actions, query.params, query.values, query.raws, strict=False):
            step: dict[str, Any] = {"input": ab.abstract(action, combo), "raw": raw}
            if combo:
                step["params"] = combo
            if vals:
                step["values"] = vals
            out_steps.append(step)
        record = self.store.query(query_id)
        return {"query_id": query_id, "status": record["status"], "error": record["error"], "steps": out_steps,
                "wall_s": round(record["wall_s"], 3)}


def _loaded(aid: str, info: dict[str, Any], abstraction: InputAbstraction) -> dict[str, Any]:
    """Describe an input mapper version that was just loaded.

    :param aid: Its ID.
    :param info: What the worker says about it.
    :param abstraction: Its input groups.
    :return: Its inputs and parameters, and the groups that had to change to fit it.
    """
    inputs = abstraction.symbols() if abstraction.partition else info["inputs"]
    out = {"input_mapper_id": aid, "class": info["input_mapper"], "inputs": inputs}
    if info.get("params"):
        out["params"] = info["params"]
    if abstraction.fitted or abstraction.dropped:
        partitioning: dict[str, Any] = {"inputs": sorted(inputs)}
        if abstraction.fitted:
            partitioning["new_groups"] = {action: [f"{action}[{group}]" for group in groups]
                                          for action, groups in abstraction.fitted.items()}
        if abstraction.dropped:
            partitioning["coarse_again"] = abstraction.dropped  # its groups do not fit this version
        out["input_partitioning"] = partitioning
    return out
