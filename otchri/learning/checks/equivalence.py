"""Equivalence checks (EQUIVALENCE, POST_EQUIVALENCE): properties, the equivalence tests and the stored traces,
and the oracle AALpy calls to run them."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from aalpy.base import Oracle

from otchri.analysis import properties
from otchri.analysis.model import model_to_dict
from otchri.learning.checks.pipeline import Check, CheckPipeline, Counterexample, Stage
from otchri.learning.heuristics.bounds import Bounds


class CheckingOracle(Oracle):
    """The pipeline's equivalence stages, as AALpy's equivalence oracle."""

    def __init__(self, pipeline: CheckPipeline, alphabet: list, inner: Oracle, *,
                 on_cex: Callable[[Counterexample], None], set_phase: Callable[[str], None],
                 set_purpose: Callable[[str], None]):
        """Wrap a pipeline.

        :param pipeline: The job's checks.
        :param alphabet: Abstract inputs.
        :param inner: The equivalence oracle among the checks (it receives AALpy's system adapter).
        :param on_cex: Records a counterexample.
        :param set_phase: Sets the job's phase.
        :param set_purpose: Sets what the job's runs are stored as: equivalence, or membership afterwards.
        :return: None.
        """
        self.pipeline, self.inner = pipeline, inner
        self.on_cex, self.set_phase, self.set_purpose = on_cex, set_phase, set_purpose
        super().__init__(alphabet, inner.sul)

    @property
    def sul(self):
        """The system adapter the equivalence oracle queries."""
        return self.inner.sul

    @sul.setter
    def sul(self, value):  # a learner that swaps in its cache wrapper: the oracle must query through it
        """Forward a system-adapter replacement to the equivalence oracle."""
        self.inner.sul = value

    def find_cex(self, hypothesis):
        """Run the equivalence stages and record any counterexample.

        :param hypothesis: AALpy hypothesis.
        :return: A counterexample word, or None.
        """
        self.set_purpose("equivalence")
        try:
            cex = self.pipeline.find_cex(hypothesis, self.set_phase)
        finally:
            self.set_purpose("membership")
        if cex is None:
            return None
        self.on_cex(cex)
        return cex.word




class Properties(Check):
    """Check the properties on each hypothesis before its equivalence tests.

    Replay each violating word up to its first disagreement with the hypothesis. A disagreement is a
    counterexample. Full agreement confirms the violation once for the job.
    """

    name = "properties"
    stages = frozenset({Stage.EQUIVALENCE})
    phase = "properties"

    def __init__(self, run_exact: Callable[..., tuple[list[str], int | None]], bounds: Bounds | None,
                 specs: Iterable[dict[str, str]], on_violation: Callable[[str, tuple, list[str], int | None], None]):
        """Check properties.

        :param run_exact: Answers a violating word from a stored run of all its inputs, or runs it
                          (``ProjectSUL.run_exact``).
        :param bounds: The job's bounds, if any.
        :param specs: Properties from properties.parse.
        :param on_violation: Receives the name, word, outputs, and run ID of each confirmed violation.
        :return: None.
        """
        self.run_exact, self.bounds = run_exact, bounds
        self._checks = {spec["name"]: {k: v for k, v in spec.items() if k != "name"} for spec in specs}
        self._confirmed: set[str] = set()
        self.on_violation = on_violation

    def find_cex(self, hypothesis) -> Counterexample | None:
        """Check each property not yet confirmed; replay a violation on the system."""
        model = model_to_dict(hypothesis)
        for name, spec in self._checks.items():
            if name in self._confirmed:
                continue
            result = properties.check(model, **spec, bounds=self.bounds)
            if result["holds"]:
                continue
            witness = result["witness"]
            word = tuple(witness["word"])
            expected = [step["output"] for step in witness["steps"]]
            outputs, run_id = self.run_exact(word, expected=expected)
            for i, (actual, predicted) in enumerate(zip(outputs, expected, strict=True)):
                if actual != predicted:
                    return Counterexample(word[:i + 1], f"property: {name}")
            self.on_violation(name, word, outputs, run_id)
            self._confirmed.add(name)
        return None


class Equivalence(Check):
    """The job's equivalence oracle: random-W walks, scenarios, or both."""

    name = "equivalence_tests"
    stages = frozenset({Stage.EQUIVALENCE})
    phase = "equivalence"

    def __init__(self, oracle: Oracle):
        """:param oracle: AALpy equivalence oracle (the job counts its tests from the start of this phase)."""
        self.oracle = oracle

    def find_cex(self, hypothesis) -> Counterexample | None:
        """Run the oracle's tests."""
        cex = self.oracle.find_cex(hypothesis)
        if cex is None:
            return None
        return Counterexample(tuple(cex), getattr(self.oracle, "source", "") or type(self.oracle).__name__)


class StoredTraces(Check):
    """A hypothesis that passed must agree with every stored trace.

    The learner asks only for the words it needs, so a stored trace can contradict a hypothesis unnoticed. The stored
    traces come last: first, they would change the order of counterexamples, and repeating a job would draw new
    random tests instead of finding the earlier ones in the store.
    """

    name = "stored_traces"
    stages = frozenset({Stage.POST_EQUIVALENCE})
    phase = "stored_traces"

    def __init__(self, refute: Callable[[Any], tuple[tuple[str, ...], int | None] | None],
                 recheck: Callable[[tuple, int | None], None] = lambda word, run_id: None):
        """:param refute: Finds a shortest stored word the hypothesis gets wrong (``ProjectSUL.refute``).
        :param recheck: Sends that word again with other parameter classes (``ProjectSUL.recheck_classes``)."""
        self.refute, self.recheck = refute, recheck

    def find_cex(self, hypothesis) -> Counterexample | None:
        """Compare the hypothesis with the stored traces."""
        stored = self.refute(hypothesis)
        if stored is None:
            return None
        word, run_id = stored
        self.recheck(tuple(word), run_id)
        return Counterexample(tuple(word), "stored trace", run_id)
