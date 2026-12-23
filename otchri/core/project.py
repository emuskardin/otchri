"""A project: one target system, its adapter versions, its trace store and its budgets."""

from __future__ import annotations

import json
import logging
import random
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from otchri.adapter.host import AdapterError, AdapterHost, AdapterTimeout, MapperHost
from otchri.core.candidates import Candidates, candidates_of, require_reproduced, was_reproduced
from otchri.core.inputs import Combo, InputAbstraction, Scenario, concrete_name
from otchri.core.obstree import Conflict, ObservationTree
from otchri.core.store import COMPLETE, ERROR, FUZZ, PARALLEL_PENDING, Trace, TraceStore, adapter_id, mapper_id

BUDGET_KEYS = ("max_queries", "max_steps", "max_wall_s")
SAME_AS_SAMPLE = 20  # stored traces of the old version replayed on the new one before it inherits them
FINDING_KINDS = ("finding", "note", "question", "retracted")
# what to do when stored traces are older than a change of the target; said wherever a run contradicts older ones
TARGET_CHANGED = ("If the target changed since (a fix, an update), its stored traces are outdated, and each job sets "
                  "aside only one: load the adapter as a new version instead (set_input_adapter with a changed file or "
                  "config, without same_as) and learn on that.")
log = logging.getLogger("otchri")


class BudgetExceeded(RuntimeError):
    pass


class NoAdapter(RuntimeError):
    pass


class NoMapper(RuntimeError):
    pass


class ProjectBusy(RuntimeError):
    """The project directory already has an active owner."""


@dataclass(frozen=True)
class AbstractRun:
    """One stored trace as the learner sees it: abstract inputs and output symbols, next to the concrete trace."""

    trace: Trace
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]


class View:
    """Stored traces of the current adapter, abstracted by the current input partition and mapper, as an
    observation tree."""

    def __init__(self, mapper_id: str, runs: list[AbstractRun], abstraction: InputAbstraction):
        """Build an observation tree from already abstracted traces.

        :param mapper_id: Mapper version that produced the output symbols.
        :param runs: Abstract traces and their concrete evidence.
        :param abstraction: Input partition used for the view.
        :return: None.
        """
        self.mapper_id = mapper_id
        self.runs = runs
        self.abstraction = abstraction
        self.tree = ObservationTree()
        for r in runs:
            self.tree.insert(r.inputs, r.outputs, r.trace.run_id)

    @property
    def conflicts(self) -> list[Conflict]:
        """Expose disagreements detected in the observation tree.

        :return: Conflicting prefixes with their evidence run IDs.
        """
        return self.tree.conflicts

    def per_input(self) -> dict[str, list[str]]:
        """Collect distinct outputs for each abstract input in first-observed order.

        :return: Output symbols keyed by abstract input.
        """
        out: dict[str, dict[str, None]] = {}
        for r in self.runs:
            for a, sym in zip(r.inputs, r.outputs, strict=True):
                out.setdefault(a, {})[sym] = None
        return {a: list(syms) for a, syms in out.items()}

    def symbol_counts(self) -> Counter[str]:
        """Count every mapped output, including observations after a conflict.

        :return: Occurrence counts keyed by output symbol.
        """
        return Counter(sym for r in self.runs for sym in r.outputs)

    def summary(self, top: int | None = 30, terminal: frozenset[str] = frozenset()) -> dict[str, Any]:
        """Summarize the view and any terminal violations.

        :param top: Maximum number of output symbols to display, each with the steps that gave it, or None for all.
        :param terminal: Mapper outputs declared absorbing.
        :return: Trace counts, examples, and refinement diagnostics.
        """
        outputs = self.symbol_counts().most_common()
        out = {
            "mapper_id": self.mapper_id,
            "traces": len(self.runs),
            "distinct_outputs": len(outputs),
            "outputs": dict(outputs[:top] if top is not None else outputs),
            "symbols_per_input": {a: len(syms) for a, syms in sorted(self.per_input().items())},
            "conflicts": len(self.conflicts),
            "first_conflicts": [{"inputs": list(c.inputs), "known": c.known, "observed": c.observed,
                                 "runs": [c.known_run, c.observed_run]} for c in self.conflicts[:3]],
        }
        if top is not None and len(outputs) > top:
            out["outputs_shown"] = f"the {top} most frequent of {len(outputs)}: observations(top=null) lists all"
        if terminal:
            violations = self.tree.terminal_violations(terminal)
            out["terminal"] = {"declared": sorted(terminal), "violations": len(violations),
                               "first_violations": violations[:3]}
        return out


