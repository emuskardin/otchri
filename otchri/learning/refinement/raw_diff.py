"""Where two raw observations differ, and which of the differences the output mapper sees."""

from __future__ import annotations

import copy
import itertools
import json
from collections.abc import Callable, Iterator
from typing import Any

from otchri.core.project.current import NoOutputMapper
from otchri.input_mapper.host import WorkerError, WorkerTimeout

VALUE_LIMIT = 120


DIFF_LIMIT = 20


class _Index(int):
    """A list position in a path to a raw field, written ``[i]``."""


_ABSENT = object()  # the value of a key that only the other observation has


def _short(v: Any) -> Any:
    """Keep small JSON values intact and shorten larger ones for display.

    :param v: JSON-compatible value, or the marker of an absent key.
    :return: Original value, its truncated serialization, or ``<absent>``.
    """
    if v is _ABSENT:
        return "<absent>"
    text = json.dumps(v)
    return v if len(text) <= VALUE_LIMIT else text[:VALUE_LIMIT] + "…"


def walk(a: Any, b: Any, keys: tuple = ()) -> Iterator[tuple[tuple, Any, Any]]:
    """Yield each changed field of two JSON values, in path order, as its key path and both values.

    A key that only one side has, a list whose length changed, or a value of another type is one change.
    """
    if a == b:  # skips equal subtrees without recursing into them
        return
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b), key=str):
            if key in a and key in b:
                yield from walk(a[key], b[key], (*keys, key))
            else:
                yield (*keys, key), a.get(key, _ABSENT), b.get(key, _ABSENT)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            yield from walk(x, y, (*keys, _Index(i)))
    else:
        yield keys, a, b


def _change(keys: tuple, a: Any, b: Any) -> dict[str, Any]:
    """Show one change as its dotted path and both values, shortened."""
    path = ""
    for k in keys:
        path += f"[{k}]" if isinstance(k, _Index) else (f".{k}" if path else str(k))
    return {"path": path or "<root>", "a": _short(a), "b": _short(b)}


def json_diff(a: Any, b: Any) -> list[dict[str, Any]]:
    """Compare two JSON values recursively and report changed paths.

    :param a: First JSON-compatible value.
    :param b: Second JSON-compatible value.
    :return: Changed paths with their before and after values.
    """
    return [_change(*c) for c in walk(a, b)]


def _replace(raw: Any, keys: tuple, value: Any) -> Any:
    """Copy a raw observation with the value at a key path replaced, or removed when it is absent."""
    if not keys:
        return value
    out = copy.copy(raw)
    if len(keys) > 1:
        out[keys[0]] = _replace(raw[keys[0]], keys[1:], value)
    elif value is _ABSENT:
        del out[keys[0]]
    else:
        out[keys[0]] = value
    return out


def symbol_diff(map_raws: Callable[[list[Any]], list[str]], raw_a: Any, raw_b: Any, *,
                limit: int | None = None) -> dict[str, Any]:
    """Show what tells two raw observations apart for the output mapper.

    Each changed field gets the other observation's value alone, in ``raw_a`` and in ``raw_b``; the fields whose value
    changes the symbol the output mapper gives either one decide it (a field can matter only in one of them, as when
    another
    field selects what the output mapper reads). When no field decides alone (the symbol depends on several
    together), or the
    output mapper fails on a changed observation, every change is shown.

    :param map_raws: The output mapper over a batch of raw observations.
    :param raw_a: First raw observation.
    :param raw_b: Second raw observation.
    :param limit: Most changes to show, or None for all.
    :return: ``raw_diff`` with the deciding changes and ``changes_output_mapper_ignores`` counting the others, or
        ``raw_diff`` with every change.
    """
    changes = list(walk(raw_a, raw_b))
    try:
        base_a, base_b, *symbols = map_raws([raw_a, raw_b, *(_replace(raw_a, keys, b) for keys, _, b in changes),
                                             *(_replace(raw_b, keys, a) for keys, a, _ in changes)])
    except (WorkerError, WorkerTimeout, NoOutputMapper):
        decides = []
    else:
        in_a, in_b = symbols[:len(changes)], symbols[len(changes):]
        decides = [c for c, sa, sb in zip(changes, in_a, in_b, strict=True) if sa != base_a or sb != base_b]
    diff: dict[str, Any] = {"raw_diff": [_change(*c) for c in itertools.islice(decides or changes, limit)]}
    if decides:
        diff["changes_output_mapper_ignores"] = len(changes) - len(decides)
    return diff


def clip(raw: Any, limit: int = 1500) -> Any:
    """Limit the size of a JSON observation in a report.

    :param raw: Raw JSON-compatible observation.
    :param limit: Maximum serialized length to keep.
    :return: Original observation or a preview marked as truncated.
    """
    text = json.dumps(raw)
    return raw if len(text) <= limit else {"__truncated__": True, "head": text[:limit]}
