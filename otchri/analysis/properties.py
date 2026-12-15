"""Safety properties over a learned Mealy machine, checked by search on the model × a small monitor.

Patterns are regular expressions matched (search) against each transition written as ``"input / output"``, so a
property can talk about inputs, outputs, or both: ``"confirm / 200"``, ``"/ 401"``, ``"^logout "``.

Kinds:
  never         ``target`` never happens.
  requires      every ``target`` is preceded by ``requires`` since the last ``reset`` (or since the start).
  absent_after  after ``trigger``, ``target`` does not happen until ``release``.

A violated property comes with its shortest witness word, ready to confirm on the system with run_word. Properties
given to a learning job are checked on every hypothesis and confirmed on the system right away.
"""

from __future__ import annotations

import re
from collections import deque
from typing import Any

from otchri.analysis.model import _backtrack, _run, model_from_dict
from otchri.learning.heuristics.bounds import Bounds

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
    """Validate the properties of a learning job and give each a unique name.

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


def check(model: dict[str, Any], kind: str, target: str, *, requires: str | None = None, reset: str | None = None,
          trigger: str | None = None, release: str | None = None, bounds: Bounds | None = None) -> dict[str, Any]:
    """Check a safety property by exploring the machine and its monitor.

    :param model: Persisted model snapshot.
    :param kind: Rule type, one of ``never``, ``requires``, or ``absent_after``.
    :param target: Pattern identifying transitions subject to the rule.
    :param requires: Pattern that satisfies a prerequisite.
    :param reset: Pattern that clears the prerequisite.
    :param trigger: Pattern that starts a period in which the target is forbidden.
    :param release: Pattern that ends the forbidden period.
    :param bounds: Limits on the inputs that reach the system, if any.
    :return: Whether the rule holds, with a shortest witness on violation.
    """
    _validate(kind, requires, trigger)
    is_target, is_req, is_reset = _matcher(target), _matcher(requires), _matcher(reset)
    is_trigger, is_release = _matcher(trigger), _matcher(release)
    machine = model_from_dict(model)

    # monitor flag: requires -> "precondition seen"; absent_after -> "armed"; never -> unused
    # A model state can represent several depths, for example after an absorbing output.
    start = (machine.initial_state, False, bounds.initial_depth if bounds else ())
    prev = {start: None}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        state, flag, depth = node
        for a in model["inputs"]:
            next_depth = bounds.advance(depth, a) if bounds else depth
            if next_depth is None:
                continue
            label = f"{a} / {state.output_fun[a]}"
            violated = is_target(label) and (kind == "never" or (kind == "requires" and not flag)
                                             or (kind == "absent_after" and flag))
            if violated:
                word = _backtrack(prev, node) + [a]
                return {"holds": False, "kind": kind, "witness": {"word": word, **_run(machine, word, start[0])}}
            if kind == "requires":
                nflag = True if is_req(label) else (False if is_reset(label) else flag)
            elif kind == "absent_after":
                nflag = False if is_release(label) else (True if is_trigger(label) else flag)
            else:
                nflag = False
            nxt = (state.transitions[a], nflag, next_depth)
            if nxt not in prev:
                prev[nxt] = (node, a)
                queue.append(nxt)
    return {"holds": True, "kind": kind, "checked_states": len(prev)}
