"""FINAL: what experiment_status shows from a model and the experiment's events, also for experiments of earlier
sessions."""

from __future__ import annotations

from typing import Any

from otchri.analysis import properties
from otchri.analysis.model import equivalent_inputs
from otchri.core.inputs import InputAbstraction


def property_verdicts(specs: list[dict[str, Any]], violations: dict[str, dict[str, Any]],
                      learned: bool, alphabet: list[str]) -> list[dict[str, Any]]:
    """Each property's verdict: violated on the system, holds on the experiment's model, open, or vacuous when its
    pattern names no input of the experiment, so it can never fire.

    :param specs: The experiment's properties.
    :param violations: Violations the system confirmed, by property name.
    :param learned: Whether the experiment has a final model.
    :param alphabet: The experiment's inputs.
    :return: One verdict per property.
    """
    out = []
    for spec in specs:
        if spec["name"] in violations:
            out.append({"name": spec["name"], "verdict": "violated", **violations[spec["name"]]})
            continue
        empty = properties.vacuity(spec["kind"], properties.unknown_inputs(spec, alphabet), alphabet)
        verdict = "vacuous" if empty.pop("vacuous", False) else "holds" if learned else "open"
        out.append({"name": spec["name"], "verdict": verdict, **empty})
    return out


def merge_candidates(model: dict[str, Any], abstraction: InputAbstraction) -> dict[str, Any] | None:
    """Inputs of one action that act identically in every state of a finished model.

    :param model: The final model.
    :param abstraction: Input abstraction the experiment learned with.
    :return: The groups and a note, or None.
    """
    mergeable = []
    for group in equivalent_inputs(model):
        by_action: dict[str, list[str]] = {}
        for sym in group:
            by_action.setdefault(abstraction.resolve(sym)[0], []).append(sym)
        mergeable += [syms for syms in by_action.values() if len(syms) > 1]
    if not mergeable:
        return None
    return {"groups": mergeable, "note": "inputs of one action that act identically in every state: "
                                         "input_partitioning(merge=...) them for a smaller model"}
