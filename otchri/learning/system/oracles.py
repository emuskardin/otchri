"""The equivalence oracle of an experiment. AALpy chooses, runs and compares the tests: its random-W oracle draws them,
its ``ProvidedSequencesOracleWrapper`` puts the words the experiment has to get right first, and its
``ParallelOracleWrapper`` runs them on the input mapper workers. This module configures the three and reports to the
experiment."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aalpy.oracles import ParallelOracleWrapper, ProvidedSequencesOracleWrapper, RandomWMethodEqOracle
from aalpy.oracles.ParallelOracleWrapper import CounterexampleFound

from otchri.learning.checks.pipeline import Stop
from otchri.learning.system.sul import RecordingSUL

ORACLES = ("random_w", "scenarios", "combined")
DEFAULT_WALKS_PER_STATE = 100
DEFAULT_WALK_LEN = 16  # longest random walk; each test draws a length from 1 to this


class RequiredThenRandomEqOracle(ParallelOracleWrapper):
    """AALpy's random-W tests on the experiment's input mapper workers, after the words the experiment requires."""

    def __init__(self, alphabet: list[str], sul: RecordingSUL, workers: list[RecordingSUL], *, walks_per_state: int,
                 walk_len: int, run_check: Callable[..., Any], on_cex: Callable[[tuple, str], None]):
        """Configure AALpy's oracles.

        :param alphabet: Abstract inputs.
        :param sul: The system the learner queries.
        :param workers: The same system on each input mapper worker.
        :param walks_per_state: Random walks from each state; 0 runs the required words only.
        :param walk_len: Longest random walk.
        :param run_check: Runs a named check for the experiment's record (``CheckPipeline.run``).
        :param on_cex: Receives each counterexample and its source before AALpy does. May raise Stop.
        :return: None.
        """
        self.random_w = RandomWMethodEqOracle(alphabet, sul, walks_per_state, walk_len)
        # Words every hypothesis has to get right, and where they come from: the counterexamples so far, which AALpy
        # needs again when it learns again, and the scenarios. Their answers are stored.
        self.required: dict[tuple, str] = {}
        self._waiting: list[tuple] = []  # of those, the ones AALpy has not run on the current hypothesis
        super().__init__(ProvidedSequencesOracleWrapper(alphabet, sul, self.random_w, self._waiting), workers)
        self.tree, self.counts, self.run_check, self.on_cex = sul.tree, sul.counts, run_check, on_cex

    def planned(self, hypothesis) -> int:
        """Count the tests a hypothesis gets. AALpy draws no new walks for an access word that has had its share.

        :param hypothesis: AALpy hypothesis.
        :return: Number of tests.
        """
        walked = sum(self.random_w.freq_dict.get(state.prefix, 0) for state in hypothesis.states)
        return len(self.required) + self.random_w.walks_per_state * len(hypothesis.states) - walked

    def find_cex(self, hypothesis) -> tuple | None:
        """Let AALpy test a hypothesis, as one of the experiment's recorded checks.

        :param hypothesis: AALpy hypothesis.
        :return: The counterexample, or None.
        """
        return self.run_check("equivalence_tests", self._test, hypothesis)

    def _test(self, hypothesis) -> tuple | None:
        """Run AALpy's search, and report a counterexample to the experiment."""
        self._waiting[:] = self.required
        cex = super().find_cex(hypothesis)
        if cex is not None:
            self.on_cex(cex, self._source(cex))
        return cex

    def _source(self, cex: tuple) -> str:
        """Where a counterexample came from. The required words run first, so one that starts with it found it."""
        for word, source in self.required.items():
            if word[:len(cex)] == cex:
                return source
        return "random_w"

    def run_batch(self) -> None:
        """Run a batch, and count its tests for the experiment's progress.

        AALpy raises the first worker's exception only. A conflict that another worker met goes first: until its queries
        are replayed, the experiment's parallel queries may not become evidence.

        :return: None. Raises Stop on a conflict.
        """
        before, failed = self.num_queries, 0
        try:
            super().run_batch()
        except CounterexampleFound:
            failed = 1
            raise
        except Exception as exc:
            if self.tree.conflicts:  # none when the experiment started: the abstraction check stops on those
                raise Stop("conflict", conflict=self.tree.conflicts[0]) from exc
            raise
        finally:
            compared = self.num_queries - before
            self.counts["compared"] += compared
            self.counts["passed"] += compared - failed
