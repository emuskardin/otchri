"""Send what a check found on a model to the system, and save what the system shows as a suspected bug.

A model can be wrong, so a word that breaks a property in it, or that two models answer differently, proves nothing
yet. ``confirm`` sends each word right away, with the input mapper version, output mapper and input groups its model
was learned
with:

- The system answers as predicted: the word is saved as a suspected bug.
- It does not: the word is sent again with the same concrete inputs. If the system answers as predicted at least once,
  the word is saved with how often it did. If it never does, the model is wrong there. The queries are stored, so
  learning again starts from them.

A word that is in the list already is not sent. When the system did not do it the last time it was sent, for example
after a fix, the result says so in ``not_seen_last_time``.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from otchri.analysis.confirming.sending import concrete_steps, send, spelled
from otchri.core.project.budget import BudgetExceeded
from otchri.core.project.project import Project
from otchri.core.suspected_bugs import SuspectedBugs, seen
from otchri.input_mapper.host import OutputMapperHost, WorkerError, WorkerTimeout

FAILURES = (BudgetExceeded, WorkerError, WorkerTimeout, ValueError)


@dataclass
class Prediction:
    """A query with the outputs that a model predicts, and what the system answered to it."""

    query: dict[str, Any]
    experiment_id: str  # the experiment whose model predicts it
    answers: list[dict[str, Any]] = field(default_factory=list)

    @property
    def times_seen(self) -> int:
        """How often the system answered as predicted."""
        return sum(answer["matches"] for answer in self.answers)


@dataclass
class Found:
    """What a check found in one place."""

    source: str  # the check, such as `never` or `comparison`
    title: str  # what it shows, the same wherever it shows
    predictions: list[Prediction]  # the system has to answer all of them as predicted to show it
    group: dict[str, Any]  # what a tool shows once for all places that show the same
    place: dict[str, Any]  # what it shows for this place
    unsendable: str | None = None  # why no query can show it
    compares_implementations: bool = (
        False  # it is a difference between implementations, which may use other output mappers
    )
    failure: str | None = None  # why not every query could be sent

    @property
    def queries(self) -> list[dict[str, Any]]:
        """The queries that show it."""
        return [prediction.query for prediction in self.predictions]

    @property
    def experiment_ids(self) -> list[str]:
        """The experiments whose models predict it."""
        return [prediction.experiment_id for prediction in self.predictions]


def confirm_places(project: Project, places: list[Found], limit: int) -> dict[str, Any]:
    """Confirm the places where a check found something, and list them by what they show.

    Nothing is left out without being counted: ``to_judge`` has every place without a category, listed or not.

    :param project: The project.
    :param places: Every place, the ones to look at first in front.
    :param limit: Most places to send and to list. The judged ones do not count.
    :return: ``to_judge``, the number of ``judged`` places per category, and ``found``: groups with their places, each
        with its suspected bug, a ``model_error``, or why it is ``not_confirmed``. ``not_seen_last_time`` has the IDs
        of the suspected bugs, judged or listed, that the system did not show when they were last sent.
    """
    judged: Counter[str] = Counter()
    left, not_seen = [], []
    known = {id(place): bug for place, bug in zip(places, _known(project.suspected_bugs, places), strict=True)}
    for place in places:
        bug = known[id(place)]
        if bug is not None and bug["category"]:
            judged[bug["category"]] += 1
            not_seen.append(bug)
        else:
            left.append(place)
    left.sort(key=lambda place: place.unsendable is not None)  # last, so they do not keep others from being listed
    listed = left[:limit]
    not_seen += [bug for place in listed if (bug := known[id(place)])]
    outcomes = _confirm(project, listed)
    result: dict[str, Any] = {"to_judge": len(left)}
    if judged:
        result["judged"] = dict(judged)
    if ids := [bug["id"] for bug in not_seen if bug.get("not_seen_last_time")]:
        result["not_seen_last_time"] = ids
    result["found"] = _grouped(project.suspected_bugs, listed, outcomes)
    return result


def _grouped(bugs: SuspectedBugs, places: list[Found], outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Put places that show the same under one heading.

    :param bugs: The project's suspected bugs.
    :param places: The places.
    :param outcomes: The outcome of each.
    :return: The groups in the order of their first places, with similar judged ones as a hint.
    """
    groups: dict[str, dict[str, Any]] = {}
    for place, outcome in zip(places, outcomes, strict=True):
        key = json.dumps(place.group, sort_keys=True)
        if key not in groups:
            groups[key] = dict(place.group)
            if alike := bugs.judged_alike(place.queries):
                groups[key]["judged_alike"] = alike
            groups[key]["places"] = []
        groups[key]["places"].append(place.place | outcome)
    return list(groups.values())


def _known(bugs: SuspectedBugs, places: list[Found]) -> list[dict[str, Any] | None]:
    """:return: For each place the suspected bug kept for exactly its queries, or None."""
    known = bugs.known([(place.queries, place.experiment_ids) for place in places])
    return [None if place.unsendable else bug for place, bug in zip(places, known, strict=True)]


# -- on the system ----------------------------------------------------------------------------------------------------
def _confirm(project: Project, places: list[Found], *, times: int = 6) -> list[dict[str, Any]]:
    """Send the words of places, and save those that the system answers as predicted.

    :param project: The project.
    :param places: What the checks found.
    :param times: How often a word is sent, in all, when the first answer is not the predicted one.
    :return: What a tool shows for each: the suspected bug, a ``model_error``, or why it is ``not_confirmed``.
    """
    bugs = project.suspected_bugs
    known = _known(bugs, places)
    new = [place for place, bug in zip(places, known, strict=True) if bug is None and not place.unsendable]
    _send_all(project, new, times)
    return [_outcome(bugs, place) if bug is None else _shown(bugs, bug)
            for place, bug in zip(places, known, strict=True)]


