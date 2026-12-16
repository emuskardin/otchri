"""The checks a learning job runs, and when.

A job runs its checks at fixed stages of the learning loop:

  PREFLIGHT         once, on the stored evidence, before the first query
  ON_RUN            on every answer the job had not seen: a new run, or a bounded answer built from stored runs
  ON_HYPOTHESIS     on every hypothesis, from the model alone (a check may confirm on the system before stopping)
  STORED            on every hypothesis, against the stored traces, without queries: the cheapest refutation first
  EQUIVALENCE       on a hypothesis the stored traces agree with, on the system: the first counterexample ends it
  FINAL             what job_status shows from the job's model and events (also for jobs of earlier sessions)

A check either lets learning go on, returns a counterexample (equivalence stages), or raises ``Stop`` with the
evidence for a report. Checks of one stage run in the order they were added; in EQUIVALENCE the properties come
first. Every counterexample, whichever check found it, goes through ``recheck`` before the learner sees it: the job
sends it again with other parameter classes, which can turn it into a conflict. The pipeline records what each
check of a round did and emits it as one ``checks`` event per round.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from otchri.core.obstree import Conflict
from otchri.core.project import View


class Stage(StrEnum):
    PREFLIGHT = "preflight"
    ON_RUN = "on_run"
    ON_HYPOTHESIS = "on_hypothesis"
    EQUIVALENCE = "equivalence"
    STORED = "stored"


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
    """New answers for the ON_RUN checks."""

    inputs: tuple[str, ...] = ()  # inputs that reached the system
    symbols: tuple[str, ...] | list[str] = ()  # their outputs
    outputs: Iterable[str] = ()  # every output answered, the bounded ones included
    run_id: int | None = None
    conflicts: list[Conflict] = field(default_factory=list)  # what inserting the run into the tree found


@dataclass
class Counterexample:
    """A word the hypothesis gets wrong, and where it came from (for the job's event)."""

    word: tuple
    source: str
    run_id: int | None = None


class Check:
    """One check. It takes part in the stages it lists, through the method of each."""

    name = ""
    stages: frozenset[Stage] = frozenset()
    phase: str | None = None  # the job's phase while an equivalence check runs

    def preflight(self, view: View) -> None:
        """Check the stored evidence before learning starts. Raises Stop."""

    def on_run(self, seen: Seen) -> None:
        """Check new answers. Called with the job's cache lock held: keep it cheap. Raises Stop."""

    def on_hypothesis(self, model: dict[str, Any], chains: list[dict[str, Any]] | None) -> None:
        """Check a new hypothesis. Raises Stop."""

    def find_cex(self, hypothesis) -> Counterexample | None:
        """Look for a counterexample to the hypothesis."""
        return None


class CheckPipeline:
    """A job's checks, run stage by stage, with a record of what each did in the current round."""

    def __init__(self, checks: Iterable[Check] = (), *, queries: Callable[[], int] = lambda: 0,
                 on_round: Callable[[dict[str, Any]], None] | None = None,
                 recheck: Callable[[Counterexample], None] = lambda cex: None):
        """Collect checks.

        :param checks: Checks in the order they run within a stage.
        :param queries: Reads the job's count of system queries, to charge each check what it ran.
        :param on_round: Receives ``{check name: {outcome, queries}}`` at the end of each round.
        :param recheck: Receives each counterexample before it is returned; may raise Stop (a conflict). Its queries
                        are charged to the check that found the counterexample.
        :return: None.
        """
        self.checks = list(checks)
        self.queries = queries
        self.on_round = on_round
        self.recheck = recheck
        self.trace: dict[str, dict[str, Any]] = {}

    def add(self, *checks: Check) -> None:
        """Append checks.

        :param checks: Checks that run after the ones already added.
        :return: None.
        """
        self.checks += checks

    def at(self, stage: Stage) -> list[Check]:
        """The checks of one stage, in order.

        :param stage: Stage of the learning loop.
        :return: Its checks.
        """
        return [c for c in self.checks if stage in c.stages]

    def preflight(self, view: View) -> None:
        """Run the PREFLIGHT checks. Raises Stop."""
        for check in self.at(Stage.PREFLIGHT):
            check.preflight(view)

    def on_run(self, seen: Seen) -> None:
        """Run the ON_RUN checks. Raises Stop."""
        for check in self.at(Stage.ON_RUN):
            check.on_run(seen)

    def on_hypothesis(self, model: dict[str, Any], chains: list[dict[str, Any]] | None) -> None:
        """Start a round: run the ON_HYPOTHESIS checks. Raises Stop (and reports the round first)."""
        self.trace = {}
        for check in self.at(Stage.ON_HYPOTHESIS):
            self._traced(check, check.on_hypothesis, model, chains)

    def find_cex(self, hypothesis, set_phase: Callable[[str], None] = lambda _: None) -> Counterexample | None:
        """Run the STORED checks, then the EQUIVALENCE ones, up to the first counterexample.

        :param hypothesis: AALpy hypothesis.
        :param set_phase: Receives the phase of each check that has one, before it runs.
        :return: The counterexample, or None when the hypothesis passed every check.
        """
        for stage in (Stage.STORED, Stage.EQUIVALENCE):
            for check in self.at(stage):
                if check.phase:
                    set_phase(check.phase)
                cex = self._traced(check, self._rechecked, check, hypothesis)
                if cex is not None:
                    self._end_round()
                    return cex
        self._end_round()
        return None

    def stored_cex(self, hypothesis) -> Counterexample | None:
        """Run the STORED checks alone, outside a round and without ``recheck``: they read stored evidence only,
        so this sends no query. For the report after a time limit: parallel tests cut off by it were run and stored
        but not compared, and may contradict the hypothesis the STORED checks passed.

        :param hypothesis: AALpy hypothesis.
        :return: The first counterexample, or None.
        """
        for check in self.at(Stage.STORED):
            cex = check.find_cex(hypothesis)
            if cex is not None:
                return cex
        return None

    def _rechecked(self, check: Check, hypothesis) -> Counterexample | None:
        """Run one equivalence check and pass its counterexample through ``recheck``.

        :param check: The check.
        :param hypothesis: AALpy hypothesis.
        :return: The counterexample, or None.
        """
        cex = check.find_cex(hypothesis)
        if cex is not None:
            self.recheck(cex)
        return cex

    def _traced(self, check: Check, method: Callable[..., Any], *args: Any) -> Any:
        """Run one check's method and record its outcome and the queries it ran.

        :param check: The check.
        :param method: Its method for the current stage.
        :param args: Arguments of the method.
        :return: What the method returned.
        """
        before = self.queries()
        try:
            result = method(*args)
        except Stop as stop:
            self.trace[check.name] = {"outcome": f"stop: {stop.kind}", "queries": self.queries() - before}
            self._end_round()
            raise
        self.trace[check.name] = {"outcome": "counterexample" if isinstance(result, Counterexample) else "ok",
                                  "queries": self.queries() - before}
        return result

    def _end_round(self) -> None:
        """Hand the round's record to the job."""
        if self.on_round is not None and self.trace:
            self.on_round(self.trace)
        self.trace = {}
