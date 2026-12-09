"""Active learning over a project: AALpy KV (default) or L#, with RandomWMethod equivalence queries.

Every query the learner makes goes through the project's adapter and mapper and is stored as a concrete trace. The
observation tree is seeded from all stored traces under the current mapper, so after a refinement nothing already
observed is queried again. Learning stops early, with a refinement report, when the abstraction breaks:
a conflict, too many distinct outputs, or a hypothesis over the state budget.

A job can also be given a time limit. The last equivalence check usually takes longest (it searches its whole budget
for a counterexample that is not there), so a job that runs out of time while checking a hypothesis reports that
hypothesis, and whether it has already passed more tests than any earlier check needed to refute one.

Jobs outlive the session: every job's events (parameters, hypotheses, final model, report) are in the project's
event log, and a new session restores them, so models learned earlier can still be read, compared and checked
without learning them again. A batch learns the same feature on several adapters, one after another, in one call.
"""

from __future__ import annotations

import logging
import queue
import random
import threading
import time
import uuid
import warnings
from collections import Counter, deque
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

with warnings.catch_warnings():
    warnings.simplefilter("ignore", SyntaxWarning)
    from aalpy.base import SUL, Oracle
    from aalpy.learning_algs import run_KV, run_Lsharp

from otchri.adapter.host import AdapterError, AdapterHost, AdapterTimeout
from otchri.analysis.model import equivalent_inputs
from otchri.core.inputs import InputAbstraction
from otchri.core.obstree import Conflict
from otchri.core.project import BudgetExceeded, Project, Run, View
from otchri.learning import oracles, parallel
from otchri.learning.refine import conflict_report, terminal_report, variety_report

ALGORITHMS = {"kv": run_KV, "lsharp": run_Lsharp}
GROWTH_WINDOW = 8  # rounds over which steady growth of the hypothesis is reported
FEATURE_SIZE = 8  # more inputs than this in one job: suggest learning one feature at a time
TERMINAL_CHECK_EVERY = 20  # one in this many queries stopped at a terminal output runs to the end
LIKELY_FINAL_FACTOR = 2  # a hypothesis that passed this many times more tests than any earlier check needed...
LIKELY_FINAL_MIN_TESTS = 20  # ...and at least this many, is reported as likely final when time runs out
# the status a job ends with, by the type of its last event (a job with none of these was cut off by the session's end)
END_STATUS = {"final": "done", "time_limit": "time_limit", "refinement": "needs_refinement", "stopped": "stopped",
              "failed": "failed"}
log = logging.getLogger("otchri")


def _still_growing(states: list[int]) -> int:
    """States added over the last GROWTH_WINDOW rounds when the hypothesis grew in most of them, else 0."""
    if len(states) <= GROWTH_WINDOW:
        return 0
    window = states[-GROWTH_WINDOW - 1:]
    grew = sum(b > a for a, b in zip(window, window[1:], strict=False))
    return window[-1] - window[0] if grew >= GROWTH_WINDOW - 2 else 0


