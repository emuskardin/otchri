"""Which numeric fields of the raw observations count the repetitions of a segment."""

from __future__ import annotations

from itertools import combinations
from typing import Any


def _flatten(raw: Any, prefix: str = "", out: dict[str, float] | None = None, depth: int = 6) -> dict[str, float]:
    """Numeric leaves of a JSON observation, by path (booleans excluded).

    :param raw: Raw observation.
    :param prefix: Path so far.
    :param out: Accumulator.
    :param depth: Remaining nesting depth.
    :return: Path to number.
    """
    out = {} if out is None else out
    if isinstance(raw, bool) or depth < 0:
        return out
    if isinstance(raw, (int, float)):
        out[prefix or "<root>"] = raw
    elif isinstance(raw, dict):
        for k, v in raw.items():
            _flatten(v, f"{prefix}.{k}" if prefix else str(k), out, depth - 1)
    elif isinstance(raw, list):
        for i, v in enumerate(raw[:50]):
            _flatten(v, f"{prefix}[{i}]", out, depth - 1)
    return out


def _steady(xs: list[float] | tuple[float, ...]) -> bool:
    """Whether a series only ever moves one way and is still moving in its second half (it counts, perhaps once
    every few repetitions, rather than settling).

    :param xs: Values by repetition count.
    :return: True for a monotone series with at least three values that has not levelled off.
    """
    diffs = [b - a for a, b in zip(xs, xs[1:], strict=False)]
    if len(set(xs)) < 3 or not (all(d >= 0 for d in diffs) or all(d <= 0 for d in diffs)):
        return False
    return xs[len(xs) // 2] != xs[-1]


def counting_fields(raws: list[Any], symbols: list[str], top: int = 6) -> dict[str, Any]:
    """Numeric raw fields, and differences of two, that keep changing one way with the repetition count.

    Fields with the same series are one entry. A difference of two fields is reported when it counts and the two
    fields either both count, at different rates (one falls behind the other), or neither counts alone.

    :param raws: Raw observation after u·v^k, by k.
    :param symbols: Output symbol at the same step, by k.
    :param top: Most entries to report.
    :return: Counting fields with their series, and whether the output symbols follow the count.
    """
    varying = _varying_fields(raws)
    counting: dict[tuple[float, ...], list[str]] = {}  # the fields that count, by their values
    for path, values in varying.items():
        if _steady(values):
            counting.setdefault(values, []).append(path)
    found = []
    for values, paths in counting.items():
        name = " = ".join(paths[:4])
        if len(paths) > 4:
            name += f" (+{len(paths) - 4} more)"
        found.append({"field": name, "values": list(values)})
    differences: dict[tuple[float, ...], str] = {}
    for x, y in combinations(sorted(varying), 2):
        if (varying[x] in counting) != (varying[y] in counting):
            continue  # a count minus a small varying value: the count itself, already reported
        values = tuple(a - b for a, b in zip(varying[x], varying[y], strict=True))
        if _steady(values) and values not in counting and values not in differences:
            differences[values] = f"{x} - {y}"
    found += [{"field": name, "values": list(values)} for values, name in differences.items()]
    return {"fields": found[:top], "fields_found": len(found), "symbols": _visibility(symbols)}


def _varying_fields(raws: list[Any]) -> dict[str, tuple[float, ...]]:
    """:return: The values of each numeric field that every observation has and that is not always the same."""
    flat = [_flatten(raw) for raw in raws]
    varying = {}
    for path in flat[0] if flat else ():
        if all(path in fields for fields in flat):
            values = tuple(fields[path] for fields in flat)
            if len(set(values)) > 1:
                varying[path] = values
    return varying


def _visibility(symbols: list[str]) -> str:
    """Say whether the output symbols show a count.

    :param symbols: Output symbol by repetition count. The first two can differ from the rest without a count.
    :return: ``hidden``, ``visible`` or ``partly visible``.
    """
    if len(set(symbols[2:])) <= 1:
        return "hidden"
    return "visible" if len(set(symbols)) == len(symbols) else "partly visible"
