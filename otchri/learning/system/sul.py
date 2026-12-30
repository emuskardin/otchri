"""The experiment's system under learning, as an AALpy ``SUL`` that records every query.

AALpy asks for whole words: ``query``, and ``adaptive_query`` for L#. A word that earlier recordings (the stored
traces) answer is not run. Any other word goes through AALpy's own ``SUL.query`` or ``SUL.adaptive_query``, which call
``pre``, ``step`` and ``post`` here: one recorded query on the input mapper. Every query enters the experiment's
evidence,
and the ON_QUERY checks (``otchri.learning.checks``) see it.

``on_worker`` gives the same system on another input mapper worker, for AALpy's ``ParallelOracleWrapper``.
"""

from __future__ import annotations

import itertools
import random
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import suppress
from copy import copy
from typing import Any

from aalpy.base import SUL

from otchri.core.bounds import BOUNDED, Bounds, not_taken
from otchri.core.inputs import Combo
from otchri.core.obstree import ObservationTree
from otchri.core.project.budget import BudgetExceeded
from otchri.core.project.project import Project
from otchri.core.project.view import View
from otchri.input_mapper.host import InputMapperHost, WorkerError, WorkerTimeout
from otchri.learning.checks import evidence
from otchri.learning.checks.pipeline import CheckPipeline, Seen, Stop

DEFAULT_TERMINAL_AUDIT_EVERY = 20  # one in this many queries stopped at a terminal output runs to the end


def check_running(stop: threading.Event, deadline: float | None) -> None:
    """Raise the corresponding experiment result when cancelled or past the deadline."""
    if stop.is_set():
        raise Stop("stopped", {"reason": "stop_experiment was called"})
    if deadline is not None and time.monotonic() > deadline:
        raise Stop("time_limit")


class NotStoredError(Exception):
    """The stored traces do not answer the word."""


class StoredSUL(SUL):
    """The system as far as the stored traces know it, so that AALpy's ``adaptive_query`` can be answered from them."""

    def __init__(self, tree: ObservationTree, terminal: frozenset[str], bounds: Bounds | None):
        """Answer from a tree.

        :param tree: The experiment's stored traces.
        :param terminal: Output symbols declared absorbing.
        :param bounds: Inputs not taken past a depth, if any.
        :return: None.
        """
        super().__init__()
        self.tree, self.terminal, self.bounds = tree, terminal, bounds

    def pre(self) -> None:
        """Start at the root."""
        self.node, self.ended = self.tree.root, None
        self.tracker = self.bounds.tracker() if self.bounds else None
        self.supplied: list[str] = []  # outputs of blocked inputs

    def step(self, letter: str) -> str:
        """Follow a stored trace.

        :param letter: Abstract input symbol.
        :return: Its output. Raises NotStoredError when no trace holds it.
        """
        if self.tracker is not None and self.tracker.blocked(letter):
            self.supplied.append(not_taken(self.ended))
            return self.supplied[-1]
        child = self.node.children.get(letter)
        if child is None:
            raise NotStoredError
        self.node = child
        if self.ended is None and child.output in self.terminal:
            self.ended = child.output
        return child.output

    def post(self) -> None:
        """Nothing to clean up."""


