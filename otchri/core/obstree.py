"""Abstract observation tree: every abstract trace seen under one mapper version.

It is both the query cache the learner reads first and the place where abstraction failures show up: the same
abstract input word yielding two different abstract outputs is a *conflict*, kept with the runs that produced it
so the refinement step can show the agent the concrete evidence.

Terminal outputs (declared by the mapper, e.g. a closed connection) are absorbing: once one is observed, every
later output is the same. ``lookup`` answers any extension of a word that reached one without a query, and
``terminal_violations`` finds stored evidence against a declaration.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class _Node:
    output: str | None = None
    run_id: int | None = None  # first run that observed this output
    count: int = 0
    children: dict[str, _Node] = field(default_factory=dict)


@dataclass(frozen=True)
class Conflict:
    inputs: tuple[str, ...]
    known: str
    observed: str
    known_run: int | None
    observed_run: int | None


class ObservationTree:
    def __init__(self) -> None:
        self.root = _Node()
        self.conflicts: list[Conflict] = []

    def insert(self, inputs: list[str] | tuple[str, ...], outputs: list[str] | tuple[str, ...],
               run_id: int | None = None) -> list[Conflict]:
        if len(inputs) != len(outputs):
            raise ValueError("inputs and outputs must have the same length")
        node, new = self.root, []
        for i, (a, o) in enumerate(zip(inputs, outputs, strict=True)):
            child = node.children.get(a)
            if child is None:
                child = node.children[a] = _Node(output=o, run_id=run_id)
            elif child.output != o:
                new.append(Conflict(tuple(inputs[: i + 1]), child.output or "", o, child.run_id, run_id))
                self.conflicts.extend(new[-1:])
                break  # past a conflict, the suffix is not evidence about the known branch
            child.count += 1
            node = child
        return new

    def lookup(self, inputs: list[str] | tuple[str, ...], terminal: frozenset[str] = frozenset()) -> list[str] | None:
        """The observed outputs of ``inputs``, or None if not observed. Past a ``terminal`` output, unobserved
        steps repeat it."""
        node, outputs, dead = self.root, [], None
        for i, a in enumerate(inputs):
            child = node.children.get(a)
            if child is None:
                return outputs + [dead] * (len(inputs) - i) if dead is not None else None
            node = child
            outputs.append(node.output or "")
            if dead is None and node.output in terminal:
                dead = node.output
        return outputs

    def terminal_violations(self, terminal: frozenset[str]) -> list[dict]:
        """Observed words where a ``terminal`` output was followed by a different output."""
        found: list[dict] = []
        stack: list[tuple[_Node, tuple[str, ...], str | None, int | None]] = [(self.root, (), None, None)]
        while stack:
            node, word, dead, run = stack.pop()
            for a, child in node.children.items():
                w = (*word, a)
                if dead is not None and child.output != dead:
                    found.append({"inputs": list(w), "terminal": dead, "observed": child.output,
                                  "terminal_run": run, "observed_run": child.run_id})
                    continue
                if dead is None and child.output in terminal:
                    stack.append((child, w, child.output, child.run_id))
                else:
                    stack.append((child, w, dead, run))
        return sorted(found, key=lambda v: len(v["inputs"]))

    def size(self) -> int:
        stack, n = [self.root], 0
        while stack:
            node = stack.pop()
            n += len(node.children)
            stack.extend(node.children.values())
        return n

    def outputs(self) -> dict[str, int]:
        """Distinct output symbols and how often each was observed."""
        seen: dict[str, int] = {}
        stack = [self.root]
        while stack:
            node = stack.pop()
            for child in node.children.values():
                seen[child.output or ""] = seen.get(child.output or "", 0) + child.count
                stack.append(child)
        return seen