def _duration(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"


def _cause(event: dict[str, Any]) -> str:
    report = event.get("report")
    return f" ({report.get('kind')}: {report.get('cause', '')})" if isinstance(report, dict) else ""


class Stop(Exception):  # noqa: N818 - control flow, not an error
    """Raised inside the learner to end a job early; ``kind`` and ``detail`` say why."""

    def __init__(self, kind: str, detail: dict[str, Any] | None = None, conflict: Conflict | None = None):
        super().__init__(kind)
        self.kind, self.detail, self.conflict = kind, detail or {}, conflict


def model_to_dict(mealy) -> dict[str, Any]:
    """A Mealy machine as plain data. States are s0..sN in BFS order; each has its shortest access sequence."""
    alphabet = sorted(mealy.get_input_alphabet())
    order, access, queue = [mealy.initial_state], {mealy.initial_state: []}, deque([mealy.initial_state])
    while queue:
        s = queue.popleft()
        for a in alphabet:
            t = s.transitions[a]
            if t not in access:
                access[t] = access[s] + [a]
                order.append(t)
                queue.append(t)
    name = {s: f"s{i}" for i, s in enumerate(order)}
    return {
        "initial": "s0",
        "inputs": alphabet,
        "states": [{"id": name[s], "access": access[s]} for s in order],
        "transitions": [{"src": name[s], "input": a, "output": s.output_fun[a], "dst": name[s.transitions[a]]}
                        for s in order for a in alphabet],
    }


class ProjectSUL(SUL):
    """The system as AALpy sees it: abstract inputs are concretized (parameter classes drawn with ``rng``), stored
    traces answer queries first, and every new query is recorded (Project's Run) and checked against the
    observation tree.

    Past a terminal output (the mapper's TERMINAL) a query stops; the rest of its outputs repeat the terminal
    one. One in TERMINAL_CHECK_EVERY such queries runs to the end anyway, to catch a wrong declaration.

    ``first_cex`` runs equivalence tests on ``hosts``, one adapter worker each, ``len(hosts)`` at a time."""

    def __init__(self, project: Project, view: View, stop: threading.Event, max_outputs: int,
                 rng: random.Random, counts: dict[str, int], terminal: frozenset[str] = frozenset()):
        super().__init__()
        self.project, self.tree, self.abstraction = project, view.tree, view.abstraction
        self.mapper_id = view.mapper_id
        self.stop, self.max_outputs, self.rng, self.counts = stop, max_outputs, rng, counts
        self.terminal = terminal
        self.outputs = set(self.tree.outputs())  # kept current here instead of re-walking the tree per query
        self.purpose = "membership"
        self.hosts: list[AdapterHost | None] = [None]  # None: the project's own adapter host
        self.pool: ThreadPoolExecutor | None = None
        self.parallel_runs: list[int] = []  # runs made next to other workers
        self._lock = threading.Lock()  # tree, outputs, counts: shared by the parallel workers
        self._cut = 0  # queries stopped at a terminal output
        self.deadline: float | None = None  # time.time() after which no new query starts

    # AALpy's SUL interface: whole queries (query), and L#'s adaptive queries; never step by step
    def pre(self) -> None:
        raise NotImplementedError("ProjectSUL answers whole queries")

    def step(self, letter: str) -> str:
        raise NotImplementedError("ProjectSUL answers whole queries")

    def post(self) -> None:
        raise NotImplementedError("ProjectSUL answers whole queries")

    def query(self, word: tuple) -> list:
        cached = self.lookup(word)
        if cached is not None:  # observed before (possibly under an earlier mapper), or past a terminal output
            return cached
        self.num_queries += 1
        self.num_steps += len(word)
        return self.execute(tuple(word))

    def lookup(self, word) -> list[str] | None:
        with self._lock:
            cached = self.tree.lookup(list(word), self.terminal)
            if cached is not None:
                self.counts["reused"] += 1
        return cached

    def adaptive_query(self, word, ads) -> tuple[list, list[str]]:
        """L#'s adaptive query: after ``word``, each next input depends on the last output (an adaptive
        distinguishing sequence, ``ads``). Run on the system step by step, as AALpy's SUL.adaptive_query does
        (Mealy), and recorded like any other query."""
        self._check_can_start()
        word, outputs = list(word), []
        run = Run(self.project, self.purpose)

        def step(letter) -> str:
            symbol = self._map(run, run.step(*self.abstraction.parse(letter, self.rng)))
            outputs.append(symbol)
            return symbol

        try:
            run.reset()
            for letter in word:
                step(letter)
            last = None  # as in AALpy: the sequence starts from the state after `word`
            while (letter := ads.next_input(last)) is not None:
                if letter == ():  # DFA/Moore only
                    last = outputs[-1] if outputs else None
                    continue
                word.append(letter)
                last = step(letter)
        except (AdapterError, AdapterTimeout) as exc:
            run.finish(exc)
            raise
        self._record(tuple(word), outputs, run.finish(), parallel=False)
        return word, outputs

    def _check_can_start(self) -> None:
        if self.stop.is_set():
            raise Stop("stopped", {"reason": "stop_job was called"})
        if self.deadline is not None and time.time() > self.deadline:
            raise Stop("time_limit")
        self.project._check_budget(0)

    def execute(self, word: tuple, host: AdapterHost | None = None, expected: list[str] | None = None,
                steps: list | None = None, parallel: bool = False) -> list[str]:
        """Run ``word`` from reset and record it. Returns its outputs; when ``expected`` is given, only up to the
        first output that differs from it."""
        self._check_can_start()
        steps = steps or [self.abstraction.parse(a, self.rng) for a in word]
        run, symbols, dead, cut = Run(self.project, self.purpose, host), [], None, False
        try:
            run.reset()
            for i, (action, combo) in enumerate(steps):
                symbol = self._map(run, run.step(action, combo))
                symbols.append(symbol)
                if dead is not None and symbol != dead:
                    break  # a terminal output was not terminal: recorded below, then reported
                if expected is not None and symbol != expected[i]:
                    break
                if dead is None and symbol in self.terminal and i + 1 < len(word):
                    dead = symbol
                    with self._lock:
                        self._cut += 1
                        cut = (self._cut - 1) % TERMINAL_CHECK_EVERY != 0  # the first, and one in N, run on
                    if cut:
                        break
        except (AdapterError, AdapterTimeout) as exc:
            run.finish(exc)  # no-op when _map already recorded it
            raise
        run_id = run.finish()
        self._record(word[:len(symbols)], symbols, run_id, parallel)
        if dead is not None and symbols[-1] != dead:
            raise Stop("terminal_violation", {"inputs": list(word[:len(symbols)]), "outputs": symbols,
                                              "terminal": dead, "run_id": run_id})
        if cut:
            with self._lock:
                self.counts["skipped_steps"] += len(word) - len(symbols)
            symbols += [dead] * (len(word) - len(symbols))
        return symbols

    def _map(self, run: Run, raw: Any) -> str:
        """The output symbol of one step. If the mapper fails, the run so far is still recorded as complete: the
        system answered every step, so a fixed mapper can use it without querying again."""
        try:
            return self.project.map_raws([raw])[0]
        except (AdapterError, AdapterTimeout):
            run.finish()
            raise

    def _record(self, inputs: tuple, symbols: list[str], run_id: int, parallel: bool) -> None:
        with self._lock:
            self.counts["queries"] += 1
            self.counts["steps"] += len(symbols)
            if parallel:
                self.parallel_runs.append(run_id)
            self.project._symbols[(self.mapper_id, run_id)] = tuple(symbols)
            conflicts = self.tree.insert(list(inputs), symbols, run_id)
            if conflicts:
                raise Stop("conflict", conflict=conflicts[0])
            self.outputs.update(symbols)
            if len(self.outputs) > self.max_outputs:
                raise Stop("output_variety", {"max_outputs": self.max_outputs})

    # -- equivalence tests ---------------------------------------------------------------------------------------
    def first_cex(self, tests: Iterable[tuple], hypothesis) -> tuple[tuple, tuple] | None:
        """Run test words, in order, ``len(hosts)`` at a time. Returns the first test (in order) on which the
        system and ``hypothesis`` disagree, with its shortest disagreeing prefix."""
        batch: list[tuple] = []
        for word in tests:
            batch.append(tuple(word))
            if len(batch) == len(self.hosts):
                found = self._check_batch(batch, hypothesis)
                if found:
                    return found
                batch = []
        return self._check_batch(batch, hypothesis) if batch else None

    def _check_batch(self, batch: list[tuple], hypothesis) -> tuple[tuple, tuple] | None:
        expected = []
        for word in batch:
            hypothesis.reset_to_initial()
            expected.append([hypothesis.step(a) for a in word])
        results: list[list[str] | None] = [self.lookup(w) for w in batch]
        todo = [i for i, r in enumerate(results) if r is None]
        if len(todo) > 1 and len(self.hosts) > 1:
            free: queue.SimpleQueue = queue.SimpleQueue()
            for h in self.hosts:
                free.put(h)
            # parameter classes are drawn here, in order, so a parallel run draws what a sequential one would
            steps = {i: [self.abstraction.parse(a, self.rng) for a in batch[i]] for i in todo}

            def run(i: int) -> list[str]:
                host = free.get()
                try:
                    return self.execute(batch[i], host, expected[i], steps[i], parallel=True)
                finally:
                    free.put(host)

            futures = {i: self.pool.submit(run, i) for i in todo}
            wait(list(futures.values()))
            for i in todo:  # the first failure in test order, after every worker has finished
                results[i] = futures[i].result()
        for i, word in enumerate(batch):
            if results[i] is None:  # one test to run: on worker 0, and only up to a counterexample
                results[i] = self.execute(word, expected=expected[i])
            for j, (o, e) in enumerate(zip(results[i], expected[i], strict=False)):
                if o != e:
                    return word, word[:j + 1]
        return None


class RecordingOracle(Oracle):
    """Wraps an equivalence oracle: marks its queries as equivalence queries and records each counterexample.
    Hypotheses are recorded by the learner's on_hypothesis callback (Job._on_hypothesis)."""

    def __init__(self, inner: Oracle, sul: ProjectSUL, emit: Callable[[dict[str, Any]], None],
                 round_of: Callable[[], int]):
        self.inner, self.project_sul, self.emit, self.round_of = inner, sul, emit, round_of
        super().__init__(inner.alphabet, inner.sul)

    @property
    def sul(self):
        return self.inner.sul

    @sul.setter
    def sul(self, value):  # the learner swaps in its cache wrapper; the inner oracle must query through it
        self.inner.sul = value

    def find_cex(self, hypothesis):
        self.project_sul.purpose = "equivalence"
        try:
            cex = self.inner.find_cex(hypothesis)
        finally:
            self.project_sul.purpose = "membership"
        if cex is not None:
            self.emit({"type": "counterexample", "round": self.round_of(), "cex": list(cex),
                       "oracle": getattr(self.inner, "source", type(self.inner).__name__)})
        return cex


class Job:
    def __init__(self, project: Project, params: dict[str, Any]):
        self.id = "job_" + uuid.uuid4().hex[:8]
        self.project, self.params = project, params
        self.status = "running"
        self.events: list[dict[str, Any]] = []
        self.model: dict[str, Any] | None = None
        self.report: dict[str, Any] | None = None
        self.error: str | None = None
        self.stats: dict[str, Any] = {}
        self.labels: dict[str, str] = {}
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=self.id)
        # real queries and steps; queries answered by the store (or past a terminal output); steps not run after one
        self.counts = {"queries": 0, "steps": 0, "reused": 0, "skipped_steps": 0}
        self.abstraction: InputAbstraction | None = None
        self.round = 0
        self._latest: dict[str, Any] | None = None  # the latest hypothesis (earlier ones are in the event log)
        self.started_at = time.time()
        self.phase = "starting"
        self._eq_base = 0  # tests answered when the current equivalence check began
        self._eq_planned = 0
        self._cex_tests: list[int] = []  # per refuted hypothesis: equivalence tests it took to find the counterexample
        self._sul: ProjectSUL | None = None
        self.workers = 1  # adapter workers in use (params["workers"] is what was asked for)
        self.independence: dict[str, Any] | None = None
        self.earlier = False  # restored from an earlier session's event log

    @classmethod
    def restore(cls, project: Project, job_id: str, events: list[dict[str, Any]]) -> Job:
        """A job of an earlier session, rebuilt from its events: its models and reports can be read, compared and
        checked; it does not run again. One the session ended while it ran is 'interrupted', with its latest
        hypothesis."""
        job = cls(project, events[0]["params"])
        job.id, job.earlier, job.started_at = job_id, True, events[0]["t"]
        job.counts.update({k: events[-1].get(k, 0) for k in job.counts})
        for event in events:
            if "model" in event:
                job._latest = event["model"]
            if event["type"] == "hypothesis":
                job.round = event["round"]
            job.events.append({k: v for k, v in event.items() if k != "model"})
        last = events[-1]
        job.status = job.phase = END_STATUS.get(last["type"], "interrupted")
        if last["type"] in ("final", "time_limit") and "model" in last:
            job.model = last["model"]
        job.report, job.error = last.get("report"), last.get("error")
        return job

    # -- event stream --------------------------------------------------------------------------------------------
    def _emit(self, event: dict[str, Any]) -> None:
        event = {"job": self.id, **event, "t": time.time(), **self.counts}
        self.project.store.log_event("learning", event)
        kind = event["type"]
        if kind == "hypothesis":
            self.phase = "equivalence"
            self._eq_base = self.counts["queries"] + self.counts["reused"]
            self._eq_planned = self._planned_tests(event["states"])
        elif kind == "counterexample":
            self.phase = "membership"
            self._cex_tests.append(self.counts["queries"] + self.counts["reused"] - self._eq_base)
        if "model" in event:
            self._latest = event["model"]
            event = {k: v for k, v in event.items() if k != "model"}  # in memory, only the latest model is kept
        self.events.append(event)
        log.info("%s %s", self.id, self.progress()["summary"] if kind in ("hypothesis", "counterexample")
                 else f"{kind} {event.get('states', '')}{_cause(event)}")

    @property
    def latest_model(self) -> dict[str, Any] | None:
        return self.model if self.model is not None else self._latest

    def _planned_tests(self, states: int) -> int:
        """About how many tests the equivalence oracle runs on a hypothesis of ``states`` states."""
        n = self.params["walks_per_state"] * states
        if self.params["oracle"] != "random_w":
            n += (1 + oracles.WALKS_PER_SCENARIO) * len(self.params["scenarios"])
        return n

    def progress(self) -> dict[str, Any]:
        """Where the job is and how it is going, for the agent (and the server log)."""
        hyps = [e["states"] for e in self.events if e["type"] == "hypothesis"]
        elapsed = time.time() - self.started_at
        real = self.counts["queries"]
        out: dict[str, Any] = {"phase": self.phase, "round": self.round, "elapsed_s": round(elapsed),
                               "queries_per_s": round(real / elapsed, 1) if elapsed else 0.0,
                               "states_per_round": hyps[-12:]}
        if self.status != "running":
            out["phase"] = self.status
            summary = f"{self.status}: {hyps[-1] if hyps else 0} states after {self.round} rounds"
        elif self.phase == "equivalence":
            done = self.counts["queries"] + self.counts["reused"] - self._eq_base
            out["equivalence_tests"] = {"done": done, "planned": self._eq_planned}
            summary = (f"round {self.round}: checking the {hyps[-1]}-state hypothesis, test {done} of "
                       f"~{self._eq_planned}")
        elif self.phase == "membership":
            summary = f"round {self.round + 1}: refining the hypothesis after a counterexample"
        else:
            summary = "building the first hypothesis"
        summary += f"; {real} queries ({out['queries_per_s']}/s), {_duration(elapsed)}"
        if self.workers > 1:
            out["workers"] = self.workers
            summary += f", {self.workers} workers"
        limit = self.params.get("time_limit_s")
        if limit and self.status == "running":
            out["time_left_s"] = max(0, round(limit - elapsed))
            summary += f", {_duration(out['time_left_s'])} left"
        growing = _still_growing(hyps)
        if growing:
            out["warning"] = (
                f"The hypothesis grew by {growing} states over the last {GROWTH_WINDOW} rounds and has not "
                "levelled off. Learning assumes the system, as your abstraction shows it, is finite-state "
                "(regular). Behaviour that depends on an unbounded count or nesting (items, lines, balanced "
                "add/remove, depth) has no finite model and keeps adding states: abstract it away (bounded "
                "classes in the mapper, fresh or bounded values in the adapter) or leave the input out. If the "
                "system is simply large, let it run or raise max_states.")
            summary += f"; still growing (+{growing} states in {GROWTH_WINDOW} rounds)"
        out["summary"] = summary
        return out

    def brief(self) -> dict[str, Any]:
        """What the agent needs to decide its next step: the one-line summary, the size, and anything it must act
        on (a report, a warning, merge candidates, an error). status_dict has everything."""
        hyps = [e["states"] for e in self.events if e["type"] == "hypothesis"]
        progress = self.progress()
        out: dict[str, Any] = {"job_id": self.id, "status": self.status, "summary": progress["summary"],
                               "hypothesis_states": hyps[-1] if hyps else None,
                               "system_queries": self.counts["queries"], "reused_from_store": self.counts["reused"]}
        if self.earlier:
            out["session"] = "earlier"
        if "warning" in progress:
            out["warning"] = progress["warning"]
        return out | self._extras(note=self.status == "running" and self.round == 0)

    def status_dict(self) -> dict[str, Any]:
        hyps = [e for e in self.events if e["type"] == "hypothesis"]
        cexs = [e for e in self.events if e["type"] == "counterexample"]
        out = {"job_id": self.id, "status": self.status, "params": self.params,
               "round": self.round,
               "hypothesis_states": hyps[-1]["states"] if hyps else None,
               "system_queries": self.counts["queries"], "system_steps": self.counts["steps"],
               "reused_from_store": self.counts["reused"],
               "steps_skipped_after_terminal": self.counts["skipped_steps"],
               "last_counterexample": cexs[-1]["cex"] if cexs else None,
               "counterexamples_by_oracle": dict(Counter(e["oracle"] for e in cexs)),
               "progress": self.progress()}
        if self.stats:
            out["stats"] = self.stats
        if self.params.get("workers", 1) > 1:
            out["parallel"] = {"workers": self.workers, "requested": self.params.get("workers", 1),
                               "independence": self.independence}
        if self.earlier:
            out["session"] = "earlier"
        return out | self._extras(note=True)

    def _extras(self, note: bool) -> dict[str, Any]:
        """The parts of a status the agent must act on: the size note, a report, merge candidates, an error."""
        out: dict[str, Any] = {}
        if note and len(self.params["alphabet"]) > FEATURE_SIZE:
            out["note"] = (f"{len(self.params['alphabet'])} inputs in one job. Learning cost grows quickly with the "
                           "input alphabet; unless this question needs them all together, learn one feature at a "
                           f"time (about 4-{FEATURE_SIZE} inputs, start_learning(alphabet=[...])) and combine "
                           "features only where they interact.")
        if self.report:
            out["time_limit" if self.status == "time_limit" else "refinement_report"] = self.report
        if self.status in ("done", "time_limit") and self.model and self.abstraction:
            mergeable = []
            for group in equivalent_inputs(self.model):
                by_action: dict[str, list[str]] = {}
                for sym in group:
                    by_action.setdefault(self.abstraction.resolve(sym)[0], []).append(sym)
                mergeable += [syms for syms in by_action.values() if len(syms) > 1]
            if mergeable:
                out["merge_candidates"] = {"groups": mergeable, "note": "inputs of one action that act identically "
                                           "in every state: merge_input them for a smaller model"}
        if self.error:
            out["error"] = self.error
        return out

    def _time_limit_report(self) -> dict[str, Any]:
        """What the job had when its time ran out, and how far to trust the latest hypothesis."""
        hyps = [e for e in self.events if e["type"] == "hypothesis"]
        out: dict[str, Any] = {"kind": "time_limit", "time_limit_s": self.params.get("time_limit_s"),
                               "phase": self.phase, "round": self.round,
                               "hypothesis_states": hyps[-1]["states"] if hyps else None}
        if self.phase != "equivalence" or not hyps:
            out["likely_final"] = False
            out["note"] = ("Time ran out while the learner was refining a hypothesis after a counterexample (or "
                           "before the first one): the latest hypothesis is known to be incomplete. Raise "
                           "time_limit_s, use workers, or learn a smaller feature.")
            return out
        passed = self.counts["queries"] + self.counts["reused"] - self._eq_base
        longest = max(self._cex_tests, default=0)
        likely = passed >= max(LIKELY_FINAL_FACTOR * longest, LIKELY_FINAL_MIN_TESTS)
        out |= {"equivalence_tests": {"passed": passed, "planned": self._eq_planned},
                "longest_earlier_search": longest, "likely_final": likely}
        out["note"] = (
            f"Time ran out while checking the {out['hypothesis_states']}-state hypothesis: it passed {passed} of "
            f"~{self._eq_planned} planned tests, and no earlier hypothesis survived more than {longest}. "
            + ("It is likely the final model: the last equivalence check, the one that finds nothing, is usually "
               "the longest. Use it (get_hypothesis, compare_models, check_property all take this job), and say "
               "in your results that its equivalence check was cut short."
               if likely else
               "Too few tests to call it final: use it with care, or learn again with a longer time limit or "
               "more workers. Stored traces are reused, so a new job gets back here quickly."))
        return out

    def _on_hypothesis(self, hypothesis, learner_round: int) -> None:
        """AALpy calls this before each equivalence query; the hypothesis is serialised here, while it is valid."""
        self.round += 1
        model = model_to_dict(hypothesis)
        self._emit({"type": "hypothesis", "round": self.round, "learner_round": learner_round,
                    "states": len(model["states"]), "model": model})
        if len(model["states"]) > self.params["max_states"]:
            raise Stop("state_budget", {"max_states": self.params["max_states"], "states": len(model["states"]),
                                        "model": model})

    # -- parallel workers -------------------------------------------------------------------------------------------
    def _start_workers(self, view: View, sul: ProjectSUL) -> None:
        """Start the extra adapter workers, and use them only if they are independent (see parallel.py)."""
        p, n = self.project, self.params.get("workers", 1)
        known = p.store.get_meta("independence", {}).get(p.adapter_id)
        try:
            hosts = p.worker_hosts(n)
        except (AdapterError, AdapterTimeout) as exc:
            self.independence = {"ok": False, "workers": n, "errors": [f"starting the workers: {exc}"],
                                 "next": "Give each worker its own resources (self.worker), or use workers=1."}
            self._emit({"type": "independence", **self.independence})
            return
        sul.hosts = hosts
        if known and known["ok"] and known["workers"] >= n:
            self.independence = {**known, "checked": "earlier, for this adapter version"}
        else:
            self._emit({"type": "independence_check", "workers": n})
            self.independence = parallel.check(p, view, hosts, self.params["alphabet"], self.params["walk_len"],
                                               self.params["seed"])
            self._remember_independence(self.independence)
        self._emit({"type": "independence", **self.independence})
        if not self.independence["ok"]:
            self._stop_workers(sul)
            return
        self.workers = n
        sul.pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix=self.id)

    def _stop_workers(self, sul: ProjectSUL) -> None:
        if sul.pool is not None:
            sul.pool.shutdown(wait=True)
            sul.pool = None
        for host in sul.hosts[1:]:
            if host is not None:
                host.close()
        sul.hosts = sul.hosts[:1]

    def _remember_independence(self, result: dict[str, Any]) -> None:
        record = {k: result[k] for k in ("ok", "workers") if k in result}
        known = self.project.store.get_meta("independence", {})
        self.project.store.set_meta("independence", known | {self.project.adapter_id: {**record, "t": time.time()}})

    # -- the run ---------------------------------------------------------------------------------------------------
    def _run(self) -> None:
        started = time.perf_counter()
        try:
            try:
                self._learn()
            except Stop as stop:  # reporting may query or map again, and fail: handled below like any failure
                self._stopped(stop)
        except BudgetExceeded as exc:
            self.status, self.error = "stopped", str(exc)
            self._emit({"type": "stopped", "error": self.error})
        except Exception as exc:  # a job thread must always end with a status
            self.status, self.error = "failed", f"{type(exc).__name__}: {exc}"
            self._emit({"type": "failed", "error": self.error})
        finally:
            self.stats["wall_s"] = round(time.perf_counter() - started, 3)
            if self._sul is not None:
                self._stop_workers(self._sul)

    def _learn(self) -> None:
        p, params = self.project, self.params
        with p._lock:
            view = p.view()
            self.abstraction = view.abstraction
            if view.conflicts:
                raise Stop("conflict", conflict=view.conflicts[0])
            terminal = p.terminal_outputs()
            violations = view.tree.terminal_violations(terminal)
            if violations:
                raise Stop("terminal_violation", violations[0])
            random.seed(params["seed"])
            alphabet = params["alphabet"]
            sul = self._sul = ProjectSUL(p, view, self.stop_event, params["max_outputs"],
                                         random.Random(params["seed"]), self.counts, terminal)
            if params.get("time_limit_s"):
                sul.deadline = self.started_at + params["time_limit_s"]
            if params.get("workers", 1) > 1:
                self._start_workers(view, sul)
            inner = oracles.build(params["oracle"], alphabet, sul, scenarios=params["scenarios"],
                                  walks_per_state=params["walks_per_state"], walk_len=params["walk_len"],
                                  seed=params["seed"])
            oracle = RecordingOracle(inner, sul, self._emit, lambda: self.round)
            self._emit({"type": "started", "params": params, "seeded_traces": len(view.runs)})
            # Otchri's observation tree is the cache and the nondeterminism check: unlike AALpy's CacheSUL
            # it keeps the run ids a refinement report needs, and it persists across jobs and mappers.
            # Always Mealy, never DFA/Moore, even for accept/reject outputs: far fewer states, and the number
            # of states drives the cost of learning.
            mealy, info = ALGORITHMS[params["algorithm"]](alphabet, sul, oracle, automaton_type="mealy",
                                                           cache_and_non_det_check=False, return_data=True,
                                                           print_level=0, on_hypothesis=self._on_hypothesis)
        self.model = model_to_dict(mealy)
        self.stats = {k: v for k, v in info.items() if isinstance(v, int | float | str)}
        self.status = "done"
        self._emit({"type": "final", "states": len(self.model["states"]), "model": self.model})

    def _stopped(self, stop: Stop) -> None:
        """End the job on ``stop`` with the report that explains it."""
        p = self.project
        interference = None
        if stop.kind == "conflict" and self._sul is not None and self._sul.parallel_runs:
            try:
                with p._lock:
                    interference = parallel.confirm(p, p.view(), stop.conflict, self._sul.parallel_runs,
                                                    self.params["seed"])
            except (AdapterError, AdapterTimeout) as exc:  # cannot tell: report the plain conflict
                log.info("%s interference check failed: %s", self.id, exc)
        if interference:
            self.report = interference
            self._remember_independence({"ok": False, "workers": self.workers, "found_during": self.id})
        elif stop.kind == "conflict":
            self.report = conflict_report(p, stop.conflict)
        elif stop.kind == "terminal_violation":
            self.report = terminal_report(p, stop.detail)
        elif stop.kind in ("output_variety", "state_budget"):
            self.report = variety_report(p.view(), stop.kind, stop.detail)
        elif stop.kind == "time_limit":
            self.report = self._time_limit_report()
            if self.report["likely_final"]:
                self.model = self._latest
            self.status = "time_limit"  # last: pollers see the report
            self._emit({"type": "time_limit", "states": self.report["hypothesis_states"],
                        "report": self.report, **({"model": self.model} if self.model else {})})
            return
        else:
            self.report = {"kind": stop.kind, **stop.detail}
        self.status = "stopped" if stop.kind == "stopped" else "needs_refinement"  # last: pollers see the report
        self._emit({"type": "refinement" if self.status == "needs_refinement" else "stopped",
                    "report": self.report})


