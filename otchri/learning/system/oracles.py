"""AALpy random-W and agent-proposed scenarios with cached, batched execution.

AALpy generates random-W tests against the hypothesis. Otchri checks the resulting words against evidence
and live workers. Combined checks start with scenarios and walks from those scenarios, then use random-W.
Properties given to a job are checked before any of these (``otchri.learning.checks``).
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from threading import Lock

from aalpy.automata import MealyMachine
from aalpy.base import Oracle
from aalpy.oracles import RandomWMethodEqOracle
from aalpy.SULs import AutomatonSUL

from otchri.core.inputs import Scenario

ORACLES = ("random_w", "scenarios", "combined")
DEFAULT_WALKS_PER_STATE = 100
DEFAULT_WALK_LEN = 16  # longest random walk; each test draws a length from 1 to this
DEFAULT_WALKS_PER_SCENARIO = 10
_AALPY_RANDOM_LOCK = Lock()


@contextmanager
def _aalpy_random(rng: random.Random) -> Iterator[None]:
    """Use a job's RNG during AALpy's in-memory generation and restore the module RNG afterward.

    :param rng: Generator owned by the learning job.
    :return: Context for calls to AALpy's module-level random functions.
    """
    with _AALPY_RANDOM_LOCK:
        previous = random.getstate()
        random.setstate(rng.getstate())
        try:
            yield
        finally:
            rng.setstate(random.getstate())
            random.setstate(previous)


def _shortest_paths(hypothesis: MealyMachine) -> dict:
    """Each state's shortest input word from the initial state (AALpy's breadth-first search, in alphabet order).

    :param hypothesis: AALpy hypothesis.
    :return: Word by state.
    """
    return {state: tuple(hypothesis.get_shortest_path(hypothesis.initial_state, state)) for state in hypothesis.states}


@contextmanager
def _independent_of_learner(hypothesis: MealyMachine) -> Iterator[None]:
    """Give random-W what does not depend on how the learner reached the hypothesis, and restore the learner's after.

    The learner's access words and the order of its states depend on the counterexamples it got, and AALpy's
    characterizing suffixes depend on that order. A job repeated on stored evidence reaches the same hypothesis by
    other counterexamples, so it would test other words. Instead each state's access word is its shortest path, and
    the suffixes are computed with the states in that order (sorted; the alphabet when none is found).

    :param hypothesis: AALpy hypothesis about to be tested.
    :return: Context during which random-W generates its tests.
    """
    paths = _shortest_paths(hypothesis)
    learner = ({state: state.prefix for state in hypothesis.states}, hypothesis.states, hypothesis.characterization_set)
    try:
        for state, prefix in paths.items():
            state.prefix = prefix
        hypothesis.states = sorted(learner[1], key=lambda state: (len(paths[state]), paths[state]))
        suffixes = hypothesis.compute_characterization_set() or [(a,) for a in hypothesis.get_input_alphabet()]
        hypothesis.states = learner[1]
        hypothesis.characterization_set = sorted(suffixes)
        yield
    finally:
        for state, prefix in learner[0].items():
            state.prefix = prefix
        hypothesis.states, hypothesis.characterization_set = learner[1], learner[2]


class _FoundCounterexample(Exception):
    """Stop AALpy's generation when an executed test refutes the hypothesis."""


class _BatchedTestCases(AutomatonSUL):
    """Stream AALpy's model-generated input words to the worker pool."""

    def __init__(self, hypothesis: MealyMachine, size: int, check: Callable[[list[tuple]], None]):
        """Record tests against an independent cursor over the hypothesis.

        :param hypothesis: Machine used to generate tests.
        :param size: Number of test words to send in each batch.
        :param check: Callback that checks a batch and raises on a counterexample.
        :return: None.
        """
        super().__init__(MealyMachine(hypothesis.initial_state, hypothesis.states))
        self.size, self.check = size, check
        self._word: list[str] = []
        self._words: list[tuple] = []

    def pre(self) -> None:
        """Reset the recording cursor for the next word."""
        self._word.clear()
        super().pre()

    def step(self, letter: str) -> str:
        """Record the input while returning the model output to AALpy."""
        self._word.append(letter)
        return self.automaton.step(letter)

    def post(self) -> None:
        """Record the completed word and send the batch when it is full.

        :return: None.
        """
        self._words.append(tuple(self._word))
        if len(self._words) == self.size:
            self.flush()

    def flush(self) -> None:
        """Send the recorded words in generation order.

        :return: None.
        """
        if self._words:
            words, self._words = self._words, []
            self.check(words)


