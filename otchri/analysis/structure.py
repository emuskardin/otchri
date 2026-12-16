"""Questions about a learned model that need no written property.

``suspicious`` lists two patterns that often point at a bug, each with words to replay on the system:

  error_changes_state  an input answers with an error, yet the system ends in a different state
  repeat_differs       an input that succeeds twice in a row leaves a different state than doing it once

``compare_histories`` says whether two input words lead to the same state, and if not, what tells them apart.

Neither decides what is a bug: an error may close a connection, and adding an item twice may be meant to add two.
"""

from __future__ import annotations

import re
from collections import deque
from typing import Any

from aalpy.automata import MealyState

from otchri.analysis.model import _backtrack, _run, _state, model_from_dict
from otchri.learning.heuristics.bounds import BOUNDED, Bounds

# "err_txn", "KeyError", "404 not_found", "409_conflict", "fail"; not "deferred", and nothing that starts with a
# success status or word: "200 rejected" and "OK rejected" name a state the request reached
ERROR = (r"(?i)^(?!(?:[123]\d\d|ok|success)(?![a-z\d])).*?"
         r"(?:(?<![a-z])err|error|fail|denied|refused|rejected|invalid|forbidden|unauth|unsupported|timeout"
         r"|not[ _]found|^[45]\d\d(?!\d))")
ERROR_OUTPUTS_SHOWN = 12  # output symbols listed as errors, so a wrong pattern is easy to see


def _separate(p: MealyState, q: MealyState, inputs: list[str], *, bounds: Bounds | None = None,
              depths: tuple[tuple[int, ...], tuple[int, ...]] = ((), ())) -> list[str] | None:
    """Find a shortest word that the system answers differently from two states.

    Inputs past a bound are left out: they never reach the system, so no replay can show a difference there.

    :param p: First state.
    :param q: Second state.
    :param inputs: Input alphabet of the model.
    :param bounds: Limits on the inputs that reach the system, if known.
    :param depths: Starting depths for the two states.
    :return: The separating word, or None when the states behave the same.
    """
    start = (p, q, *depths)
    prev = {start: None}
    queue = deque([start])
    while queue:
        pair = queue.popleft()
        a, b, depth_a, depth_b = pair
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
                return _backtrack(prev, pair) + [letter]
            successors = a.transitions[letter], b.transitions[letter], next_a, next_b
            if successors not in prev:
                prev[successors] = (pair, letter)
                queue.append(successors)
    return None


def suspicious(model: dict[str, Any], error: str = ERROR, limit: int = 10) -> dict[str, Any]:
    """List inputs that change the state although they report an error, or again when repeated.

    A repeat whose second output is an error is listed under ``error_changes_state`` only.

    :param model: Persisted model snapshot.
    :param error: Regular expression that recognizes error outputs.
    :param limit: Maximum number of entries to return.
    :return: Entries per rule and input, most affected states first, and the outputs taken as errors.
    """
    try:
        is_error = re.compile(error).search
    except re.error as exc:
        raise ValueError(f"error is not a valid regular expression: {exc}") from exc
    machine = model_from_dict(model)
    access = {st["id"]: list(st["access"]) for st in model["states"]}
    inputs = model["inputs"]
    entries = []

    def add(rule: str, letter: str, of: int, hits: list[tuple[list[str], list[str], MealyState, MealyState]]) -> None:
        """Summarize the states in which an input matches a rule.

        :param rule: Name of the rule.
        :param letter: Input that matched.
        :param of: Number of states in which the rule could have matched.
        :param hits: Word with the change, word without it, and the states they reach.
        :return: None.
        """
        if not hits:
            return
        word, without, changed, unchanged = min(hits, key=lambda hit: len(hit[0]))
        suffix = _separate(changed, unchanged, inputs)
        entries.append({
            "rule": rule, "input": letter, "states": len(hits), "of": of,
            "example": {"word": word, "outputs": machine.compute_output_seq(machine.initial_state, word),
                        "compare_with": without, "then": suffix,
                        "outputs_after_word": machine.compute_output_seq(changed, suffix),
                        "outputs_after_compare_with": machine.compute_output_seq(unchanged, suffix)}})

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
        add("error_changes_state", letter, errors, error_hits)
        add("repeat_differs", letter, repeats, repeat_hits)
    entries.sort(key=lambda e: (e["rule"], -e["states"]))
    every = sorted({t["output"] for t in model["transitions"]})
    outputs = [o for o in every if is_error(o)]
    out = {"found": len(entries), "entries": entries[:limit], "error_outputs": outputs[:ERROR_OUTPUTS_SHOWN],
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
    :param bounds: Learning bounds used to leave skipped inputs out of the replay and its continuation.
    :return: The verdict and both end states; when they differ, a shortest word that shows it and the two full
        words, from reset, to replay on the system.
    """
    machine = model_from_dict(model)
    origin = _state(machine, start)
    access = next(list(st["access"]) for st in model["states"] if st["id"] == origin.state_id)
    ends, depths, prefixes = [], [], []
    for history in (history_a, history_b):
        word = access + list(history)
        if bounds:
            tracker = bounds.tracker()
            prefix = [letter for letter in word if not tracker.blocked(letter)]
            _run(machine, prefix, machine.initial_state)
            depths.append(tracker.depth)
        else:
            steps = _run(machine, word, machine.initial_state)["steps"]
            prefix = [step["input"] for step in steps if step["output"] != BOUNDED]
            depths.append(())
        prefixes.append(prefix)
        ends.append(machine.current_state)
    suffix = _separate(*ends, model["inputs"], bounds=bounds, depths=(depths[0], depths[1]))
    out: dict[str, Any] = {"same_state": suffix is None, "state_a": ends[0].state_id, "state_b": ends[1].state_id}
    if suffix is not None:
        out |= {"then": suffix, "outputs_a": machine.compute_output_seq(ends[0], suffix),
                "outputs_b": machine.compute_output_seq(ends[1], suffix),
                "replay": [prefix + suffix for prefix in prefixes]}
    return out
