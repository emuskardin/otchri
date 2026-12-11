"""Equivalence oracles: random-W (as AALpy's RandomWMethod), agent-proposed scenarios, and the two combined.

Scenarios are input words an agent proposes because they look semantically risky ("pay, cancel, checkout again",
"logout, then reuse the session"). ``ScenarioOracle`` checks each against the hypothesis. ``CombinedOracle`` uses
the scenarios as anchors: it checks them, then runs random-W walks that start where each scenario ends (the agent
picks *where* to test, random-W *how far* around it), and finally falls back to plain random-W.
Each counterexample records which part found it. Tests go through the SUL's ``first_cex``, which answers them from
the store where it can and runs the rest in parallel batches.
"""

from __future__ import annotations

import random
import warnings
from collections.abc import Iterable, Iterator, Sequence

with warnings.catch_warnings():
    warnings.simplefilter("ignore", SyntaxWarning)
    from aalpy.base import Oracle

from otchri.core.inputs import Scenario

ORACLES = ("random_w", "scenarios", "combined")


def first_cex(sul, hypothesis, tests: Iterable) -> tuple[tuple, tuple] | None:
    """Compare ordered tests with a hypothesis, using batch execution when available.

    :param sul: System adapter answering test queries.
    :param hypothesis: AALpy hypothesis to check.
    :param tests: Ordered input words.
    :return: The first failing test and its shortest disagreeing prefix, or None.
    """
    if hasattr(sul, "first_cex"):
        return sul.first_cex(tests, hypothesis)
    for test in tests:
        if isinstance(test, Scenario) and test.choices:
            raise TypeError("concrete scenarios require a system adapter that accepts parameter choices")
        word = test.inputs if isinstance(test, Scenario) else tuple(test)
        observed = sul.query(word)
        expected = hypothesis.compute_output_seq(hypothesis.initial_state, word)
        for i, (o, e) in enumerate(zip(observed, expected, strict=True)):
            if o != e:
                return word, word[: i + 1]
    return None


def _characterization(hypothesis) -> list[tuple]:
    """Compute and cache distinguishing suffixes on the hypothesis.

    :param hypothesis: AALpy hypothesis whose states need distinguishing.
    :return: Distinguishing suffixes, falling back to individual inputs.
    """
    if not hypothesis.characterization_set:
        hypothesis.characterization_set = hypothesis.compute_characterization_set() or [
            (a,) for a in hypothesis.get_input_alphabet()]
    return list(hypothesis.characterization_set)


class RandomW(Oracle):
    """AALpy's random-W method: ``walks_per_state`` tests from each state's access word, each a random walk ending
    in a word of the characterization set; tests already run on an earlier hypothesis count. Unlike AALpy's, tests
    are answered from the store first and run in parallel batches."""

    def __init__(self, alphabet: list, sul, walks_per_state: int, walk_len: int, rng: random.Random):
        """Create a random-W oracle with a test budget per access word.

        :param alphabet: Abstract input alphabet.
        :param sul: System adapter answering test queries.
        :param walks_per_state: Number of walks to attempt from each access word.
        :param walk_len: Maximum length of each random walk.
        :param rng: Generator for choosing tests.
        :return: None.
        """
        super().__init__(alphabet, sul)
        self.walks_per_state, self.walk_len, self.rng = walks_per_state, walk_len, rng
        self.done: dict[tuple, int] = {}  # access word -> tests run from it
        self.source = "random_w"

    def tests(self, hypothesis) -> Iterator[tuple]:
        """Generate remaining tests from state access words and distinguishing suffixes.

        :param hypothesis: AALpy hypothesis that provides the access words and suffixes.
        :return: Random-W test words in execution order.
        """
        suffixes = _characterization(hypothesis)
        starts: list[tuple] = []
        for state in hypothesis.states:
            if state.prefix is None:
                state.prefix = hypothesis.get_shortest_path(hypothesis.initial_state, state)
            prefix = tuple(state.prefix)
            starts += [prefix] * (self.walks_per_state - self.done.get(prefix, 0))
        self.rng.shuffle(starts)
        for prefix in starts:
            self.done[prefix] = self.done.get(prefix, 0) + 1
            walk = tuple(self.rng.choice(self.alphabet) for _ in range(self.rng.randint(1, self.walk_len)))
            self.num_queries += 1
            yield prefix + walk + tuple(self.rng.choice(suffixes))

    def find_cex(self, hypothesis):
        """Check the hypothesis with the remaining random-W tests.

        :param hypothesis: AALpy hypothesis to check.
        :return: Shortest disagreeing prefix of the first failing test, or None.
        """
        found = first_cex(self.sul, hypothesis, self.tests(hypothesis))
        return found[1] if found else None


