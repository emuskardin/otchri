"""How many queries and steps, and how much time, a project may still spend on the target."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from otchri.core.store import TraceStore

BUDGET_KEYS = ("max_queries", "max_steps", "max_wall_s")


class BudgetExceeded(RuntimeError):
    """The project budget does not allow the next query or step."""


@dataclass(eq=False)
class Running:
    """A query that runs now, so the store does not count it yet."""

    started: float = field(default_factory=time.perf_counter)
    steps: int = 0


class Budget:
    """The limits of a project, checked before every query and step."""

    def __init__(self, store: TraceStore):
        """Use the limits and the usage in a store.

        :param store: Project trace store.
        """
        self.store = store
        self._lock = threading.RLock()
        self._running: set[Running] = set()

    def start(self, steps: int) -> Running:
        """Admit a query.

        :param steps: Steps that must fit the remaining budget.
        :return: The running query. Raises BudgetExceeded when it does not fit.
        """
        with self._lock:
            self._check(steps)
            running = Running()
            self._running.add(running)
            return running

    def step(self, running: Running) -> None:
        """Admit one more step of a running query. Raises BudgetExceeded when it does not fit.

        :param running: The query.
        :return: None.
        """
        with self._lock:
            self._check(1, new_query=False)
            running.steps += 1

    @contextmanager
    def settle(self, running: Running) -> Iterator[None]:
        """Hold the budget while a query that ended is stored, so that it is never counted twice or not at all.

        :param running: The query.
        :return: A context manager; store the query inside it.
        """
        with self._lock:
            try:
                yield
            finally:
                self._running.discard(running)

    def set(self, **limits: float | None) -> dict[str, Any]:
        """Update project budget limits.

        :param limits: Named limits to set, with ``None`` to remove a limit. One left out stays as it is.
        :return: Updated budget status.
        """
        bad = set(limits) - set(BUDGET_KEYS)
        if bad:
            raise ValueError(f"unknown budget keys {sorted(bad)}; known: {BUDGET_KEYS}")
        for key, value in limits.items():
            if value is not None and value < 0:
                raise ValueError(f"{key} must be 0 or more, or null to remove it, got {value}")
        with self._lock:
            budget = self.store.get_meta("budget", {}) | limits
            self.store.set_meta("budget", {k: v for k, v in budget.items() if v is not None})
            return self.status()

    def status(self) -> dict[str, Any]:
        """Read configured limits alongside committed usage.

        :return: Usage, limits, and remaining budget by metric.
        """
        used = self.store.counts()
        limits = self.store.get_meta("budget", {})
        return {"used": used, "limits": limits,
                "remaining": {k: limits[k] - used[k.removeprefix("max_")] for k in limits}}

    def _check(self, n_steps: int, *, new_query: bool = True) -> None:
        """Check capacity using recorded and in-flight work before dispatch.

        :param n_steps: Number of additional actions to admit.
        :param new_query: Whether to check the query limit for a new query.
        :return: None.
        """
        with self._lock:
            limits = self.store.get_meta("budget", {})
            if not limits:
                return
            used = self.store.counts(rounded=False)
            queries = used["queries"] + len(self._running)
            steps = used["steps"] + sum(running.steps for running in self._running)
            now = time.perf_counter()
            wall = used["wall_s"] + sum(now - running.started for running in self._running)
            if new_query and "max_queries" in limits and queries + 1 > limits["max_queries"]:
                raise BudgetExceeded(f"query budget exhausted ({queries}/{limits['max_queries']})")
            if "max_steps" in limits and steps + n_steps > limits["max_steps"]:
                raise BudgetExceeded(f"step budget exhausted ({steps}+{n_steps} > {limits['max_steps']})")
            if "max_wall_s" in limits and wall >= limits["max_wall_s"]:
                raise BudgetExceeded(f"wall-time budget exhausted ({wall:.3f}s/{limits['max_wall_s']}s)")
