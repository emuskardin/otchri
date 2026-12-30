"""Read what versions before 0.2.0 saved: finding candidates and, in a second list, the findings recorded from them.

The two lists stay in the project as they are. What the system had shown or the agent had decided is copied into the
suspected bugs; a candidate that no query had shown and nobody decided is left out, since the check that made it finds
and confirms it again.
"""

from __future__ import annotations

from contextlib import suppress
from typing import Any

from otchri.core.inputs import InputAbstraction
from otchri.core.store import TraceStore

CATEGORY_OF_KIND = {  # `note` and `dismissed` exist only for entries of earlier versions
    "finding": "bug", "question": "unclear", "note": "note", "retracted": "dismissed"}
SHOWN_OR_DECIDED = ("reproduced", "recorded", "dismissed")  # the status of a candidate worth keeping


def read_earlier(store: TraceStore) -> list[dict[str, Any]]:
    """Turn the saved candidates and findings into suspected bugs.

    :param store: Project trace store.
    :return: Suspected bugs with the IDs they had; empty when the project has neither list.
    """
    candidates = store.get_meta("candidates", [])
    bugs = {}
    for candidate in candidates:
        if candidate["status"] in SHOWN_OR_DECIDED or candidate.get("reproduced"):
            bugs[candidate["id"]] = _from_candidate(store, candidate)
    for finding in store.get_meta("findings", []):
        recorded = [bugs[bug_id] for bug_id in _recorded_from(finding, candidates) if bug_id in bugs]
        if recorded:
            _judge(recorded, finding)
        else:
            bugs[finding["id"]] = _from_finding(finding)
    return list(bugs.values())


def _recorded_from(finding: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    """:return: IDs of the candidates a finding was recorded from: it names them, or in older projects they name it."""
    if finding.get("suspected_bugs"):
        return finding["suspected_bugs"]
    return [candidate["id"] for candidate in candidates if candidate.get("finding") == finding["id"]]


def _judgment(finding: dict[str, Any]) -> dict[str, Any]:
    """:return: The category and reason that a finding stands for."""
    return {"category": CATEGORY_OF_KIND[finding["kind"]], "reason": finding.get("detail", "")}


def _judge(bugs: list[dict[str, Any]], finding: dict[str, Any]) -> None:
    """Give the suspected bugs behind a finding its judgment: the first one, and the others as the same as it.

    :param bugs: The suspected bugs, changed in place.
    :param finding: Saved finding.
    :return: None.
    """
    first, *others = bugs
    if first["category"] not in (None, "dismissed"):  # another finding that stands has judged it already
        return
    first |= _judgment(finding) | {"title": finding["title"]}
    first.pop("same_as", None)
    for bug in others:
        bug |= _judgment(finding) | {"same_as": first["id"]}


def _from_finding(finding: dict[str, Any]) -> dict[str, Any]:
    """:return: The suspected bug for a finding that no candidate is behind."""
    word = finding.get("inputs")
    return {"id": finding["id"], "title": finding["title"], "source": "by hand", **_judgment(finding),
            "queries": [{"word": word}] if word else [],
            "experiment_ids": finding.get("experiments", []), "query_ids": finding.get("queries", [])}


def _from_candidate(store: TraceStore, candidate: dict[str, Any]) -> dict[str, Any]:
    """Turn one candidate into a suspected bug.

    :param store: Project trace store.
    :param candidate: Saved candidate.
    :return: The suspected bug, judged when the candidate was dismissed.
    """
    bug = {"id": candidate["id"], "title": candidate["title"],
           "source": candidate["source"].removeprefix("check_model:"), "category": None,
           "queries": [_query(store, expected) for expected in candidate["expect"]],
           "experiment_ids": candidate["experiment_ids"], "query_ids": candidate["query_ids"]}
    if candidate["status"] == "dismissed":
        bug["category"], bug["reason"] = "dismissed", candidate.get("reason", "")
    return bug


def _query(store: TraceStore, expected: dict[str, Any]) -> dict[str, Any]:
    """:return: A candidate's expected query, with the groups its word uses instead of the whole partition."""
    query = dict(expected)
    partition = query.pop("input_partition", None)
    input_mapper = store.input_mapper(expected["input_mapper_id"])
    if input_mapper is not None and partition is not None:
        inputs = InputAbstraction(input_mapper["inputs"], input_mapper["params"], partition)
        with suppress(ValueError):  # groups that do not fit the input mapper: the query keeps its concrete steps
            query["groups"] = inputs.groups_in(expected["word"])
    return query
