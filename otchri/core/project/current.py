"""Which input mapper and output mapper version a project uses now."""

from __future__ import annotations

from otchri.core.store import TraceStore


class NoInputMapper(RuntimeError):
    """The project has no input mapper yet."""


class NoOutputMapper(RuntimeError):
    """The project has no output mapper yet."""


def current_input_mapper(store: TraceStore) -> str | None:
    """:return: The active input mapper version, or None before one is loaded."""
    return store.get_meta("current_input_mapper")


def current_output_mapper(store: TraceStore) -> str | None:
    """:return: The active output mapper version, or None before one is loaded."""
    return store.get_meta("current_output_mapper")


def require_input_mapper(store: TraceStore) -> str:
    """:return: The active input mapper version. Raises NoInputMapper when there is none."""
    aid = current_input_mapper(store)
    if aid is None:
        raise NoInputMapper("no input mapper loaded: write one and call set_input_mapper first")
    return aid


def require_output_mapper(store: TraceStore) -> str:
    """:return: The active output mapper version. Raises NoOutputMapper when there is none."""
    mid = current_output_mapper(store)
    if mid is None:
        raise NoOutputMapper("no output mapper set: write abstract(raw) -> str in a file and call set_output_mapper")
    return mid
