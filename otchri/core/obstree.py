"""Abstract observation tree: every abstract trace seen under one output mapper version.

It is both the query cache the learner reads first and the place where abstraction failures show up: the same
abstract input word yielding two different abstract outputs is a *conflict*, kept with the queries that produced it
so the refinement step can show the agent the concrete evidence.

Terminal outputs (declared by the output mapper, e.g. a closed connection) are absorbing: once one is observed, every
later output is the same. ``lookup`` answers any extension of a word that reached one without a query, and
``terminal_violations`` finds stored evidence against a declaration.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any


@dataclass
class _Node:
    output: str | None = None
    query_id: int | None = None  # query that observed the output, preferring independent evidence
    count: int = 0
    children: dict[str, _Node] = field(default_factory=dict)


@dataclass(frozen=True)
class Conflict:
    inputs: tuple[str, ...]
    known: str
    observed: str
    known_query: int | None
    observed_query: int | None


class ObservationTree:
    def __init__(self) -> None:
        """Create an empty prefix tree and conflict list.

        :return: None.
        """
        self.root = _Node()
        self.conflicts: list[Conflict] = []

    def insert(self, inputs: list[str] | tuple[str, ...], outputs: list[str] | tuple[str, ...],
               query_id: int | None = None, *, replace_queries: Collection[int] = ()) -> list[Conflict]:
        """Record a trace up to its first disagreement with an existing branch.

        :param inputs: Observed input word.
        :param outputs: Outputs aligned with the inputs.
        :param query_id: Optional ID of the query that produced the observation.
        :param replace_queries: IDs whose matching observations should use this query as evidence instead.
        :return: New conflicts detected during insertion.
        """
        if len(inputs) != len(outputs):
            raise ValueError("inputs and outputs must have the same length")
        node, new = self.root, []
        for i, (a, o) in enumerate(zip(inputs, outputs, strict=True)):
            child = node.children.get(a)
            if child is None:
                child = node.children[a] = _Node(output=o, query_id=query_id)
            elif child.output != o:
                new.append(Conflict(tuple(inputs[: i + 1]), child.output or "", o, child.query_id, query_id))
                self.conflicts.extend(new[-1:])
                break  # past a conflict, the suffix is not evidence about the known branch
            elif query_id is not None and child.query_id in replace_queries:
                child.query_id = query_id
            child.count += 1
            node = child
        return new

    def lookup(self, inputs: list[str] | tuple[str, ...], terminal: frozenset[str] = frozenset()) -> list[str] | None:
        """Read a cached word, inferring any missing suffix from a declared terminal output.

        :param inputs: Input word to resolve.
        :param terminal: Outputs assumed absorbing for this lookup.
        :return: Observed or inferred outputs, or ``None`` when evidence is incomplete.
        """
        return self.lookup_with_inference(inputs, terminal)[0]

    def lookup_with_inference(self, inputs: list[str] | tuple[str, ...], terminal: frozenset[str] = frozenset()
                              ) -> tuple[list[str] | None, int]:
        """Read a cached word and count the outputs inferred after a terminal observation."""
        node, outputs, dead = self.root, [], None
        for i, a in enumerate(inputs):
            child = node.children.get(a)
            if child is None:
                if dead is None:
                    return None, 0
                inferred = len(inputs) - i
                return outputs + [dead] * inferred, inferred
            node = child
            outputs.append(node.output or "")
            if dead is None and node.output in terminal:
                dead = node.output
        return outputs, 0

    def refute(self, initial_state: Any) -> tuple[tuple[str, ...], int | None] | None:
        """Find a shortest observed word that a hypothesis predicts differently.

        :param initial_state: Initial state of an AALpy Mealy machine that is complete for the tree's inputs.
        :return: The word and the query that observed it, or None when the hypothesis agrees with every observation.
        """
        queue = deque([(self.root, initial_state, ())])
        while queue:
            node, state, word = queue.popleft()
            for a, child in node.children.items():
                if child.output != state.output_fun[a]:
                    return (*word, a), child.query_id
                queue.append((child, state.transitions[a], (*word, a)))
        return None

    def terminal_violations(self, terminal: frozenset[str]) -> list[dict]:
        """Find observed transitions that contradict a terminal declaration.

        :param terminal: Outputs declared absorbing.
        :return: Violations with query IDs, shortest witness first.
        """
        found: list[dict] = []
        stack: list[tuple[_Node, tuple[str, ...], str | None, int | None]] = [(self.root, (), None, None)]
        while stack:
            node, word, dead, query = stack.pop()
            for a, child in node.children.items():
                w = (*word, a)
                if dead is not None and child.output != dead:
                    found.append({"inputs": list(w), "terminal": dead, "observed": child.output,
                                  "terminal_query": query, "observed_query": child.query_id})
                    continue
                if dead is None and child.output in terminal:
                    stack.append((child, w, child.output, child.query_id))
                else:
                    stack.append((child, w, dead, query))
        return sorted(found, key=lambda v: len(v["inputs"]))

    def outputs(self) -> dict[str, int]:
        """Count observations on the accepted branches of the tree.

        :return: Observation counts keyed by output symbol.
        """
        seen: dict[str, int] = {}
        stack = [self.root]
        while stack:
            node = stack.pop()
            for child in node.children.values():
                seen[child.output or ""] = seen.get(child.output or "", 0) + child.count
                stack.append(child)
        return seen
