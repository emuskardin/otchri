"""One query on the target, recorded whether it completes or fails."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from otchri.core.inputs import Combo
from otchri.core.project.budget import Budget, Running
from otchri.core.store import COMPLETE, ERROR, FUZZ, PARALLEL_PENDING, TraceStore
from otchri.input_mapper.host import InputMapperHost, WorkerError


class Query:
    """One query on the target: ``reset``, ``step`` concrete inputs, then ``finish`` records it, complete or
    failed. Every query goes through here, from query_sul and from learning, so each is recorded the same way.
    ``Project.new_query`` makes one."""

    def __init__(self, store: TraceStore, budget: Budget, host: Callable[[], InputMapperHost], input_mapper_id: str,
                 purpose: str, *, experiment_id: str | None = None, worker: int | None = None, evidence: bool = True):
        """Prepare a query record.

        :param store: Trace store that gets it.
        :param budget: Project budget that has to allow it.
        :param host: Gives the running input mapper, started when it is first needed.
        :param input_mapper_id: Input mapper version that this host runs.
        :param purpose: Reason for running the query.
        :param experiment_id: Learning experiment that scheduled the query, if any.
        :param worker: Worker index when the query ran concurrently, including worker zero.
        :param evidence: False for queries outside the abstraction (fuzzing): stored, never learning evidence.
        :return: None.
        """
        self.store, self.budget, self.host = store, budget, host
        self.aid, self.purpose = input_mapper_id, purpose
        self.experiment_id, self.worker, self.evidence = experiment_id, worker, evidence
        self.actions: list[str] = []
        self.params: list[Combo] = []
        self.values: list[dict[str, Any] | None] = []
        self.raws: list[Any] = []
        self.running: Running | None = None
        self.query_id: int | None = None

    def __enter__(self) -> Query:
        """Enter the query recording context.

        :return: This query.
        """
        return self

    def __exit__(self, _type, error, _traceback) -> None:
        """Record an admitted query when an exception interrupts it.

        :param _type: Exception type, if raised.
        :param error: Exception that interrupted the query.
        :param _traceback: Traceback provided by the context manager.
        :return: None.
        """
        if error is not None and self.running is not None:
            self.finish(error)

    def reset(self, *, required_steps: int = 0) -> None:
        """Reserve a query against the project budget and reset the target.

        :param required_steps: Steps that must fit the remaining budget before reset.
        :return: None.
        """
        self.running = self.budget.start(required_steps)
        self.host().reset()

    def step(self, action: str, combo: Combo, values: dict[str, Any] | None = None) -> Any:
        """Charge and execute one concrete action.

        :param action: Input mapper action name.
        :param combo: Parameter classes to use.
        :param values: Concrete values to send instead of their class's value, by parameter (fuzzing only).
        :return: Raw observation from the input mapper.
        """
        if values and self.evidence:
            raise ValueError("values outside the classes are for fuzz queries, which are never evidence")
        self.budget.step(self.running)
        self.actions.append(action)
        self.params.append(combo)
        self.values.append(values or None)
        raw = self.host().step(action, combo, values)
        self.raws.append(raw)
        return raw

    def finish(self, error: BaseException | None = None) -> int:
        """Record the observed prefix and settle the query's budget usage.

        :param error: Optional cause of failure.
        :return: Existing or newly recorded query ID.
        """
        if self.query_id is not None:
            return self.query_id
        assert self.running is not None
        message = None
        status = PARALLEL_PENDING if self.worker is not None else COMPLETE
        if error is not None:
            status = ERROR
            where = f"after {len(self.raws)} steps" if self.raws else "reset"
            if len(self.raws) < len(self.actions):
                where = f"step {len(self.raws)} ({self.actions[-1]})"
            message = f"{where}: {error}"
            if isinstance(error, WorkerError) and error.traceback:
                message += "\n" + error.traceback
        if not self.evidence:
            status = FUZZ  # an error is kept in `error`; the query is never evidence either way
        with self.budget.settle(self.running):
            self.query_id = self.store.add_query(
                self.aid, self.actions, self.raws, status=status, error=message,
                purpose=self.purpose, params=self.params, attempted_steps=len(self.actions),
                wall_s=time.perf_counter() - self.running.started, experiment_id=self.experiment_id,
                worker=self.worker, values=self.values if any(self.values) else None)
        return self.query_id
