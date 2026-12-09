"""A project: one target system, its adapter versions, its trace store and its budgets."""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from otchri.adapter.host import AdapterError, AdapterHost, AdapterTimeout, MapperHost
from otchri.core.inputs import Combo, InputAbstraction, concrete_name
from otchri.core.obstree import Conflict, ObservationTree
from otchri.core.store import COMPLETE, ERROR, Trace, TraceStore, adapter_id, mapper_id

BUDGET_KEYS = ("max_queries", "max_steps", "max_wall_s")
SAME_AS_SAMPLE = 20  # stored traces of the old version replayed on the new one before it inherits them
FINDING_KINDS = ("finding", "note", "question", "retracted")
log = logging.getLogger("otchri")


class BudgetExceeded(RuntimeError):
    pass


class NoAdapter(RuntimeError):
    pass


class NoMapper(RuntimeError):
    pass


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
        self.mapper_id = mapper_id
        self.runs = runs
        self.abstraction = abstraction
        self.tree = ObservationTree()
        for r in runs:
            self.tree.insert(r.inputs, r.outputs, r.trace.run_id)

    @property
    def conflicts(self) -> list[Conflict]:
        return self.tree.conflicts

    def per_input(self) -> dict[str, list[str]]:
        """For each abstract input, the distinct symbols that followed it, in order of first appearance."""
        out: dict[str, dict[str, None]] = {}
        for r in self.runs:
            for a, sym in zip(r.inputs, r.outputs, strict=True):
                out.setdefault(a, {})[sym] = None
        return {a: list(syms) for a, syms in out.items()}

    def symbol_counts(self) -> Counter[str]:
        """Every symbol in the stored traces (including those past a conflict) and how often it occurs."""
        return Counter(sym for r in self.runs for sym in r.outputs)

    def summary(self, top: int = 15, terminal: frozenset[str] = frozenset()) -> dict[str, Any]:
        outputs = self.symbol_counts().most_common()
        out = {
            "mapper_id": self.mapper_id,
            "traces": len(self.runs),
            "distinct_outputs": len(outputs),
            "outputs": dict(outputs[:top]),
            "symbols_per_input": {a: len(syms) for a, syms in sorted(self.per_input().items())},
            "conflicts": len(self.conflicts),
            "first_conflicts": [{"inputs": list(c.inputs), "known": c.known, "observed": c.observed,
                                 "runs": [c.known_run, c.observed_run]} for c in self.conflicts[:3]],
        }
        if terminal:
            violations = self.tree.terminal_violations(terminal)
            out["terminal"] = {"declared": sorted(terminal), "violations": len(violations),
                               "first_violations": violations[:3]}
        return out


class Run:
    """One query on the target: ``reset``, ``step`` concrete inputs, then ``finish`` records it, complete or
    failed. Every query goes through here, from run_word and from learning, so each is recorded the same way.
    ``host`` is a parallel worker's adapter; by default the project's own."""

    def __init__(self, project: Project, purpose: str, host: AdapterHost | None = None):
        self.project, self.purpose, self.host = project, purpose, host
        self.aid = project._require_adapter()
        self.actions: list[str] = []
        self.params: list[Combo] = []
        self.raws: list[Any] = []
        self.started = time.perf_counter()
        self.run_id: int | None = None

    def reset(self) -> None:
        (self.host or self.project._ensure_host()).reset()

    def step(self, action: str, combo: Combo) -> Any:
        self.actions.append(action)
        self.params.append(combo)
        raw = (self.host or self.project._ensure_host()).step(action, combo)
        self.raws.append(raw)
        return raw

    def finish(self, error: BaseException | None = None) -> int:
        """Record the run: complete, or failed with the steps that succeeded and a description of ``error``. A run
        is recorded once: finishing it again returns its id."""
        if self.run_id is not None:
            return self.run_id
        message = None
        if error is not None:
            where = f"step {len(self.raws)} ({self.actions[-1]})" if self.actions else "reset"
            message = f"{where}: {error}"
            if isinstance(error, AdapterError) and error.traceback:
                message += "\n" + error.traceback
        self.run_id = self.project.store.add_run(self.aid, self.actions, self.raws,
                                                 status=ERROR if error else COMPLETE, error=message,
                                                 purpose=self.purpose, params=self.params,
                                                 wall_s=time.perf_counter() - self.started)
        return self.run_id


