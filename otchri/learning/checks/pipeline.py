"""The checks a learning experiment runs while AALpy learns, and when.

  ABSTRACTION_CHECK  once, before the first query: do the stored traces fit the abstraction?
  ON_QUERY           on every answer the experiment had not seen: a new query, or a bounded answer built from stored
                     queries
  ON_HYPOTHESIS      on every hypothesis, from the model alone (a check may confirm on the system before stopping)

A check either lets learning go on or raises ``Stop`` with the evidence for a report. Checks of one stage run in the
order they were added. The checks of the finished model are in ``final_model``. The pipeline records what each check of
a learning round did, AALpy's equivalence tests included, and emits it as one ``checks`` event per learning round.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from otchri.core.obstree import Conflict
from otchri.core.project.view import View


class Stage(StrEnum):
    ABSTRACTION_CHECK = "abstraction_check"
    ON_QUERY = "on_query"
    ON_HYPOTHESIS = "on_hypothesis"


class Stop(Exception):  # noqa: N818 - control flow, not an error
    """Ends learning early with the evidence for a report."""

    def __init__(self, kind: str, detail: dict[str, Any] | None = None, conflict: Conflict | None = None):
        """Describe why learning stopped.

        :param kind: Stop reason used to select a report.
        :param detail: Evidence associated with the stop.
        :param conflict: Conflicting observation, when applicable.
        :return: None.
        """
        super().__init__(kind)
        self.kind, self.detail, self.conflict = kind, detail or {}, conflict


@dataclass(frozen=True)
class Seen:
    """New answers for the ON_QUERY checks."""

    inputs: tuple[str, ...] = ()  # inputs that reached the system
    symbols: tuple[str, ...] | list[str] = ()  # their outputs
    outputs: Iterable[str] = ()  # every output answered, the bounded ones included
    query_id: int | None = None
    conflicts: list[Conflict] = field(default_factory=list)  # what inserting the query into the tree found


class Check:
    """One check. It takes part in the stages it lists, through the method of each."""

    name = ""
    stages: frozenset[Stage] = frozenset()

    def check_abstraction(self, view: View) -> None:
        """Check the stored evidence before learning starts. Raises Stop."""

    def on_query(self, seen: Seen) -> None:
        """Check new answers. Called with the experiment's cache lock held: keep it cheap. Raises Stop."""

    def on_hypothesis(self, model: dict[str, Any], chains: list[dict[str, Any]] | None) -> None:
        """Check a new hypothesis. Raises Stop."""


class CheckPipeline:
    """An experiment's checks, run stage by stage, with a record of what each did in the current learning round."""

    def __init__(self, checks: Iterable[Check] = (), *, queries: Callable[[], int] = lambda: 0,
                 on_round: Callable[[dict[str, Any]], None] | None = None):
        """Collect checks.

        :param checks: Checks in the order they run within a stage.
        :param queries: Reads the experiment's count of system queries, to charge each check what it ran.
        :param on_round: Receives ``{check name: {outcome, queries}}`` at the end of each learning round.
        :return: None.
        """
        self.checks = list(checks)
        self.queries = queries
        self.on_round = on_round
        self.trace: dict[str, dict[str, Any]] = {}

    def add(self, *checks: Check) -> None:
        """Append checks.

        :param checks: Checks that query after the ones already added.
        :return: None.
        """
        self.checks += checks

    def at(self, stage: Stage) -> list[Check]:
        """The checks of one stage, in order.

        :param stage: Stage of the learning loop.
        :return: Its checks.
        """
        return [c for c in self.checks if stage in c.stages]

    def check_abstraction(self, view: View) -> None:
        """Run the ABSTRACTION_CHECK checks. Raises Stop."""
        for check in self.at(Stage.ABSTRACTION_CHECK):
            check.check_abstraction(view)

    def on_query(self, seen: Seen) -> None:
        """Run the ON_QUERY checks. Raises Stop."""
        for check in self.at(Stage.ON_QUERY):
            check.on_query(seen)

    def on_hypothesis(self, model: dict[str, Any], chains: list[dict[str, Any]] | None) -> None:
        """Start a learning round: run the ON_HYPOTHESIS checks. Raises Stop (and reports the learning round first)."""
        self.trace = {}
        for check in self.at(Stage.ON_HYPOTHESIS):
            self.run(check.name, check.on_hypothesis, model, chains)

    def run(self, name: str, method: Callable[..., Any], *args: Any) -> Any:
        """Run one check and record its outcome and the queries it ran.

        :param name: Name of the check.
        :param method: Its method: raises Stop, or returns a counterexample or None.
        :param args: Arguments of the method.
        :return: What the method returned.
        """
        # a check that runs twice in a learning round adds up
        before = self.queries() - self.trace.get(name, {}).get("queries", 0)
        try:
            result = method(*args)
        except Stop as stop:
            self.trace[name] = {"outcome": f"stop: {stop.kind}", "queries": self.queries() - before}
            self.end_round()
            raise
        self.trace[name] = {"outcome": "ok" if result is None else "counterexample", "queries": self.queries() - before}
        return result

    def end_round(self) -> None:
        """Hand the learning round's record to the experiment."""
        if self.on_round is not None and self.trace:
            self.on_round(self.trace)
        self.trace = {}