class _WalkBudget(dict[tuple, int]):
    """Track AALpy's per-prefix charges in generation order so a skipped batch tail can be refunded.

    AALpy charges an access word just before it draws that walk. The budget then seeds the generator from the job's
    seed, the access word and the walk's number, so the walk is the same word whichever hypotheses came before: a
    job repeated on stored evidence that reaches its hypotheses by other counterexamples still finds its tests in
    the store.
    """

    def __init__(self, seed: int) -> None:
        """:param seed: Seed shared by every walk of the job."""
        super().__init__()
        self.seed = seed
        self.charged: list[tuple] = []

    def __setitem__(self, prefix: tuple, count: int) -> None:
        if count > self.get(prefix, 0):
            self.charged.append(prefix)
            random.seed(f"{self.seed}:{prefix!r}:{count}")  # inside _aalpy_random: the job's generator
        super().__setitem__(prefix, count)

    def finish_batch(self, skipped: int) -> None:
        """Return the allowance for words omitted from the end of the batch."""
        for _ in range(skipped):
            prefix = self.charged.pop()
            super().__setitem__(prefix, self[prefix] - 1)
        self.charged.clear()


class RandomW(Oracle):
    """Run AALpy's random-W generator and check its words with the project SUL."""

    def __init__(self, alphabet: list, sul, walks_per_state: int, walk_len: int, rng: random.Random):
        """Create a random-W oracle with a test budget per access word.

        :param alphabet: Abstract input alphabet.
        :param sul: Project adapter checking test batches.
        :param walks_per_state: Number of walks to attempt from each access word.
        :param walk_len: Maximum length of each random walk.
        :param rng: Generator for choosing tests.
        :return: None.
        """
        super().__init__(alphabet, sul)
        self.native = RandomWMethodEqOracle(alphabet, sul, walks_per_state, walk_len)
        self._budget = self.native.freq_dict = _WalkBudget(rng.getrandbits(64))
        self.rng = rng
        self.source = "random_w"

    def planned(self, hypothesis: MealyMachine) -> int:
        """Count the walks the next check of a hypothesis runs.

        AALpy does not repeat walks that earlier rounds ran from the same access word.

        :param hypothesis: AALpy hypothesis about to be checked.
        :return: Walks left over all its states.
        """
        return sum(max(0, self.native.walks_per_state - self._budget.get(prefix, 0))
                   for prefix in _shortest_paths(hypothesis).values())

    def find_cex(self, hypothesis: MealyMachine) -> tuple | None:
        """Check the hypothesis with the remaining random-W tests.

        :param hypothesis: AALpy hypothesis to check.
        :return: Shortest disagreeing prefix of the first failing test, or None.
        """
        with ExitStack() as generation:
            def check(words: list[tuple]) -> None:
                """Check each generated word in order, outside the RNG lock.

                :param words: Test words completed by AALpy.
                :return: None.
                """
                generation.close()
                found, skipped = self.sul.check_batch(words, hypothesis)
                self._budget.finish_batch(skipped)
                if found is not None:
                    raise _FoundCounterexample(found[1])
                generation.enter_context(_aalpy_random(self.rng))

            previous_state = hypothesis.current_state
            recording = _BatchedTestCases(hypothesis, len(self.sul.hosts), check)
            self.native.sul = recording
            try:
                with _independent_of_learner(hypothesis):
                    generation.enter_context(_aalpy_random(self.rng))
                    # Both cursors use the hypothesis. Only the live or cached batch can refute it.
                    self.native.find_cex(hypothesis)
                    recording.flush()
            except _FoundCounterexample as cex:
                return cex.args[0]
            finally:
                hypothesis.current_state = previous_state
                self.native.sul = self.sul
                self._budget.charged.clear()
                self.num_queries = self.native.num_queries
        return None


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

    def planned(self, hypothesis) -> int:
        """Count the tests the next check of a hypothesis runs: every scenario.

        :param hypothesis: AALpy hypothesis about to be checked.
        :return: Number of scenarios.
        """
        return len(self.scenarios)

    def find_cex(self, hypothesis):
        """Check the scenarios and record which one exposed a discrepancy.

        :param hypothesis: AALpy hypothesis to check.
        :return: Shortest disagreeing prefix of the first failing scenario, or None.
        """
        found = self.sul.first_cex(self.scenarios, hypothesis)
        if found is None:
            return None
        self.source = f"scenario: {' '.join(found[0])}"
        return found[1]


