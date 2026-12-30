"""Answer abstract words for the counter check: from the stored traces, otherwise on the system."""

from __future__ import annotations

from typing import Any

from otchri.core.bounds import Bounds


class _Runner:
    """Runs abstract words: from stored traces when one covers the word, otherwise on the system. Every answer is kept,
    so a word asked again does not run again."""

    def __init__(self, project: Any, bounds: Bounds | None):
        """Read the project's stored traces once.

        :param project: Project with an input mapper and an output mapper.
        :param bounds: The experiment's bounds, if any.
        :return: None.
        """
        view = project.view()
        self.project, self.bounds, self.tree = project, bounds, view.tree
        self.raws = {r.trace.query_id: r.trace.raws for r in view.queries}
        self.terminal = project.terminal_outputs() if bounds else frozenset()
        self.seen: dict[tuple[str, ...], tuple[list[str], list[Any]]] = {}

    def __call__(self, word: list[str]) -> tuple[list[str], list[Any]] | None:
        """Answer a word.

        :param word: Abstract input word.
        :return: Output symbols and raw observations, or None when the query failed.
        """
        key = tuple(word)
        if key not in self.seen:
            got = self._bounded(list(word)) if self.bounds else self._real(list(word))
            if got is None:
                return None
            self.seen[key] = got
        return self.seen[key]

    def _bounded(self, word: list[str]) -> tuple[list[str], list[Any]] | None:
        """Answer a word of the bounded system: inputs not taken are answered as in learning, the raw observation
        staying the previous one (nothing changed).

        :param word: Abstract input word.
        :return: Output symbols and raw observations, or None.
        """
        real, mask = self.bounds.split(word)
        got = self._real(list(real))
        if got is None:
            return None
        raws, it, last = [], iter(got[1]), {}
        for blocked in mask:
            if not blocked:
                last = next(it)
            raws.append(last)
        return Bounds.merge(mask, got[0], self.terminal), raws

    def _real(self, word: list[str]) -> tuple[list[str], list[Any]] | None:
        """Answer a word of the real system, from the stored trace that covers it if there is one.

        :param word: Abstract input word.
        :return: Output symbols and raw observations, or None.
        """
        node, outs = self.tree.root, []
        for a in word:
            node = node.children.get(a)
            if node is None:
                break
            outs.append(node.output)
        else:  # the query that first reached the last node covers the whole word
            raws = self.raws.get(node.query_id)
            if raws is not None and len(raws) >= len(word):
                return outs, list(raws[:len(word)])
        res = self.project.query_sul(word, purpose="diagnose")
        if res["status"] != "complete":
            return None
        raws = [st["raw"] for st in res["steps"]]
        return self.project.map_raws(raws), raws


def project_runner(project: Any, bounds: Bounds | None = None) -> _Runner:
    """Run abstract words on a project's target, answering from stored traces when one already covers the word.

    :param project: Project with an input mapper and an output mapper.
    :param bounds: The experiment's Bounds, if it had any: inputs not taken are answered as in learning (BOUNDED, or the
        terminal output after one), the raw observation staying the previous one.
    :return: Word runner for diagnose.
    """
    return _Runner(project, bounds)
