"""Checks of a finished model, after AALpy has returned it: the stored traces and the properties.

A check returns the word the model gets wrong, or None. A wrong word goes back to AALpy, which learns again with it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from otchri.analysis import properties
from otchri.analysis.model import model_to_dict
from otchri.core.bounds import Bounds


@dataclass
class Counterexample:
    """A word the model gets wrong, and where it came from."""

    word: tuple
    source: str


class StoredTraces:
    """A model must agree with every stored trace.

    AALpy asks only for the words it needs, so a stored trace (another experiment's, or a word the agent ran with
    query_sul) can contradict its model unnoticed. The comparison sends no query.
    """

    def __init__(self, refute: Callable[[Any], tuple[tuple[str, ...], int | None] | None]):
        """:param refute: Finds a shortest stored word the model gets wrong (``RecordingSUL.refute``)."""
        self.refute = refute

    def find_cex(self, model) -> Counterexample | None:
        """Compare a model with the stored traces.

        :param model: AALpy model.
        :return: The word it gets wrong, or None.
        """
        wrong = self.refute(model)
        return Counterexample(wrong[0], "stored trace") if wrong else None


class Properties:
    """The specification's safety properties. Every violation in the model runs on the system: when the system answers
    differently, the model is wrong; when it answers the same, the system violates the property."""

    def __init__(self, query_exact: Callable[[tuple], tuple[list[str], int | None]], bounds: Bounds | None,
                 specs: Iterable[dict[str, str]], on_violation: Callable[[str, tuple, list[str], int | None], None]):
        """Check properties.

        :param query_exact: Answers a violating word from a stored query of all its inputs, or runs it
                          (``RecordingSUL.query_exact``).
        :param bounds: The experiment's bounds, if any.
        :param specs: Properties from properties.parse.
        :param on_violation: Receives the name, word, outputs, and query ID of each confirmed violation.
        :return: None.
        """
        self.query_exact, self.bounds, self.on_violation = query_exact, bounds, on_violation
        self.specs = {spec["name"]: {k: v for k, v in spec.items() if k != "name"} for spec in specs}

    def find_cex(self, model) -> Counterexample | None:
        """Send every violation of every property. They are reported unless one shows that the model is wrong, since
        the next model has its own; the queries are stored, so finding them again costs little.

        :param model: AALpy model.
        :return: The first word the model gets wrong, or None.
        """
        serialized = model_to_dict(model)
        confirmed = []
        try:
            for name, spec in self.specs.items():
                for violation in properties.check(serialized, **spec, bounds=self.bounds).get("violations", ()):
                    word = tuple(violation["word"])
                    outputs, query_id = self.query_exact(word)
                    for i, predicted in enumerate(violation["outputs"]):
                        if outputs[i] != predicted:
                            confirmed.clear()
                            return Counterexample(word[:i + 1], f"property: {name}")
                    confirmed.append((name, word, outputs, query_id))
        finally:  # also when the time or the budget runs out halfway
            for violation in confirmed:
                self.on_violation(*violation)
        return None