def _send_all(project: Project, places: list[Found], times: int) -> None:
    """Send every query of some places, and keep the answers in their predictions.

    The queries of one input mapper version are sent together, so that it starts only once.

    :param project: The project.
    :param places: The places, extended in place.
    :param times: How often a query is sent when its first answer is not the predicted one.
    :return: None.
    """
    by_input_mapper: dict[str, list[tuple[Found, Prediction]]] = {}
    for place in places:
        for prediction in place.predictions:
            by_input_mapper.setdefault(prediction.query["input_mapper_id"], []).append((place, prediction))
    for input_mapper_id, to_send in by_input_mapper.items():
        try:
            with project.target.access(), project.hosts.input_mapper_for(input_mapper_id):
                _send_to_input_mapper(project, to_send, times)
        except (
            FAILURES
        ) as exc:  # the input mapper or an output mapper did not start, or an experiment is using the system
            for place, _ in to_send:
                place.failure = _first_line(exc)


def _send_to_input_mapper(project: Project, to_send: list[tuple[Found, Prediction]], times: int) -> None:
    """Send queries to the input mapper version that runs now.

    :param project: The project.
    :param to_send: The predictions, each with its place.
    :param times: How often a query is sent when its first answer is not the predicted one.
    :return: None.
    """
    for output_mapper_id in dict.fromkeys(prediction.query["output_mapper_id"] for _, prediction in to_send):
        with project.hosts.output_mapper_for(output_mapper_id) as output_mapper:
            for place, prediction in to_send:
                if prediction.query["output_mapper_id"] != output_mapper_id:
                    continue
                try:
                    _send_until_seen(project, output_mapper, prediction, times)
                except (
                    FAILURES
                ) as exc:  # the budget is used up, or the input mapper or output mapper fails on this word
                    place.failure = _first_line(exc)


def _send_until_seen(project: Project, output_mapper: OutputMapperHost, prediction: Prediction, times: int) -> None:
    """Send one query, and more often when the first answer is not the predicted one.

    :param project: The project.
    :param output_mapper: Output mapper of the query.
    :param prediction: The query; each answer is added to it at once, so a failure later on does not lose it.
    :param times: How often it is sent in that case.
    :return: None. Raises WorkerError when the input mapper fails, which says nothing about the model.
    """
    query = prediction.query
    query["steps"] = concrete_steps(project, query)
    for _ in range(times):
        answer = send(project, output_mapper, query)
        if "error" in answer:
            raise WorkerError(f"query {answer['query_id']} failed: {answer['error']}")
        prediction.answers.append(answer)
        if prediction.answers[0]["matches"]:
            return


def _first_line(exc: Exception) -> str:
    """:return: The first line of an error message."""
    return str(exc).partition("\n")[0]


# -- what a tool shows ------------------------------------------------------------------------------------------------
def _outcome(bugs: SuspectedBugs, place: Found) -> dict[str, Any]:
    """Decide from the answers what a place shows, and save it when the system showed it.

    :param bugs: The project's suspected bugs.
    :param place: The place, with the answers.
    :return: What a tool shows for it.
    """
    if place.unsendable:
        return {"not_confirmed": place.unsendable}
    never_seen = [prediction for prediction in place.predictions if not prediction.times_seen]
    if never_seen and place.failure:
        return {"not_confirmed": place.failure}
    if never_seen:
        return {"model_error": _model_error(never_seen[0])}
    if place.compares_implementations and _same_raws(place):
        return {
            "not_confirmed": "the implementations returned the same raw observations: only their output mappers "
                             "differ. "
            "Learn them with one output mapper"
        }
    rarest = min(place.predictions, key=lambda prediction: prediction.times_seen / len(prediction.answers))
    query_ids = [answer["query_id"] for prediction in place.predictions for answer in prediction.answers
                 if answer["matches"]]
    bug = bugs.add(place.source, place.title, place.queries, experiment_ids=place.experiment_ids,
                   query_ids=query_ids, times_shown=rarest.times_seen, times_sent=len(rarest.answers))
    return _shown(bugs, bug)


def _same_raws(place: Found) -> bool:
    """:return: Whether the system returned the same raw observations for every prediction, where it answered as
    predicted."""
    raws = [next(answer["raw"] for answer in prediction.answers if answer["matches"])
            for prediction in place.predictions]
    return all(raw == raws[0] for raw in raws)


def _model_error(prediction: Prediction) -> dict[str, Any]:
    """:return: What the model predicts and what the system answers instead."""
    query, answers = prediction.query, prediction.answers
    return {"experiment_id": prediction.experiment_id, "word": query["word"], "predicted": query["outputs"],
            "observed": answers[0]["observed"], "sent": spelled(query), "times": len(answers),
            "query_ids": [answer["query_id"] for answer in answers]}


def _shown(bugs: SuspectedBugs, bug: dict[str, Any]) -> dict[str, Any]:
    """What a check's result says about the suspected bug behind it.

    :param bugs: The project's suspected bugs.
    :param bug: The suspected bug.
    :return: Its ID, its category once judged, how often it was seen unless it always was, and how the earlier ones
        with the same word were judged.
    """
    out: dict[str, Any] = {"suspected_bug": bug["id"]}
    if bug["category"]:
        out["category"] = bug["category"]
    if bug.get("times_shown", 0) < bug.get("times_sent", 0):
        out["seen"] = seen(bug)
    if same := bugs.same_word(bug):
        out["same_word_as"] = same
    return out
