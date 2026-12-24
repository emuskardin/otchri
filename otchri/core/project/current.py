"""Which adapter and mapper version a project uses now."""

from __future__ import annotations

from otchri.core.store import TraceStore


class NoAdapter(RuntimeError):
    """The project has no adapter yet."""


class NoMapper(RuntimeError):
    """The project has no mapper yet."""


def current_adapter(store: TraceStore) -> str | None:
    """:return: The active adapter version, or None before one is loaded."""
    return store.get_meta("current_adapter")


def current_mapper(store: TraceStore) -> str | None:
    """:return: The active mapper version, or None before one is loaded."""
    return store.get_meta("current_mapper")


def require_adapter(store: TraceStore) -> str:
    """:return: The active adapter version. Raises NoAdapter when there is none."""
    aid = current_adapter(store)
    if aid is None:
        raise NoAdapter("no adapter loaded: write one and call set_input_adapter first")
    return aid


def require_mapper(store: TraceStore) -> str:
    """:return: The active mapper version. Raises NoMapper when there is none."""
    mid = current_mapper(store)
    if mid is None:
        raise NoMapper("no mapper set: write abstract(raw) -> str in a file and call set_output_mapper")
    return mid
