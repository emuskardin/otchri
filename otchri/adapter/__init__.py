"""Compatibility for saved input mapper sources written before the rename."""

from otchri.input_mapper import InputMapper as Adapter
from otchri.input_mapper import action as action

__all__ = ["Adapter", "action"]
