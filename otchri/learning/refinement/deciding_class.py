"""Which parameter class makes the difference in a long conflict.

The two queries of a conflict can send different classes at many steps, and most of them do not matter. Queries that
take some of these classes from one and the rest from the other narrow it down: half of the steps are tried at a time,
until two queries differ in the class of a single step and still give different outputs.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def differing_steps(a: dict[str, Any], b: dict[str, Any]) -> list[int]:
    """:return: The steps at which two queries of one abstract word sent different classes."""
    return [i for i, (one, other) in enumerate(zip(a["steps"], b["steps"], strict=True)) if one != other]


def narrow(a: dict[str, Any], b: dict[str, Any], send: Callable[[list[Any]], dict[str, Any] | None]
           ) -> tuple[dict[str, Any], dict[str, Any], list[int]]:
    """Bring two queries with different outputs as close together as possible.

    :param a: A query: its concrete ``steps`` and its ``outputs``.
    :param b: A query of the same abstract word with other outputs.
    :param send: Sends concrete steps from reset, and returns the query, or None when no more can be sent.
    :return: A query with the outputs of ``a``, one with other outputs, and the steps at which they still differ: one,
        unless ``send`` gave up.
    """
    steps = differing_steps(a, b)
    while len(steps) > 1:
        half = steps[:len(steps) // 2]
        mixed = send([b["steps"][i] if i in half else step for i, step in enumerate(a["steps"])])
        if mixed is None:
            break
        if mixed["outputs"] == a["outputs"]:
            a = mixed
        else:
            b = mixed
        steps = differing_steps(a, b)
    return a, b, steps