class CombinedOracle(Oracle):
    def __init__(self, alphabet: list, sul, scenarios: Sequence[Scenario | list[str]], walks_per_state: int,
                 walk_len: int,
                 walks_per_scenario: int = DEFAULT_WALKS_PER_SCENARIO, rng: random.Random | None = None):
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
        self.rng = rng or random.Random(0)
        self.scenarios = ScenarioOracle(alphabet, sul, scenarios)
        self.random_w = RandomW(alphabet, sul, walks_per_state, walk_len, self.rng)
        super().__init__(alphabet, sul)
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
        self.scenarios.sul = self.random_w.sul = value

    def _seeded_walks(self, hypothesis, scenario: Scenario) -> Iterator[Scenario]:
        """Extend one scenario with random walks and distinguishing suffixes.

        :param hypothesis: AALpy hypothesis that provides the suffixes.
        :param scenario: Scenario providing the prefix and any concrete choices.
        :return: Scenario-anchored test words.
        """
        if self.walks_per_scenario == 0:
            return
        if not hypothesis.characterization_set:
            hypothesis.characterization_set = hypothesis.compute_characterization_set() or [
                (a,) for a in hypothesis.get_input_alphabet()]
        for _ in range(self.walks_per_scenario):
            walk = tuple(self.rng.choice(self.alphabet) for _ in range(self.rng.randint(1, self.walk_len)))
            suffix = self.rng.choice(hypothesis.characterization_set)
            yield Scenario(scenario.inputs + walk + tuple(suffix), scenario.choices)

    def planned(self, hypothesis) -> int:
        """Count the tests the next check of a hypothesis runs: scenarios, their walks, and random-W walks left.

        :param hypothesis: AALpy hypothesis about to be checked.
        :return: Number of tests.
        """
        scenarios = len(self.scenarios.scenarios)
        return scenarios * (1 + self.walks_per_scenario) + self.random_w.planned(hypothesis)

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
            found = self.sul.first_cex(self._seeded_walks(hypothesis, scenario), hypothesis)
            if found is not None:
                self.source = f"scenario-seeded walk from: {' '.join(scenario.inputs)}"
                return found[1]
        cex = self.random_w.find_cex(hypothesis)
        if cex is not None:
            self.source = "random_w"
        return cex


def build(kind: str, alphabet: list, sul, *, scenarios: Sequence[Scenario | list[str]], walks_per_state: int,
          walk_len: int, seed: int, walks_per_scenario: int = DEFAULT_WALKS_PER_SCENARIO) -> Oracle:
    """Construct the equivalence oracle configured for a job.

    :param kind: Equivalence strategy name.
    :param alphabet: Abstract input alphabet.
    :param sul: System adapter answering test queries.
    :param scenarios: Scenario words when required by the strategy.
    :param walks_per_state: Random-W test budget per state access word.
    :param walk_len: Maximum length of each random walk.
    :param seed: Seed for random test generation.
    :param walks_per_scenario: Additional walks from each scenario in combined mode.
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
    return CombinedOracle(alphabet, sul, scenarios, walks_per_state, walk_len,
                          walks_per_scenario=walks_per_scenario, rng=random.Random(seed))