class Batch:
    """The same feature learned on several adapters (implementations, configurations) one after another: each
    adapter is loaded, then learned with the same parameters. A job that does not finish (it needs refinement, or
    fails) ends the batch, since its abstraction likely needs work on the others too."""

    def __init__(self, jobs: Jobs, adapters: list[dict[str, Any]], params: dict[str, Any]):
        self.id = "batch_" + uuid.uuid4().hex[:8]
        self.jobs, self.params = jobs, params
        self.items: list[dict[str, Any]] = [{"adapter": a} for a in adapters]
        self.status = "running"
        self.error: str | None = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=self.id)

    def _run(self) -> None:
        p = self.jobs.project
        for item in self.items:
            spec = item["adapter"]
            if self.stop_event.is_set():
                self.status = "stopped"
                return
            try:
                loaded = p.load_adapter(spec["path"], spec.get("config"), same_as=spec.get("same_as"))
                item["adapter_id"] = loaded["adapter_id"]
                if "same_as" in loaded:
                    item["same_as"] = {k: v for k, v in loaded["same_as"].items() if k in ("ok", "reason")}
                job = item["job"] = self.jobs._start(**self.params)
            except Exception as exc:  # a batch thread must always end with a status
                self.status, self.error = "failed", f"{spec['path']}: {type(exc).__name__}: {exc}"
                return
            if self.stop_event.is_set():  # stopped while the adapter loaded
                job.stop_event.set()
            job.thread.join()
            if job.status not in ("done", "time_limit"):
                self.status = "stopped"
                self.error = f"{job.id} ended {job.status!r}; the adapters after it were not learned"
                return
        self.status = "done"

    def current(self) -> Job | None:
        jobs = [item["job"] for item in self.items if "job" in item]
        return jobs[-1] if jobs else None

    def stop(self) -> None:
        self.stop_event.set()
        job = self.current()
        if job is not None:
            job.stop_event.set()

    def brief(self) -> dict[str, Any]:
        rows = []
        for item in self.items:
            spec = item["adapter"]
            row: dict[str, Any] = {"adapter": Path(spec["path"]).name}
            if spec.get("config"):
                row["config"] = spec["config"]
            if "job" in item:
                job: Job = item["job"]
                brief = job.brief()
                row |= {k: v for k, v in brief.items() if k not in ("system_queries", "reused_from_store")}
            elif "adapter_id" in item:
                row["adapter_id"] = item["adapter_id"]
            if "same_as" in item:
                row["same_as"] = item["same_as"]
            rows.append(row)
        out: dict[str, Any] = {"batch_id": self.id, "status": self.status, "jobs": rows}
        if self.error:
            out["error"] = self.error
        return out