class ScenarioOracle(Oracle):
    def __init__(self, alphabet: list, sul, scenarios: Sequence[Scenario | list[str]]):
        """Create an oracle for user-proposed test scenarios.

        :param alphabet: Abstract input alphabet.
        :param sul: System adapter answering test queries.
        :param scenarios: Scenario words in priority order.
        :return: None.
        """
        super().__init__(alphabet, sul)
        self.scenarios = [s if isinstance(s, Scenario) else Scenario(tuple(s), {}) for s in scenarios if s]
        self.source = "scenario"

    def find_cex(self, hypothesis):
        """Check the scenarios and record which one exposed a discrepancy.

        :param hypothesis: AALpy hypothesis to check.
        :return: Shortest disagreeing prefix of the first failing scenario, or None.
        """
        found = first_cex(self.sul, hypothesis, self.scenarios)
        if found is None:
            return None
        self.source = f"scenario: {' '.join(found[0])}"
        return found[1]


WALKS_PER_SCENARIO = 10  # random-W walks started where each scenario ends


class CombinedOracle(Oracle):
    def __init__(self, alphabet: list, sul, scenarios: Sequence[Scenario | list[str]], walks_per_state: int,
                 walk_len: int,
                 walks_per_scenario: int = WALKS_PER_SCENARIO, rng: random.Random | None = None):
        """Create an oracle that checks scenarios before broader random-W tests.

        :param alphabet: Abstract input alphabet.
        :param sul: System adapter answering test queries.
        :param scenarios: Scenario words in priority order.
        :param walks_per_state: Number of random-W walks per state access word.
        :param walk_len: Maximum length of each random walk.
        :param walks_per_scenario: Number of walks anchored at each scenario.
        :param rng: Optional generator shared by the random test strategies.
        :return: None.
        """
        super().__init__(alphabet, sul)
        self.rng = rng or random.Random(0)
        self.scenarios = ScenarioOracle(alphabet, sul, scenarios)
        self.random_w = RandomW(alphabet, sul, walks_per_state, walk_len, self.rng)
        self.walks_per_scenario, self.walk_len = walks_per_scenario, walk_len
        self.source = ""

    @property
    def sul(self):
        """Read the adapter that answers equivalence queries.

        :return: Current system adapter.
        """
        return self._sul

    @sul.setter
    def sul(self, value):
        """Replace the query adapter on this oracle and its initialized children.

        :param value: System adapter provided by the learner.
        :return: None.
        """
        self._sul = value
        for part in ("scenarios", "random_w"):
            if hasattr(self, part):
                getattr(self, part).sul = value

    def _seeded_walks(self, hypothesis, scenario: Scenario) -> Iterator[Scenario]:
        """Extend one scenario with random walks and distinguishing suffixes.

        :param hypothesis: AALpy hypothesis that provides the suffixes.
        :param scenario: Scenario providing the prefix and any concrete choices.
        :return: Scenario-anchored test words.
        """
        suffixes = _characterization(hypothesis)
        for _ in range(self.walks_per_scenario):
            walk = tuple(self.rng.choice(self.alphabet) for _ in range(self.rng.randint(1, self.walk_len)))
            yield Scenario(scenario.inputs + walk + tuple(self.rng.choice(suffixes)), scenario.choices)

    def find_cex(self, hypothesis):
        """Check scenarios, anchored walks, then random-W tests and record the source.

        :param hypothesis: AALpy hypothesis to check.
        :return: Shortest disagreeing prefix from the first strategy that found one, or None.
        """
        cex = self.scenarios.find_cex(hypothesis)
        if cex is not None:
            self.source = self.scenarios.source
            return cex
        for scenario in self.scenarios.scenarios:
            found = first_cex(self.sul, hypothesis, self._seeded_walks(hypothesis, scenario))
            if found is not None:
                self.source = f"scenario-seeded walk from: {' '.join(scenario.inputs)}"
                return found[1]
        cex = self.random_w.find_cex(hypothesis)
        if cex is not None:
            self.source = "random_w"
        return cex


def build(kind: str, alphabet: list, sul, *, scenarios: Sequence[Scenario | list[str]], walks_per_state: int,
          walk_len: int, seed: int) -> Oracle:
    """Construct the equivalence oracle configured for a job.

    :param kind: Equivalence strategy name.
    :param alphabet: Abstract input alphabet.
    :param sul: System adapter answering test queries.
    :param scenarios: Scenario words when required by the strategy.
    :param walks_per_state: Random-W test budget per state access word.
    :param walk_len: Maximum length of each random walk.
    :param seed: Seed for random test generation.
    :return: Configured AALpy equivalence oracle.
    """
    if kind not in ORACLES:
        raise ValueError(f"oracle must be one of {ORACLES}")
    if kind == "random_w":
        return RandomW(alphabet, sul, walks_per_state, walk_len, random.Random(seed))
    if not scenarios:
        raise ValueError(f"oracle {kind!r} needs scenarios: call propose_scenarios first")
    if kind == "scenarios":
        return ScenarioOracle(alphabet, sul, scenarios)
    return CombinedOracle(alphabet, sul, scenarios, walks_per_state, walk_len, rng=random.Random(seed))
