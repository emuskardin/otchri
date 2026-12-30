"""Send the queries of suspected bugs to the system, with the input mapper and output mapper version they belong to."""

from __future__ import annotations

from typing import Any

from otchri.core.inputs import InputAbstraction, concrete_name
from otchri.core.project.project import Project
from otchri.core.suspected_bugs import seen
from otchri.input_mapper.host import OutputMapperHost


def concrete_steps(project: Project, query: dict[str, Any]) -> list[list[Any]]:
    """The action and parameter classes of each step: those of an earlier time, or drawn now.

    :param project: The project.
    :param query: Query of a suspected bug.
    :return: Action and class by parameter, per step.
    """
    if "steps" in query:
        return query["steps"]
    input_mapper = project.store.input_mapper(query["input_mapper_id"])
    ungrouped = InputAbstraction(input_mapper["inputs"], input_mapper["params"])
    groups = query.get("groups", {})
    steps = []
    for name in query["word"]:
        if name in groups:
            action, choices = name.partition("[")[0], groups[name]
        else:
            action, choices = ungrouped.resolve(name)
        steps.append([action, dict(project.rng.choice(choices))])
    return steps


def spelled(query: dict[str, Any]) -> list[str]:
    """:return: A query's concrete steps as ``query_sul`` takes them."""
    return [concrete_name(action, classes) for action, classes in query["steps"]]


def send(project: Project, output_mapper: OutputMapperHost, query: dict[str, Any]) -> dict[str, Any]:
    """Send a query once.

    :param project: The project.
    :param output_mapper: The query's output mapper.
    :param query: Query with its concrete steps.
    :return: Query ID, raw and mapped outputs, any error, and whether the system answered as the query says.
    """
    steps = [(action, classes) for action, classes in query["steps"]]
    result = project.execute(steps, purpose="suspected_bug", values=query.get("values"),
                             input_mapper_id=query["input_mapper_id"])
    raws = [step["raw"] for step in result["steps"]]
    observed = output_mapper.map(raws)
    # a query that failed when it was saved has to fail again, after the same outputs
    fails_as_before = bool(result["error"]) == bool(query.get("error"))
    answer = {"query_id": result["query_id"], "observed": observed, "raw": raws,
              "matches": observed == query["outputs"] and fails_as_before}
    if result["error"]:
        answer["error"] = result["error"].partition("\n")[0]
    return answer


def _failed_early(query: dict[str, Any], answer: dict[str, Any]) -> bool:
    """:return: Whether a query failed before it could show what is expected of it, for example with the target down."""
    expected, observed = query["outputs"], answer["observed"]
    return "error" in answer and len(observed) < len(expected) and observed == expected[:len(observed)]


def send_again(project: Project, bug_id: str) -> dict[str, Any]:
    """Send a suspected bug's queries once more, with the same concrete inputs. Its category stays.

    :param project: The project.
    :param bug_id: Suspected bug ID.
    :return: Whether the system showed it this time (``matches``; None when a query failed, which says nothing and is
        not counted), how often it did in all, and each query's expected and observed outputs, with the raw
        observations.
    """
    bug = project.suspected_bugs.get(bug_id)
    if not bug["queries"] or not all(query.get("output_mapper_id") for query in bug["queries"]):
        raise ValueError(f"{bug_id} was recorded without the queries that show it: send its word with "
                         "query_sul(inputs=[...])")
    answers = []
    with project.target.access():
        for query in bug["queries"]:
            query["steps"] = concrete_steps(project, query)
            with project.hosts.output_mapper_for(query["output_mapper_id"]) as output_mapper:
                answers.append(send(project, output_mapper, query))
    missed = [(query, answer) for query, answer in zip(bug["queries"], answers, strict=True) if not answer["matches"]]
    if missed and all(_failed_early(query, answer) for query, answer in missed):
        matches, updated = None, bug
    else:
        matches = not missed
        updated = project.suspected_bugs.sent_again(bug, [answer["query_id"] for answer in answers], matches)
    queries = [
        {"input_mapper_id": query["input_mapper_id"], "word": query["word"], "expected": query["outputs"], **answer}
        for query, answer in zip(bug["queries"], answers, strict=True)
    ]
    return {
        "suspected_bug": bug_id,
        "title": updated["title"],
        "category": updated["category"],
        "matches": matches,
        "seen": seen(updated),
        "queries": queries,
    }