class Jobs:
    """At most one running learning job per project: the target has one state."""

    def __init__(self, project: Project):
        self.project = project
        self.jobs: dict[str, Job] = {}
        self.batches: dict[str, Batch] = {}
        self.latest: str | None = None  # the job or batch started last
        self._restore()

    def _restore(self) -> None:
        """Jobs of earlier sessions, from the project's event log, with the state labels given to them."""
        events: dict[str, list[dict[str, Any]]] = {}
        for e in self.project.store.events(kind="learning"):
            events.setdefault(e["data"]["job"], []).append(e["data"])
        for job_id, evs in events.items():
            # a parallel job checks its workers before it starts; one stopped before it started has nothing to restore
            first = next((i for i, e in enumerate(evs) if e["type"] == "started"), None)
            if first is not None:
                self.jobs[job_id] = Job.restore(self.project, job_id, evs[first:])
        for e in self.project.store.events(kind="labels"):
            if e["data"]["job"] in self.jobs:
                self.jobs[e["data"]["job"]].labels = e["data"]["labels"]

    def start(self, **kw: Any) -> Job:
        """Start a learning job on the current adapter (see _start for the parameters)."""
        _check_params(**kw)
        self.ensure_idle()
        return self._start(**kw)

    def start_batch(self, adapters: list[dict[str, Any]], **kw: Any) -> Batch:
        """Learn the same feature (the same parameters) on each adapter in turn: {"path", "config", "same_as"}."""
        if not adapters:
            raise ValueError("adapters must list at least one adapter: {'path': ..., 'config': {...}}")
        for spec in adapters:
            if not isinstance(spec, dict) or "path" not in spec or set(spec) - {"path", "config", "same_as"}:
                raise ValueError(f"each adapter is {{'path': ..., 'config': {{...}}, 'same_as': ...}}, got {spec!r}")
            if not Path(spec["path"]).is_file():
                raise FileNotFoundError(f"no adapter file {spec['path']}")
        _check_params(**kw)
        self.ensure_idle()
        self.project._require_mapper()
        batch = Batch(self, adapters, kw)
        self.batches[batch.id] = batch
        self.latest = batch.id
        batch.thread.start()
        return batch

    def _start(self, *, algorithm: str = "kv", oracle: str = "auto", alphabet: list[str] | None = None,
               walks_per_state: int = 60, walk_len: int = 16, max_states: int = 40, max_outputs: int = 40,
               seed: int = 1, workers: int = 1, time_limit_s: float | None = None) -> Job:
        scenarios = [s["inputs"] for s in self.project.scenarios()]
        if oracle == "auto":
            oracle = "combined" if scenarios else "random_w"
        self.project._require_mapper()
        inputs = self.project.inputs()
        alphabet = alphabet or sorted(inputs)
        unknown = [a for a in alphabet if a not in inputs]
        if unknown:
            raise ValueError(f"unknown inputs {unknown}")
        scenarios = [w for w in scenarios if all(a in alphabet for a in w)]
        if oracle != "random_w" and not scenarios:
            raise ValueError(f"oracle {oracle!r} needs scenarios over this alphabet: propose_scenarios first")
        job = Job(self.project, {"algorithm": algorithm, "oracle": oracle, "scenarios": scenarios,
                                 "alphabet": alphabet, "walks_per_state": walks_per_state,
                                 "walk_len": walk_len, "max_states": max_states, "max_outputs": max_outputs,
                                 "seed": seed, "workers": workers, "time_limit_s": time_limit_s,
                                 "adapter_id": self.project.adapter_id,
                                 "mapper_id": self.project.mapper_id})
        self.jobs[job.id] = job
        if not any(b.status == "running" for b in self.batches.values()):
            self.latest = job.id
        job.thread.start()
        return job

    def ensure_idle(self) -> None:
        """The target has one state: refuse to touch it while a job (or a batch of jobs) is learning."""
        running = [b for b in self.batches.values() if b.status == "running"]
        running += [j for j in self.jobs.values() if j.status == "running"]
        if running:
            raise ValueError(f"learning {running[0].id} is running and owns the target; wait or stop_job")

    def get_batch(self, batch_id: str) -> Batch:
        if batch_id not in self.batches:
            raise ValueError(f"no batch {batch_id}")
        return self.batches[batch_id]

    def get(self, job_id: str | None = None) -> Job:
        if job_id is None:
            if not self.jobs:
                raise ValueError("no learning job yet: start_learning first")
            return list(self.jobs.values())[-1]
        if job_id not in self.jobs:
            raise ValueError(f"no job {job_id}")
        return self.jobs[job_id]


def _check_params(*, algorithm: str = "kv", oracle: str = "auto", workers: int = 1,
                  time_limit_s: float | None = None, walks_per_state: int = 60, walk_len: int = 16,
                  max_states: int = 40, max_outputs: int = 40, **_: Any) -> None:
    """Reject bad learning parameters before anything starts."""
    if algorithm not in ALGORITHMS:
        raise ValueError(f"algorithm must be one of {sorted(ALGORITHMS)}")
    if oracle != "auto" and oracle not in oracles.ORACLES:
        raise ValueError(f"oracle must be 'auto' or one of {oracles.ORACLES}")
    if not 1 <= workers <= parallel.MAX_WORKERS:
        raise ValueError(f"workers must be between 1 and {parallel.MAX_WORKERS}")
    if time_limit_s is not None and time_limit_s <= 0:
        raise ValueError("time_limit_s must be positive (or left out for no limit)")
    for key, value, least in (("walks_per_state", walks_per_state, 0), ("walk_len", walk_len, 1),
                              ("max_states", max_states, 1), ("max_outputs", max_outputs, 1)):
        if value < least:
            raise ValueError(f"{key} must be at least {least}, got {value}")
