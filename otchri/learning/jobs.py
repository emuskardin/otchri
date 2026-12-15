"""Active learning over a project with AALpy KV or L# and configurable equivalence tests.

Live queries go through the project's adapter and mapper and persist concrete traces. The observation tree starts
from stored evidence for the selected alphabet and current mapper. Learning reports conflicts, too many distinct
outputs, or a hypothesis over the state budget.

A job can also be given a time limit. The last equivalence check usually takes longest (it searches its whole budget
for a counterexample that is not there), so a job that runs out of time while checking a hypothesis reports that
hypothesis, and whether it has already passed more tests than any earlier check needed to refute one.

Jobs outlive the session: every job's events (parameters, hypotheses, final model, report) are in the project's
event log, and a new session restores them, so models learned earlier can still be read, compared and checked
without learning them again. A batch learns the same feature on several adapters, one after another, in one call.
"""

from __future__ import annotations

import logging
import random
import threading
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from typing import Any

from aalpy.base import SUL, Oracle
from aalpy.learning_algs import run_KV, run_Lsharp

from otchri.adapter.host import AdapterError, AdapterHost, AdapterTimeout
from otchri.analysis.model import equivalent_inputs, labels_for_snapshot, model_from_dict
from otchri.analysis.model import model_to_dict as model_to_dict
from otchri.analysis.properties import parse as parse_properties
from otchri.core.inputs import Combo, InputAbstraction, Scenario
from otchri.core.obstree import Conflict
from otchri.core.project import BudgetExceeded, Project, Run, View
from otchri.learning import determinism, oracles, parallel
from otchri.learning.heuristics import growth
from otchri.learning.heuristics.bounds import BOUNDED, Bounds, not_taken, taken
from otchri.learning.refine import conflict_report, terminal_report, unbounded_report, variety_report

ALGORITHMS = {"kv": run_KV, "lsharp": run_Lsharp}
DEFAULT_MAX_STATES = 200  # stops a model that keeps growing in breadth; counters and stacks stop earlier
GROWTH_WINDOW = 8  # rounds over which steady growth of the hypothesis is reported
FEATURE_SIZE = 8  # more inputs than this in one job: suggest learning one feature at a time
TERMINAL_CHECK_EVERY = 20  # one in this many queries stopped at a terminal output runs to the end
GROWTH_ROUNDS = 3  # hypotheses in a row over which a pump chain must keep growing before it is checked
GROWTH_QUERIES = 150  # most words a check of a growing pump chain runs on the system
BREADTH_FACTOR = 2  # the model grew this many times over while its longest pump chain did not: growth in breadth
LIKELY_FINAL_FACTOR = 2  # a hypothesis that passed this many times more tests than any earlier check needed...
LIKELY_FINAL_MIN_TESTS = 20  # ...and at least this many, is reported as likely final when time runs out
# the status a job ends with, by the type of its last event (a job with none of these was cut off by the session's end)
END_STATUS = {"final": "done", "time_limit": "time_limit", "refinement": "needs_refinement", "stopped": "stopped",
              "failed": "failed"}
log = logging.getLogger("otchri")


def _still_growing(states: list[int]) -> int:
    """Measure steady late growth in successive hypotheses.

    :param states: State counts in learning-round order.
    :return: Net growth across the recent window, or zero when growth was intermittent.
    """
    if len(states) <= GROWTH_WINDOW:
        return 0
    window = states[-GROWTH_WINDOW - 1:]
    grew = sum(b > a for a, b in zip(window, window[1:], strict=False))
    return window[-1] - window[0] if grew >= GROWTH_WINDOW - 2 else 0


def _breadth(hyps: list[tuple[int, int | None]]) -> dict[str, int] | None:
    """Find evidence of breadth growth from the measured pump chains.

    The measured tails must stay within one state over the recent rounds, and the model must have grown by
    BREADTH_FACTOR since the first time it reached that length.

    :param hyps: (states, longest pump chain tail or None when not measured) per hypothesis, in round order.
    :return: Longest recent chain, the model size at which it was first reached and the current size; or None.
    """
    tails = [c for _, c in hyps[-GROWTH_WINDOW:] if c is not None]
    if len(tails) < GROWTH_WINDOW or max(tails) - min(tails) > 1:
        return None
    longest = max(tails)
    since = next(s for s, c in hyps if c == longest)
    now = hyps[-1][0]
    if now < BREADTH_FACTOR * since:
        return None
    return {"longest_chain": longest, "since_states": since, "states": now}


