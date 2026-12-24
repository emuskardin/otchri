"""Run one check of ``check_model`` on a model, and say which queries would show each place it finds."""

from __future__ import annotations

from typing import Any

from otchri.analysis import properties, structure
from otchri.analysis.confirming.confirm import Found, Prediction
from otchri.analysis.confirming.predictor import Predictor


class ModelChecks:
    """The checks on one experiment's model. Each returns its verdict and every place it found."""

    def __init__(self, model: dict[str, Any], experiment_id: str, predictor: Predictor):
        """Prepare the checks.

        :param model: Model snapshot.
        :param experiment_id: Its experiment.
        :param predictor: What turns words into queries for it.
        """
        self.model, self.experiment_id, self.predictor = model, experiment_id, predictor

    def broken_property(self, kind: str, target: str, **patterns: str | None) -> tuple[dict[str, Any], list[Found]]:
        """Find where the model breaks a safety property.

        :param kind: Property kind.
        :param target: Pattern for the outcome under test.
        :param patterns: The kind's other patterns.
        :return: The verdict, and a place per violation.
        """
        result = properties.check(self.model, kind, target, **patterns, bounds=self.predictor.bounds)
        places = []
        for violation in result.pop("violations", ()):
            step = f"{violation['word'][-1]} / {violation['outputs'][-1]}"
            places.append(Found(kind, f"{kind} '{target}': {step}", self._predictions(violation["word"]),
                                group={"step": step}, place=violation))
        return result, places

    def suspicious(self, error: str) -> tuple[dict[str, Any], list[Found]]:
        """Find errors that change the state, and inputs that change it again when repeated.

        :param error: Pattern for error outputs.
        :return: The outputs taken as errors, and a place per state and input.
        """
        result = structure.suspicious(self.model, error)
        places = []
        for entry in result.pop("entries"):
            group = {field: entry[field] for field in ("rule", "input", "states", "of")}
            for place in entry["places"]:
                predictions = self._predictions(place["word"] + place["then"], place["compare_with"] + place["then"])
                # two places can have the same two words, and only this step tells them apart
                predictions[0].query["suspicious_step"] = len(place["word"]) - 1
                places.append(Found("suspicious", f"{entry['rule']}: {entry['input']}", predictions, group, place))
        return result, places

    def same_state(self, history_a: list[str], history_b: list[str], start: str | None
                   ) -> tuple[dict[str, Any], list[Found]]:
        """Find what differs after two histories.

        :param history_a: First input word.
        :param history_b: Second input word.
        :param start: Starting state, or None for the initial one.
        :return: The verdict with both end states, and a place per difference.
        """
        result = structure.compare_histories(self.model, history_a, history_b, start, bounds=self.predictor.bounds)
        histories = f"{' '.join(history_a) or 'reset'} and {' '.join(history_b) or 'reset'}"
        places = []
        for difference in result.pop("differences"):
            letter, output_a, output_b = difference["then"][-1], difference["output_a"], difference["output_b"]
            place = {"then": difference["then"], "words": difference["words"]}
            if not difference["first"]:
                place["after_a_difference"] = True
            places.append(Found("same_state",
                                f"{histories} reach different states: {letter} / {output_a} or {output_b}",
                                self._predictions(*difference["words"]),
                                group={"input": letter, "output_a": output_a, "output_b": output_b}, place=place))
        return result, places

    def _predictions(self, *words: list[str]) -> list[Prediction]:
        """:return: What the model says about each word."""
        return [Prediction(self.predictor.query(word), self.experiment_id) for word in words]