class Run:
    """One query on the target: ``reset``, ``step`` concrete inputs, then ``finish`` records it, complete or
    failed. Every query goes through here, from run_word and from learning, so each is recorded the same way.
    ``host`` is a parallel worker's adapter; by default the project's own."""

    def __init__(self, project: Project, purpose: str, host: AdapterHost | None = None, *,
                 job_id: str | None = None, worker: int | None = None, evidence: bool = True,
                 adapter_id: str | None = None):
        """Prepare a query record for the active adapter.

        :param project: Project that owns the target and trace store.
        :param purpose: Reason for running the query.
        :param host: Parallel adapter host, or ``None`` for the project host.
        :param job_id: Learning job that scheduled the query, if any.
        :param worker: Worker index when the query ran concurrently, including worker zero.
        :param evidence: False for runs outside the abstraction (fuzzing): stored, never learning evidence.
        :param adapter_id: Adapter version ``host`` runs, when it is not the current one.
        :return: None.
        """
        self.project, self.purpose, self.host = project, purpose, host
        self.job_id, self.worker, self.evidence = job_id, worker, evidence
        self.aid = adapter_id or project._require_adapter()
        self.actions: list[str] = []
        self.params: list[Combo] = []
        self.values: list[dict[str, Any] | None] = []
        self.raws: list[Any] = []
        self.started: float | None = None
        self.run_id: int | None = None

    def __enter__(self) -> Run:
        """Enter the query recording context.

        :return: This run.
        """
        return self

    def __exit__(self, _type, error, _traceback) -> None:
        """Record an admitted query when an exception interrupts it.

        :param _type: Exception type, if raised.
        :param error: Exception that interrupted the query.
        :param _traceback: Traceback provided by the context manager.
        :return: None.
        """
        if error is not None and self.started is not None:
            self.finish(error)

    def reset(self, *, required_steps: int = 0) -> None:
        """Reserve a query against the project budget and reset the target.

        :param required_steps: Steps that must fit the remaining budget before reset.
        :return: None.
        """
        with self.project._budget_lock:
            self.project._check_budget(required_steps)
            self.started = time.perf_counter()
            self.project._active_runs[self] = 0
        (self.host or self.project._ensure_host()).reset()

    def step(self, action: str, combo: Combo, values: dict[str, Any] | None = None) -> Any:
        """Charge and execute one concrete action.

        :param action: Adapter action name.
        :param combo: Parameter classes to use.
        :param values: Concrete values to send instead of their class's value, by parameter (fuzzing only).
        :return: Raw observation from the adapter.
        """
        if values and self.evidence:
            raise ValueError("values outside the classes are for fuzz runs, which are never evidence")
        with self.project._budget_lock:
            self.project._check_budget(1, new_query=False)
            self.project._active_runs[self] += 1
        self.actions.append(action)
        self.params.append(combo)
        self.values.append(values or None)
        raw = (self.host or self.project._ensure_host()).step(action, combo, values)
        self.raws.append(raw)
        return raw

    def finish(self, error: BaseException | None = None) -> int:
        """Record the observed prefix and settle the query's budget usage.

        :param error: Optional cause of failure.
        :return: Existing or newly recorded run ID.
        """
        if self.run_id is not None:
            return self.run_id
        assert self.started is not None
        message = None
        status = PARALLEL_PENDING if self.worker is not None else COMPLETE
        if error is not None:
            status = ERROR
            where = f"after {len(self.raws)} steps" if self.raws else "reset"
            if len(self.raws) < len(self.actions):
                where = f"step {len(self.raws)} ({self.actions[-1]})"
            message = f"{where}: {error}"
            if isinstance(error, AdapterError) and error.traceback:
                message += "\n" + error.traceback
        if not self.evidence:
            status = FUZZ  # an error is kept in `error`; the run is never evidence either way
        with self.project._budget_lock:
            try:
                self.run_id = self.project.store.add_run(
                    self.aid, self.actions, self.raws, status=status, error=message,
                    purpose=self.purpose, params=self.params, attempted_steps=len(self.actions),
                    wall_s=time.perf_counter() - self.started, job_id=self.job_id, worker=self.worker,
                    values=self.values if any(self.values) else None,
                )
            finally:
                self.project._active_runs.pop(self, None)
        return self.run_id


