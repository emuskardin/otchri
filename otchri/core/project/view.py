"""Stored traces as the learner sees them."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from otchri.core.inputs import InputAbstraction
from otchri.core.obstree import Conflict, ObservationTree
from otchri.core.store import Trace


@dataclass(frozen=True)
class AbstractQuery:
    """One stored trace as the learner sees it: abstract inputs and output symbols, next to the concrete trace."""

    trace: Trace
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]


class View:
    """Stored traces of the current input mapper, abstracted by the current input partition and output mapper, as an
    observation tree."""

    def __init__(self, output_mapper_id: str, queries: list[AbstractQuery], abstraction: InputAbstraction):
        """Build an observation tree from already abstracted traces.

        :param output_mapper_id: Output mapper version that produced the output symbols.
        :param queries: Abstract traces and their concrete evidence.
        :param abstraction: Input partition used for the view.
        :return: None.
        """
        self.output_mapper_id = output_mapper_id
        self.queries = queries
        self.abstraction = abstraction
        self.tree = ObservationTree()
        for r in queries:
            self.tree.insert(r.inputs, r.outputs, r.trace.query_id)

    @property
    def conflicts(self) -> list[Conflict]:
        """Expose disagreements detected in the observation tree.

        :return: Conflicting prefixes with their evidence query IDs.
        """
        return self.tree.conflicts

    def per_input(self) -> dict[str, list[str]]:
        """Collect distinct outputs for each abstract input in first-observed order.

        :return: Output symbols keyed by abstract input.
        """
        out: dict[str, dict[str, None]] = {}
        for r in self.queries:
            for a, sym in zip(r.inputs, r.outputs, strict=True):
                out.setdefault(a, {})[sym] = None
        return {a: list(syms) for a, syms in out.items()}

    def symbol_counts(self) -> Counter[str]:
        """Count every mapped output, including observations after a conflict.

        :return: Occurrence counts keyed by output symbol.
        """
        return Counter(sym for r in self.queries for sym in r.outputs)

    def summary(self, top: int | None = 30, terminal: frozenset[str] = frozenset()) -> dict[str, Any]:
        """Summarize the view and any terminal violations.

        :param top: Maximum number of output symbols to display, each with the steps that gave it, or None for all.
        :param terminal: Output mapper outputs declared absorbing.
        :return: Trace counts, examples, and refinement diagnostics.
        """
        outputs = self.symbol_counts().most_common()
        out = {
            "output_mapper_id": self.output_mapper_id,
            "traces": len(self.queries),
            "distinct_outputs": len(outputs),
            "outputs": dict(outputs[:top] if top is not None else outputs),
            "symbols_per_input": {a: len(syms) for a, syms in sorted(self.per_input().items())},
            "conflicts": len(self.conflicts),
            "first_conflicts": [{"inputs": list(c.inputs), "known": c.known, "observed": c.observed,
                                 "queries": [c.known_query, c.observed_query]} for c in self.conflicts[:3]],
        }
        if top is not None and len(outputs) > top:
            out["outputs_shown"] = f"the {top} most frequent of {len(outputs)}: observations(top=null) lists all"
        if terminal:
            violations = self.tree.terminal_violations(terminal)
            out["terminal"] = {"declared": sorted(terminal), "violations": len(violations),
                               "first_violations": violations[:3]}
        return out
