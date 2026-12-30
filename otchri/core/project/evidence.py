"""The stored traces that count as evidence, under the current output mapper and input groups."""

from __future__ import annotations

import threading
from collections.abc import Callable, Collection
from typing import Any

from otchri.core.inputs import InputAbstraction
from otchri.core.project.current import current_output_mapper, require_input_mapper
from otchri.core.project.view import AbstractQuery, View
from otchri.core.store import COMPLETE, PARALLEL_PENDING, Trace, TraceStore


class Evidence:
    """Builds views of the stored traces. It keeps traces and output symbols, so that only new ones are read and
    mapped."""

    def __init__(self, store: TraceStore, map_raws: Callable[[list[Any]], list[str]], lock: threading.RLock):
        """Start with nothing read.

        :param store: Project trace store.
        :param map_raws: The current output mapper over a batch of raw observations.
        :param lock: The project's lock on versions, workers and views.
        """
        self.store, self.map_raws = store, map_raws
        self._lock = lock
        self._symbols: dict[tuple[str, int], tuple[str, ...]] = {}  # (output mapper id, query id) -> output symbols
        self._traces: dict[tuple[str, str], list[Trace]] = {}  # (input mapper, output mapper) -> complete traces so far

    def view(self, aid: str, mid: str, abstraction: InputAbstraction, alphabet: Collection[str] | None,
             prefix_length: Callable[[tuple[str, ...]], int] | None) -> View:
        """Abstract the complete, eligible traces.

        :param aid: Current input mapper version.
        :param mid: Current output mapper version.
        :param abstraction: Input groups of the input mapper version.
        :param alphabet: Optional allowlist of abstract inputs. The first other one ends a trace.
        :param prefix_length: Optional further limit on each trace's reusable prefix.
        :return: Abstract queries and their observation tree.
        """
        with self._lock:
            traces = self._traces.setdefault((aid, mid), [])
            traces += self.store.traces(aid, after=traces[-1].query_id if traces else 0, output_mapper=mid)
            allowed = None if alphabet is None else set(alphabet)
            restricted = allowed is not None or prefix_length is not None
            kept = []
            for trace in traces:
                word = tuple(abstraction.abstract(*step) for step in zip(trace.actions, trace.params, strict=True))
                size = _usable_steps(word, allowed, prefix_length)
                if size > 0 or not restricted:
                    kept.append((trace.prefix(size), word[:size]))
            self._map_traces(mid, [trace for trace, _ in kept])
            queries = [AbstractQuery(trace, word, self._symbols.get((mid, trace.query_id), ())[:len(word)])
                       for trace, word in kept]
        return View(mid, queries, abstraction)

    def _map_traces(self, mid: str, traces: list[Trace]) -> None:
        """Map the traces whose output symbols are not known yet, in one batch.

        :param mid: Current output mapper version.
        :param traces: Traces, each up to the last step that is needed.
        :return: None.
        """
        new = [trace for trace in traces if len(self._symbols.get((mid, trace.query_id), ())) < len(trace.raws)]
        if not new:
            return
        symbols = iter(self.map_raws([raw for trace in new for raw in trace.raws]))
        for trace in new:
            self._symbols[(mid, trace.query_id)] = tuple(next(symbols) for _ in trace.raws)

    def forget_traces(self) -> None:
        """Read the traces again at the next view, after it changed which of the earlier ones count.

        :return: None.
        """
        with self._lock:
            self._traces.clear()

    def discard(self, query_ids: list[int], status: str) -> None:
        """Change recorded statuses and remove the affected traces from cached views.

        :param query_ids: IDs of queries to discard from evidence.
        :param status: Status to assign to each query.
        :return: None.
        """
        drop = set(query_ids)
        with self._lock:
            self.store.set_status(query_ids, status)
            for aid, traces in self._traces.items():
                self._traces[aid] = [t for t in traces if t.query_id not in drop]

    def accept_parallel(self, query_ids: list[int]) -> None:
        """Admit previously pending queries to the project's evidence.

        :param query_ids: Successfully checked concurrent queries.
        :return: None.
        """
        if not query_ids:
            return
        with self._lock:
            self.store.set_status(query_ids, COMPLETE, previous=PARALLEL_PENDING)
            self._traces.clear()  # newly eligible queries can precede already cached traces

    def revoke_inherited(self, query_id: int) -> bool:
        """Withdraw one trace from the active input mapper's inherited evidence.

        :param query_id: Earlier input mapper's query contradicted by a replay on the active version.
        :return: Whether the active input mapper inherited this trace and stopped reusing it.
        """
        with self._lock:
            aid = require_input_mapper(self.store)
            parent = self.store.input_mapper(aid)["inherits"]
            if parent is None or not self.store.revoke_inheritance(
                    aid, parent, current_output_mapper(self.store), query_id=query_id):
                return False
            self._traces.clear()
            return True

    def symbols(self, output_mapper_id: str, query_id: int) -> tuple[str, ...]:
        """Read the symbols previously observed for a query under the selected output mapper.

        :param output_mapper_id: Version that produced the output symbols.
        :param query_id: Recorded query ID.
        :return: Cached symbols in order, or an empty tuple when unavailable.
        """
        with self._lock:
            return self._symbols.get((output_mapper_id, query_id), ())

    def remember_symbols(self, output_mapper_id: str, query_id: int, symbols: list[str]) -> None:
        """Cache a recorded query's mapped observations.

        :param output_mapper_id: Version that produced the output symbols.
        :param query_id: Recorded query ID.
        :param symbols: Mapped observations in order.
        :return: None.
        """
        with self._lock:
            self._symbols[(output_mapper_id, query_id)] = tuple(symbols)


def _usable_steps(word: tuple[str, ...], allowed: set[str] | None,
                  prefix_length: Callable[[tuple[str, ...]], int] | None) -> int:
    """How many steps of a stored word a view shows.

    :param word: Abstract inputs of a trace.
    :param allowed: The inputs of the view, or None for all. The first other one ends the word.
    :param prefix_length: Optional further limit.
    :return: Number of steps.
    """
    size = len(word)
    if allowed is not None:
        size = next((step for step, letter in enumerate(word) if letter not in allowed), size)
    if prefix_length is not None:
        size = prefix_length(word[:size])
    return size
