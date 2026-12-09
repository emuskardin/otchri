"""Questions an agent can ask a learned (serialized) Mealy machine."""

from __future__ import annotations

import re
from collections import deque
from typing import Any


def _delta(model: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(t["src"], t["input"]): t for t in model["transitions"]}


def _backtrack(prev: dict, node) -> list[str]:
    """The input word to ``node`` from a breadth-first search's parent pointers (node -> (parent, input))."""
    word = []
    while prev[node] is not None:
        node, a = prev[node]
        word.append(a)
    return word[::-1]


def _state(model: dict[str, Any], state: str | None) -> str:
    """``state`` (default: the initial state), checked to be a state of ``model``."""
    if state is None:
        return model["initial"]
    if state not in {s["id"] for s in model["states"]}:
        raise ValueError(f"no state {state!r} in the model; states: {[s['id'] for s in model['states']]}")
    return state


def run(model: dict[str, Any], word: list[str], start: str | None = None) -> dict[str, Any]:
    """Predicted outputs and visited states for ``word``."""
    delta, state = _delta(model), _state(model, start)
    steps = []
    for a in word:
        if (state, a) not in delta:
            raise ValueError(f"input {a!r} is not in the model's alphabet {model['inputs']}")
        t = delta[(state, a)]
        steps.append({"input": a, "output": t["output"], "state": t["dst"]})
        state = t["dst"]
    return {"start": _state(model, start), "steps": steps}


def shortest_path(model: dict[str, Any], output: str, *, regex: bool = False,
                  start: str | None = None) -> dict[str, Any] | None:
    """Shortest input word from ``start`` (default: initial) whose *last* output matches ``output``.

    Matching is substring, or a regular expression with ``regex=True``.
    """
    match = re.compile(output).search if regex else (lambda o: output in o)
    delta, origin = _delta(model), _state(model, start)
    prev: dict[str, tuple[str, str] | None] = {origin: None}
    queue = deque([origin])
    while queue:
        s = queue.popleft()
        for a in model["inputs"]:
            t = delta[(s, a)]
            if match(t["output"]):
                word = _backtrack(prev, s) + [a]
                return {"word": word, **run(model, word, origin)}
            if t["dst"] not in prev:
                prev[t["dst"]] = (s, a)
                queue.append(t["dst"])
    return None


def to_text(model: dict[str, Any], labels: dict[str, str] | None = None) -> str:
    """Compact, agent-readable listing: per state, its access word, moves to other states, and self-loops."""
    labels = labels or {}
    lines = [f"{len(model['states'])} states, inputs: {', '.join(model['inputs'])}; initial {model['initial']}"]
    by_src: dict[str, list[dict[str, Any]]] = {}
    for t in model["transitions"]:
        by_src.setdefault(t["src"], []).append(t)
    for st in model["states"]:
        sid = st["id"]
        access = " ".join(st["access"]) or "ε"
        name = f"{sid} [{labels[sid]}]" if sid in labels else sid
        lines.append(f"\n{name}  (reached by: {access})")
        for t in by_src.get(sid, []):
            if t["dst"] != sid:
                lines.append(f"  {t['input']} / {t['output']} -> {t['dst']}")
        loops = [f"{t['input']}/{t['output']}" for t in by_src.get(sid, []) if t["dst"] == sid]
        if loops:
            lines.append(f"  stays: {', '.join(loops)}")
    return "\n".join(lines)


def to_dot(model: dict[str, Any], *, self_loops: bool = True) -> str:
    out = ["digraph learned {", "  rankdir=LR;", '  node [shape=circle, fontname="Helvetica"];',
           '  __start [shape=point]; __start -> ' + model["initial"] + ";"]
    edges: dict[tuple[str, str], list[str]] = {}
    for t in model["transitions"]:
        if t["src"] == t["dst"] and not self_loops:
            continue
        edges.setdefault((t["src"], t["dst"]), []).append(f"{t['input']} / {t['output']}")
    for (s, d), labels in edges.items():
        label = "\\n".join(labels).replace('"', '\\"')
        out.append(f'  {s} -> {d} [label="{label}"];')
    out.append("}")
    return "\n".join(out)


def differences(a: dict[str, Any], b: dict[str, Any], *, start_a: str | None = None, start_b: str | None = None,
                limit: int = 10) -> dict[str, Any]:
    """Input words on which two Mealy machines (or two states of one) give different outputs.

    Breadth-first search over the product of both machines, on the inputs they share. Differences are grouped by
    (last input, output in a, output in b); each group is reported with its shortest word, shortest groups first.
    """
    in_a, in_b = set(a["inputs"]), set(b["inputs"])
    inputs = [x for x in a["inputs"] if x in in_b]
    da, db = _delta(a), _delta(b)
    origin = (_state(a, start_a), _state(b, start_b))
    prev: dict[tuple[str, str], tuple[tuple[str, str], str] | None] = {origin: None}
    queue, found = deque([origin]), {}

    while queue:
        pair = queue.popleft()
        for x in inputs:
            ta, tb = da[(pair[0], x)], db[(pair[1], x)]
            if ta["output"] != tb["output"]:
                key = (x, ta["output"], tb["output"])
                if key not in found:
                    found[key] = _backtrack(prev, pair) + [x]
                continue  # behaviour already differs here; what follows is not informative
            nxt = (ta["dst"], tb["dst"])
            if nxt not in prev:
                prev[nxt] = (pair, x)
                queue.append(nxt)
    groups = sorted(found.items(), key=lambda kv: (len(kv[1]), kv[1]))
    out = [{"word": w, "input": k[0], "output_a": k[1], "output_b": k[2],
            "outputs_a": [s["output"] for s in run(a, w, origin[0])["steps"]],
            "outputs_b": [s["output"] for s in run(b, w, origin[1])["steps"]]} for k, w in groups[:limit]]
    return {"equivalent": not found, "shared_inputs": inputs,
            "only_in_a": [x for x in a["inputs"] if x not in inputs],
            "only_in_b": [x for x in b["inputs"] if x not in in_a],
            "difference_kinds": len(found), "differences": out}


def equivalent_inputs(model: dict[str, Any]) -> list[list[str]]:
    """Groups of inputs that act identically (same output, same successor) in every state: candidates to merge."""
    delta = _delta(model)
    groups: dict[tuple, list[str]] = {}
    for a in model["inputs"]:
        column = tuple((delta[(st["id"], a)]["output"], delta[(st["id"], a)]["dst"]) for st in model["states"])
        groups.setdefault(column, []).append(a)
    return [g for g in groups.values() if len(g) > 1]