class Project:
    def __init__(self, root: Path, *, step_timeout: float = 30.0, reset_timeout: float = 60.0):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "adapters").mkdir(exist_ok=True)
        self.store = TraceStore(self.root / "otchri.sqlite")
        self.step_timeout = step_timeout
        self.reset_timeout = reset_timeout
        self._host: AdapterHost | None = None
        self._mapper: MapperHost | None = None
        self._symbols: dict[tuple[str, int], tuple[str, ...]] = {}  # (mapper id, run id) -> output symbols
        self._traces: dict[str, list[Trace]] = {}  # adapter id -> complete traces loaded so far (runs only grow)
        self._lock = threading.RLock()  # one query at a time: the target has one state
        self._findings_lock = threading.Lock()  # tools run in threads: record_finding reads, then writes the list
        self.rng = random.Random(0)  # parameter classes for run_word; learning jobs use their own seed

    def close(self) -> None:
        with self._lock:
            for h in (self._host, self._mapper):
                if h is not None:
                    h.close()
            self._host = self._mapper = None
            self.store.close()

    # -- adapter -----------------------------------------------------------------------------------------------
    @property
    def adapter_id(self) -> str | None:
        return self.store.get_meta("current_adapter")

    def load_adapter(self, path: str | Path, config: dict[str, Any] | None = None, *, same_as: str | None = None,
                     sample: int = SAME_AS_SAMPLE) -> dict[str, Any]:
        """Snapshot the adapter source into the project (so its id always matches what runs) and start it.
        With ``same_as`` (an earlier version's id), the new version inherits that version's traces if it answers a
        sample of them the same way (see ``_inherit``)."""
        origin = Path(path).resolve()
        source = origin.read_text()
        config = config or {}
        with self._lock:
            aid = adapter_id(source, config)
            copy = self.root / "adapters" / f"{aid}.py"
            copy.write_text(source)
            host = self._new_host(copy, config)
            try:
                info = host.start()
            except Exception:
                host.close()
                raise
            if self._host is not None:
                self._host.close()
            self._host = host
            self.store.add_adapter(source, config, str(origin), info["inputs"], info.get("params"))
            self.store.set_meta("current_adapter", aid)
            self.store.log_event("adapter", {"adapter_id": aid, "path": str(origin), "source": source,
                                             "inputs": info["inputs"]})
        log.info("adapter %s loaded: %d actions", aid, len(info["inputs"]))
        out = {"adapter_id": aid, "class": info["adapter"], "inputs": info["inputs"]}
        if info.get("params"):
            out["params"] = info["params"]
        if same_as is not None:
            out["same_as"] = self._inherit(aid, same_as, sample)
        return out

    def adapters(self) -> list[dict[str, Any]]:
        """Every adapter version: where it came from, its config and inputs, its traces (own and inherited)."""
        versions = self.store.adapters()
        own = {a["id"]: a["own_traces"] for a in versions}
        for a in versions:
            a["traces"] = sum(own.get(x, 0) for x in self.store.lineage(a["id"]))
            a["current"] = a["id"] == self.adapter_id
        return versions

    def _inherit(self, aid: str, old: str, sample: int) -> dict[str, Any]:
        """Replay a sample of ``old``'s stored traces (the longest half, the rest at random) on the loaded version
        ``aid``, with the same concrete inputs. If every step answers as stored (the same output symbols under the
        current mapper, or the same raw observation before there is one), ``aid`` inherits ``old``'s traces:
        learning reuses them instead of querying again. Otherwise nothing is inherited and the first difference is
        reported. The replays are stored as runs of ``aid`` either way."""
        if old == aid:
            return {"ok": True, "inherited_traces": 0, "note": "the same version: nothing to carry over"}
        info = self.store.adapter(old)
        if info is None:
            raise ValueError(f"no adapter {old}: list_adapters shows the versions")
        missing = sorted(set(info["inputs"]) - set(self.store.adapter(aid)["inputs"]))
        if missing:
            return {"ok": False, "reason": f"the new version has no input {missing}; inputs may be added, not "
                                           "removed or renamed", "inherited_traces": 0}
        traces = self.store.traces(old)
        by_length = sorted(traces, key=lambda t: (-len(t.actions), t.run_id))
        picks = by_length[:sample // 2]
        rest = by_length[sample // 2:]
        picks += random.Random(0).sample(rest, min(len(rest), sample - len(picks)))
        compare = "outputs" if self.mapper_id is not None else "raw"

        def observed(raws) -> list[Any]:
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
                for i, (a, b) in enumerate(zip(observed(t.raws), observed(new_raws), strict=True)):
                    if a != b:
                        what = "output" if compare == "outputs" else "raw observation"
                        return fail | {
                            "step": i, "old": a if compare == "outputs" else t.raws[i],
                            "new": b if compare == "outputs" else new_raws[i],
                            "reason": f"step {i} gives a different {what} than the old version's run "
                                      f"{t.run_id}. If the system is not deterministic there (probe_volatility), "
                                      "abstract that field in the mapper; otherwise the change is not "
                                      "behaviour-preserving and the new version starts with its own traces."}
            self.store.set_inherits(aid, old)
            self._traces.pop(aid, None)
            self.store.log_event("adapter_inherits", {"adapter_id": aid, "inherits": old, "checked": len(picks)})
        log.info("adapter %s inherits %d traces from %s (%d replayed)", aid, len(traces), old, len(picks))
        return {"ok": True, "inherited_traces": len(traces), "checked": len(picks), "compared": compare}

    # -- mapper ------------------------------------------------------------------------------------------------
    @property
    def mapper_id(self) -> str | None:
        return self.store.get_meta("current_mapper")

    def set_mapper(self, path: str | Path) -> dict[str, Any]:
        """Install an agent-written mapper and re-abstract every stored trace with it (no new queries)."""
        origin = Path(path).resolve()
        source = origin.read_text()
        mid = mapper_id(source)
        copy = self.root / "mappers" / f"{mid}.py"
        copy.parent.mkdir(exist_ok=True)
        copy.write_text(source)
        host = MapperHost(copy, self.root / "logs" / "mapper.log", timeout=self.step_timeout)
        try:
            host.start()
        except Exception:
            host.close()
            raise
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
        except AdapterError as exc:  # the new mapper fails on a stored observation: report, keep it installed
            summary = {"mapper_id": mid, "error": str(exc)}
        self.store.log_event("view", summary)
        log.info("mapper %s: %s traces re-abstracted, %s distinct outputs, %s conflicts", mid,
                 summary.get("traces"), summary.get("distinct_outputs"), summary.get("conflicts"))
        return summary

    def map_raws(self, raws: list[Any]) -> list[str]:
        return self._ensure_mapper().map(raws) if raws else []

    def terminal_outputs(self) -> frozenset[str]:
        """Output symbols the current mapper declares absorbing (its TERMINAL)."""
        return self._ensure_mapper().terminal

    def view(self) -> View:
        """Every complete trace of the current adapter, abstracted by the current input partition and mapper.
        Traces are loaded from the store once; output symbols are cached per mapper version."""
        aid = self._require_adapter()
        mid = self._require_mapper()
        traces = self._traces.setdefault(aid, [])
        traces += self.store.traces(aid, after=traces[-1].run_id if traces else 0)
        todo = [t for t in traces if (mid, t.run_id) not in self._symbols]
        if todo:
            flat = self.map_raws([r for t in todo for r in t.raws])
            i = 0
            for t in todo:
                self._symbols[(mid, t.run_id)] = tuple(flat[i:i + len(t.raws)])
                i += len(t.raws)
        ab = self.input_abstraction()
        runs = [AbstractRun(t, tuple(ab.abstract(a, p) for a, p in zip(t.actions, t.params, strict=True)),
                            self._symbols[(mid, t.run_id)]) for t in traces]
        return View(mid, runs, ab)

    def discard_runs(self, run_ids: list[int], status: str) -> None:
        """Mark runs as no longer evidence (e.g. ``interfered``): they stay stored but leave every view."""
        drop = set(run_ids)
        with self._lock:
            self.store.set_status(run_ids, status)
            for aid, traces in self._traces.items():
                self._traces[aid] = [t for t in traces if t.run_id not in drop]

    def inputs(self) -> dict[str, str]:
        """The abstract inputs under the current partition, with their docs."""
        return self.input_abstraction().symbols()

    def input_abstraction(self) -> InputAbstraction:
        """The current adapter's actions under the project's input partition. The partition is kept by action
        name, so it carries over to a new adapter version or another implementation with the same classes."""
        meta = self.store.adapter(self._require_adapter())
        return InputAbstraction(meta["inputs"], meta["params"], self.store.get_meta("partition", {}))

    def set_partition(self, partition: dict[str, Any], *, reason: str) -> dict[str, Any]:
        """Install a new input partition and re-abstract the stored traces and scenarios (no new queries)."""
        with self._lock:
            self.store.set_meta("partition", partition)
            inputs = self.inputs()
            self.store.log_event("inputs", {"partition": partition, "reason": reason, "inputs": sorted(inputs)})
        out: dict[str, Any] = {"inputs": inputs}
        if self.mapper_id:
            out["view"] = self.view().summary(terminal=self.terminal_outputs())
        log.info("inputs (%s): %s", reason, ", ".join(sorted(inputs)))
        return out

    # -- queries -----------------------------------------------------------------------------------------------
    def run_word(self, inputs: list[str], *, purpose: str = "explore") -> dict[str, Any]:
        """Reset the target, apply ``inputs`` (abstract, or concrete like ``add_item(qty=zero)``), record the
        concrete trace, and return it."""
        ab = self.input_abstraction()
        return self.execute([ab.parse(a, self.rng) for a in inputs], purpose=purpose, abstraction=ab)

    def execute(self, steps: list[tuple[str, Combo]], *, purpose: str,
                abstraction: InputAbstraction | None = None) -> dict[str, Any]:
        """Run concrete steps as one query. An adapter failure part-way is recorded (status ``error``, with the
        steps that succeeded) and reported in the result; it does not raise."""
        ab = abstraction or self.input_abstraction()
        with self._lock:
            self._check_budget(len(steps))
            run, error = Run(self, purpose), None
            try:
                run.reset()
                for action, combo in steps:
                    run.step(action, combo)
            except (AdapterError, AdapterTimeout) as exc:
                error = exc
            run_id = run.finish(error)
        if error is not None:
            log.info("run %d (%s) failed: %s", run_id, purpose, str(error).splitlines()[0][:200])
        out_steps = []
        for action, combo, raw in zip(run.actions, run.params, run.raws, strict=False):
            step: dict[str, Any] = {"input": ab.abstract(action, combo), "raw": raw}
            if combo:
                step["params"] = combo
            out_steps.append(step)
        record = self.store.run(run_id)
        return {"run_id": run_id, "status": record["status"], "error": record["error"], "steps": out_steps,
                "wall_s": round(record["wall_s"], 3)}

    def validate_adapter(self) -> dict[str, Any]:
        """Run every action once from the initial state, once per parameter class combination. Reports which work
        and what each returns."""
        report: dict[str, Any] = {}
        ab = self.input_abstraction()
        for action in ab.docs:
            for combo in ab.all_combos(action):
                res = self.execute([(action, combo)], purpose="validate", abstraction=ab)
                report[concrete_name(action, combo)] = (
                    {"ok": True, "raw": res["steps"][0]["raw"], "run_id": res["run_id"]}
                    if res["status"] == COMPLETE else {"ok": False, "error": res["error"], "run_id": res["run_id"]})
        return {"adapter_id": self.adapter_id, "all_ok": all(r["ok"] for r in report.values()), "inputs": report}

    # -- scenarios (agent-proposed tests for the equivalence oracle) ---------------------------------------------
    def scenarios(self) -> list[dict[str, Any]]:
        """Scenarios as abstract words under the current partition. They are stored concretely (action and the
        class combinations each step stood for), like traces, so splitting or merging inputs never strands them:
        a step that now spans several inputs takes the one of its first combination."""
        stored = self.store.get_meta("scenarios", [])
        if not stored:  # scenarios are only added once there is an adapter
            return []
        ab = self.input_abstraction()
        out = []
        for sc in stored:
            if all(st["action"] in ab.docs for st in sc["steps"]):
                word = [ab.abstract(st["action"], st["combos"][0]) for st in sc["steps"]]
                out.append({"inputs": word, "rationale": sc.get("rationale", "")})
        return out

    def add_scenarios(self, scenarios: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
        return self.store.get_meta("findings", [])

    def record_finding(self, title: str, detail: str = "", kind: str = "finding", *, finding_id: str | None = None,
                       inputs: list[str] | None = None, jobs: list[str] | None = None,
                       runs: list[int] | None = None) -> dict[str, Any]:
        """Add a finding (or replace the one with ``finding_id``). Findings survive the session: a later session
        reads them in the project summary instead of redoing the work."""
        if kind not in FINDING_KINDS:
            raise ValueError(f"kind must be one of {FINDING_KINDS}")
        with self._findings_lock:
            found = self.findings()
            entry: dict[str, Any] = {"id": finding_id or f"f{len(found) + 1}", "kind": kind, "title": title}
            for key, value in (("detail", detail), ("inputs", inputs), ("jobs", jobs), ("runs", runs)):
                if value:
                    entry[key] = value
            if finding_id is not None:
                if not any(f["id"] == finding_id for f in found):
                    raise ValueError(f"no finding {finding_id}")
                found = [entry if f["id"] == finding_id else f for f in found]
            else:
                found.append(entry)
            self.store.set_meta("findings", found)
            self.store.log_event("finding", entry)
        return entry

    # -- budgets -----------------------------------------------------------------------------------------------
    def set_budget(self, **limits: float | None) -> dict[str, Any]:
        bad = set(limits) - set(BUDGET_KEYS)
        if bad:
            raise ValueError(f"unknown budget keys {sorted(bad)}; known: {BUDGET_KEYS}")
        budget = self.store.get_meta("budget", {}) | limits
        self.store.set_meta("budget", {k: v for k, v in budget.items() if v is not None})
        return self.budget_status()

    def budget_status(self) -> dict[str, Any]:
        used = self.store.counts()
        limits = self.store.get_meta("budget", {})
        return {"used": used, "limits": limits,
                "remaining": {k: limits[k] - used[k.removeprefix("max_")] for k in limits}}

    def _check_budget(self, n_steps: int) -> None:
        limits = self.store.get_meta("budget", {})
        if not limits:
            return
        used = self.store.counts()
        if "max_queries" in limits and used["queries"] + 1 > limits["max_queries"]:
            raise BudgetExceeded(f"query budget exhausted ({used['queries']}/{limits['max_queries']})")
        if "max_steps" in limits and used["steps"] + n_steps > limits["max_steps"]:
            raise BudgetExceeded(f"step budget exhausted ({used['steps']}+{n_steps} > {limits['max_steps']})")
        if "max_wall_s" in limits and used["wall_s"] >= limits["max_wall_s"]:
            raise BudgetExceeded(f"wall-time budget exhausted ({used['wall_s']}s/{limits['max_wall_s']}s)")

    # -- internals ---------------------------------------------------------------------------------------------
    def _require_adapter(self) -> str:
        aid = self.adapter_id
        if aid is None:
            raise NoAdapter("no adapter loaded: write one and call load_adapter first")
        return aid

    def _require_mapper(self) -> str:
        mid = self.mapper_id
        if mid is None:
            raise NoMapper("no mapper set: write abstract(raw) -> str in a file and call set_mapper")
        return mid

    def _ensure_mapper(self) -> MapperHost:
        if self._mapper is None:
            mid = self._require_mapper()
            self._mapper = MapperHost(self.root / "mappers" / f"{mid}.py", self.root / "logs" / "mapper.log",
                                      timeout=self.step_timeout)
            self._mapper.start()
        return self._mapper

    def _new_host(self, path: Path, config: dict[str, Any], worker: int = 0) -> AdapterHost:
        log_name = f"adapter.w{worker}.log" if worker else "adapter.log"
        return AdapterHost(path, config, self.root / "logs" / log_name, step_timeout=self.step_timeout,
                           reset_timeout=self.reset_timeout, worker=worker)

    def worker_hosts(self, n: int) -> list[AdapterHost]:
        """The current adapter as ``n`` parallel workers: the project's own host is worker 0, the others are new
        processes (the caller closes them)."""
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
        """The current adapter's worker, restarted from the stored snapshot after a server restart."""
        if self._host is None:
            aid = self._require_adapter()
            meta = self.store.adapter(aid)
            self._host = self._new_host(self.root / "adapters" / f"{aid}.py", meta["config"])
            self._host.start()
        return self._host

