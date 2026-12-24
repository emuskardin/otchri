"""Safety properties over a learned Mealy machine, checked by search on the model × a small monitor.

Patterns are regular expressions matched (search) against each transition written as ``"input / output"``, so a
property can talk about inputs, outputs, or both: ``"confirm / 200"``, ``"/ 401"``, ``"^logout "``.

Kinds:
  never         ``target`` never happens.
  requires      every ``target`` is preceded by ``requires`` since the last ``reset`` (or since the start). A step
                that is ``requires`` and ``reset`` counts as ``requires``.
  absent_after  after ``trigger``, ``target`` does not happen until ``release``. A step that is ``target`` and
                ``release`` violates it; one that is ``trigger`` and ``release`` releases.

A violated property comes with every place where the model breaks it: each state and input, with a shortest word. One
word would not do, since a property can be broken in several ways, and each may be a bug of its own.
"""

from __future__ import annotations

import re
from collections import deque
from typing import Any

from otchri.analysis.model import _backtrack, model_from_dict
from otchri.core.bounds import Bounds

KINDS = ("never", "requires", "absent_after")
PATTERNS = ("target", "requires", "reset", "trigger", "release")


def _matcher(pattern: str | None):
    """Build a transition-label predicate.

    :param pattern: Regular expression, or None to match nothing.
    :return: Predicate that tests a transition label.
    """
    if pattern is None:
        return lambda _: False
    rx = re.compile(pattern)
    return lambda label: rx.search(label) is not None


_BRACKET = re.compile(r"(?<!\\)([\[\]])")


def _escaped(pattern: str) -> str:
    """The pattern with its unescaped brackets as literal characters, the way a split input is spelled."""
    return _BRACKET.sub(r"\\\1", pattern)


def _names_an_input(pattern: str, inputs: list[str], *, whole: bool) -> bool:
    """Whether a pattern matches one of the inputs: all of it (``whole``, ending there) or anywhere in it.

    :param pattern: Regular expression.
    :param inputs: Input names.
    :param whole: Match the end of the name: the pattern is the input part of ``input / output``.
    :return: True when some input matches; a pattern that does not compile matches none.
    """
    try:
        rx = re.compile(f"(?:{pattern})$" if whole else pattern)
    except re.error:
        return False
    return any(rx.search(i) for i in inputs)


def unknown_inputs(spec: dict[str, Any], inputs: list[str]) -> dict[str, str]:
    """Patterns that cannot name an input: an input part, before ' / ', that matches none of the inputs, often
    because an input was split into ``action[group]`` after the pattern was written; or a pattern with unescaped
    brackets, which a regular expression reads as one character of a set, where escaping them names an input.

    :param spec: The property's patterns by field.
    :param inputs: The model's or experiment's inputs.
    :return: The input part (or the whole pattern) of each such pattern, by field.
    """
    out = {}
    for field in PATTERNS:
        pattern = spec.get(field) or ""
        left, sep, _ = pattern.partition(" / ")
        if sep and left.strip():
            try:
                re.compile(left)
            except re.error:  # a split inside a group or a flag: no input part to test
                continue
            if not _names_an_input(left, inputs, whole=True):
                out[field] = left
        elif (not sep and _escaped(pattern) != pattern and not _names_an_input(pattern, inputs, whole=False)
              and _names_an_input(_escaped(pattern), inputs, whole=False)):
            out[field] = pattern
    return out


def vacuity(kind: str, unknown: dict[str, str], inputs: list[str]) -> dict[str, Any]:
    """What unknown inputs mean for a rule that holds.

    :param kind: Rule type.
    :param unknown: ``unknown_inputs`` of the rule.
    :param inputs: The inputs they were tested against.
    :return: Nothing, or ``unmatched_inputs`` with a note, ``escaped`` (the spelling that names an input, for a
        pattern with unescaped brackets), and ``vacuous`` when the rule cannot fire at all.
    """
    if not unknown:
        return {}
    out: dict[str, Any] = {"unmatched_inputs": unknown}
    if "target" in unknown or (kind == "absent_after" and "trigger" in unknown):
        out["vacuous"] = True
    escaped = {f: _escaped(v) for f, v in unknown.items()
               if _escaped(v) != v and _names_an_input(_escaped(v), inputs, whole=False)}
    note = (f"{', '.join(f"{f} '{v}'" for f, v in unknown.items())} matches none of the inputs {inputs}, so it "
            "never matches a transition" + (" and the rule holds without testing anything" if out.get("vacuous")
                                            else ""))
    if escaped:
        out["escaped"] = escaped
        note += ("; in a regular expression brackets stand for one character of a set, so escape them: write "
                 + ", ".join(f"'{e}'" for e in escaped.values()))
    else:
        note += "; a split input is spelled action[group], e.g. 'edit\\[short\\] / ' or 'edit(\\[.*\\])? / '"
    out["note"] = note
    return out


def _validate(kind: str, requires: str | None, trigger: str | None) -> None:
    """Reject an unknown kind or a kind without its required pattern.

    :param kind: Rule type.
    :param requires: Pattern that satisfies a prerequisite, if any.
    :param trigger: Pattern that starts a forbidden period, if any.
    :return: None.
    """
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if kind == "requires" and requires is None:
        raise ValueError("kind 'requires' needs `requires`")
    if kind == "absent_after" and trigger is None:
        raise ValueError("kind 'absent_after' needs `trigger`")


