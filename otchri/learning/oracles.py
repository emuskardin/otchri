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
from collections.abc import Iterable, Iterator
from typing import Any

with warnings.catch_warnings():
    warnings.simplefilter("ignore", SyntaxWarning)
    from aalpy.base import Oracle

ORACLES = ("random_w", "scenarios", "combined")


def _hyp_outputs(hypothesis, word) -> list[Any]:
    hypothesis.reset_to_initial()
    return [hypothesis.step(a) for a in word]


def first_cex(sul, hypothesis, tests: Iterable) -> tuple[tuple, tuple] | None:
    """The first test (in order) on which ``sul`` and ``hypothesis`` disagree, with its shortest disagreeing
    prefix. Otchri's SUL runs tests in parallel batches; any other SUL runs them one by one."""
    if hasattr(sul, "first_cex"):
        return sul.first_cex(tests, hypothesis)
    for word in tests:
        word = tuple(word)
        observed = sul.query(word)
        for i, (o, e) in enumerate(zip(observed, _hyp_outputs(hypothesis, word), strict=True)):
            if o != e:
                return word, word[: i + 1]
    return None


def _characterization(hypothesis) -> list[tuple]:
    if not hypothesis.characterization_set:
        hypothesis.characterization_set = hypothesis.compute_characterization_set() or [
            (a,) for a in hypothesis.get_input_alphabet()]
    return list(hypothesis.characterization_set)


class RandomW(Oracle):
    """AALpy's random-W method: ``walks_per_state`` tests from each state's access word, each a random walk ending
    in a word of the characterization set; tests already run on an earlier hypothesis count. Unlike AALpy's, tests
    are answered from the store first and run in parallel batches."""

    def __init__(self, alphabet: list, sul, walks_per_state: int, walk_len: int, rng: random.Random):
        super().__init__(alphabet, sul)
        self.walks_per_state, self.walk_len, self.rng = walks_per_state, walk_len, rng
        self.done: dict[tuple, int] = {}  # access word -> tests run from it
        self.source = "random_w"

    def tests(self, hypothesis) -> Iterator[tuple]:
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
        found = first_cex(self.sul, hypothesis, self.tests(hypothesis))
        return found[1] if found else None


class ScenarioOracle(Oracle):
    def __init__(self, alphabet: list, sul, scenarios: list[list[str]]):
        super().__init__(alphabet, sul)
        self.scenarios = [tuple(s) for s in scenarios if s]
        self.source = "scenario"

    def find_cex(self, hypothesis):
        found = first_cex(self.sul, hypothesis, self.scenarios)
        if found is None:
            return None
        self.source = f"scenario: {' '.join(found[0])}"
        return found[1]


WALKS_PER_SCENARIO = 10  # random-W walks started where each scenario ends


class CombinedOracle(Oracle):
    def __init__(self, alphabet: list, sul, scenarios: list[list[str]], walks_per_state: int, walk_len: int,
                 walks_per_scenario: int = WALKS_PER_SCENARIO, rng: random.Random | None = None):
        super().__init__(alphabet, sul)
        self.rng = rng or random.Random(0)
        self.scenarios = ScenarioOracle(alphabet, sul, scenarios)
        self.random_w = RandomW(alphabet, sul, walks_per_state, walk_len, self.rng)
        self.walks_per_scenario, self.walk_len = walks_per_scenario, walk_len
        self.source = ""

    @property
    def sul(self):
        return self._sul

    @sul.setter
    def sul(self, value):
        self._sul = value
        for part in ("scenarios", "random_w"):
            if hasattr(self, part):
                getattr(self, part).sul = value

    def _seeded_walks(self, hypothesis, origin: dict[tuple, tuple]) -> Iterator[tuple]:
        suffixes = _characterization(hypothesis)
        for word in self.scenarios.scenarios:
            for _ in range(self.walks_per_scenario):
                walk = tuple(self.rng.choice(self.alphabet) for _ in range(self.rng.randint(1, self.walk_len)))
                test = word + walk + tuple(self.rng.choice(suffixes))
                origin[test] = word
                yield test

    def find_cex(self, hypothesis):
        cex = self.scenarios.find_cex(hypothesis)
        if cex is not None:
            self.source = self.scenarios.source
            return cex
        origin: dict[tuple, tuple] = {}
        found = first_cex(self.sul, hypothesis, self._seeded_walks(hypothesis, origin))
        if found is not None:
            self.source = f"scenario-seeded walk from: {' '.join(origin[found[0]])}"
            return found[1]
        cex = self.random_w.find_cex(hypothesis)
        if cex is not None:
            self.source = "random_w"
        return cex


def build(kind: str, alphabet: list, sul, *, scenarios: list[list[str]], walks_per_state: int, walk_len: int,
          seed: int) -> Oracle:
    if kind not in ORACLES:
        raise ValueError(f"oracle must be one of {ORACLES}")
    if kind == "random_w":
        return RandomW(alphabet, sul, walks_per_state, walk_len, random.Random(seed))
    if not scenarios:
        raise ValueError(f"oracle {kind!r} needs scenarios: call propose_scenarios first")
    if kind == "scenarios":
        return ScenarioOracle(alphabet, sul, scenarios)
    return CombinedOracle(alphabet, sul, scenarios, walks_per_state, walk_len, rng=random.Random(seed))
