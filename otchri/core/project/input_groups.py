"""The input groups of each input mapper version."""

from __future__ import annotations

from typing import Any

from otchri.core.inputs import InputAbstraction
from otchri.core.store import TraceStore


class InputGroups:
    """Reads and saves which parameter classes stand behind an abstract input, per input mapper version."""

    def __init__(self, store: TraceStore):
        """Use the groups in a store.

        :param store: Project trace store.
        """
        self.store = store

    def abstraction(self, aid: str) -> InputAbstraction:
        """:return: An input mapper version's input abstraction, from its saved groups."""
        return self._fitted(aid, self._saved(aid))

    def save(self, aid: str, partition: dict[str, Any]) -> None:
        """Save the groups of an input mapper version.

        :param aid: Input mapper version.
        :param partition: Groups by action.
        :return: None.
        """
        self.store.set_meta(f"partition:{aid}", partition)

    def take_over(self, aid: str, base: str | None) -> InputAbstraction:
        """Give an input mapper version groups, when it has none, from those of another one.

        :param aid: Input mapper version.
        :param base: The other version, or None to start without groups.
        :return: The version's input abstraction, which says which groups had to change to fit it.
        """
        if self.store.get_meta(f"partition:{aid}") is not None:
            return self.abstraction(aid)
        abstraction = self._fitted(aid, self._saved(base) if base else {})
        self.save(aid, abstraction.partition)
        return abstraction

    def _fitted(self, aid: str, partition: dict[str, Any]) -> InputAbstraction:
        """Build an input mapper version's input abstraction under some groups.

        :param aid: Input mapper version.
        :param partition: Groups by action, fitted to the version's classes.
        :return: The input abstraction.
        """
        meta = self.store.input_mapper(aid)
        return InputAbstraction(meta["inputs"], meta["params"], partition)

    def _saved(self, aid: str) -> dict[str, Any]:
        """Read the input groups saved for an input mapper version.

        :param aid: Input mapper version.
        :return: Its groups by action; a project from before groups were kept per version has one set for all.
        """
        saved = self.store.get_meta(f"partition:{aid}")
        return saved if saved is not None else self.store.get_meta("partition", {})