def _duration(seconds: float) -> str:
    """Format a duration for a learning progress message.

    :param seconds: Elapsed seconds.
    :return: Whole seconds, with a minute component when needed.
    """
    m, s = divmod(int(seconds), 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"


def _cause(event: dict[str, Any]) -> str:
    """Extract a short reason for a job event.

    :param event: Event that may contain a refinement report.
    :return: Parenthesized reason, or an empty string.
    """
    report = event.get("report")
    return f" ({report.get('kind')}: {report.get('cause', '')})" if isinstance(report, dict) else ""


class Stop(Exception):  # noqa: N818 - control flow, not an error
    """Raised inside the learner to end a job early; ``kind`` and ``detail`` say why."""

    def __init__(self, kind: str, detail: dict[str, Any] | None = None, conflict: Conflict | None = None):
        """Capture a reason to interrupt the learner.

        :param kind: Machine-readable reason.
        :param detail: Evidence or limits associated with the reason.
        :param conflict: Conflicting observation when present.
        :return: None.
        """
        super().__init__(kind)
        self.kind, self.detail, self.conflict = kind, detail or {}, conflict


def _check_job_running(stop: threading.Event, deadline: float | None) -> None:
    """Raise the corresponding job result when cancelled or past the deadline."""
    if stop.is_set():
        raise Stop("stopped", {"reason": "stop_job was called"})
    if deadline is not None and time.time() > deadline:
        raise Stop("time_limit")


@dataclass(frozen=True)
class _EquivalenceTest:
    """A test's concrete constraints, hypothesis prediction, and any cached answer."""

    word: tuple
    expected: list[str]
    choices: dict[int, tuple[tuple[str, Combo], ...]]
    cached: list[str] | None
    audit_terminal: bool


class ProjectSUL(SUL):
    """The system as AALpy sees it: abstract inputs are concretized (parameter classes drawn with ``rng``), stored
    traces answer queries first, and every new query is recorded (Project's Run) and checked against the
    observation tree.

    Membership queries can infer suffixes after a terminal output. Live queries and equivalence checks sample
    these shortcuts to catch incorrect terminal declarations.

    ``first_cex`` runs equivalence tests on ``hosts``, one adapter worker each, ``len(hosts)`` at a time."""

    def __init__(self, project: Project, view: View, stop: threading.Event, max_outputs: int,
                 rng: random.Random, counts: dict[str, int], terminal: frozenset[str] = frozenset(), *,
                 job_id: str | None = None, bounds: Bounds | None = None):
        """Seed AALpy's system adapter from the current observation view.

        :param project: Project that runs experiments.
        :param view: Abstracted evidence used to seed the cache.
        :param stop: Event that requests cancellation.
        :param max_outputs: Maximum number of distinct output symbols.
        :param rng: Generator used to choose parameter classes.
        :param counts: Counters shared with the job.
        :param terminal: Output symbols declared absorbing by the mapper.
        :param job_id: Learning job that scheduled the queries, if any.
        :param bounds: Inputs not taken past a depth (answered BOUNDED without reaching the system), if any.
        :return: None.
        """
        super().__init__()
        self.bounds = bounds
        self.project, self.tree, self.abstraction = project, view.tree, view.abstraction
        self.job_id = job_id
        self.mapper_id = view.mapper_id
        self.stop, self.max_outputs, self.rng, self.counts = stop, max_outputs, rng, counts
        self.terminal = terminal
        self.outputs = set(self.tree.outputs())  # kept current here instead of re-walking the tree per query
        self.purpose = "membership"
        self.hosts: list[AdapterHost | None] = [None]  # None: the project's own adapter host
        self.pool: ThreadPoolExecutor | None = None
        self._lock = threading.Lock()  # tree, outputs, counts: shared by the parallel workers
        self._cut = 0  # queries stopped at a terminal output
        self._parallel_runs: set[int] = set()  # runs made next to other workers, which may yet prove to interfere
        self._last_run: int | None = None  # the latest recorded run
        self.deadline: float | None = None  # time.time() after which no new query starts

    # AALpy's SUL interface: whole queries (query), and L#'s adaptive queries; never step by step
    def pre(self) -> None:
        """Reject AALpy's incremental setup interface. Use query or adaptive_query.

        :return: None. This method always raises.
        """
        raise NotImplementedError("ProjectSUL answers whole queries")

    def step(self, letter: str) -> str:
        """Reject AALpy's incremental step interface. Use query or adaptive_query.

        :param letter: Abstract input symbol.
        :return: None. This method always raises.
        """
        raise NotImplementedError("ProjectSUL answers whole queries")

    def post(self) -> None:
        """Reject AALpy's incremental teardown interface. Query methods own their runs.

        :return: None. This method always raises.
        """
        raise NotImplementedError("ProjectSUL answers whole queries")

    def query(self, word: tuple) -> list:
        """Answer an AALpy membership query from evidence or a reset-and-run experiment.

        :param word: Abstract input sequence.
        :return: One output symbol per input.
        """
        self._check_can_start()
        cached, _ = self._lookup(word)
        if cached is not None:  # observed before (possibly under an earlier mapper), or past a terminal output
            return cached
        self.num_queries += 1
        self.num_steps += len(word)
        return self.execute(tuple(word))

    def observe(self, word: list[str]) -> tuple[list[str], list[Any]]:
        """Answer a word as a membership query, with the raw observation after each input (for growth checks).

        :param word: Abstract input word.
        :return: Output symbols, and raw observations (after an input that is not taken, or past the end of the
            stored run that answered, the previous one: nothing changed).
        """
        outputs = self.query(tuple(word))
        real, mask = self.bounds.split(word) if self.bounds else (tuple(word), None)
        run_id, depth = self._stored_run(real)  # shorter than the word when answered past a terminal output
        record = self.project.store.run(run_id) if run_id is not None else None
        stored = iter([st["raw"] for st in record["steps"][:depth]] if record else [])
        raws, last = [], {}
        for blocked in mask or [False] * len(word):
            if not blocked:
                last = next(stored, last)
            raws.append(last)
        return outputs, raws

    def run_exact(self, word: tuple, *, expected: list[str] | None = None) -> tuple[list[str], int | None]:
        """Answer a word from a stored run of all its inputs, or run it, past a terminal output too.

        A run made next to other workers does not count: the word runs again alone. Call it between parallel tests.

        :param word: Abstract input word.
        :param expected: Hypothesis outputs. A live replay stops as soon as it disagrees.
        :return: Observed outputs, and the ID of the run that holds them.
        """
        self._check_can_start()
        real, mask = self.bounds.split(word) if self.bounds else (word, None)
        run_id, _ = self._stored_run(real)
        with self._lock:
            outputs = None if run_id in self._parallel_runs else self.tree.lookup(real)
            if outputs is not None:
                self.counts["reused"] += 1
        if outputs is None:
            purpose, self.purpose = self.purpose, "property"
            try:
                outputs = self.execute(word, expected=expected, audit_terminal=True)
            finally:
                self.purpose = purpose
            run_id = self._last_run
        elif mask is not None:
            outputs = Bounds.merge(mask, outputs, self.terminal)
        return outputs, run_id

    def refute(self, hypothesis) -> tuple[tuple[str, ...], int | None] | None:
        """Compare a hypothesis with the job's evidence without querying the system.

        Bounds need no special care: the tree holds only inputs that were taken, which the bounds never block.

        :param hypothesis: AALpy hypothesis to check.
        :return: A shortest contradicting word and its run ID, or None.
        """
        with self._lock:
            return self.tree.refute(hypothesis.initial_state)

    def _stored_run(self, real: Sequence[str]) -> tuple[int | None, int]:
        """Find the run behind the longest stored prefix of a word.

        :param real: Inputs that reach the system.
        :return: The run's ID, or None when nothing is stored, and the length of the prefix.
        """
        node, run_id, depth = self.tree.root, None, 0
        with self._lock:
            for a in real:
                node = node.children.get(a)
                if node is None:
                    break
                run_id, depth = node.run_id, depth + 1
        return run_id, depth

    def _lookup(self, word: tuple, *, audit: bool = False) -> tuple[list[str] | None, bool]:
        """Read exact evidence or infer a terminal suffix, optionally scheduling a live check.

        :param word: Abstract input sequence.
        :param audit: Whether to sample inferred suffixes for live verification.
        :return: Cached outputs, if available, and whether a live terminal check was selected.
        """
        real, mask = self.bounds.split(word) if self.bounds else (word, None)  # stored traces: the real system's
        with self._lock:
            cached = self.tree.lookup(real)
            if cached is None and self.terminal:
                cached = self.tree.lookup(real, self.terminal)
                if cached is not None and audit and self._audit_terminal():
                    return None, True
            if cached is not None:
                self.counts["reused"] += 1
        if cached is not None and mask is not None:
            cached = Bounds.merge(mask, cached, self.terminal)
            if BOUNDED in cached:
                with self._lock:
                    self._track_outputs((BOUNDED,))
        return cached, False

    def _audit_terminal(self) -> bool:
        """Advance terminal sampling while holding the cache lock.

        :return: Whether this terminal shortcut should be verified live.
        """
        self._cut += 1
        return (self._cut - 1) % TERMINAL_CHECK_EVERY == 0

    def adaptive_query(self, word, ads) -> tuple[list, list[str]]:
        """Answer a prefix and let L# choose further inputs from previous answers.

        :param word: Abstract prefix to execute before adapting.
        :param ads: AALpy's adaptive distinguishing sequence.
        :return: The entire input word and its output symbols.
        """
        self._check_can_start()
        word = list(word)
        cached = self._cached_adaptive_query(word, ads)
        if cached is not None:
            return cached
        ads.reset_to_root()

        mask = []
        tracker = self.bounds.tracker() if self.bounds else None
        dead = None  # terminal output seen: inputs not taken answer it
        with Run(self.project, self.purpose, job_id=self.job_id) as run:
            def step(letter) -> str:
                """Execute and map the next input of the adaptive query.

                :param letter: Next abstract input symbol.
                :return: Its observed output symbol.
                """
                nonlocal dead
                self._check_can_start()
                blocked = tracker is not None and tracker.blocked(letter)
                mask.append(blocked)
                if blocked:
                    return not_taken(dead)
                symbol = self._map(run, run.step(*self.abstraction.parse(letter, self.rng)))
                if dead is None and symbol in self.terminal:
                    dead = symbol
                return symbol

            run.reset(required_steps=bool(word))
            answer = self._follow_ads(word, ads, step)
            assert answer is not None  # a live step returns an output or raises
            inputs, outputs = answer
            self._record(tuple(inputs), outputs, run.finish(), mask if tracker is not None else None)
        return inputs, outputs

    def _cached_adaptive_query(self, word: list[str], ads) -> tuple[list, list[str]] | None:
        """Follow the ADS using the same job-scoped evidence as ordinary membership queries."""
        tracker = self.bounds.tracker() if self.bounds else None
        node, dead = self.tree.root, None

        def step(letter: str) -> str | None:
            nonlocal node, dead
            self._check_can_start()
            if tracker is not None and tracker.blocked(letter):
                return not_taken(dead)
            if dead is not None:
                return None  # keep any verification past a terminal output live
            child = node.children.get(letter)
            if child is None:
                return None
            node = child
            if node.output in self.terminal:
                dead = node.output
            return node.output

        with self._lock:
            answer = self._follow_ads(word, ads, step)
            if answer is not None:
                self.counts["reused"] += 1
                if tracker is not None and BOUNDED in answer[1]:
                    self._track_outputs((BOUNDED,))
        return answer

    @staticmethod
    def _follow_ads(word: list[str], ads, step: Callable[[str], str | None]) -> tuple[list, list[str]] | None:
        """Follow an ADS from the state after the prefix, stopping if a step has no answer."""
        outputs = []
        for letter in word:
            symbol = step(letter)
            if symbol is None:
                return None
            outputs.append(symbol)
        inputs, last = list(word), None
        while (letter := ads.next_input(last)) is not None:
            if letter == ():  # DFA/Moore only
                last = outputs[-1] if outputs else None
                continue
            last = step(letter)
            if last is None:
                return None
            inputs.append(letter)
            outputs.append(last)
        return inputs, outputs

    def _check_can_start(self) -> None:
        """Raise Stop when the job has been cancelled or its time limit has elapsed.

        :return: None.
        """
        _check_job_running(self.stop, self.deadline)

    def execute(self, word: tuple, host: AdapterHost | None = None, expected: list[str] | None = None,
                steps: list[tuple[str, Combo]] | None = None, parallel: bool = False,
                audit_terminal: bool = False) -> list[str]:
        """Reset a worker, execute a word, and persist the concrete evidence.

        :param word: Abstract input sequence.
        :param host: Worker to use, defaulting to worker zero.
        :param expected: Hypothesis outputs, used to stop at the first discrepancy.
        :param steps: Preselected concrete steps when supplied.
        :param parallel: Whether other workers ran at the same time.
        :param audit_terminal: Whether to continue past a declared terminal output.
        :return: Outputs through the first discrepancy, or the full output word.
        """
        self._check_can_start()
        steps = steps or [self.abstraction.parse(a, self.rng) for a in word]
        blocked = self.bounds.mask(word) if self.bounds else None
        symbols, dead, cut = [], None, False
        worker = host.worker if parallel and host is not None else None
        with Run(self.project, self.purpose, host, job_id=self.job_id, worker=worker) as run:
            run.reset(required_steps=bool(steps))
            for i, (action, combo) in enumerate(steps):
                self._check_can_start()
                # an input that is not taken (bounds): the system never sees it
                symbol = not_taken(dead) if blocked and blocked[i] else self._map(run, run.step(action, combo))
                symbols.append(symbol)
                if dead is not None and symbol != dead:
                    break  # a terminal output was not terminal: recorded below, then reported
                if expected is not None and symbol != expected[i]:
                    break
                if dead is None and symbol in self.terminal and i + 1 < len(word):
                    dead = symbol
                    with self._lock:
                        cut = not audit_terminal and not self._audit_terminal()
                    if cut:
                        break
            run_id = run.finish()
        with self._lock:
            self._last_run = run_id
        self._record(word[:len(symbols)], symbols, run_id, blocked[:len(symbols)] if blocked else None,
                     parallel=worker is not None)
        if cut:
            with self._lock:
                self.counts["skipped_steps"] += len(word) - len(symbols)
            symbols += [dead] * (len(word) - len(symbols))
        return symbols

    def _map(self, run: Run, raw: Any) -> str:
        """Map one response and preserve raw evidence if the mapper raises.

        :param run: Run that recorded the response.
        :param raw: Raw adapter response.
        :return: Mapped output symbol.
        """
        try:
            return self.project.map_raws([raw])[0]
        except (AdapterError, AdapterTimeout):
            run.finish()
            raise

    def _record(self, inputs: tuple, symbols: list[str], run_id: int, mask: list[bool] | None = None, *,
                parallel: bool = False) -> None:
        """Cache a persisted run and check it for refinement evidence.

        :param inputs: Abstract inputs actually executed.
        :param symbols: Output symbols actually observed.
        :param run_id: Persistent ID of the concrete run.
        :param mask: Inputs that were not taken (bounds), if any: the run holds the taken inputs only.
        :param parallel: Whether other workers were active during the run.
        :return: None.
        """
        observed_outputs = symbols
        if mask is not None:
            inputs, symbols = tuple(taken(inputs, mask)), taken(symbols, mask)
        with self._lock:
            self.counts["queries"] += 1
            self.counts["steps"] += len(symbols)
            self.project.remember_symbols(self.mapper_id, run_id, symbols)
            if parallel:
                self._parallel_runs.add(run_id)
            conflicts = self.tree.insert(inputs, symbols, run_id, replace_runs=() if parallel else self._parallel_runs)
            if conflicts:
                raise Stop("conflict", conflict=conflicts[0])
            if self.terminal:
                terminal = None
                for i, symbol in enumerate(symbols):
                    if terminal is not None and symbol != terminal:
                        raise Stop("terminal_violation", {"inputs": list(inputs[:i + 1]), "outputs": symbols[:i + 1],
                                                          "terminal": terminal, "run_id": run_id})
                    if symbol in self.terminal:
                        terminal = symbol
            self._track_outputs(observed_outputs)

    def _track_outputs(self, symbols: Iterable[str]) -> None:
        """Check the output budget with the cache lock held, including outputs for blocked inputs."""
        self.outputs.update(symbols)
        if len(self.outputs) > self.max_outputs:
            detail = {"max_outputs": self.max_outputs}
            if self.bounds and BOUNDED in self.outputs:
                detail["bounded_output"] = BOUNDED
            raise Stop("output_variety", detail)

    # -- equivalence tests ---------------------------------------------------------------------------------------
    def first_cex(self, tests: Iterable[tuple | Scenario], hypothesis) -> tuple[tuple, tuple] | None:
        """Check ordered equivalence tests in batches sized to the worker pool.

        Compare outputs in input order. Each live run stops at its first differing output.

        :param tests: Test words that may include explicit parameter classes.
        :param hypothesis: AALpy hypothesis to check.
        :return: The failing abstract word and its shortest disagreeing prefix, or None.
        """
        words = (word if isinstance(word, Scenario) else tuple(word) for word in tests)
        for batch in batched(words, len(self.hosts)):
            found, _ = self.check_batch(batch, hypothesis)
            if found:
                return found
        return None

    def check_batch(self, batch: Sequence[tuple | Scenario], hypothesis) -> tuple[tuple[tuple, tuple] | None, int]:
        """Compare a worker-sized batch against the hypothesis in test order.

        :param batch: Test words that may include explicit parameter classes.
        :param hypothesis: AALpy hypothesis to check.
        :return: The first failing test and prefix, if any, and the number of tests cut from the batch.
        """
        self._check_can_start()
        tests = []
        for word in batch:
            test = self._prepare_test(word, hypothesis)
            tests.append(test)
            if test.cached is not None and test.cached != test.expected:
                break  # only earlier tests can produce the first counterexample
        results: list[list[str] | Exception | None] = [test.cached for test in tests]
        pending = [(i, test) for i, test in enumerate(tests) if test.cached is None]
        if self.pool is not None and len(pending) > 1:
            # A batch fits in the pool. Pick parameter classes in test order before submitting each word.
            futures = {
                i: self.pool.submit(self.execute, test.word, host, test.expected, self._test_steps(test),
                                    parallel=True, audit_terminal=test.audit_terminal)
                for (i, test), host in zip(pending, self.hosts, strict=False)
            }
            wait(list(futures.values()))
            for i, future in futures.items():
                try:
                    results[i] = future.result()
                except (Stop, BudgetExceeded, AdapterError, AdapterTimeout) as exc:
                    results[i] = exc
            refinements = [result for result in results
                           if isinstance(result, Stop) and result.kind not in ("stopped", "time_limit")]
            if refinements:
                # Resolve conflicting parallel evidence before acting on another worker's refinement.
                raise next((stop for stop in refinements if stop.kind == "conflict"), refinements[0])
        for test, observed in zip(tests, results, strict=True):
            if isinstance(observed, Exception):
                raise observed
            if observed is None:
                observed = self.execute(test.word, expected=test.expected, steps=self._test_steps(test),
                                        audit_terminal=test.audit_terminal)
            for i, (actual, predicted) in enumerate(zip(observed, test.expected, strict=False)):
                if actual != predicted:
                    return (test.word, test.word[:i + 1]), len(batch) - len(tests)
        return None, 0

    def _prepare_test(self, original: tuple | Scenario, hypothesis) -> _EquivalenceTest:
        """Resolve constraints and predict the outputs of the corresponding abstract word.

        :param original: Test word that may include explicit parameter classes.
        :param hypothesis: AALpy hypothesis to check.
        :return: Prepared test with a cached result when the observed word can be reused.
        """
        word, choices = (original.inputs, original.choices) if isinstance(original, Scenario) else (original, {})
        cached, audit = (None, True) if choices else self._lookup(word, audit=True)
        expected = hypothesis.compute_output_seq(hypothesis.initial_state, word)
        return _EquivalenceTest(word, expected, choices, cached, audit)

    def _test_steps(self, test: _EquivalenceTest) -> list[tuple[str, Combo]]:
        """Fill in the parameter choices for an equivalence test.

        :param test: Prepared test with any concrete step constraints.
        :return: One concrete action and parameter assignment per input.
        """
        steps = []
        for i, symbol in enumerate(test.word):
            choices = test.choices.get(i)
            if choices:
                steps.append(choices[0] if len(choices) == 1 else self.rng.choice(choices))
            else:
                steps.append(self.abstraction.parse(symbol, self.rng))
        return steps


class RecordingOracle(Oracle):
    """Wraps an equivalence oracle: marks its queries as equivalence queries, compares a hypothesis that passed with
    the stored traces, and records each counterexample.
    Hypotheses are recorded by the learner's on_hypothesis callback (Job._on_hypothesis)."""

    def __init__(self, inner: Oracle, sul: ProjectSUL, emit: Callable[[dict[str, Any]], None],
                 round_of: Callable[[], int]):
        """Wrap an oracle to record the counterexamples it finds.

        :param inner: Equivalence oracle to wrap.
        :param sul: Project system adapter whose query purpose is updated.
        :param emit: Callback that persists a learning event.
        :param round_of: Callback that reads the current learning round.
        :return: None.
        """
        self.inner, self.project_sul, self.emit, self.round_of = inner, sul, emit, round_of
        super().__init__(inner.alphabet, inner.sul)

    @property
    def sul(self):
        """Read the system adapter used by the wrapped oracle.

        :return: The wrapped oracle's current system adapter.
        """
        return self.inner.sul

    @sul.setter
    def sul(self, value):  # the learner swaps in its cache wrapper; the inner oracle must query through it
        """Forward a system-adapter replacement to the wrapped oracle.

        :param value: System adapter provided by the learner.
        :return: None.
        """
        self.inner.sul = value

    def find_cex(self, hypothesis):
        """Run the wrapped oracle, then check the stored traces, and record any counterexample.

        The learner asks only for the words it needs, so a stored trace can contradict a hypothesis unnoticed. The
        stored traces come last: first, they would change the order of counterexamples, and repeating a job would
        draw new random tests instead of finding the earlier ones in the store.

        :param hypothesis: AALpy hypothesis to check.
        :return: A counterexample prefix, or None.
        """
        self.project_sul.purpose = "equivalence"
        try:
            cex = self.inner.find_cex(hypothesis)
        finally:
            self.project_sul.purpose = "membership"
        if cex is not None:
            self.emit({"type": "counterexample", "round": self.round_of(), "cex": list(cex),
                       "oracle": getattr(self.inner, "source", type(self.inner).__name__)})
            return cex
        stored = self.project_sul.refute(hypothesis)
        if stored is None:
            return None
        word, run_id = stored
        self.emit({"type": "counterexample", "round": self.round_of(), "cex": list(word), "oracle": "stored trace",
                   "run_id": run_id})
        return word


class Job:
    def __init__(self, project: Project, params: dict[str, Any], scenarios: list[Scenario] | None = None):
        """Create a learning job and its background thread.

        :param project: Project that supplies target access and evidence.
        :param params: Validated learning options and adapter and mapper IDs.
        :param scenarios: Concrete restrictions for scenarios in this live job.
        :return: None.
        """
        self.id = "job_" + uuid.uuid4().hex[:8]
        self.project, self.params = project, params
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
        # real queries and steps; queries answered by the store (or past a terminal output); steps not run after one
        self.counts = {"queries": 0, "steps": 0, "reused": 0, "skipped_steps": 0}
        self.abstraction: InputAbstraction | None = None
        self.round = 0
        self._latest: dict[str, Any] | None = None  # the latest hypothesis (earlier ones are in the event log)
        self.started_at = time.time()
        limit = params.get("time_limit_s")
        self.deadline = self.started_at + limit if limit else None
        self.phase = "starting"
        self._eq_base = 0  # tests answered when the current equivalence check began
        self._eq_planned = 0
        self._cex_tests: list[int] = []  # per refuted hypothesis: equivalence tests it took to find the counterexample
        self._sul: ProjectSUL | None = None
        self.workers = 1  # adapter workers in use (params["workers"] is what was asked for)
        self.independence: dict[str, Any] | None = None
        self.earlier = False  # restored from an earlier session's event log
        self.violations_reported = 0  # confirmed property violations that job_status has returned
        specs = params.get("bounds")
        self.bounds = Bounds(specs, params.get("alphabet")) if specs else None  # validated when the job started
        self._tails: deque[dict[tuple[str, ...], int]] = deque(maxlen=GROWTH_ROUNDS)
        self._cleared: dict[tuple[str, ...], int] = {}  # segments the system did not confirm, at their tail then

    @classmethod
    def restore(cls, project: Project, job_id: str, events: list[dict[str, Any]]) -> Job:
        """Rebuild a historical job from events, marking an unfinished run interrupted.

        :param project: Project that owns the event store.
        :param job_id: Persisted job ID.
        :param events: Ordered event records starting with the job's admission or start.
        :return: Historical job with its latest saved hypothesis and status.
        """
        first, last = events[0]["data"], events[-1]["data"]
        job = cls(project, first["params"])
        job.id, job.earlier, job.started_at = job_id, True, first["t"]
        job.counts.update({k: last.get(k, 0) for k in job.counts})
        for record in events:
            event = record["data"]
            if "model" in event:
                job._latest = event["model"]
                job._model_event = record["id"]
            if event["type"] == "hypothesis":
                job.round = event["round"]
            job.events.append({k: v for k, v in event.items() if k != "model"})
        job.status = job.phase = END_STATUS.get(last["type"], "interrupted")
        if last["type"] in ("final", "time_limit") and "model" in last:
            job.model = last["model"]
        job.report, job.error = last.get("report"), last.get("error")
        return job

    # -- properties ----------------------------------------------------------------------------------------------
    @property
    def violations(self) -> dict[str, dict[str, Any]]:
        """Collect the property violations confirmed on the system.

        :return: Word, outputs, and run ID by property name.
        """
        return {e["property"]: {k: e[k] for k in ("word", "outputs", "run_id")}
                for e in self.events if e["type"] == "property_violation"}

    def _on_violation(self, name: str, word: tuple, outputs: list[str], run_id: int | None) -> None:
        """Record a property violation that the system confirmed.

        :param name: Name of the property.
        :param word: Violating input word.
        :param outputs: Outputs the system gave.
        :param run_id: Run that holds them.
        :return: None.
        """
        self._emit({"type": "property_violation", "round": self.round, "property": name, "word": list(word),
                    "outputs": outputs, "run_id": run_id})

    def _property_results(self) -> list[dict[str, Any]]:
        """Report each property of the job.

        :return: Names with the verdict: violated on the system, holds on the job's model, or open.
        """
        violations = self.violations
        return [{"name": spec["name"], "verdict": "violated", **violations[spec["name"]]} if spec["name"] in violations
                else {"name": spec["name"], "verdict": "holds" if self.model is not None else "open"}
                for spec in self.params.get("properties", [])]

    # -- event stream --------------------------------------------------------------------------------------------
    def _begin_equivalence(self) -> None:
        """Start counting equivalence tests after property checks finish."""
        self._eq_base = self.counts["queries"] + self.counts["reused"]
        self.phase = "equivalence"

    def _emit(self, event: dict[str, Any]) -> None:
        """Persist a learning event and update the status visible to pollers.

        :param event: Event payload before its timestamp and counters are added.
        :return: None.
        """
        event = {"job": self.id, **event, "t": time.time(), **self.counts}
        event_id = self.project.store.log_event("learning", event)
        kind = event["type"]
        if kind == "hypothesis":
            self.phase = "properties" if self.params.get("properties") else "equivalence"
            self._eq_base = self.counts["queries"] + self.counts["reused"]
            self._eq_planned = self._planned_tests(event["states"])
        elif kind == "counterexample":
            if self.phase == "equivalence":
                self._cex_tests.append(self.counts["queries"] + self.counts["reused"] - self._eq_base)
            self.phase = "membership"
        if "model" in event:
            self._latest = event["model"]
            self._model_event = event_id
            event = {k: v for k, v in event.items() if k != "model"}  # in memory, only the latest model is kept
        self.events.append(event)
        log.info("%s %s", self.id, self.progress()["summary"] if kind in ("hypothesis", "counterexample")
                 else f"{kind} {event.get('states', '')}{_cause(event)}")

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

    def _planned_tests(self, states: int) -> int:
        """Estimate the size of the upcoming equivalence check.

        :param states: Number of states in the current hypothesis.
        :return: Approximate test count shown in progress.
        """
        oracle = self.params["oracle"]
        scenarios = len(self.params["scenarios"])
        if oracle == "scenarios":
            return scenarios
        random_walks = self.params["walks_per_state"] * states
        if oracle == "combined":
            walks_per_scenario = self.params.get("walks_per_scenario", oracles.DEFAULT_WALKS_PER_SCENARIO)
            return random_walks + (1 + walks_per_scenario) * scenarios
        return random_walks

    def progress(self) -> dict[str, Any]:
        """Summarize learning progress and recent hypothesis growth.

        :return: Progress fields and a short human-readable summary.
        """
        events = [e for e in self.events if e["type"] == "hypothesis"]
        hyps = [e["states"] for e in events]
        elapsed = time.time() - self.started_at
        real = self.counts["queries"]
        out: dict[str, Any] = {"phase": self.phase, "round": self.round, "elapsed_s": round(elapsed),
                               "queries_per_s": round(real / elapsed, 1) if elapsed else 0.0,
                               "states_per_round": hyps[-12:]}
        if self.status != "running":
            out["phase"] = self.status
            summary = f"{self.status}: {hyps[-1] if hyps else 0} states after {self.round} rounds"
        elif self.phase == "equivalence" and hyps:
            done = self.counts["queries"] + self.counts["reused"] - self._eq_base
            out["equivalence_tests"] = {"done": done, "planned": self._eq_planned}
            summary = (f"round {self.round}: checking the {hyps[-1]}-state hypothesis, test {done} of "
                       f"~{self._eq_planned}")
        elif self.phase == "properties":
            summary = f"round {self.round}: checking properties on the current hypothesis"
        elif self.phase == "membership":
            summary = f"round {self.round + 1}: refining the hypothesis after a counterexample"
        elif self.phase == "diagnose":
            summary = f"round {self.round}: checking a growing input segment on the system"
        elif self.phase == "diagnose_conflict":
            summary = "replaying conflicting observations on the system"
        else:
            summary = "building the first hypothesis"
        summary += f"; {real} queries ({out['queries_per_s']}/s), {_duration(elapsed)}"
        if self.workers > 1:
            out["workers"] = self.workers
            summary += f", {self.workers} workers"
        violated = len(self.violations)
        if violated:
            summary += f", {violated} property violation{'s' if violated > 1 else ''} confirmed"
        limit = self.params.get("time_limit_s")
        if limit and self.status == "running":
            out["time_left_s"] = max(0, round(limit - elapsed))
            summary += f", {_duration(out['time_left_s'])} left"
        growing = _still_growing(hyps)
        breadth = _breadth([(e["states"], e.get("longest_chain")) for e in events]) if growing else None
        if breadth:
            out["growth"] = {"shape": "breadth", "tentative": True, **breadth}
            out["warning"] = (
                f"The hypothesis grew by {growing} states over the last {GROWTH_WINDOW} rounds. Among the input "
                f"segments searched, the longest pump chain tail stayed near {breadth['longest_chain']} states, "
                f"a length first seen at {breadth['since_states']} states (now {breadth['states']}). This suggests "
                "breadth growth. Untested segments may still drive a counter or stack. Use "
                "diagnose_growth(job_id, segment=...) to check a suspected sequence. To get a smaller model, "
                "learn fewer inputs at a time, coarsen outputs irrelevant to the question, or tighten the bounds "
                "the adapter applies.")
            summary += f". Still growing, possibly in breadth (+{growing} states in {GROWTH_WINDOW} rounds)"
        elif growing:
            out["warning"] = (
                f"The hypothesis grew by {growing} states over the last {GROWTH_WINDOW} rounds and has not "
                "levelled off. Learning assumes the system, as your abstraction shows it, is finite-state "
                "(regular). Behaviour that depends on an unbounded count or nesting (items, lines, balanced "
                "add/remove, depth, a value one side falls behind by) has no finite model and keeps adding states. "
                "diagnose_growth(job_id) finds the input segment that counts, confirms it on the system and names "
                "any raw field that tracks the count. Leave the counting inputs out, or bound the count with "
                "start_learning(bounds=[...]) when individual inputs determine it, or in the adapter otherwise. "
                "If the check is inconclusive, the system may simply be large.")
            summary += f"; still growing (+{growing} states in {GROWTH_WINDOW} rounds)"
        out["summary"] = summary
        return out

    def brief(self) -> dict[str, Any]:
        """Summarize the result or progress for routine polling.

        :return: Compact status, counters, and any actionable report.
        """
        hyps = [e["states"] for e in self.events if e["type"] == "hypothesis"]
        progress = self.progress()
        out: dict[str, Any] = {"job_id": self.id, "status": self.status, "summary": progress["summary"],
                               "hypothesis_states": hyps[-1] if hyps else None,
                               "system_queries": self.counts["queries"], "reused_from_store": self.counts["reused"]}
        if self.earlier:
            out["session"] = "earlier"
        if self.bounds:
            out["bounds"] = self.bounds.describe()  # the model holds within these bounds only
        if "warning" in progress:
            out["warning"] = progress["warning"]
        return out | self._extras(note=self.status == "running" and self.round == 0)

    def status_dict(self) -> dict[str, Any]:
        """Build the detailed learning status for clients.

        :return: Parameters, progress, counters, and final report when available.
        """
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
        """Collect supplemental status details and refinement advice.

        :param note: Whether to include the alphabet-size note.
        :return: Optional notes, report, merge candidates, and error.
        """
        out: dict[str, Any] = {}
        if note and len(self.params["alphabet"]) > FEATURE_SIZE:
            out["note"] = (f"{len(self.params['alphabet'])} inputs in one job. Learning cost grows quickly with the "
                           "input alphabet; unless this question needs them all together, learn one feature at a "
                           f"time (about 4-{FEATURE_SIZE} inputs, start_learning(alphabet=[...])) and combine "
                           "features only where they interact.")
        if self.report:
            out["time_limit" if self.status == "time_limit" else "refinement_report"] = self.report
        if self.params.get("properties"):
            out["properties"] = self._property_results()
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
        """Assess how much checking the latest hypothesis received before the deadline.

        :return: Time-limit report and whether the model is likely final.
        """
        hyps = [e for e in self.events if e["type"] == "hypothesis"]
        out: dict[str, Any] = {"kind": "time_limit", "time_limit_s": self.params.get("time_limit_s"),
                               "phase": self.phase, "round": self.round,
                               "hypothesis_states": hyps[-1]["states"] if hyps else None}
        if self.phase == "diagnose":
            return out | {"likely_final": False, "note": "Time ran out while checking a growing input segment, "
                          "before equivalence testing of this hypothesis began."}
        if self.phase == "diagnose_conflict":
            return out | {"likely_final": False, "note": "Time ran out while replaying a conflict."}
        if self.phase == "properties":
            return out | {"likely_final": False, "note": "Time ran out while checking properties, before equivalence "
                          "testing of this hypothesis began."}
        if self.phase != "equivalence" or not hyps:
            out["likely_final"] = False
            out["note"] = ("Time ran out while the learner was refining a hypothesis after a counterexample (or "
                           "before the first one): the latest hypothesis is known to be incomplete. Raise "
                           "time_limit_s, use workers, or learn a smaller feature.")
            return out
        passed = self.counts["queries"] + self.counts["reused"] - self._eq_base
        longest = max(self._cex_tests, default=0)
        likely = passed >= max(LIKELY_FINAL_FACTOR * longest, LIKELY_FINAL_MIN_TESTS)
        stored = self._sul.refute(model_from_dict(self._latest)) if likely and self._sul is not None else None
        if stored is not None:
            word, run_id = stored
            return out | {"likely_final": False, "contradicting_run": run_id, "contradicting_word": list(word),
                          "note": f"Time ran out while checking the {out['hypothesis_states']}-state hypothesis, and "
                                  f"stored run {run_id} contradicts it. Learn again with a longer time limit."}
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
        """Snapshot a new AALpy hypothesis immediately and enforce the state budget.

        :param hypothesis: Current AALpy hypothesis.
        :param learner_round: Learning round reported by AALpy.
        :return: None.
        """
        self.round += 1
        model = model_to_dict(hypothesis)
        counter_check = self.params.get("stop_on_counter", True)
        states = [e["states"] for e in self.events if e["type"] == "hypothesis"] + [len(model["states"])]
        chains = growth.pumps(model) if counter_check or _still_growing(states) else None  # no queries
        event = {"type": "hypothesis", "round": self.round, "learner_round": learner_round,
                 "states": len(model["states"]), "model": model}
        if chains is not None:
            event["longest_chain"] = max((c["tail"] for c in chains), default=0)  # breadth or depth (_breadth)
        self._emit(event)
        max_states = self.params["max_states"]
        if max_states is not None and len(model["states"]) > max_states:
            raise Stop("state_budget", {"max_states": max_states, "states": len(model["states"]),
                                        "model": model})
        if counter_check:
            self._check_growth(model, chains)

    def _check_growth(self, model: dict[str, Any], chains: list[dict[str, Any]]) -> None:
        """Stop learning a counter or a stack: when repeating a segment has reached ever more states over the last
        hypotheses, confirm it on the system and stop if it counts without bound (it has no finite model).

        :param model: The new hypothesis.
        :param chains: Its pump chains (growth.pumps).
        :return: None. Raises Stop("unbounded_state") with the diagnosis when the system confirms the count.
        """
        self._tails.append({tuple(c["segment"]): c["tail"] for c in chains})
        if len(self._tails) < GROWTH_ROUNDS:
            return
        for c in chains:
            seg = tuple(c["segment"])
            tail = c["tail"]
            tails = [t[seg] for t in self._tails if seg in t]
            if (tail < growth.SUSPECT or len(tails) < GROWTH_ROUNDS
                    or any(b <= a for a, b in zip(tails, tails[1:], strict=False))):
                continue  # require observed growth in every round of the window
            if seg in self._cleared and tail < self._cleared[seg] + growth.SUSPECT:
                continue  # checked already, and the system did not confirm it
            sul = self._sul
            phase = self.phase
            self.phase = "diagnose"
            purpose, sul.purpose = sul.purpose, "diagnose"
            try:  # through the job's own cache: the words checked are evidence for learning too
                diagnosis = growth.diagnose(model, sul.observe, segment=list(seg), max_queries=GROWTH_QUERIES)
            finally:
                sul.purpose = purpose
            self._eq_base = self.counts["queries"] + self.counts["reused"]
            self.phase = phase
            self._emit({"type": "growth_check", "round": self.round, "segment": list(seg), "tail": tail,
                        "cause": diagnosis["cause"], "diagnostic_queries": diagnosis.get("queries", 0)})
            if diagnosis["cause"] in ("counter", "nesting"):
                raise Stop("unbounded_state", {"states": len(model["states"]), "diagnosis": diagnosis})
            self._cleared[seg] = tail
            return  # at most one check per hypothesis

    # -- parallel workers -------------------------------------------------------------------------------------------
    def _start_workers(self, view: View, sul: ProjectSUL) -> None:
        """Start additional workers and verify isolation before using them.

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
            self._emit({"type": "independence", **self.independence})
            return
        sul.hosts = hosts
        scope = self._independence_scope()
        if known and known["ok"] and known["workers"] >= n and known.get("scope") == scope:
            self.independence = {**known, "checked": "earlier, for this adapter version"}
        else:
            self._emit({"type": "independence_check", "workers": n})
            self.independence = parallel.check(p, view, hosts, self.params["alphabet"], self.params["walk_len"],
                                               self.params["seed"], sul._check_can_start, job_id=self.id,
                                               bounds=self.bounds)
            self._remember_independence(self.independence)
        self._emit({"type": "independence", **self.independence})
        if not self.independence["ok"]:
            self._stop_workers(sul)
            return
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
                self._learn()
                status = "done"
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
                    self.project.release_target(self.id)

    def _learn(self) -> None:
        """Build the evidence view, invoke AALpy, and persist the final hypothesis.

        :return: None.
        """
        p, params = self.project, self.params
        view = self._learning_view()
        self.abstraction = view.abstraction
        if view.conflicts:
            raise Stop("conflict", conflict=view.conflicts[0])
        if len(view.symbol_counts()) > params["max_outputs"]:
            raise Stop("output_variety", {"max_outputs": params["max_outputs"]})
        terminal = p.terminal_outputs()
        violations = view.tree.terminal_violations(terminal)
        if violations:
            raise Stop("terminal_violation", violations[0])
        alphabet = params["alphabet"]
        sul = self._sul = ProjectSUL(p, view, self.stop_event, params["max_outputs"],
                                     random.Random(params["seed"]), self.counts, terminal, job_id=self.id,
                                     bounds=self.bounds)
        sul.deadline = self.deadline
        if params.get("workers", 1) > 1:
            self._start_workers(view, sul)
        inner = oracles.build(params["oracle"], alphabet, sul, scenarios=self.scenarios,
                              walks_per_state=params["walks_per_state"], walk_len=params["walk_len"],
                              walks_per_scenario=params.get("walks_per_scenario", oracles.DEFAULT_WALKS_PER_SCENARIO),
                              seed=params["seed"])
        if params.get("properties"):
            inner = oracles.PropertyOracle(inner, sul, params["properties"], self._on_violation,
                                           self._begin_equivalence)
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
        self._emit({"type": "final", "states": len(self.model["states"]), "model": self.model})

    def _stopped(self, stop: Stop) -> str:
        """Build and persist a report for an early stop.

        :param stop: Reason and evidence that interrupted learning.
        :return: Final job status.
        """
        p = self.project
        if stop.kind == "conflict":
            try:
                self.report = self._report_conflict(stop.conflict)
            except Stop as interrupted:
                stop = interrupted
        if stop.kind == "terminal_violation":
            self.report = terminal_report(p, stop.detail)
        elif stop.kind in ("output_variety", "state_budget"):
            self.report = variety_report(self._learning_view(), stop.kind, stop.detail)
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
                "next": "Inspect the conflicting runs with get_run. Restart learning with one worker to check the "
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
        self.phase = "diagnose_conflict"
        try:
            return determinism.check(self.project, conflict, report, check_running=self._check_can_replay,
                                     job_id=self.id)
        except Stop as stop:
            stop.detail["conflict"] = report
            raise

    def _check_can_replay(self) -> None:
        """Check job limits even when the conflict came from stored evidence before the SUL was created."""
        _check_job_running(self.stop_event, self.deadline)


class Batch:
    """The same feature learned on several adapters (implementations, configurations) one after another: each
    adapter is loaded, then learned with the same parameters. A job that does not finish (it needs refinement, or
    fails) ends the batch, since its abstraction likely needs work on the others too."""

    def __init__(self, jobs: Jobs, adapters: list[dict[str, Any]], params: dict[str, Any]):
        """Create a sequential batch of learning jobs.

        :param jobs: Registry that creates the child jobs.
        :param adapters: Ordered adapter paths, configurations, and optional inheritance references.
        :param params: Learning options shared by the child jobs.
        :return: None.
        """
        self.id = "batch_" + uuid.uuid4().hex[:8]
        self.jobs, self.params = jobs, params
        self.items: list[dict[str, Any]] = [{"adapter": a} for a in adapters]
        self.status = "running"
        self.error: str | None = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=self.id)

    def _run(self) -> None:
        """Run the batch and release its target lease on exit.

        :return: None.
        """
        status = "failed"
        try:
            status = self._run_items()
        finally:
            project = self.jobs.project
            with project._target:
                self.status = status
                project.release_target(self.id)

    def _run_items(self) -> str:
        """Load each adapter and wait for its child job before moving to the next.

        :return: Final batch status.
        """
        p = self.jobs.project
        for item in self.items:
            spec = item["adapter"]
            if self.stop_event.is_set():
                return "stopped"
            try:
                with p.target_access(self.id):
                    loaded = p.load_adapter(spec["path"], spec.get("config"), same_as=spec.get("same_as"))
                    item["adapter_id"] = loaded["adapter_id"]
                    if "same_as" in loaded:
                        item["same_as"] = {k: v for k, v in loaded["same_as"].items() if k in ("ok", "reason")}
                    job = item["job"] = self.jobs._start(**self.params)
            except Exception as exc:  # a batch thread must always end with a status
                self.error = f"{spec['path']}: {type(exc).__name__}: {exc}"
                return "failed"
            if self.stop_event.is_set():  # stopped while the adapter loaded
                job.stop_event.set()
            job.thread.join()
            if job.status not in ("done", "time_limit"):
                self.error = f"{job.id} ended {job.status!r}; the adapters after it were not learned"
                return "stopped"
        return "done"

    def current(self) -> Job | None:
        """Find the most recently started child job.

        :return: Latest child job, or None before any child has started.
        """
        jobs = [item["job"] for item in self.items if "job" in item]
        return jobs[-1] if jobs else None

    def stop(self) -> None:
        """Request cancellation of the batch and its current child job.

        :return: None.
        """
        self.stop_event.set()
        job = self.current()
        if job is not None:
            job.stop_event.set()

    def brief(self) -> dict[str, Any]:
        """Summarize the batch and each planned or started item.

        :return: Batch status and one row per adapter.
        """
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
        """Create a job registry and restore historical jobs.

        :param project: Project whose target and job history are managed.
        :return: None.
        """
        self.project = project
        self.jobs: dict[str, Job] = {}
        self.batches: dict[str, Batch] = {}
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
                self.jobs[job_id] = Job.restore(self.project, job_id, evs[first:])
        label_events: dict[str, list[dict[str, Any]]] = {}
        for e in self.project.store.events(kind="labels"):
            label_events.setdefault(e["data"]["job"], []).append(e)
        for job_id, evs in label_events.items():
            job = self.jobs.get(job_id)
            if job is not None and job._model_event is not None:
                job.labels = labels_for_snapshot(job.latest_model, job._model_event, evs)

    def start(self, **kw: Any) -> Job:
        """Start learning on the current adapter.

        :param kw: Options accepted by _start.
        :return: The started background job.
        """
        _check_params(**kw)
        with self.project.target_access():
            return self._start(owns_target=True, **kw)

    def start_batch(self, adapters: list[dict[str, Any]], **kw: Any) -> Batch:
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
            batch = Batch(self, adapters, kw)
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
               max_states: int | None = DEFAULT_MAX_STATES, max_outputs: int = 40,
               seed: int = 1, workers: int = 1, time_limit_s: float | None = None, owns_target: bool = False,
               walks_per_scenario: int = oracles.DEFAULT_WALKS_PER_SCENARIO,
               bounds: list[dict[str, Any]] | None = None, stop_on_counter: bool = True,
               properties: list[dict[str, Any]] | None = None) -> Job:
        """Resolve the current learning configuration and launch a job.

        :param algorithm: AALpy learning algorithm.
        :param oracle: Equivalence test strategy.
        :param alphabet: Abstract inputs to learn, defaulting to all current inputs.
        :param walks_per_state: Random walks allowed per state access sequence.
        :param walk_len: Maximum random-walk length.
        :param max_states: Maximum allowed hypothesis states, or None for no limit.
        :param max_outputs: Maximum allowed distinct output symbols.
        :param seed: Seed for input choices and test generation.
        :param workers: Requested number of isolated adapter workers.
        :param time_limit_s: Optional elapsed time limit in seconds.
        :param owns_target: Whether to claim the target directly instead of using a batch's lease.
        :param walks_per_scenario: Additional walks from each scenario in combined mode.
        :param bounds: Inputs not taken past a depth ({"up", "down", "max"}; see otchri.learning.heuristics.bounds).
        :param stop_on_counter: Stop when a growing pump chain is confirmed on the system as a counter or a stack.
        :param properties: Safety properties to check on every hypothesis (see otchri.analysis.properties.parse).
        :return: The started background job.
        """
        self.project._require_mapper()
        inputs = self.project.inputs()
        alphabet = list(alphabet) if alphabet else sorted(inputs)
        unknown = [a for a in alphabet if a not in inputs]
        if unknown:
            raise ValueError(f"unknown inputs {unknown}")
        if bounds:
            Bounds(bounds, alphabet)  # validate before the job starts
        scenarios = [s["test"] for s in self.project.scenarios(for_learning=True)
                     if all(a in alphabet for a in s["inputs"])]
        if oracle == "auto":
            oracle = "combined" if scenarios else "random_w"
        if oracle != "random_w" and not scenarios:
            raise ValueError(f"oracle {oracle!r} needs scenarios over this alphabet: propose_scenarios first")
        words = [list(s.inputs) for s in scenarios]
        job = Job(self.project, {"algorithm": algorithm, "oracle": oracle, "scenarios": words,
                                 "alphabet": alphabet, "walks_per_state": walks_per_state,
                                 "walks_per_scenario": walks_per_scenario,
                                 "walk_len": walk_len, "max_states": max_states, "max_outputs": max_outputs,
                                 "seed": seed, "workers": workers, "time_limit_s": time_limit_s,
                                 **({"bounds": bounds} if bounds else {}),
                                 **({} if stop_on_counter else {"stop_on_counter": False}),
                                 **({"properties": parse_properties(properties)} if properties else {}),
                                 "adapter_id": self.project.adapter_id,
                                 "mapper_id": self.project.mapper_id,
                                 "input_partition": self.project.store.get_meta("partition", {})}, scenarios)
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

    def get_batch(self, batch_id: str) -> Batch:
        """Look up a batch by ID.

        :param batch_id: ID of a batch in this registry.
        :return: The matching batch.
        """
        if batch_id not in self.batches:
            raise ValueError(f"no batch {batch_id}")
        return self.batches[batch_id]

    def ensure_idle(self) -> None:
        """Require that the target is available at the time of the check.

        :return: None.
        """
        with self.project.target_access():
            return

    def get(self, job_id: str | None = None) -> Job:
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
                  max_states: int | None = DEFAULT_MAX_STATES, max_outputs: int = 40,
                  properties: list[dict[str, Any]] | None = None, **_: Any) -> None:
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
                              ("max_states", max_states, 1), ("max_outputs", max_outputs, 1)):
        if value is None and key == "max_states":
            continue  # no state cap
        if value < least:
            raise ValueError(f"{key} must be at least {least}, got {value}")
