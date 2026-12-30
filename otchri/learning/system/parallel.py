"""Parallel input mapper workers, and the evidence that they are independent.

Equivalence tests can run on several copies of the input mapper at once (``start_learning(oracle={'workers': N})``),
but only if the copies cannot see each other. Two Git input mappers sharing a directory, two web clients sharing a
server-side cart, or a ``reset()`` that wipes a shared database would let one worker's queries change another's
answers. Learning would then see nondeterminism the system does not have, or learn a wrong model.

Two checks guard this:

1. Before an experiment uses N workers, ``check`` calls AALpy's ``ParallelOracleWrapper.verify_parallelization``. It
   runs random words one worker at a time, on all workers at once, and on one worker while another runs in between. The
   outputs must not change. Otherwise the experiment goes on with one worker.
2. During the experiment, every conflict's queries are replayed alone (``refinement/determinism.py``). When the replays
   all agree against a query made in parallel, the experiment marks all its parallel queries interfered and reports the
   evidence.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from typing import Any

from aalpy.base import SUL
from aalpy.oracles import ParallelOracleWrapper, RandomWMethodEqOracle

from otchri.core.bounds import Bounds, not_taken
from otchri.core.inputs import InputAbstraction
from otchri.core.project.budget import BudgetExceeded
from otchri.core.project.project import Project
from otchri.core.project.query import Query
from otchri.core.store import INTERFERED
from otchri.input_mapper.host import InputMapperHost

MAX_WORKERS = 32


class WorkerSUL(SUL):
    """One input mapper worker during the check. Every word runs, whatever is stored, with the same parameter
    classes each
    time. The queries stay out of the evidence until the check has passed."""

    def __init__(self, project: Project, host: InputMapperHost, abstraction: InputAbstraction, bounds: Bounds | None,
                 check_running: Callable[[], None], experiment_id: str | None):
        """Run words on a worker.

        :param project: Project that records the queries.
        :param host: The input mapper worker.
        :param abstraction: Input abstraction that gives each input's concrete step.
        :param bounds: Inputs not taken past a depth, if any: they are not sent.
        :param check_running: Raises when the experiment should stop.
        :param experiment_id: Experiment that scheduled the check, if any.
        :return: None.
        """
        super().__init__()
        self.project, self.host, self.abstraction, self.bounds = project, host, abstraction, bounds
        self.check_running, self.experiment_id = check_running, experiment_id
        self.current: Query | None = None

    def pre(self) -> None:
        """Start a query: reset the worker."""
        self.check_running()
        self.classes = random.Random(0)
        self.tracker = self.bounds.tracker() if self.bounds else None
        self.current = self.project.new_query("independence", self.host, experiment_id=self.experiment_id,
                                              worker=self.host.worker)
        with self.current:  # an error ends the query and records it
            self.current.reset(required_steps=1)

    def step(self, letter: str) -> str:
        """Send an input, unless a bound blocks it.

        :param letter: Abstract input symbol.
        :return: Its output symbol.
        """
        if self.tracker is not None and self.tracker.blocked(letter):
            return not_taken(None)
        with self.current:
            self.check_running()
            raw = self.current.step(*self.abstraction.parse(letter, self.classes))
            return self.project.map_raws([raw])[0]

    def post(self) -> None:
        """Record the query."""
        self.current.finish()

    def close(self) -> None:
        """Record a query that was cut short because another worker ended the check, so that it no longer counts as
        running against the project budget.

        :return: None.
        """
        if self.current is not None and self.current.running is not None and self.current.query_id is None:
            self.current.finish(RuntimeError("the isolation check ended while another worker ran"))


def check(project: Project, abstraction: InputAbstraction, hosts: list[InputMapperHost], alphabet: list[str],
          walk_len: int, check_running: Callable[[], None] = lambda: None, *, experiment_id: str | None = None,
          bounds: Bounds | None = None) -> dict[str, Any]:
    """Check that the workers behave the same and do not influence each other.

    :param project: Project that runs and records the words.
    :param abstraction: Input abstraction.
    :param hosts: Input mapper hosts checked together.
    :param alphabet: Abstract inputs available for the check.
    :param walk_len: Length of each word.
    :param check_running: Raises when the experiment should stop.
    :param experiment_id: Experiment that scheduled the check, if any.
    :param bounds: Limits on the inputs the experiment can send to the system.
    :return: ``ok``, the number of workers and the duration; after a failure also the ``error`` and what to do next.
    """
    started = time.perf_counter()
    workers = [WorkerSUL(project, host, abstraction, bounds, check_running, experiment_id) for host in hosts]
    oracle = ParallelOracleWrapper(RandomWMethodEqOracle(alphabet, workers[0]), workers)
    out: dict[str, Any] = {"ok": True, "workers": len(hosts)}
    try:
        oracle.verify_parallelization(word_length=walk_len)
    except BudgetExceeded:
        raise  # says nothing about the workers: the queries stay pending
    except RuntimeError as exc:  # the outputs differ, or a worker failed next to the others
        project.evidence.discard(project.store.pending_parallel_queries(experiment_id), INTERFERED)
        out |= {
            "ok": False,
            "error": str(exc),
            "next": "Give each worker its own resources, chosen by self.worker (0..N-1) in the input mapper: its own "
            "temporary directory, user account, server instance or port. Then set_input_mapper and "
            "start_learning with workers again. If the outputs differ one copy at a time too, the system "
            "is nondeterministic on its own (see the conflict reports when learning).",
        }
    else:
        project.evidence.accept_parallel(project.store.pending_parallel_queries(experiment_id))
    finally:
        for worker in workers:
            worker.close()
    return out | {"wall_s": round(time.perf_counter() - started, 2)}
