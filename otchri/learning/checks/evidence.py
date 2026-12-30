"""Evidence checks (ABSTRACTION_CHECK, ON_QUERY): stored and new queries agree, stop at terminal outputs, and keep to
the output budget."""

from __future__ import annotations

from otchri.core.bounds import BOUNDED, Bounds
from otchri.core.project.view import View
from otchri.learning.checks.pipeline import Check, Seen, Stage, Stop


class Consistency(Check):
    """Identical abstract inputs must give identical outputs: a conflict stops learning for a refinement report."""

    name = "consistency"
    stages = frozenset({Stage.ABSTRACTION_CHECK, Stage.ON_QUERY})

    def check_abstraction(self, view: View) -> None:
        """Stop on a conflict in the stored evidence."""
        if view.conflicts:
            raise Stop("conflict", {"stored": len(view.conflicts)}, conflict=view.conflicts[0])

    def on_query(self, seen: Seen) -> None:
        """Stop on a conflict the new query brought."""
        if seen.conflicts:
            raise Stop("conflict", conflict=seen.conflicts[0])


class TerminalOutputs(Check):
    """An output the output mapper declares terminal must repeat for every later input."""

    name = "terminal_outputs"
    stages = frozenset({Stage.ABSTRACTION_CHECK, Stage.ON_QUERY})

    def __init__(self, terminal: frozenset[str]):
        """:param terminal: Output symbols declared absorbing."""
        self.terminal = terminal

    def check_abstraction(self, view: View) -> None:
        """Stop on a stored trace that leaves a terminal output."""
        violations = view.tree.terminal_violations(self.terminal)
        if violations:
            raise Stop("terminal_violation", violations[0])

    def on_query(self, seen: Seen) -> None:
        """Stop on a new query that leaves a terminal output."""
        if not self.terminal:
            return
        terminal = None
        for i, symbol in enumerate(seen.symbols):
            if terminal is not None and symbol != terminal:
                raise Stop("terminal_violation", {"inputs": list(seen.inputs[:i + 1]),
                                                  "outputs": list(seen.symbols[:i + 1]), "terminal": terminal,
                                                  "query_id": seen.query_id})
            if symbol in self.terminal:
                terminal = symbol


class OutputBudget(Check):
    """More distinct outputs than ``max_outputs`` usually means volatile values reach the symbols."""

    name = "output_budget"
    stages = frozenset({Stage.ABSTRACTION_CHECK, Stage.ON_QUERY})

    def __init__(self, max_outputs: int, view: View, bounds: Bounds | None = None):
        """:param max_outputs: Most distinct outputs. :param view: Evidence the experiment starts from.
        :param bounds: Learning bounds, if any (their output is named in the report)."""
        self.max_outputs, self.bounds = max_outputs, bounds
        self.outputs = set(view.tree.outputs())

    def check_abstraction(self, view: View) -> None:
        """Seed the budget from the checked view and stop if it already exceeds the limit."""
        self.outputs = set(view.symbol_counts())
        if len(self.outputs) > self.max_outputs:
            raise Stop("output_variety", {"max_outputs": self.max_outputs})

    def on_query(self, seen: Seen) -> None:
        """Stop when the new outputs pass the budget."""
        self.outputs.update(seen.outputs)
        if len(self.outputs) > self.max_outputs:
            detail = {"max_outputs": self.max_outputs}
            if self.bounds and BOUNDED in self.outputs:
                detail["bounded_output"] = BOUNDED
            raise Stop("output_variety", detail)


def evidence_checks(view: View, max_outputs: int, terminal: frozenset[str],
                    bounds: Bounds | None = None) -> list[Check]:
    """The ABSTRACTION_CHECK and ON_QUERY checks, in their order.

    :param view: Evidence the experiment starts from.
    :param max_outputs: Most distinct outputs.
    :param terminal: Output symbols declared absorbing.
    :param bounds: Learning bounds, if any.
    :return: Consistency, terminal outputs, output budget.
    """
    return [Consistency(), TerminalOutputs(terminal), OutputBudget(max_outputs, view, bounds)]


