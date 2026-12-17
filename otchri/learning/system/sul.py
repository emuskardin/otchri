"""The job's system under learning: AALpy's queries answered from the observation tree or by runs on the system.

Every new answer goes through the job's ON_RUN checks (``otchri.learning.checks``). Equivalence tests run in
batches, on parallel adapter workers when the job has them.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import dataclass
from itertools import batched
from typing import Any

from aalpy.base import SUL

from otchri.adapter.host import AdapterError, AdapterHost, AdapterTimeout
from otchri.core.inputs import Combo, Scenario
from otchri.core.project import BudgetExceeded, Project, Run, View
from otchri.learning.checks import evidence
from otchri.learning.checks.pipeline import CheckPipeline, Seen, Stop
from otchri.learning.heuristics.bounds import BOUNDED, Bounds, not_taken, taken

DEFAULT_TERMINAL_AUDIT_EVERY = 20  # one in this many queries stopped at a terminal output runs to the end
log = logging.getLogger("otchri")


def check_running(stop: threading.Event, deadline: float | None) -> None:
    """Raise the corresponding job result when cancelled or past the deadline."""
    if stop.is_set():
        raise Stop("stopped", {"reason": "stop_job was called"})
    if deadline is not None and time.monotonic() > deadline:
        raise Stop("time_limit")


@dataclass(frozen=True)
class _EquivalenceTest:
    """A test's concrete constraints, hypothesis prediction, and any cached answer."""

    word: tuple
    expected: list[str]
    choices: dict[int, tuple[tuple[str, Combo], ...]]
    cached: list[str] | None
    audit_terminal: bool
    synthetic_steps: int


