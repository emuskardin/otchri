"""Questions about a learned model that need no written property.

``suspicious`` lists two patterns that often point at a bug, in every state that has them, each with two words that
show it on the system:

  error_changes_state  an input answers with an error, yet the system ends in a different state
  repeat_differs       an input that succeeds twice in a row leaves a different state than doing it once

``compare_histories`` says whether two input words lead to the same state, and if not, everything that differs after
them: one difference can be harmless and another a bug.

Neither decides what is a bug: an error may close a connection, and adding an item twice may be meant to add two.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from aalpy.automata import MealyMachine, MealyState

from otchri.analysis.model import _backtrack, _run, _state, model_from_dict
from otchri.core.bounds import BOUNDED, Bounds

# "err_txn", "KeyError", "404 not_found", "409_conflict", "fail"; not "deferred", and nothing that starts with a
# success status or word: "200 rejected" and "OK rejected" name a state the request reached
ERROR = (r"(?i)^(?!(?:[123]\d\d|ok|success)(?![a-z\d])).*?"
         r"(?:(?<![a-z])err|error|fail|denied|refused|rejected|invalid|forbidden|unauth|unsupported|timeout"
         r"|not[ _]found|^[45]\d\d(?!\d))")
ERROR_OUTPUTS_SHOWN = 12  # output symbols listed as errors, so a wrong pattern is easy to see


@dataclass(frozen=True)
class Difference:
    """A word whose last input two states answer differently."""

    word: list[str]
    outputs: tuple[str, str]  # the answers to the last input
    first: bool  # everything before the last input was answered alike
    place: tuple[MealyState, MealyState, str]  # the states before the last input, and that input


def _differences(p: MealyState, q: MealyState, inputs: list[str], *, bounds: Bounds | None = None,
                 depths: tuple[tuple[int, ...], tuple[int, ...]] = ((), ())) -> Iterator[Difference]:
    """Find the words whose last input the system answers differently from two states, in every combination of states
    that they reach by one word, shortest first.

    Inputs past a bound are left out: they never reach the system, so no query can show a difference there.

    :param p: First state.
    :param q: Second state.
    :param inputs: Input alphabet of the model.
    :param bounds: Limits on the inputs that reach the system, if known.
    :param depths: Starting depths for the two states.
    :return: The differences. The same combination of states can come twice: once with a word that has no difference
        before its last input, and once with one that has.
    """
    start = (p, q, *depths, True)
    prev = {start: None}
    queue = deque([start])
    while queue:
        reached = queue.popleft()
        a, b, depth_a, depth_b, alike = reached
        if a is b:
            continue
        for letter in inputs:
            outputs = a.output_fun[letter], b.output_fun[letter]
            if bounds:
                next_a, next_b = bounds.advance(depth_a, letter), bounds.advance(depth_b, letter)
                if next_a is None or next_b is None:
                    continue
            elif BOUNDED in outputs:
                continue
            else:
                next_a, next_b = depth_a, depth_b
            if outputs[0] != outputs[1]:
                yield Difference(_backtrack(prev, reached) + [letter], outputs, alike, (a, b, letter))
            following = a.transitions[letter], b.transitions[letter], next_a, next_b, alike and outputs[0] == outputs[1]
            if following not in prev:
                prev[following] = (reached, letter)
                queue.append(following)


def _separate(p: MealyState, q: MealyState, inputs: list[str]) -> list[str] | None:
    """:return: A shortest word that two states answer differently, or None when they behave the same."""
    return next((difference.word for difference in _differences(p, q, inputs)), None)


def _state_change(machine: MealyMachine, inputs: list[str], word: list[str], without: list[str], changed: MealyState,
                  unchanged: MealyState) -> dict[str, Any]:
    """Describe one place where an input changed the state.

    :param machine: The model.
    :param inputs: Its inputs.
    :param word: Word that ends with the input.
    :param without: The word without it.
    :param changed: State the word reaches.
    :param unchanged: State it reaches without the input.
    :return: Both words, a shortest word that tells the two states apart, and the outputs of each part.
    """
    then = _separate(changed, unchanged, inputs)
    return {"word": word, "outputs": machine.compute_output_seq(machine.initial_state, word),
            "compare_with": without, "then": then,
            "outputs_after_word": machine.compute_output_seq(changed, then),
            "outputs_after_compare_with": machine.compute_output_seq(unchanged, then)}


def suspicious(model: dict[str, Any], error: str = ERROR) -> dict[str, Any]:
    """List inputs that change the state although they report an error, or again when repeated.

    A repeat whose second output is an error is listed under ``error_changes_state`` only.

    :param model: Persisted model snapshot.
    :param error: Regular expression that recognizes error outputs.
    :return: ``entries`` per rule and input, most affected states first, each with every state it holds in
        (``places``), and the outputs taken as errors.
    """
    try:
        is_error = re.compile(error).search
    except re.error as exc:
        raise ValueError(f"error is not a valid regular expression: {exc}") from exc
    machine = model_from_dict(model)
    access = {st["id"]: list(st["access"]) for st in model["states"]}
    inputs = model["inputs"]
    entries = []
    for letter in inputs:
        errors, error_hits, repeats, repeat_hits = 0, [], 0, []
        for state in machine.states:
            word = access[state.state_id] + [letter]
            successor = state.transitions[letter]
            if is_error(state.output_fun[letter]):
                errors += 1
                if _separate(state, successor, inputs):
                    error_hits.append((word, word[:-1], successor, state))
            elif not is_error(successor.output_fun[letter]):
                repeats += 1
                again = successor.transitions[letter]
                if _separate(successor, again, inputs):
                    repeat_hits.append((word + [letter], word, again, successor))
        for rule, of, hits in (("error_changes_state", errors, error_hits), ("repeat_differs", repeats, repeat_hits)):
            if hits:
                hits.sort(key=lambda hit: len(hit[0]))
                entries.append({"rule": rule, "input": letter, "states": len(hits), "of": of,
                                "places": [_state_change(machine, inputs, *hit) for hit in hits]})
    entries.sort(key=lambda e: (e["rule"], -e["states"]))
    every = sorted({t["output"] for t in model["transitions"]})
    outputs = [o for o in every if is_error(o)]
    out = {"entries": entries, "error_outputs": outputs[:ERROR_OUTPUTS_SHOWN],
           "error_outputs_total": len(outputs)}
    if not outputs:
        out["note"] = ("no output matched the error pattern, so no error was tested: give `error` a regular "
                       f"expression that matches this model's error outputs, among {every[:ERROR_OUTPUTS_SHOWN]}")
    return out


def compare_histories(model: dict[str, Any], history_a: list[str], history_b: list[str],
                      start: str | None = None, *, bounds: Bounds | None = None) -> dict[str, Any]:
    """Decide whether two input words lead to states that behave the same.

    States that differ only in how far they are from a learning bound count as the same.

    :param model: Persisted model snapshot.
    :param history_a: First input word; empty for the starting state itself.
    :param history_b: Second input word; empty for the starting state itself.
    :param start: Starting state ID, or None for the initial state.
    :param bounds: Learning bounds used to leave skipped inputs out of the words.
    :return: The verdict, both end states, and every difference: the word after the histories, both answers to its last
        input, whether it is a ``first`` one, and the two full words, from reset, that show it on the system.
    """
    machine = model_from_dict(model)
    origin = _state(machine, start)
    access = next(list(st["access"]) for st in model["states"] if st["id"] == origin.state_id)
    end_a, prefix_a, depth_a = _follow(machine, access + list(history_a), bounds)
    end_b, prefix_b, depth_b = _follow(machine, access + list(history_b), bounds)
    found = sorted(_differences(end_a, end_b, model["inputs"], bounds=bounds, depths=(depth_a, depth_b)),
                   key=lambda difference: not difference.first)  # stable, so shorter words stay in front
    places: dict[Any, Difference] = {}
    for difference in found:
        places.setdefault(difference.place, difference)
    differences = []
    for difference in places.values():
        output_a, output_b = difference.outputs
        differences.append({"then": difference.word, "output_a": output_a, "output_b": output_b,
                            "first": difference.first,
                            "words": [prefix_a + difference.word, prefix_b + difference.word]})
    return {"same_state": not places, "state_a": end_a.state_id, "state_b": end_b.state_id,
            "differences": differences}


def _follow(machine: MealyMachine, word: list[str], bounds: Bounds | None
            ) -> tuple[MealyState, list[str], tuple[int, ...]]:
    """Follow a word from reset, without the inputs that a bound blocks.

    :param machine: The model.
    :param word: Input word.
    :param bounds: Learning bounds, if known. Without them, a blocked input shows by its output.
    :return: The state reached, the inputs that reach the system, and the depth of each bound there.
    """
    if bounds:
        tracker = bounds.tracker()
        sent = [letter for letter in word if not tracker.blocked(letter)]
        depth = tracker.depth
        _run(machine, sent, machine.initial_state)
    else:
        steps = _run(machine, word, machine.initial_state)["steps"]
        sent = [step["input"] for step in steps if step["output"] != BOUNDED]
        depth = ()
    return machine.current_state, sent, depth