class Project:
    def __init__(self, root: Path, *, step_timeout: float = 30.0, reset_timeout: float = 60.0):
        """Open a project directory and its trace store.

        :param root: Project directory to create or open.
        :param step_timeout: Per-step and mapper call timeout in seconds.
        :param reset_timeout: Reset and adapter setup timeout in seconds.
        :return: None.
        """
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._ownership = self._claim_directory()
        try:
            (self.root / "adapters").mkdir(exist_ok=True)
            self.store = TraceStore(self.root / "otchri.sqlite")
        except BaseException:
            self._ownership.close()
            raise
        self.step_timeout = step_timeout
        self.reset_timeout = reset_timeout
        self._host: AdapterHost | None = None
        self._mapper: MapperHost | None = None
        self._symbols: dict[tuple[str, int], tuple[str, ...]] = {}  # (mapper id, run id) -> output symbols
        self._traces: dict[tuple[str, str], list[Trace]] = {}  # (adapter, mapper) -> complete traces so far
        self._lock = threading.RLock()  # versions, hosts and trace views
        self._target = threading.Condition(threading.RLock())
        self._owner: tuple[str, Callable[[], None]] | None = None
        self._target_thread: int | None = None
        self._closing = False
        self._budget_lock = threading.RLock()
        self._active_runs: dict[Run, int] = {}  # running queries and their dispatched steps
        self._findings_lock = threading.Lock()  # tools run in threads: record_finding reads, then writes the list
        self.candidates = Candidates(self.store)
        self.rng = random.Random(0)  # parameter classes for run_word; learning jobs use their own seed

    def _claim_directory(self) -> sqlite3.Connection:
        """Hold a process-wide writer lock on a database separate from trace storage.

        :return: Connection that owns the directory until closed.
        """
        lock = sqlite3.connect(self.root / ".otchri.lock", timeout=0, check_same_thread=False)
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            lock.close()
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise ProjectBusy(f"project {self.root.resolve()} is already open in another Otchri instance") from exc
            raise
        return lock

    @contextmanager
    def target_access(self, owner: str | None = None):
        """Hold exclusive synchronous access while respecting job and batch ownership.

        :param owner: ID of the job or batch requesting access, if any.
        :return: A context manager that yields ``None`` once access is granted.
        """
        with self._target:
            current = threading.get_ident()
            previous = self._target_thread
            if previous != current:
                if self._closing:
                    raise ValueError("project is closing")
                if self._owner is not None and self._owner[0] != owner:
                    raise ValueError(f"learning {self._owner[0]} is running and owns the target; wait or stop_job")
            self._target_thread = current
            try:
                yield
            finally:
                self._target_thread = previous

    def claim_target(self, owner: str, stop: Callable[[], None]) -> None:
        """Reserve the target until a job or batch releases it.

        :param owner: ID that will own the target.
        :param stop: Callback that requests the job or batch to stop.
        :return: None.
        """
        with self.target_access():
            if self._owner is not None:
                raise ValueError(f"learning {self._owner[0]} is running and owns the target; wait or stop_job")
            self._owner = (owner, stop)

    def release_target(self, owner: str) -> None:
        """Release the reservation if it belongs to the supplied owner.

        :param owner: Current owner ID.
        :return: None.
        """
        with self._target:
            if self._owner is not None and self._owner[0] == owner:
                self._owner = None
                self._target.notify_all()

    def close(self) -> None:
        """Stop the active owner, wait for release, and close workers and storage.

        :return: None.
        """
        with self._target:
            self._closing = True
            if self._owner is not None:
                self._owner[1]()
                self._target.wait_for(lambda: self._owner is None)
        with self._lock:
            if self._ownership is None:
                return
            with ExitStack() as cleanup:
                cleanup.callback(self._ownership.close)
                cleanup.callback(self.store.close)
                for h in (self._host, self._mapper):
                    if h is not None:
                        cleanup.callback(h.close)
                self._host = self._mapper = None
                self._ownership = None

    # -- adapter -----------------------------------------------------------------------------------------------
    @property
    def adapter_id(self) -> str | None:
        """Read the active adapter version.

        :return: Adapter ID, or ``None`` before an adapter is loaded.
        """
        return self.store.get_meta("current_adapter")

    def set_input_adapter(self, path: str | Path, config: dict[str, Any] | None = None, *, same_as: str | None = None,
                          sample: int = SAME_AS_SAMPLE) -> dict[str, Any]:
        """Snapshot and start an adapter, optionally checking reuse of earlier traces.

        :param path: Adapter source path.
        :param config: Optional adapter configuration.
        :param same_as: Earlier adapter version whose traces may be reused.
        :param sample: Maximum number of traces to replay for comparison.
        :return: Loaded adapter metadata and optional comparison report.
        """
        with self.target_access():
            origin = Path(path).resolve()
            source = origin.read_text()
            config = config or {}
            aid = adapter_id(source, config)
            if same_as is not None and sample < 1:
                raise ValueError(f"sample must be at least 1, got {sample}: it is the number of earlier traces to "
                                 "replay; nothing was loaded")
            if same_as is not None and same_as != aid and self.store.adapter(same_as) is None:
                raise ValueError(f"no adapter {same_as}: project_summary(section='adapters') shows the versions; "
                                 "nothing was loaded")
            with self._lock:
                previous = self.adapter_id
                known = self.store.adapter(aid) is not None
                copy = self.root / "adapters" / f"{aid}.py"
                copy.write_text(source)
                host = self._new_host(copy, config)
                info = host.start()
                if self._host is not None:
                    self._host.close()
                self._host = host
                self.store.add_adapter(source, config, str(origin), info["inputs"], info.get("params"))
                self.store.set_meta("current_adapter", aid)
                self.store.log_event("adapter", {"adapter_id": aid, "path": str(origin), "source": source,
                                                 "inputs": info["inputs"]})
                if self.store.get_meta(f"partition:{aid}") is None:
                    # Previously loaded versions without a per-version partition still use the legacy groups.
                    base = aid if known else same_as or previous
                    ab = self._abstraction(aid, self._partition(base) if base else {})
                    self.store.set_meta(f"partition:{aid}", ab.partition)
                else:
                    ab = self.input_abstraction()
            log.info("adapter %s loaded: %d actions", aid, len(info["inputs"]))
            inputs = ab.symbols() if ab.partition else info["inputs"]
            out = {"adapter_id": aid, "class": info["adapter"], "inputs": inputs}
            if info.get("params"):
                out["params"] = info["params"]
            if ab.fitted or ab.dropped:
                out["input_partitioning"] = {"inputs": sorted(inputs)}
                if ab.fitted:
                    out["input_partitioning"]["new_groups"] = {a: [f"{a}[{g}]" for g in gs]
                                                               for a, gs in ab.fitted.items()}
                if ab.dropped:
                    out["input_partitioning"]["coarse_again"] = ab.dropped  # its groups do not fit this version
            if same_as is not None:
                try:
                    result = self._inherit(aid, same_as, sample)
                except (AdapterError, AdapterTimeout, BudgetExceeded) as exc:
                    # the adapter is current by now: report it as loaded, and leave what it reused before as it is
                    out["same_as"] = {"ok": False, "inherited_traces": 0,
                                      "reason": f"the comparison did not finish: {exc}",
                                      "next": f"{aid} is loaded and current. Solve the reason, then load it with "
                                              "same_as again to reuse the earlier traces"}
                    return out
                out["same_as"] = result
                if not result["ok"]:
                    with self._lock:
                        self.store.revoke_inheritance(aid, same_as, self.mapper_id)
                        self._traces.clear()
                    result["next"] = (f"{aid} is loaded and current, without the traces of {same_as} (they stay "
                                      "with it): start_learning collects new ones")
            return out

    def adapters(self) -> list[dict[str, Any]]:
        """List adapter versions and their eligible evidence counts under the current mapper.

        :return: Adapter metadata and trace counts.
        """
        versions = self.store.adapters()
        mid, current = self.mapper_id, self.adapter_id
        for a in versions:
            a["traces"] = self.store.trace_count(a["id"], mid)
            a["current"] = a["id"] == current
        return versions

    def _inherit(self, aid: str, old: str, sample: int) -> dict[str, Any]:
        """Replay half the sample from the longest traces and draw the rest at random. Restrict reuse to the mapper
        for mapped comparisons.

        :param aid: Current adapter version receiving the evidence.
        :param old: Earlier adapter version providing traces.
        :param sample: Maximum number of traces to replay.
        :return: Inheritance report with the first mismatch or number of eligible traces.
        """
        if old == aid:
            return {"ok": True, "inherited_traces": 0, "note": "the same version: nothing to carry over"}
        info = self.store.adapter(old)
        if info is None:
            raise ValueError(f"no adapter {old}: project_summary(section='adapters') shows the versions")
        new = self.store.adapter(aid)
        missing = sorted(set(info["inputs"]) - set(new["inputs"]))
        if missing:
            return {"ok": False, "reason": f"the new version has no input {missing}; inputs may be added, not "
                                           "removed or renamed", "inherited_traces": 0}
        mid = self.mapper_id
        traces = self.store.traces(old, mapper=mid)
        for action in info["inputs"]:
            previous = info["params"].get(action, {})
            current = new["params"].get(action, {})
            reason = _params_changed(action, previous, current)
            if reason:
                return {"ok": False, "reason": reason, "inherited_traces": 0}
        prefixes: dict[int, int] = {}
        dropped = 0
        cutting = self._host is not None and self._host.info.get("reusable_prefix")
        if cutting:
            # the new version answers like the old one only up to some point: reuse each trace up to there
            kept = []
            for t, k in zip(traces, self._host.reusable([t.raws for t in traces]), strict=True):
                if k == 0:
                    dropped += 1
                    continue
                if k < len(t.raws):
                    prefixes[t.run_id] = k
                    t = replace(t, actions=t.actions[:k], raws=t.raws[:k], params=t.params[:k])
                kept.append(t)
            traces = kept
            if not traces:
                return {"ok": False, "reason": "reusable_prefix keeps no step of any earlier trace",
                        "inherited_traces": 0}
        by_length = sorted(traces, key=lambda t: (-len(t.actions), t.run_id))
        picks = by_length[:sample // 2]
        rest = by_length[sample // 2:]
        picks += random.Random(0).sample(rest, min(len(rest), sample - len(picks)))
        compare = "outputs" if mid is not None else "raw"
        raw_verified = set()

        def observed(raws) -> list[Any]:
            """Normalize observations for the active replay comparison.

            :param raws: Raw observations in step order.
            :return: Mapped symbols or canonical JSON values.
            """
            return self.map_raws(list(raws)) if compare == "outputs" else [json.dumps(r, sort_keys=True)
                                                                            for r in raws]

        with self._lock:
            for checked, t in enumerate(picks, 1):
                res = self.execute(list(zip(t.actions, t.params, strict=True)), purpose="same_as_check")
                fail = {"ok": False, "inherited_traces": 0, "checked": checked, "old_run": t.run_id,
                        "new_run": res["run_id"],
                        "inputs": [concrete_name(a, c) for a, c in zip(t.actions, t.params, strict=True)]}
                if res["status"] != COMPLETE:
                    return fail | {"reason": f"the new version failed: {res['error'].splitlines()[0]}"}
                new_raws = [st["raw"] for st in res["steps"]]
                if json.dumps(t.raws, sort_keys=True) == json.dumps(new_raws, sort_keys=True):
                    raw_verified.add(t.run_id)
                for i, (a, b) in enumerate(zip(observed(t.raws), observed(new_raws), strict=True)):
                    if a != b:
                        what = "output" if compare == "outputs" else "raw observation"
                        return fail | {
                            "step": i, "old": a if compare == "outputs" else t.raws[i],
                            "new": b if compare == "outputs" else new_raws[i],
                            "reason": f"step {i} gives a different {what} than the old version's run "
                                      f"{t.run_id}. If the system is not deterministic there "
                                      "(probe(kind='volatility')), abstract that field in the mapper; otherwise "
                                      "the change is not behaviour-preserving and the new version starts with its "
                                      "own traces."}
            eligible = traces if mid is not None else picks
            run_ids = [t.run_id for t in eligible]
            self.store.set_inherits(aid, old, run_ids, mapper=mid, raw_verified=raw_verified, prefixes=prefixes)
            self._traces.clear()
            self.store.log_event("adapter_inherits", {"adapter_id": aid, "inherits": old, "checked": len(picks),
                                                     "mapper_id": mid, "inherited_traces": len(run_ids)})
        log.info("adapter %s inherits %d traces from %s (%d replayed)", aid, len(run_ids), old, len(picks))
        out = {"ok": True, "inherited_traces": len(run_ids), "checked": len(picks), "compared": compare}
        if cutting:
            out |= {"cut_by_reusable_prefix": len(prefixes), "dropped_by_reusable_prefix": dropped}
        return out

    # -- mapper ------------------------------------------------------------------------------------------------
    @property
    def mapper_id(self) -> str | None:
        """Read the active mapper version.

        :return: Mapper ID, or ``None`` before a mapper is loaded.
        """
        return self.store.get_meta("current_mapper")

    def set_output_mapper(self, path: str | Path) -> dict[str, Any]:
        """Activate a mapper and re-abstract eligible stored observations.

        :param path: Mapper source path.
        :return: A summary of the new observation view or a mapping error.
        """
        with self.target_access():
            origin = Path(path).resolve()
            source = origin.read_text()
            mid = mapper_id(source)
            copy = self.root / "mappers" / f"{mid}.py"
            copy.parent.mkdir(exist_ok=True)
            copy.write_text(source)
            host = MapperHost(copy, self.root / "logs" / "mapper.log", timeout=self.step_timeout)
            host.start()
            with self._lock:
                previous, self._mapper = self._mapper, host
                if previous is not None:
                    previous.close()
                self.store.add_mapper(source, str(origin))
                self.store.set_meta("current_mapper", mid)
                self.store.log_event("mapper", {"mapper_id": mid, "path": str(origin), "source": source})
            try:
                summary = (self.view().summary(terminal=host.terminal) if self.adapter_id
                           else {"mapper_id": mid, "traces": 0})
            except (AdapterError, AdapterTimeout) as exc:  # it fails on a stored observation: report, keep it installed
                summary = {"mapper_id": mid, "error": str(exc)}
            self.store.log_event("view", summary)
            log.info("mapper %s: %s traces re-abstracted, %s distinct outputs, %s conflicts", mid,
                     summary.get("traces"), summary.get("distinct_outputs"), summary.get("conflicts"))
            return summary

    def map_raws(self, raws: list[Any]) -> list[str]:
        """Map a batch of concrete observations through the active mapper.

        :param raws: Raw observations in step order.
        :return: Output symbols in the same order.
        """
        with self._lock:
            return self._ensure_mapper().map(raws) if raws else []

    @contextmanager
    def mapper_for(self, mid: str) -> Iterator[MapperHost]:
        """Use a saved mapper without switching the project's active abstraction."""
        source = self.store.mapper_source(mid)
        if source is None or mapper_id(source) != mid:
            raise ValueError(f"mapper version {mid} has no valid saved source")
        path = self.root / "mappers" / f"{mid}.py"
        if not path.is_file():
            path.parent.mkdir(exist_ok=True)
            path.write_text(source)
        elif path.read_text() != source:
            raise ValueError(f"mapper snapshot {mid} differs from its saved source")
        if mid == self.mapper_id:
            yield self._ensure_mapper()
            return
        host = MapperHost(path, self.root / "logs" / "mapper.log", timeout=self.step_timeout)
        try:
            host.start()
            yield host
        finally:
            host.close()

    def terminal_outputs(self) -> frozenset[str]:
        """Read the active mapper's terminal declaration.

        :return: Output symbols declared absorbing.
        """
        return self._ensure_mapper().terminal

    def view(self, alphabet: Collection[str] | None = None, *,
             prefix_length: Callable[[tuple[str, ...]], int] | None = None) -> View:
        """Build an abstract view of complete, eligible traces, optionally truncated at the first out-of-alphabet input.

        :param alphabet: Optional allowlist of abstract inputs.
        :param prefix_length: Optional further limit on each trace's reusable prefix.
        :return: Abstract runs and their observation tree.
        """
        with self._lock:
            aid, mid = self._require_adapter(), self._require_mapper()
            traces = self._traces.setdefault((aid, mid), [])
            traces += self.store.traces(aid, after=traces[-1].run_id if traces else 0, mapper=mid)
            ab = self.input_abstraction()
            projected = []
            allowed = None if alphabet is None else set(alphabet)
            for t in traces:
                word = tuple(ab.abstract(a, p) for a, p in zip(t.actions, t.params, strict=True))
                size = len(word) if allowed is None else next((i for i, a in enumerate(word) if a not in allowed),
                                                              len(word))
                if prefix_length is not None:
                    size = prefix_length(word[:size])
                if size == 0 and (allowed is not None or prefix_length is not None):
                    continue
                if size < len(word):
                    t = replace(t, actions=t.actions[:size], params=t.params[:size], raws=t.raws[:size])
                    word = word[:size]
                projected.append((t, word))
            todo = [t for t, _ in projected if len(self._symbols.get((mid, t.run_id), ())) < len(t.raws)]
            if todo:
                flat = iter(self.map_raws([raw for t in todo for raw in t.raws]))
                for t in todo:
                    self._symbols[(mid, t.run_id)] = tuple(next(flat) for _ in t.raws)
            runs = [AbstractRun(t, word, self._symbols.get((mid, t.run_id), ())[:len(word)])
                    for t, word in projected]
        return View(mid, runs, ab)

    def discard_runs(self, run_ids: list[int], status: str) -> None:
        """Change recorded statuses and remove the affected traces from cached views.

        :param run_ids: IDs of runs to discard from evidence.
        :param status: Status to assign to each run.
        :return: None.
        """
        drop = set(run_ids)
        with self._lock:
            self.store.set_status(run_ids, status)
            for aid, traces in self._traces.items():
                self._traces[aid] = [t for t in traces if t.run_id not in drop]

    def accept_parallel_runs(self, run_ids: list[int]) -> None:
        """Admit previously pending runs to the project's evidence.

        :param run_ids: Successfully checked concurrent runs.
        :return: None.
        """
        if not run_ids:
            return
        with self._lock:
            self.store.set_status(run_ids, COMPLETE, previous=PARALLEL_PENDING)
            self._traces.clear()  # newly eligible runs can precede already cached traces

    def revoke_inherited_run(self, run_id: int) -> bool:
        """Withdraw one trace from the active adapter's inherited evidence.

        :param run_id: Earlier adapter's run contradicted by a replay on the active version.
        :return: Whether the active adapter inherited this trace and stopped reusing it.
        """
        with self._lock:
            aid = self._require_adapter()
            parent = self.store.adapter(aid)["inherits"]
            if parent is None or not self.store.revoke_inheritance(aid, parent, self.mapper_id, run_id=run_id):
                return False
            self._traces.clear()
            return True

    def remembered_symbols(self, mapper_id: str, run_id: int) -> tuple[str, ...]:
        """Read the symbols previously observed for a run under the selected mapper.

        :param mapper_id: Version that produced the output symbols.
        :param run_id: Recorded run ID.
        :return: Cached symbols in order, or an empty tuple when unavailable.
        """
        with self._lock:
            return self._symbols.get((mapper_id, run_id), ())

    def remember_symbols(self, mapper_id: str, run_id: int, symbols: list[str]) -> None:
        """Cache a recorded run's mapped observations.

        :param mapper_id: Version that produced the output symbols.
        :param run_id: Recorded run ID.
        :param symbols: Mapped observations in order.
        :return: None.
        """
        with self._lock:
            self._symbols[(mapper_id, run_id)] = tuple(symbols)

    def inputs(self) -> dict[str, str]:
        """Describe the current abstract input alphabet.

        :return: Descriptions keyed by input symbol.
        """
        return self.input_abstraction().symbols()

    def input_abstraction(self) -> InputAbstraction:
        """Build the active adapter's input abstraction from its saved groups.

        :return: An input abstraction for the current adapter and its groups.
        """
        aid = self._require_adapter()
        return self._abstraction(aid, self._partition(aid))

    def _abstraction(self, aid: str, partition: dict[str, Any]) -> InputAbstraction:
        """Build an adapter version's input abstraction under some groups.

        :param aid: Adapter version.
        :param partition: Groups by action, fitted to the version's classes.
        :return: The input abstraction.
        """
        meta = self.store.adapter(aid)
        return InputAbstraction(meta["inputs"], meta["params"], partition)

    def _partition(self, aid: str) -> dict[str, Any]:
        """Read the input groups saved for an adapter version.

        :param aid: Adapter version.
        :return: Its groups by action; a project from before groups were kept per version has one set for all.
        """
        saved = self.store.get_meta(f"partition:{aid}")
        return saved if saved is not None else self.store.get_meta("partition", {})

    def set_partition(self, partition: dict[str, Any], *, reason: str) -> dict[str, Any]:
        """Save a partition and re-abstract the eligible evidence.

        :param partition: Groups by action.
        :param reason: Explanation recorded in the project log.
        :return: The new alphabet and, when a mapper is active, its view summary.
        """
        with self.target_access():
            with self._lock:
                aid = self._require_adapter()
                self.store.set_meta(f"partition:{aid}", partition)
                inputs = self.inputs()
                self.store.log_event("inputs", {"adapter_id": aid, "partition": partition, "reason": reason,
                                                "inputs": sorted(inputs)})
            out: dict[str, Any] = {"inputs": inputs}
            if self.mapper_id:
                try:
                    out["view"] = self.view().summary(terminal=self.terminal_outputs())
                except (AdapterError, AdapterTimeout) as exc:  # as in set_output_mapper: the groups are saved
                    out["view"] = {"mapper_id": self.mapper_id, "error": str(exc)}
            log.info("inputs (%s): %s", reason, ", ".join(sorted(inputs)))
            return out

    # -- queries -----------------------------------------------------------------------------------------------
    def run_word(self, inputs: list[str], *, purpose: str = "explore") -> dict[str, Any]:
        """Reset the target, concretize an input word, and record the query.

        :param inputs: Abstract or concrete input spellings in step order.
        :param purpose: Reason for executing the run.
        :return: Run status, observations, and record ID.
        """
        with self.target_access():
            ab = self.input_abstraction()
            return self.execute([ab.parse(a, self.rng) for a in inputs], purpose=purpose, abstraction=ab)

    def execute(self, steps: list[tuple[str, Combo]], *, purpose: str,
                abstraction: InputAbstraction | None = None,
                values: list[dict[str, Any] | None] | None = None, adapter_id: str | None = None) -> dict[str, Any]:
        """Execute a concrete query and record adapter errors with the observed prefix.

        :param steps: Action and parameter class pairs in step order.
        :param purpose: Reason for executing the run.
        :param abstraction: Optional input abstraction for labeling the returned steps.
        :param values: Concrete values to send instead of their class's value, by step. A run with any is a fuzz
                       run: stored with status ``fuzz`` and never used as evidence.
        :param adapter_id: Stored adapter version to run it on, if not the current one.
        :return: Run status, observations, and record ID.
        """
        values = values or [None] * len(steps)
        other = adapter_id not in (None, self.adapter_id)
        with self.target_access(), (self._stored_adapter(adapter_id) if other else nullcontext()) as host:
            ab = abstraction or self.input_abstraction()
            with Run(self, purpose, host, evidence=not any(values), adapter_id=adapter_id) as run:
                error = None
                try:
                    run.reset(required_steps=len(steps))
                    for (action, combo), vals in zip(steps, values, strict=True):
                        run.step(action, combo, vals)
                except (AdapterError, AdapterTimeout) as exc:
                    error = exc
                run_id = run.finish(error)
        if error is not None:
            log.info("run %d (%s) failed: %s", run_id, purpose, str(error).splitlines()[0][:200])
        out_steps = []
        for action, combo, vals, raw in zip(run.actions, run.params, run.values, run.raws, strict=False):
            step: dict[str, Any] = {"input": ab.abstract(action, combo), "raw": raw}
            if combo:
                step["params"] = combo
            if vals:
                step["values"] = vals
            out_steps.append(step)
        record = self.store.run(run_id)
        return {"run_id": run_id, "status": record["status"], "error": record["error"], "steps": out_steps,
                "wall_s": round(record["wall_s"], 3)}

    def sample_value(self, action: str, param: str, cls: str) -> dict[str, Any]:
        """Draw one concrete value of a parameter class from the adapter (its factory runs if it has one).

        :param action: Adapter action name.
        :param param: Parameter of that action.
        :param cls: Class of that parameter.
        :return: ``{"value": ..., "fresh": bool}``.
        """
        return self._ensure_host().sample(action, param, cls)

    def validate_adapter(self) -> dict[str, Any]:
        """Try every parameter combination of every action after reset, as far as the budget goes.

        :return: Validation status and observations per concrete input, with ``not_run`` (the inputs left and why)
            when the budget ran out.
        """
        with self.target_access():
            report: dict[str, Any] = {}
            ab = self.input_abstraction()
            todo = [(action, combo) for action in ab.docs for combo in ab.all_combos(action)]
            out: dict[str, Any] = {"adapter_id": self.adapter_id, "inputs": report}
            for i, (action, combo) in enumerate(todo):
                try:
                    res = self.execute([(action, combo)], purpose="validate", abstraction=ab)
                except BudgetExceeded as exc:
                    out["not_run"] = {"inputs": [concrete_name(*step) for step in todo[i:]], "reason": str(exc)}
                    break
                report[concrete_name(action, combo)] = (
                    {"ok": True, "raw": res["steps"][0]["raw"], "run_id": res["run_id"]}
                    if res["status"] == COMPLETE else {"ok": False, "error": res["error"], "run_id": res["run_id"]})
            return out | {"all_ok": "not_run" not in out and all(r["ok"] for r in report.values())}

    # -- scenarios (agent-proposed tests for the equivalence oracle) ---------------------------------------------
    def scenarios(self, *, for_learning: bool = False) -> list[dict[str, Any]]:
        """Project saved scenarios into the active input partition.

        :param for_learning: Whether to include a test word that preserves concrete class choices.
        :return: Projected scenario words and their rationales.
        """
        stored = self.store.get_meta("scenarios", [])
        if not stored:  # scenarios are only added once there is an adapter
            return []
        ab = self.input_abstraction()
        out = []
        for sc in stored:
            word, choices = [], {}
            for st in sc["steps"]:
                action = st["action"]
                params = ab.params.get(action, {})
                combos = [c for c in st["combos"] if c.keys() == params.keys()
                          and all(value in params[p] for p, value in c.items())]
                if action not in ab.docs or not combos:
                    break
                symbol = ab.abstract(action, combos[0])
                word.append(symbol)
                group = ab.resolve(symbol)[1]
                allowed = tuple((action, c) for c in combos if ab.abstract(action, c) == symbol)
                if len(allowed) < len(group):
                    choices[len(word) - 1] = allowed
            else:
                result = {"inputs": word, "rationale": sc.get("rationale", "")}
                if for_learning:
                    result["test"] = Scenario(tuple(word), choices)
                out.append(result)
        return out

    def add_scenarios(self, scenarios: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Resolve input words and save their concrete choices for future jobs.

        :param scenarios: Scenario dictionaries with inputs and optional rationales.
        :return: Current deduplicated scenarios.
        """
        with self._lock:
            ab = self.input_abstraction()
            stored = self.store.get_meta("scenarios", [])
            known = {json.dumps(sc["steps"], sort_keys=True) for sc in stored}
            for sc in scenarios:
                word = list(sc.get("inputs") or [])
                if not word:
                    raise ValueError("a scenario needs at least one input")
                steps = []
                for a in word:
                    action, combos = ab.resolve(a)  # raises on unknown inputs
                    steps.append({"action": action, "combos": combos})
                key = json.dumps(steps, sort_keys=True)
                if key not in known:
                    stored.append({"steps": steps, "rationale": sc.get("rationale", "")})
                    known.add(key)
            self.store.set_meta("scenarios", stored)
            current = self.scenarios()
            self.store.log_event("scenarios", {"scenarios": current})
            return current

    # -- findings (the agent's results, kept for later sessions) ---------------------------------------------------
    def findings(self) -> list[dict[str, Any]]:
        """Read the findings saved in this project.

        :return: Saved finding records.
        """
        return self.store.get_meta("findings", [])

    def record_finding(self, title: str | None, detail: str = "", kind: str | None = None, *,
                       finding_id: str | None = None, inputs: list[str] | None = None,
                       jobs: list[str] | None = None, runs: list[int] | None = None,
                       candidate: dict[str, Any] | None = None) -> dict[str, Any]:
        """Save a finding, update one by ID, or attach a candidate's evidence.

        An update keeps every field it does not give, the word, jobs and runs included, so changing a title
        loses no evidence. A finding is never turned into a note or question: that would drop it silently. The entry
        lists the candidates it was recorded from, and their status follows it.

        :param title: Short finding title.
        :param detail: Optional supporting detail.
        :param kind: Category of the entry; None keeps an updated entry's kind, and is ``finding`` for a new one or
                     for a retracted entry a candidate joins.
        :param finding_id: ID of an existing finding to update.
        :param inputs: Optional related input word.
        :param jobs: Optional supporting job IDs.
        :param runs: Optional supporting run IDs.
        :param candidate: Candidate whose word and evidence support the finding; a ``finding`` needs it
                          reproduced.
        :return: The saved finding record.
        """
        if kind is not None and kind not in FINDING_KINDS:
            raise ValueError(f"kind must be one of {FINDING_KINDS}")
        with self._findings_lock:
            found = self.findings()
            index = None
            old: dict[str, Any] = {}
            if finding_id is not None:
                index = next((i for i, f in enumerate(found) if f["id"] == finding_id), None)
                if index is None:
                    raise ValueError(f"no finding {finding_id}")
                old = found[index]
            # a candidate joining a retracted entry brings it back as a finding: kept retracted, the candidate would
            # be dismissed with it
            revived = candidate is not None and old.get("kind") == "retracted"
            kind = kind or ("finding" if revived else old.get("kind", "finding"))
            if old.get("kind") == "finding" and kind in ("note", "question"):
                raise ValueError(f"{finding_id} is a finding: record the {kind} without id to add it as its own "
                                 f"entry, or kind='retracted' to withdraw {finding_id}")
            known = self.candidates.all()
            linked = candidates_of(old, known) if old else []
            if kind == "finding" and candidate is None and old.get("kind") != "finding":
                behind = [c for c in known if c["id"] in linked]
                if behind and not any(was_reproduced(c) for c in behind):
                    require_reproduced(behind[0])  # a question does not become a finding by its ID alone
            if candidate is not None:
                if kind == "finding":
                    require_reproduced(candidate)
                linked = list(dict.fromkeys([*linked, candidate["id"]]))
                title = title or old.get("title") or candidate["title"]
                detail = "\n\n".join(filter(None, (old.get("detail"), detail)))
                inputs = inputs or old.get("inputs") or candidate["expect"][0]["word"]
                jobs = jobs or list(dict.fromkeys([*old.get("jobs", []), *candidate["job_ids"]]))
                runs = runs or list(dict.fromkeys([*old.get("runs", []), *candidate["run_ids"]]))
            else:  # an update keeps what it does not give
                title, detail = title or old.get("title"), detail or old.get("detail", "")
                inputs, jobs, runs = inputs or old.get("inputs"), jobs or old.get("jobs"), runs or old.get("runs")
            if not title:
                raise ValueError("record_finding needs a title or a candidate_id")
            entry: dict[str, Any] = {"id": finding_id or f"f{len(found) + 1}", "kind": kind, "title": title}
            for key, value in (("detail", detail), ("inputs", inputs), ("jobs", jobs), ("runs", runs),
                               ("candidates", linked)):
                if value:
                    entry[key] = value
            if index is None:
                found.append(entry)
            else:
                found[index] = entry
            self.store.set_meta("findings", found)
            self.store.log_event("finding", entry)
            self.candidates.follow_entries(entry, found)
        return entry

    # -- budgets -----------------------------------------------------------------------------------------------
    def set_budget(self, **limits: float | None) -> dict[str, Any]:
        """Update project budget limits.

        :param limits: Named limits to set, with ``None`` to remove a limit. One left out stays as it is.
        :return: Updated budget status.
        """
        bad = set(limits) - set(BUDGET_KEYS)
        if bad:
            raise ValueError(f"unknown budget keys {sorted(bad)}; known: {BUDGET_KEYS}")
        for key, value in limits.items():
            if value is not None and value < 0:
                raise ValueError(f"{key} must be 0 or more, or null to remove it, got {value}")
        with self._budget_lock:
            budget = self.store.get_meta("budget", {}) | limits
            self.store.set_meta("budget", {k: v for k, v in budget.items() if v is not None})
            return self.budget_status()

    def budget_status(self) -> dict[str, Any]:
        """Read configured limits alongside committed usage.

        :return: Usage, limits, and remaining budget by metric.
        """
        used = self.store.counts()
        limits = self.store.get_meta("budget", {})
        return {"used": used, "limits": limits,
                "remaining": {k: limits[k] - used[k.removeprefix("max_")] for k in limits}}

    def _check_budget(self, n_steps: int, *, new_query: bool = True) -> None:
        """Check capacity using recorded and in-flight work before dispatch.

        :param n_steps: Number of additional actions to admit.
        :param new_query: Whether to check the query limit for a new run.
        :return: None.
        """
        with self._budget_lock:
            limits = self.store.get_meta("budget", {})
            if not limits:
                return
            used = self.store.counts(rounded=False)
            queries = used["queries"] + len(self._active_runs)
            steps = used["steps"] + sum(self._active_runs.values())
            now = time.perf_counter()
            wall = used["wall_s"] + sum(now - run.started for run in self._active_runs)
            if new_query and "max_queries" in limits and queries + 1 > limits["max_queries"]:
                raise BudgetExceeded(f"query budget exhausted ({queries}/{limits['max_queries']})")
            if "max_steps" in limits and steps + n_steps > limits["max_steps"]:
                raise BudgetExceeded(f"step budget exhausted ({steps}+{n_steps} > {limits['max_steps']})")
            if "max_wall_s" in limits and wall >= limits["max_wall_s"]:
                raise BudgetExceeded(f"wall-time budget exhausted ({wall:.3f}s/{limits['max_wall_s']}s)")

    # -- internals ---------------------------------------------------------------------------------------------
    def _require_adapter(self) -> str:
        """Require an active adapter version.

        :return: The active adapter ID.
        """
        aid = self.adapter_id
        if aid is None:
            raise NoAdapter("no adapter loaded: write one and call set_input_adapter first")
        return aid

    def _require_mapper(self) -> str:
        """Require an active mapper version.

        :return: The active mapper ID.
        """
        mid = self.mapper_id
        if mid is None:
            raise NoMapper("no mapper set: write abstract(raw) -> str in a file and call set_output_mapper")
        return mid

    def _ensure_mapper(self) -> MapperHost:
        """Start the saved mapper on demand.

        :return: The running mapper host.
        """
        with self._lock:
            if self._mapper is None:
                mid = self._require_mapper()
                host = MapperHost(self.root / "mappers" / f"{mid}.py", self.root / "logs" / "mapper.log",
                                  timeout=self.step_timeout)
                host.start()
                self._mapper = host
            return self._mapper

    def _new_host(self, path: Path, config: dict[str, Any], worker: int = 0) -> AdapterHost:
        """Configure an adapter subprocess for a worker slot.

        :param path: Path to the snapshotted adapter source.
        :param config: Configuration to send to the adapter.
        :param worker: Worker index used for configuration and logging.
        :return: The configured adapter host before startup.
        """
        log_name = f"adapter.w{worker}.log" if worker else "adapter.log"
        return AdapterHost(path, config, self.root / "logs" / log_name, step_timeout=self.step_timeout,
                           reset_timeout=self.reset_timeout, worker=worker)

    @contextmanager
    def _stored_adapter(self, aid: str) -> Iterator[AdapterHost]:
        """Run a stored adapter version in place of the current one, which stops first so that the two never share
        the target. The current version starts again on its next use.

        :param aid: Adapter version.
        :return: Its host, closed on exit.
        """
        meta = self.store.adapter(aid)
        if meta is None:
            raise ValueError(f"no adapter {aid}: project_summary(section='adapters') shows the versions")
        with self._lock:
            if self._host is not None:
                self._host.close()
                self._host = None
        host = self._new_host(self.root / "adapters" / f"{aid}.py", meta["config"])
        try:
            host.start()
            yield host
        finally:
            host.close()

    def worker_hosts(self, n: int) -> list[AdapterHost]:
        """Start additional hosts for the current adapter.

        :param n: Total number of workers, including the project host.
        :return: Project host followed by caller-owned hosts.
        """
        aid = self._require_adapter()
        config = self.store.adapter(aid)["config"]
        hosts = [self._ensure_host()]
        try:
            for i in range(1, n):
                hosts.append(self._new_host(self.root / "adapters" / f"{aid}.py", config, worker=i))
                hosts[-1].start()
        except Exception:
            for h in hosts[1:]:
                h.close()
            raise
        return hosts

    def _ensure_host(self) -> AdapterHost:
        """Start the project adapter from its snapshot on demand.

        :return: The project adapter host.
        """
        with self._lock:
            if self._host is None:
                aid = self._require_adapter()
                meta = self.store.adapter(aid)
                host = self._new_host(self.root / "adapters" / f"{aid}.py", meta["config"])
                host.start()
                self._host = host
            return self._host


def _params_changed(action: str, previous: dict[str, list[str]], current: dict[str, list[str]]) -> str | None:
    """Why an action's earlier traces cannot be replayed on a new adapter version, or None if they can.

    :param action: Adapter action.
    :param previous: Its parameter classes in the earlier version.
    :param current: Its parameter classes in the new version.
    :return: The reason, with what to do, or None.
    """
    added, gone = sorted(current.keys() - previous.keys()), sorted(previous.keys() - current.keys())
    if added:
        return (f"{action!r} has new parameters {added}: its earlier traces sent no value for them, so they cannot "
                "be replayed")
    if gone:
        return f"{action!r} lost the parameters {gone} that its earlier traces sent"
    missing = {p: sorted(set(cs) - set(current[p])) for p, cs in previous.items() if set(cs) - set(current[p])}
    if missing:
        return (f"{action!r} no longer has the classes {missing} that its earlier traces used; classes may be "
                "added, not removed or renamed")
    return None