class RecordingSUL(SUL):
    """Runs words on the system through the project's input mapper and output mapper, and records every query. It
    answers from the
    recordings when they hold the word."""

    def __init__(self, project: Project, view: View, stop: threading.Event, max_outputs: int,
                 rng: random.Random, counts: dict[str, int], terminal: frozenset[str] = frozenset(), *,
                 experiment_id: str | None = None, bounds: Bounds | None = None, pipeline: CheckPipeline | None = None,
                 terminal_audit_every: int = DEFAULT_TERMINAL_AUDIT_EVERY):
        """Seed the system from the stored traces.

        :param project: Project that runs experiments.
        :param view: Abstracted evidence that answers queries.
        :param stop: Event that requests cancellation.
        :param max_outputs: Maximum number of distinct output symbols.
        :param rng: Generator used to choose parameter classes.
        :param counts: Counters shared with the experiment.
        :param terminal: Output symbols declared absorbing by the output mapper.
        :param experiment_id: Learning experiment that scheduled the queries, if any.
        :param bounds: Inputs not taken past a depth (answered BOUNDED without reaching the system), if any.
        :param pipeline: The experiment's checks, whose ON_QUERY stage sees every new answer; by default the evidence
            checks.
        :param terminal_audit_every: One in this many queries stopped at a terminal output runs to the end.
        :return: None.
        """
        super().__init__()
        self.project, self.tree, self.abstraction = project, view.tree, view.abstraction
        self.experiment_id, self.output_mapper_id, self.bounds = experiment_id, view.output_mapper_id, bounds
        self.stop, self.rng, self.counts, self.terminal = stop, rng, counts, terminal
        self.checks = pipeline or CheckPipeline(evidence.evidence_checks(view, max_outputs, terminal, bounds))
        self.terminal_audit_every = terminal_audit_every
        self.deadline: float | None = None  # time.monotonic() after which no new query starts
        self.purpose = "membership"
        self.host: InputMapperHost | None = None  # None: the project's own input mapper worker
        self.worker: int | None = None  # the worker's index when others run at the same time
        # shared with the copies on other workers
        self._lock = threading.Lock()  # tree, counts, ON_QUERY checks
        self._ended_early = itertools.count()  # queries that met a terminal output before their last input
        self._parallel_queries: set[int] = set()  # queries made next to other workers, which may yet prove to interfere
        # the current query
        self._chosen: Iterator[tuple[str, Combo]] = iter(())  # concrete steps to send instead of drawing classes
        self._to_the_end = False
        self._last_query: int | None = None

    def on_worker(self, host: InputMapperHost | None, *, parallel: bool) -> RecordingSUL:
        """The same system on an input mapper worker, for equivalence tests. It shares the experiment's evidence and
        counters.

        :param host: The worker, or None for the project's own.
        :param parallel: Whether other workers run at the same time: its queries count once they prove not to interfere.
        :return: A separate AALpy system.
        """
        other = copy(self)
        other.host, other.purpose = host, "equivalence"
        other.worker = host.worker if parallel and host is not None else None
        other.rng = random.Random(self.rng.getrandbits(64))
        return other

    # -- AALpy's SUL interface ---------------------------------------------------------------------------------------
    def query(self, word: tuple) -> list:
        """Answer a word from the stored traces, or run it.

        :param word: Abstract input sequence.
        :return: One output symbol per input.
        """
        self._check_can_start()
        known, audit = self._lookup(word)
        return known if known is not None else self.query_live(word, to_the_end=audit)

    def adaptive_query(self, word: list, ads: Any) -> tuple[list, list[str]]:
        """Answer a prefix, then the inputs L# chooses from the outputs so far, from the stored traces or by a query.
        The query goes on past a terminal output: L# seldom asks twice, so this checks the declaration.

        :param word: Abstract prefix to execute before adapting.
        :param ads: AALpy's adaptive distinguishing sequence.
        :return: The entire input word and its output symbols.
        """
        self._check_can_start()
        stored = StoredSUL(self.tree, self.terminal, self.bounds)
        with self._lock, suppress(NotStoredError):
            answer = stored.adaptive_query(list(word), ads)
            self._count_reused(stored.supplied)
            return answer
        ads.reset_to_root()
        self._to_the_end = True
        try:
            return super().adaptive_query(list(word), ads)
        finally:
            self._to_the_end = False

    def pre(self) -> None:
        """Start a query: reset the input mapper."""
        self._check_can_start()
        self._query = self.project.new_query(self.purpose, self.host, experiment_id=self.experiment_id,
                                             worker=self.worker)
        self._tracker = self.bounds.tracker() if self.bounds else None
        self._inputs, self._outputs = [], []  # what the input mapper ran
        self._supplied: list[str] = []  # outputs given without the input mapper
        self._ended: str | None = None  # the terminal output, once seen
        self._cut: bool | None = None  # whether the inputs after it are skipped
        with self._query:  # an error ends the query and records it
            self._query.reset(required_steps=1)

    def step(self, letter: str) -> str:
        """Send an input, unless a bound blocks it or a terminal output already answers it.

        :param letter: Abstract input symbol.
        :return: Its output symbol.
        """
        chosen = next(self._chosen, None)
        if self._tracker is not None and self._tracker.blocked(letter):
            self._supplied.append(not_taken(self._ended))
            return self._supplied[-1]
        if self._ended is not None and self._skips_the_rest():
            self._supplied.append(self._ended)
            with self._lock:
                self.counts["skipped_steps"] += 1
            return self._ended
        with self._query:
            self._check_can_start()
            output = self._map(self._query.step(*(chosen or self.abstraction.parse(letter, self.rng))))
        self._inputs.append(letter)
        self._outputs.append(output)
        if self._ended is None and output in self.terminal:
            self._ended = output
        return output

    def post(self) -> None:
        """Record the query and check it. Raises Stop when it contradicts the evidence or passes a limit."""
        query_id = self._last_query = self._query.finish()
        inputs, parallel = tuple(self._inputs), self.worker is not None
        with self._lock:
            self.counts["queries"] += 1
            self.counts["steps"] += len(inputs)
            self._count_supplied(self._supplied)
            self.project.evidence.remember_symbols(self.output_mapper_id, query_id, self._outputs)
            if parallel:
                self._parallel_queries.add(query_id)
            conflicts = self.tree.insert(inputs, self._outputs, query_id,
                                         replace_queries=() if parallel else self._parallel_queries)
            self.checks.on_query(Seen(inputs, self._outputs, [*self._outputs, *self._supplied], query_id, conflicts))

    # -- live queries -------------------------------------------------------------------------------------------------
    def query_live(self, word: Sequence[str], steps: Sequence[tuple[str, Combo]] = (), *,
                   to_the_end: bool = False) -> list[str]:
        """Run a word on the system, whatever the stored traces hold.

        :param word: Abstract input sequence.
        :param steps: Concrete steps to send, one per input; by default each input draws one of its classes.
        :param to_the_end: Run the inputs after a terminal output too, instead of supplying their outputs.
        :return: One output symbol per input.
        """
        self._chosen, self._to_the_end = iter(steps), to_the_end
        try:
            return super().query(tuple(word))
        finally:
            self._chosen, self._to_the_end = iter(()), False

    def query_exact(self, word: tuple) -> tuple[list[str], int | None]:
        """Answer a word from a stored query of all its inputs, or run it, past a terminal output too.

        A query made next to other workers does not count: the word runs again alone. Call it between parallel tests.

        :param word: Abstract input word.
        :return: Observed outputs, and the ID of the query that holds them.
        """
        self._check_can_start()
        real, mask = self._split(word)
        query_id, _ = self.stored_query(word)
        with self._lock:
            outputs = None if query_id in self._parallel_queries else self.tree.lookup(real)
        if outputs is None:
            purpose, self.purpose = self.purpose, "property"
            try:
                return self.query_live(word, to_the_end=True), self._last_query
            finally:
                self.purpose = purpose
        outputs = Bounds.merge(mask, outputs, self.terminal)
        with self._lock:
            self._count_reused([o for o, blocked in zip(outputs, mask, strict=True) if blocked])
        return outputs, query_id

    def recheck(self, word: tuple) -> None:
        """Send a counterexample again with other parameter classes wherever an input stands for several.

        Each step of such an input drew one of its classes. When they behave differently, every draw becomes a fact
        the learner has to explain, and the model grows: the conflict shows only when the same word is answered
        twice, which L# seldom asks. One replay per counterexample turns that into a conflict report
        (``parameter_classes_differ``); when the classes behave alike here, the replay agrees and adds evidence.
        The replay queries the whole word, past a terminal output too. Inputs the bounds block are not sent.

        :param word: The counterexample up to its first wrong output. Nothing is sent unless a stored query covers
                     every input that reaches the system.
        :return: None; a conflict stops the experiment (``Stop``).
        """
        query_id, depth = self.stored_query(word)
        real, mask = self._split(word)
        if query_id is None or depth < len(real):
            return
        stored = iter(self.project.store.query(query_id)["steps"])
        other, changed = [], False
        for symbol, blocked in zip(word, mask, strict=True):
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
            # The disagreement already refutes the hypothesis even if a replay no longer fits the budget.
            with suppress(BudgetExceeded):
                self.query_live(word, other, to_the_end=True)

    # -- the stored traces ---------------------------------------------------------------------------------------------
    def observe(self, word: list[str]) -> tuple[list[str], list[Any]]:
        """Answer a word as a membership query, with the raw observation after each input (for growth checks).

        :param word: Abstract input word.
        :return: Output symbols, and raw observations (after an input that is not taken, or past the end of the
            stored query that answered, the previous one: nothing changed).
        """
        outputs = self.query(tuple(word))
        query_id, depth = self.stored_query(word)  # shorter than the word when answered past a terminal output
        record = self.project.store.query(query_id) if query_id is not None else None
        stored = iter([st["raw"] for st in record["steps"][:depth]] if record else [])
        raws, last = [], {}
        for blocked in self._split(word)[1]:
            if not blocked:
                last = next(stored, last)
            raws.append(last)
        return outputs, raws

    def refute(self, hypothesis) -> tuple[tuple[str, ...], int | None] | None:
        """Compare a hypothesis with the experiment's evidence without querying the system.

        Bounds need no special care: the tree holds only inputs that were taken, which the bounds never block.

        :param hypothesis: AALpy hypothesis to check.
        :return: A shortest contradicting word and its query ID, or None.
        """
        with self._lock:
            return self.tree.refute(hypothesis.initial_state)

    def stored_query(self, word: Sequence[str]) -> tuple[int | None, int]:
        """Find the query behind the longest stored prefix of a word.

        :param word: Abstract input word.
        :return: The query's ID, or None when nothing is stored, and how many of the inputs that reach the system it
            covers.
        """
        node, query_id, depth = self.tree.root, None, 0
        with self._lock:
            for a in self._split(word)[0]:
                node = node.children.get(a)
                if node is None:
                    break
                query_id, depth = node.query_id, depth + 1
        return query_id, depth

    def _lookup(self, word: tuple) -> tuple[list[str] | None, bool]:
        """Answer a word from the stored traces. One in ``terminal_audit_every`` equivalence tests whose last outputs
        only follow from a terminal output is run instead, to check that declaration.

        :param word: Abstract input sequence.
        :return: The outputs, or None, and whether the word was picked for that check.
        """
        real, mask = self._split(word)
        with self._lock:
            known, inferred = self.tree.lookup_with_inference(real, self.terminal)
            if known is None or (inferred and self.purpose == "equivalence" and self._audit_is_due()):
                return None, known is not None
            outputs = Bounds.merge(mask, known, self.terminal)
            supplied = [o for o, blocked in zip(outputs, mask, strict=True) if blocked]
            self._count_reused(supplied + known[len(known) - inferred:])
        return outputs, False

    # -- helpers -------------------------------------------------------------------------------------------------------
    def _split(self, word: Sequence[str]) -> tuple[tuple[str, ...], list[bool]]:
        """The inputs of a word that reach the system, and which of its inputs do not."""
        return self.bounds.split(word) if self.bounds else (tuple(word), [False] * len(word))

    def _audit_is_due(self) -> bool:
        """Count a query that met a terminal output early, and pick one in ``terminal_audit_every``."""
        return next(self._ended_early) % self.terminal_audit_every == 0

    def _skips_the_rest(self) -> bool:
        """Decide once per query whether the inputs after a terminal output are skipped."""
        if self._cut is None:
            self._cut = not self._to_the_end and not self._audit_is_due()
        return self._cut

    def _count_reused(self, supplied: list[str]) -> None:
        """Account for a word that needed no query, with the lock held.

        :param supplied: Its outputs that no stored trace holds.
        :return: None.
        """
        self.counts["reused"] += 1
        self._count_supplied(supplied)
        if BOUNDED in supplied:
            self.checks.on_query(Seen(outputs=(BOUNDED,)))

    def _count_supplied(self, supplied: list[str]) -> None:
        """Account for outputs given without the input mapper, with the lock held."""
        self.counts["synthetic_steps"] = self.counts.get("synthetic_steps", 0) + len(supplied)

    def _check_can_start(self) -> None:
        """Raise Stop when the experiment has been cancelled or its time limit has elapsed."""
        check_running(self.stop, self.deadline)

    def _map(self, raw: Any) -> str:
        """Map one response. If the output mapper raises, the query is recorded as it is.

        :param raw: Raw input mapper response.
        :return: Mapped output symbol.
        """
        try:
            return self.project.map_raws([raw])[0]
        except (WorkerError, WorkerTimeout):
            self._query.finish()
            raise
