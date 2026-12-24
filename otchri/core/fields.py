"""Build records whose optional fields are left out instead of being null."""

from __future__ import annotations

from typing import Any


def given(**fields: Any) -> dict[str, Any]:
    """:return: The fields that have a value: ``given(worker=2, error=None)`` is ``{"worker": 2}``."""
    return {name: value for name, value in fields.items() if value is not None}
