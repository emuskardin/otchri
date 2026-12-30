"""Tests that the agent proposed for the equivalence oracle, kept independent of the input groups."""

from __future__ import annotations

import json
from typing import Any

from otchri.core.inputs import Combo, InputAbstraction, Scenario


def in_groups(stored: list[dict[str, Any]], abstraction: InputAbstraction, *, for_learning: bool = False
              ) -> list[dict[str, Any]]:
    """Spell saved scenarios in the current input groups.

    :param stored: Saved scenarios, each with the parameter classes of every step.
    :param abstraction: The current input groups.
    :param for_learning: Whether to include a test word that preserves concrete class choices.
    :return: The words with their rationales, without the scenarios that the input mapper version cannot run.
    """
    out = []
    for scenario in stored:
        test = _test(scenario["steps"], abstraction)
        if test is None:
            continue
        result: dict[str, Any] = {"inputs": list(test.inputs), "rationale": scenario.get("rationale", "")}
        if for_learning:
            result["test"] = test
        out.append(result)
    return out


def _test(steps: list[dict[str, Any]], abstraction: InputAbstraction) -> Scenario | None:
    """Turn a saved scenario into a test word.

    :param steps: Its steps.
    :param abstraction: The current input groups.
    :return: The word, with the choices of the steps that name only some classes of their group. None when an action or
        all its classes are gone.
    """
    word: list[str] = []
    choices = {}
    for step in steps:
        action, combos = step["action"], _known(step["combos"], abstraction.params.get(step["action"], {}))
        if action not in abstraction.docs or not combos:
            return None
        symbol = abstraction.abstract(action, combos[0])
        allowed = tuple((action, combo) for combo in combos if abstraction.abstract(action, combo) == symbol)
        if len(allowed) < len(abstraction.resolve(symbol)[1]):
            choices[len(word)] = allowed
        word.append(symbol)
    return Scenario(tuple(word), choices)


def _known(combos: list[Combo], params: dict[str, list[str]]) -> list[Combo]:
    """:return: The class combinations that an action still has."""
    return [combo for combo in combos if combo.keys() == params.keys()
            and all(cls in params[param] for param, cls in combo.items())]


def with_new(stored: list[dict[str, Any]], proposed: list[dict[str, Any]], abstraction: InputAbstraction
             ) -> list[dict[str, Any]]:
    """Resolve proposed scenarios to parameter classes, and add those that are new.

    :param stored: Saved scenarios.
    :param proposed: Scenarios with inputs and optional rationales.
    :param abstraction: The current input groups.
    :return: All scenarios to save. Raises ValueError on an empty scenario or an unknown input.
    """
    scenarios = list(stored)
    known = {json.dumps(scenario["steps"], sort_keys=True) for scenario in stored}
    for scenario in proposed:
        if not scenario.get("inputs"):
            raise ValueError("a scenario needs at least one input")
        steps = []
        for name in scenario["inputs"]:
            action, combos = abstraction.resolve(name)
            steps.append({"action": action, "combos": combos})
        key = json.dumps(steps, sort_keys=True)
        if key not in known:
            scenarios.append({"steps": steps, "rationale": scenario.get("rationale", "")})
            known.add(key)
    return scenarios
