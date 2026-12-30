"""Turn a word into the query that shows whether a model is right about it."""

from __future__ import annotations

from typing import Any

from otchri.analysis.model import model_from_dict
from otchri.core.bounds import BOUNDED, Bounds, taken
from otchri.core.inputs import InputAbstraction
from otchri.core.project.project import Project


class Predictor:
    """What an experiment's model says about words, with the abstraction the experiment used."""

    def __init__(self, project: Project, params: dict[str, Any], model: dict[str, Any] | None = None):
        """Prepare the abstraction of an experiment, and its model.

        :param project: The project.
        :param params: Parameters of the experiment: its input mapper version, output mapper, input groups and bounds.
        :param model: Its model, or None when the outputs of every word are given.
        """
        self.params = params
        self.bounds = Bounds(params["bounds"]) if params.get("bounds") else None
        self.machine = model_from_dict(model) if model else None
        self.inputs = None
        if "input_partition" in params:  # experiments of early versions did not keep their groups
            input_mapper = project.store.input_mapper(params["input_mapper_id"])
            self.inputs = InputAbstraction(input_mapper["inputs"], input_mapper["params"], params["input_partition"])

    def outputs(self, word: list[str]) -> list[str]:
        """:return: What the model answers to a word from reset."""
        return self.machine.compute_output_seq(self.machine.initial_state, word)

    def blocked(self, word: list[str], outputs: list[str]) -> list[bool]:
        """:return: True for each input of a word that a bound keeps from the system."""
        if self.bounds:
            return self.bounds.mask(word)
        return [output == BOUNDED for output in outputs]

    def query(self, word: list[str], outputs: list[str] | None = None) -> dict[str, Any]:
        """A word as a query.

        :param word: Input word from reset. Inputs that a bound blocks are left out, since the system never gets them.
        :param outputs: The outputs to expect, or None for those of the model.
        :return: The query, without concrete steps.
        """
        if outputs is None:
            outputs = self.outputs(word)
        blocked = self.blocked(word, outputs)
        sent = taken(word, blocked)
        return {"input_mapper_id": self.params["input_mapper_id"], "output_mapper_id": self.params["output_mapper_id"],
                "groups": self.inputs.groups_in(sent) if self.inputs else {},
                "word": sent, "outputs": taken(outputs, blocked)}