def parse(specs: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Validate the properties of a learning experiment and give each a unique name.

    :param specs: Arguments of ``check`` without the model, each with an optional ``name``.
    :return: The specifications with a name and without empty patterns.
    """
    out: list[dict[str, str]] = []
    for spec in specs:
        if not isinstance(spec, dict) or set(spec) - {"name", "kind", *PATTERNS} or not {"kind", "target"} <= set(spec):
            raise ValueError(f"a property is {{'kind', 'target'}} with optional 'name', {PATTERNS[1:]}, got {spec!r}")
        for field in ("kind", "target"):
            if not isinstance(spec[field], str):
                raise ValueError(f"a property's {field} must be a string, got {spec[field]!r}")
        spec = {k: v for k, v in spec.items() if v is not None}
        _validate(spec["kind"], spec.get("requires"), spec.get("trigger"))
        for field in PATTERNS:
            if field not in spec:
                continue
            pattern = spec[field]
            if not isinstance(pattern, str):
                raise ValueError(f"a property's {field} must be a string, got {pattern!r}")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"{field} {pattern!r} is not a valid regular expression: {exc}") from exc
        name = spec.get("name", f"{spec['kind']} {spec['target']}")
        if not isinstance(name, str):
            raise ValueError(f"a property's name must be a string, got {name!r}")
        if any(name == other["name"] for other in out):
            raise ValueError(f"two properties are named {name!r}: give each its own name")
        out.append({**spec, "name": name})
    return out


class _Monitor:
    """Follows a rule along a word, with one flag: for ``requires``, whether the prerequisite is met; for
    ``absent_after``, whether the target is forbidden now. ``never`` does not use it."""

    def __init__(self, kind: str, target: str, *, requires: str | None, reset: str | None, trigger: str | None,
                 release: str | None):
        """Compile the patterns of a rule (see ``check``).

        :param kind: Rule type.
        :param target: Pattern for the steps subject to the rule.
        :param requires: Pattern that satisfies a prerequisite.
        :param reset: Pattern that clears it.
        :param trigger: Pattern that starts a period in which the target is forbidden.
        :param release: Pattern that ends it.
        """
        self.kind = kind
        self.is_target = _matcher(target)
        if kind == "requires":
            self.sets_flag, self.clears_flag = _matcher(requires), _matcher(reset)
        else:
            self.sets_flag, self.clears_flag = _matcher(trigger), _matcher(release)

    def violated(self, label: str, flag: bool) -> bool:
        """:return: Whether a step breaks the rule."""
        if not self.is_target(label):
            return False
        if self.kind == "requires":
            return not flag
        return self.kind == "never" or flag

    def advance(self, label: str, flag: bool) -> bool:
        """:return: The flag after a step."""
        if self.kind == "never":
            return False
        sets, clears = self.sets_flag(label), self.clears_flag(label)
        if sets and clears:  # a step that matches both: the prerequisite is met, or the period has ended
            return self.kind == "requires"
        return bool(sets) or (flag and not clears)


def check(model: dict[str, Any], kind: str, target: str, *, requires: str | None = None, reset: str | None = None,
          trigger: str | None = None, release: str | None = None, bounds: Bounds | None = None) -> dict[str, Any]:
    """Check a safety property by exploring the machine and its monitor completely.

    :param model: Persisted model snapshot.
    :param kind: Rule type, one of ``never``, ``requires``, or ``absent_after``.
    :param target: Pattern identifying transitions subject to the rule.
    :param requires: Pattern that satisfies a prerequisite.
    :param reset: Pattern that clears the prerequisite.
    :param trigger: Pattern that starts a period in which the target is forbidden.
    :param release: Pattern that ends the forbidden period.
    :param bounds: Limits on the inputs that reach the system, if any.
    :return: Whether the rule holds. If not, ``violations``: per state, monitor flag and input that break it the
        shortest word and its outputs, shortest first.
    """
    _validate(kind, requires, trigger)
    monitor = _Monitor(kind, target, requires=requires, reset=reset, trigger=trigger, release=release)
    machine = model_from_dict(model)
    # A model state can represent several depths, for example after an absorbing output.
    start = (machine.initial_state, False, bounds.initial_depth if bounds else ())
    prev = {start: None}
    queue = deque([start])
    violations: dict[tuple, dict[str, Any]] = {}
    while queue:
        node = queue.popleft()
        state, flag, depth = node
        for letter in model["inputs"]:
            next_depth = bounds.advance(depth, letter) if bounds else depth
            if next_depth is None:
                continue
            label = f"{letter} / {state.output_fun[letter]}"
            if monitor.violated(label, flag) and (state, flag, letter) not in violations:
                word = _backtrack(prev, node) + [letter]
                violations[state, flag, letter] = {
                    "word": word, "outputs": machine.compute_output_seq(machine.initial_state, word)}
            following = (state.transitions[letter], monitor.advance(label, flag), next_depth)
            if following not in prev:
                prev[following] = (node, letter)
                queue.append(following)
    if violations:
        return {"holds": False, "kind": kind, "violations": list(violations.values())}
    patterns = {"target": target, "requires": requires, "reset": reset, "trigger": trigger, "release": release}
    # prev holds (state, monitor flag, depth) nodes: one model state can appear more than once
    return {"holds": True, "kind": kind, "checked_states": len({node[0] for node in prev}),
            **vacuity(kind, unknown_inputs(patterns, model["inputs"]), model["inputs"])}
