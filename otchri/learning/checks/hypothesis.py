"""Hypothesis checks (ON_HYPOTHESIS), from the model alone: the state budget and growing pump chains."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from otchri.learning.checks.pipeline import Check, Stage, Stop
from otchri.learning.growth import counter_check, growth

DEFAULT_COUNTER_ROUNDS = 3  # hypotheses in a row over which a pump chain must keep growing before it is checked


class StateBudget(Check):
    """A hypothesis larger than ``max_states`` stops learning."""

    name = "state_budget"
    stages = frozenset({Stage.ON_HYPOTHESIS})

    def __init__(self, max_states: int):
        """:param max_states: Most states a hypothesis may have."""
        self.max_states = max_states

    def on_hypothesis(self, model: dict[str, Any], chains: list[dict[str, Any]] | None) -> None:
        """Stop on a hypothesis over the budget."""
        if len(model["states"]) > self.max_states:
            raise Stop("state_budget", {"max_states": self.max_states, "states": len(model["states"]),
                                        "model": model})


class Growth(Check):
    """Stop learning a counter or a stack: when repeating a segment has reached ever more states over the last
    hypotheses, confirm it on the system and stop if it counts without bound (it has no finite model)."""

    name = "growth"
    stages = frozenset({Stage.ON_HYPOTHESIS})

    def __init__(self, observe: Callable[[list[str]], tuple[list[str], list[Any]]],
                 diagnosing: Callable[[], AbstractContextManager], report: Callable[[dict[str, Any]], None], *,
                 rounds: int = DEFAULT_COUNTER_ROUNDS, max_queries: int = counter_check.DEFAULT_MAX_QUERIES):
        """Check counting segments on the system.

        :param observe: Answers a word through the experiment's cache (the words checked are evidence for learning too),
                        with the raw observation after each input.
        :param diagnosing: Context the experiment is in while a segment is checked.
        :param report: Receives each check's segment, tail, cause and query count.
        :param rounds: Hypotheses in a row over which a pump chain must grow before it is checked.
        :param max_queries: Most words one check runs on the system.
        :return: None.
        """
        self.observe, self.diagnosing, self.report = observe, diagnosing, report
        self.rounds, self.max_queries = rounds, max_queries
        self._tails: list[dict[tuple[str, ...], int]] = []
        self._cleared: dict[tuple[str, ...], int] = {}  # segments the system did not confirm, at their tail then

    def on_hypothesis(self, model: dict[str, Any], chains: list[dict[str, Any]] | None) -> None:
        """Check the segment whose pump chain grew in each of the last learning rounds. Raises
        Stop("unbounded_state")."""
        keep = self.rounds - 1  # earlier learning rounds kept next to this one
        self._tails = [*(self._tails[-keep:] if keep else []), {tuple(c["segment"]): c["tail"] for c in chains or ()}]
        for seg, tails in growth.counting(self._tails, self.rounds):
            tail = tails[-1]
            if seg in self._cleared and tail < self._cleared[seg] + growth.SUSPECT:
                continue  # checked already, and the system did not confirm it
            with self.diagnosing():
                diagnosis = counter_check.diagnose(model, self.observe, segment=list(seg), max_queries=self.max_queries)
            self.report({"segment": list(seg), "tail": tail, "cause": diagnosis["cause"],
                         "diagnostic_queries": diagnosis.get("queries", 0)})
            if diagnosis["cause"] in ("counter", "nesting"):
                raise Stop("unbounded_state", {"states": len(model["states"]), "diagnosis": diagnosis})
            self._cleared[seg] = tail
            return  # at most one check per hypothesis