class ProjectSUL(SUL):
    """The system as AALpy sees it: abstract inputs are concretized (parameter classes drawn with ``rng``), stored
    traces answer queries first, and every new query is recorded (Project's Run) and checked against the
    observation tree.

    Membership queries can infer suffixes after a terminal output. Live queries and equivalence checks sample
    these shortcuts to catch incorrect terminal declarations.

    ``first_cex`` runs equivalence tests on ``hosts``, one adapter worker each, ``len(hosts)`` at a time."""

    def __init__(self, project: Project, view: View, stop: threading.Event, max_outputs: int,
                 rng: random.Random, counts: dict[str, int], terminal: frozenset[str] = frozenset(), *,
                 job_id: str | None = None, bounds: Bounds | None = None, pipeline: CheckPipeline | None = None,
                 terminal_audit_every: int = DEFAULT_TERMINAL_AUDIT_EVERY):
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
        :param pipeline: The job's checks, whose ON_RUN stage sees every new answer; by default the evidence checks.
        :param terminal_audit_every: One in this many queries stopped at a terminal output runs to the end.
        :return: None.
        """
        super().__init__()
        self.bounds = bounds
        self.project, self.tree, self.abstraction = project, view.tree, view.abstraction
        self.job_id = job_id
        self.mapper_id = view.mapper_id
        self.stop, self.max_outputs, self.rng, self.counts = stop, max_outputs, rng, counts
        self.terminal = terminal
        self.checks = pipeline or CheckPipeline(evidence.evidence_checks(view, max_outputs, terminal, bounds))
        self.purpose = "membership"
        self.hosts: list[AdapterHost | None] = [None]  # None: the project's own adapter host
        self.pool: ThreadPoolExecutor | None = None
        self._lock = threading.Lock()  # tree, counts, ON_RUN checks: shared by the parallel workers
        self._cut = 0  # queries stopped at a terminal output
        self.terminal_audit_every = terminal_audit_every
        self._parallel_runs: set[int] = set()  # runs made next to other workers, which may yet prove to interfere
        self._last_run: int | None = None  # the latest recorded run
        self.deadline: float | None = None  # time.monotonic() after which no new query starts

    # AALpy's SUL interface. Otchri answers whole queries only: membership queries (query) and L#'s adaptive
    # queries (adaptive_query), which AALpy's cache passes through.
    def pre(self) -> None:
        """Not used: queries are answered whole.

        :return: None.
        """
        raise NotImplementedError("ProjectSUL answers whole queries")

    def step(self, letter: str) -> str:
        """Not used: queries are answered whole.

        :param letter: Abstract input symbol.
        :return: Never returns.
        """
        raise NotImplementedError("ProjectSUL answers whole queries")

    def post(self) -> None:
        """Not used: queries are answered whole.

        :return: None.
        """
        raise NotImplementedError("ProjectSUL answers whole queries")

    def adaptive_query(self, word: list, ads: Any) -> tuple[list, list[str]]:
        """Answer a prefix, then the inputs L# chooses from the outputs so far: from the observation tree when it
        knows every answer, otherwise live from reset.

        :param word: Abstract prefix to execute before adapting.
        :param ads: AALpy's adaptive distinguishing sequence.
        :return: The entire input word and its output symbols.
        """
        self._check_can_start()
        word = list(word)
        answer = self._adaptive_from_tree(word, ads)
        if answer is not None:
            return answer
        ads.reset_to_root()
        mask: list[bool] = []
        tracker = self.bounds.tracker() if self.bounds else None
        dead = None  # terminal output seen: inputs not taken answer it
        with Run(self.project, self.purpose, job_id=self.job_id) as run:
            def step(letter: str) -> str:
                """Run and map the next input.

                :param letter: Abstract input symbol.
                :return: Its output symbol.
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

            run.reset(required_steps=len(word))
            inputs, outputs = _follow_ads(word, ads, step)
            self.num_queries += 1
            self.num_steps += len(inputs)
            self._record(tuple(inputs), outputs, run.finish(), mask if tracker is not None else None)
        return inputs, outputs

    def _adaptive_from_tree(self, word: list[str], ads: Any) -> tuple[list, list[str]] | None:
        """Answer an adaptive query from the observation tree, if it knows every answer.

        :param word: Abstract prefix.
        :param ads: AALpy's adaptive distinguishing sequence.
        :return: The entire input word and its outputs, or None (past a terminal output: always, so that a check
                 past it runs live).
        """
        tracker = self.bounds.tracker() if self.bounds else None
        node, dead, blocked_steps = self.tree.root, None, 0

        def step(letter: str) -> str | None:
            """Answer the next input from the tree.

            :param letter: Abstract input symbol.
            :return: Its output, or None when the tree has none.
            """
            nonlocal node, dead, blocked_steps
            if tracker is not None and tracker.blocked(letter):
                blocked_steps += 1
                return not_taken(dead)
            if dead is not None:
                return None
            child = node.children.get(letter)
            if child is None:
                return None
            node = child
            if child.output in self.terminal:
                dead = child.output
            return child.output

        with self._lock:
            answer = _follow_ads(word, ads, step)
            if answer is not None:
                self._count_cached(blocked_steps)
                if tracker is not None and BOUNDED in answer[1]:
                    self.checks.on_run(Seen(outputs=(BOUNDED,)))
        return answer

    def query(self, word: tuple) -> list:
        """Answer an AALpy membership query from evidence or a reset-and-run experiment.

        :param word: Abstract input sequence.
        :return: One output symbol per input.
        """
        self._check_can_start()
        cached, _, synthetic_steps = self._lookup(word)
        if cached is not None:  # observed before (possibly under an earlier mapper), or past a terminal output
            with self._lock:
                self._count_cached(synthetic_steps)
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
                self._count_cached(sum(mask or ()))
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

    def _lookup(self, word: tuple, *, audit: bool = False) -> tuple[list[str] | None, bool, int]:
        """Read exact evidence or infer a terminal suffix, optionally scheduling a live check.

        :param word: Abstract input sequence.
        :param audit: Whether to sample inferred suffixes for live verification.
        :return: Cached outputs, whether a live terminal check was selected, and the number of synthetic outputs.
        """
        real, mask = self.bounds.split(word) if self.bounds else (word, None)  # stored traces: the real system's
        with self._lock:
            cached, inferred = self.tree.lookup_with_inference(real, self.terminal)
            if inferred and audit and self._audit_terminal():
                return None, True, 0
        if cached is not None and mask is not None:
            cached = Bounds.merge(mask, cached, self.terminal)
            if BOUNDED in cached:
                with self._lock:
                    self.checks.on_run(Seen(outputs=(BOUNDED,)))
        return cached, False, inferred + sum(mask or ())

    def _count_cached(self, synthetic_steps: int) -> None:
        """Account for a used observation-tree answer while holding the cache lock."""
        self.counts["reused"] += 1
        self._count_synthetic(synthetic_steps)

    def _count_synthetic(self, steps: int) -> None:
        """Account for outputs supplied by bounds or terminal inference while holding the cache lock."""
        self.counts["synthetic_steps"] = self.counts.get("synthetic_steps", 0) + steps

    def _audit_terminal(self) -> bool:
        """Advance terminal sampling while holding the cache lock.

        :return: Whether this terminal shortcut should be verified live.
        """
        self._cut += 1
        return (self._cut - 1) % self.terminal_audit_every == 0

    def _check_can_start(self) -> None:
        """Raise Stop when the job has been cancelled or its time limit has elapsed.

        :return: None.
        """
        check_running(self.stop, self.deadline)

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
                self._count_synthetic(len(word) - len(symbols))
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
            self._count_synthetic(sum(mask or ()))
            self._insert(tuple(inputs), symbols, observed_outputs, run_id, parallel)

    def admit(self, inputs: tuple, symbols: list[str], run_id: int) -> None:
        """Add a run made outside this SUL, one at a time (worker isolation's reference runs), to the job's
        evidence. It goes through the ON_RUN checks like the SUL's own runs, but is not counted as SUL work.

        :param inputs: Abstract inputs that reached the system.
        :param symbols: Their output symbols.
        :param run_id: Persistent ID of the run.
        :return: None; raises Stop when a check stops on the run.
        """
        with self._lock:
            self._insert(tuple(inputs), list(symbols), symbols, run_id, parallel=False)

    def _insert(self, inputs: tuple, symbols: list[str], observed_outputs: Iterable[str], run_id: int,
                parallel: bool) -> None:
        """Put a run into the observation tree and run the ON_RUN checks on it. Call with the lock held.

        :param inputs: Abstract inputs that reached the system.
        :param symbols: Their output symbols.
        :param observed_outputs: Every output answered, the bounded ones included.
        :param run_id: Persistent ID of the run.
        :param parallel: Whether other workers were active during the run.
        :return: None.
        """
        self.project.remember_symbols(self.mapper_id, run_id, symbols)
        if parallel:
            self._parallel_runs.add(run_id)
        conflicts = self.tree.insert(inputs, symbols, run_id, replace_runs=() if parallel else self._parallel_runs)
        self.checks.on_run(Seen(inputs, symbols, observed_outputs, run_id, conflicts))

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
            futures = {}
            for (i, test), host in zip(pending, self.hosts, strict=False):
                futures[i] = self.pool.submit(self.execute, test.word, host, test.expected, self._test_steps(test),
                                              parallel=True, audit_terminal=test.audit_terminal)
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
            elif test.cached is not None:
                with self._lock:
                    self._count_cached(test.synthetic_steps)
            for i, (actual, predicted) in enumerate(zip(observed, test.expected, strict=False)):
                if actual != predicted:
                    self.counts["compared"] = self.counts.get("compared", 0) + 1
                    return (test.word, test.word[:i + 1]), len(batch) - len(tests)
            if len(observed) != len(test.expected):
                raise RuntimeError("equivalence test ended without a complete answer or a counterexample")
            self.counts.update(compared=self.counts.get("compared", 0) + 1, passed=self.counts.get("passed", 0) + 1)
        return None, 0

    def recheck(self, word: tuple, run_id: int | None = None) -> None:
        """Send a counterexample again with other parameter classes wherever an input stands for several.

        Each step of such an input drew one of its classes. When they behave differently, every draw becomes a fact
        the learner has to explain, and the model grows: the conflict shows only when the same word is answered
        twice, which L# seldom asks. One replay per counterexample turns that into a conflict report
        (``parameter_classes_differ``); when the classes behave alike here, the replay agrees and adds evidence.
        The replay runs the whole word, past a terminal output too. Inputs the bounds block are not sent.

        :param word: The counterexample up to its first wrong output.
        :param run_id: The run that answered it; by default the stored run behind the word. Nothing is sent unless
                       that run covers every input that reaches the system.
        :return: None; a conflict stops the job (``Stop``).
        """
        real, mask = self.bounds.split(word) if self.bounds else (tuple(word), None)
        if run_id is None:
            run_id, _ = self._stored_run(real)
        record = self.project.store.run(run_id) if run_id is not None else None
        if record is None or len(record["steps"]) < len(real):
            return
        stored = iter(record["steps"])
        other, changed = [], False
        for symbol, blocked in zip(word, mask or [False] * len(word), strict=True):
            action, combos = self.abstraction.resolve(symbol)
            if blocked:  # never sent: any class will do
                other.append((action, dict(combos[0])))
                continue
            step = next(stored)
            combo = self.abstraction.complete(step["input"], step.get("params", {}))
            alternatives = [c for c in combos if c != combo]
            changed = changed or bool(alternatives)
            other.append((action, dict(self.rng.choice(alternatives))) if alternatives else (action, combo))
        if changed:
            # The disagreement already answers the equivalence check even if a replay no longer fits the budget.
            with suppress(BudgetExceeded):
                self.execute(tuple(word), steps=other, audit_terminal=True)

    def _prepare_test(self, original: tuple | Scenario, hypothesis) -> _EquivalenceTest:
        """Resolve constraints and predict the outputs of the corresponding abstract word.

        :param original: Test word that may include explicit parameter classes.
        :param hypothesis: AALpy hypothesis to check.
        :return: Prepared test with a cached result when the observed word can be reused.
        """
        word, choices = (original.inputs, original.choices) if isinstance(original, Scenario) else (original, {})
        cached, audit, synthetic_steps = (None, True, 0) if choices else self._lookup(word, audit=True)
        expected = hypothesis.compute_output_seq(hypothesis.initial_state, word)
        return _EquivalenceTest(word, expected, choices, cached, audit, synthetic_steps)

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


def _follow_ads(word: list[str], ads: Any, step: Callable[[str], str | None]) -> tuple[list, list[str]] | None:
    """Answer the prefix, then follow the ADS from the state it reaches, stopping when a step has no answer.

    :param word: Abstract prefix.
    :param ads: AALpy's adaptive distinguishing sequence.
    :param step: Answers one input, or returns None.
    :return: The entire input word and its outputs, or None.
    """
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
