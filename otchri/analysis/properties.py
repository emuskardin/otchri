"""Safety properties over a learned Mealy machine, checked by search on the model × a small monitor.

Patterns are regular expressions matched (search) against each transition written as ``"input / output"``, so a
property can talk about inputs, outputs, or both: ``"confirm / 200"``, ``"/ 401"``, ``"^logout "``.

Kinds:
  never         ``target`` never happens.
  requires      every ``target`` is preceded by ``requires`` since the last ``reset`` (or since the start).
  absent_after  after ``trigger``, ``target`` does not happen until ``release``.

A violated property comes with its shortest witness word, ready to confirm on the system with run_word.
"""

from __future__ import annotations

import re
from collections import deque
from typing import Any

from otchri.analysis.model import _backtrack, run

KINDS = ("never", "requires", "absent_after")


def _matcher(pattern: str | None):
    if pattern is None:
        return lambda _: False
    rx = re.compile(pattern)
    return lambda label: rx.search(label) is not None


def check(model: dict[str, Any], kind: str, target: str, *, requires: str | None = None, reset: str | None = None,
          trigger: str | None = None, release: str | None = None) -> dict[str, Any]:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if kind == "requires" and requires is None:
        raise ValueError("kind 'requires' needs `requires`")
    if kind == "absent_after" and trigger is None:
        raise ValueError("kind 'absent_after' needs `trigger`")
    is_target, is_req, is_reset = _matcher(target), _matcher(requires), _matcher(reset)
    is_trigger, is_release = _matcher(trigger), _matcher(release)
    delta = {(t["src"], t["input"]): t for t in model["transitions"]}

    # monitor flag: requires -> "precondition seen"; absent_after -> "armed"; never -> unused
    start = (model["initial"], False)
    prev: dict[tuple[str, bool], tuple[tuple[str, bool], str] | None] = {start: None}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        state, flag = node
        for a in model["inputs"]:
            t = delta[(state, a)]
            label = f"{a} / {t['output']}"
            violated = is_target(label) and (kind == "never" or (kind == "requires" and not flag)
                                             or (kind == "absent_after" and flag))
            if violated:
                word = _backtrack(prev, node) + [a]
                return {"holds": False, "kind": kind, "witness": {"word": word, **run(model, word)}}
            if kind == "requires":
                nflag = True if is_req(label) else (False if is_reset(label) else flag)
            elif kind == "absent_after":
                nflag = False if is_release(label) else (True if is_trigger(label) else flag)
            else:
                nflag = False
            nxt = (t["dst"], nflag)
            if nxt not in prev:
                prev[nxt] = (node, a)
                queue.append(nxt)
    return {"holds": True, "kind": kind, "checked_states": len(prev)}
