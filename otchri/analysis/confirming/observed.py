"""Save as a suspected bug what the system has shown already, from its stored queries.

A property violated while learning, nondeterminism and a fuzz deviation need no confirmation: the system did them. The
suspected bug keeps the concrete steps and values that were sent, so that ``query_sul(suspected_bug=...)`` can send
the same again.
"""

from __future__ import annotations

from typing import Any

from otchri.analysis.confirming.predictor import Predictor
from otchri.core.project.project import Project
from otchri.input_mapper.host import INPUT_MAPPER_CODE, WorkerError, WorkerTimeout


def _concrete(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """:return: What was sent in stored steps: the parameter classes, and any values in place of a class's own."""
    sent: dict[str, Any] = {"steps": [[step["input"], step.get("params", {})] for step in steps]}
    values = [step.get("values") for step in steps]
    if any(values):
        sent["values"] = values
    return sent


def _attempted(record: dict[str, Any]) -> list[dict[str, Any]]:
    """:return: The steps of a stored query, with the one it failed at."""
    if "failed_step" in record:
        return [*record["steps"], record["failed_step"]]
    return record["steps"]


def from_violation(project: Project, experiment_id: str, params: dict[str, Any], name: str, word: list[str],
                   outputs: list[str], query_id: int | None) -> str:
    """Save a property violation that the system showed while learning.

    :param project: The project.
    :param experiment_id: The experiment.
    :param params: Its parameters.
    :param name: Property name.
    :param word: Violating word.
    :param outputs: Outputs the system gave.
    :param query_id: Query that holds them.
    :return: Suspected bug ID.
    """
    query = Predictor(project, params).query(word, outputs)
    record = project.store.query(query_id) if query_id is not None else None
    if record is not None and len(record["steps"]) >= len(query["word"]):
        # the query may come from an earlier input mapper version whose traces this one inherits
        query |= {"input_mapper_id": record["input_mapper_id"], **_concrete(record["steps"][:len(query["word"])])}
    return project.suspected_bugs.add("property", f"property '{name}' violated: {word[-1]} / {outputs[-1]}", [query],
                                      experiment_ids=[experiment_id],
                                      query_ids=[query_id] if query_id is not None else [])["id"]


def from_nondeterminism(project: Project, experiment_id: str, params: dict[str, Any],
                        report: dict[str, Any]) -> str | None:
    """Save the rarer outcome of the same concrete inputs, once the replays put the difference on the system.

    :param project: The project.
    :param experiment_id: The experiment that met the conflict.
    :param params: Its parameters.
    :param report: A determinism report with ``lean: system``.
    :return: Suspected bug ID, or None when the report has fewer than two outcomes.
    """
    outcomes = report.get("determinism_check", {}).get("outcomes", [])
    if len(outcomes) < 2:
        return None
    rare = outcomes[-1]
    record = project.store.query(rare["query_ids"][0])
    length = rare["outputs_from_step"] + len(rare["outputs"])
    steps = record["steps"][:length]
    word = report.get("inputs", [step["input"] for step in steps])[:length]
    outputs = project.map_raws([step["raw"] for step in steps])
    query = Predictor(project, params).query(word, outputs) | {
        "input_mapper_id": record["input_mapper_id"],
        **_concrete(steps),
    }
    query_ids = [query_id for outcome in outcomes for query_id in outcome["query_ids"]]
    return project.suspected_bugs.add(
        "nondeterminism", f"same inputs, {len(outcomes)} outcomes: {' '.join(word)}", [query],
        experiment_ids=[experiment_id], query_ids=query_ids, times_shown=len(rare["query_ids"]),
        times_sent=len(query_ids))["id"]


def from_fuzz(project: Project, experiment_id: str, verdict: str, group: dict[str, Any], example: dict[str, Any],
              words: list[list[str]]) -> dict[str, Any] | None:
    """Save what a fuzz test showed from one state.

    :param project: The project.
    :param experiment_id: Experiment whose model was fuzzed.
    :param verdict: ``deviation``, ``error`` or ``other_class``.
    :param group: The group of the fuzz report the test belongs to.
    :param example: The test as the report shows it.
    :param words: The inputs of each query that shows it, as the report spells them, up to the last that matters:
        several words when only the answers to several suffixes together deviate.
    :return: The suspected bug, or None when the input mapper or the output mapper failed rather than the system.
    """
    query_ids = example["query_ids"]
    queries = []
    for word, query_id in zip(words, query_ids, strict=False):  # the query that confirmed a single word has no own word
        query = _fuzzed_query(project, word, query_id, verdict)
        if query is None:
            return None
        queries.append(query)
    # That a value is treated like another class says what it does after every word. A deviation says nothing about
    # other words, so each word is a suspected bug of its own.
    effect = None
    if verdict == "other_class":
        effect = [group["param"], group["class"], *group["fuzz"], example["behaves_like"]]
    reproduced = example.get("reproduced")  # None when it was sent only once
    return project.suspected_bugs.add(
        "fuzz", _fuzz_title(group, example), queries, experiment_ids=[experiment_id], query_ids=query_ids,
        times_shown=2 if reproduced else 1, times_sent=1 if reproduced is None else 2, effect=effect)


def _fuzzed_query(project: Project, word: list[str], query_id: int, verdict: str) -> dict[str, Any] | None:
    """Read a stored fuzz query as the query of a suspected bug.

    :param project: The project.
    :param word: Its inputs as the report spells them, up to the last that matters.
    :param query_id: The stored query.
    :param verdict: What the test showed.
    :return: The query, or None when it says nothing about the system: the input mapper's own code, the output
        mapper or the reset
        failed.
    """
    record = project.store.query(query_id)
    if verdict == "error" and (record["error"] is None or INPUT_MAPPER_CODE in record["error"]):
        return None
    try:
        outputs = project.map_raws([step["raw"] for step in record["steps"]])
    except (WorkerError, WorkerTimeout):
        return None
    sent = _attempted(record)[:len(word)]
    if not sent:  # the reset failed, so no input reached the system
        return None
    # the steps say which classes were sent, so the groups only tell this word from the same one after a split
    actions = {step["input"] for step in sent}
    used = [name for name in project.inputs() if name.partition("[")[0] in actions]
    query = {"input_mapper_id": record["input_mapper_id"], "output_mapper_id": project.output_mapper_id,
             "groups": project.input_abstraction().groups_in(used), "word": word[:len(sent)],
             "outputs": outputs[:len(word)], **_concrete(sent)}
    if verdict == "error":
        query["error"] = True
    return query


def _fuzz_title(group: dict[str, Any], example: dict[str, Any]) -> str:
    """One line for a fuzz result: the value and what it changed.

    :param group: The group of the fuzz report.
    :param example: The test.
    :return: The title.
    """
    if "suffix_matches" in example:
        effect = "no class predicts the answers to all suffixes"
    elif example.get("error"):
        effect = example["error"]
    else:
        effect = f"{example.get('input_at_divergence')}: {example.get('output_at_divergence', '?')}"
    if not example.get("error") and example.get("class_value_gives") is not None:
        effect += f", where the class value gives {example['class_value_gives']}"
    if "behaves_like" in example:
        effect = f"behaves like {', '.join(example['behaves_like'])}, {effect}"
    value = example["value"]
    if len(value) > 40:  # leave room for the effect
        value = f"{value[:40]}…"
    return f"fuzz {group['param']}={value} ({group['class']}): {effect}"[:300]


def from_query(project: Project, query_id: int) -> dict[str, Any]:
    """Read a stored query that the agent found to be suspicious as the query of a suspected bug.

    :param project: The project.
    :param query_id: The query, read with the current output mapper.
    :return: The query, with its word, outputs and concrete steps.
    """
    record = project.store.query(query_id)
    if record is None:
        raise ValueError(f"no query {query_id}: queries() lists the latest")
    if record["error"] and "failed_step" not in record:
        raise ValueError(f"query {query_id} failed outside its inputs: {record['error'].partition(chr(10))[0]}")
    sent = _attempted(record)
    inputs = project.groups.abstraction(record["input_mapper_id"])
    word = [inputs.abstract(step["input"], step.get("params", {})) for step in sent]
    query = {
        "input_mapper_id": record["input_mapper_id"],
        "output_mapper_id": project.output_mapper_id,
        "groups": inputs.groups_in(word),
        "word": word,
        "outputs": project.map_raws([step["raw"] for step in record["steps"]]),
        **_concrete(sent),
    }
    if record["error"]:
        query["error"] = True
    return query
