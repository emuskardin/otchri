"""Queries that show the agent how to abstract: which fields vary by themselves, and which parameter classes differ."""

from __future__ import annotations

import json
from typing import Any

from otchri.core.inputs import combo_name, concrete_name
from otchri.core.project.budget import BudgetExceeded
from otchri.core.project.project import Project
from otchri.input_mapper.host import WorkerError, WorkerTimeout
from otchri.learning.refinement.raw_diff import clip, json_diff


def volatility(project: Project, inputs: list[str], repeats: int = 3) -> dict[str, Any]:
    """Repeat one set of concrete inputs to find raw fields that change between queries.

    :param project: Project used to run and map the experiment.
    :param inputs: Input word to resolve once and replay.
    :param repeats: Requested repetitions, with a minimum of two.
    :return: Volatile fields and query IDs, or the first execution error.
    """
    ab = project.input_abstraction()
    sent = [ab.parse(a, project.rng) for a in inputs]  # drawn once: every repeat sends the same concrete inputs
    queries: list[dict[str, Any]] = []
    try:
        for _ in range(max(2, repeats)):
            queries.append(project.execute(sent, purpose="probe", abstraction=ab))
    except BudgetExceeded as exc:
        if not queries:
            raise
        return {"error": f"{exc}, after {len(queries)} of {max(2, repeats)} repeats",
                "query_ids": [r["query_id"] for r in queries]}
    failed = [r for r in queries if r["status"] != "complete"]
    if failed:
        return {"error": failed[0]["error"], "query_ids": [r["query_id"] for r in queries]}
    steps = []
    for i, a in enumerate(inputs):
        first = queries[0]["steps"][i]["raw"]
        paths: dict[str, list[Any]] = {}
        for other in queries[1:]:
            for d in json_diff(first, other["steps"][i]["raw"]):
                paths.setdefault(d["path"], [d["a"]]).append(d["b"])
        step = {"step": i, "input": a, "volatile": {p: vals[:3] for p, vals in paths.items()}}
        if ab.params.get(sent[i][0]):
            step["sent"] = concrete_name(*sent[i])  # the class drawn for an input that stands for several
        steps.append(step)
    report: dict[str, Any] = {"query_ids": [r["query_id"] for r in queries], "steps": steps,
                              "note": "only the responses of these steps are compared; error responses can carry "
                                      "their own changing fields (a request counter), so include a rejected input"}
    if project.output_mapper_id:
        try:
            symbols = [project.map_raws([s["raw"] for s in r["steps"]]) for r in queries]
        except (WorkerError, WorkerTimeout) as exc:
            return report | {"output_mapper_error": str(exc)}
        report["output_mapper_stable"] = all(s == symbols[0] for s in symbols)
        if not report["output_mapper_stable"]:
            report["output_mapper_symbols"] = symbols
    return report


def probe_params(project: Project, text: str, prefixes: list[list[str]] | None = None,
                 suffixes: list[list[str]] | None = None) -> dict[str, Any]:
    """Compare concrete parameter choices in fixed prefix and suffix contexts.

    :param project: Project used to run the experiment.
    :param text: Input symbol or action whose classes should be compared.
    :param prefixes: Optional words used to reach the state under test.
    :param suffixes: Optional words used to observe behavior after the input.
    :return: Per-class queries and a proposed grouping by observed behavior; no grouping when a query failed.
    """
    ab = project.input_abstraction()
    action, combos = ab.resolve(text)
    if action not in ab.params:
        raise ValueError(f"{action!r} has no parameter classes; actions with parameters: {sorted(ab.params)}")
    prefixes, suffixes = prefixes or [[]], suffixes or [[]]
    if len(combos) * len(prefixes) * len(suffixes) > 200:
        raise ValueError("more than 200 queries: use fewer prefixes or suffixes")
    contexts = []  # an input that stands for several classes gets one of them, the same for all rows
    for prefix in prefixes:
        for suffix in suffixes:
            before = [ab.parse(letter, project.rng) for letter in prefix]
            contexts.append((prefix, suffix, before, [ab.parse(letter, project.rng) for letter in suffix]))
    table: list[dict[str, Any]] = []
    groups: dict[tuple[str, ...], list[dict[str, str]]] = {}  # the combinations by what they gave in every context
    failed: list[str] = []  # the combinations that a query says nothing about
    stopped = None
    for combo in combos:
        answers: list[str] = []
        for prefix, suffix, before, after in contexts:
            try:
                res = project.execute([*before, (action, combo), *after], purpose="probe", abstraction=ab)
            except BudgetExceeded as exc:
                if not table:
                    raise
                stopped = str(exc)
                break
            row = {"prefix": prefix, "input": concrete_name(action, combo), "suffix": suffix,
                   **_probe_answer(project, res, len(prefix)), "query_id": res["query_id"]}
            if "outputs" in row:
                answers.append(json.dumps(row["outputs"]))
            for field, word, steps in (("prefix_sent", prefix, before), ("suffix_sent", suffix, after)):
                sent = [concrete_name(*step) for step in steps]
                if sent != list(word):
                    row[field] = sent
            table.append(row)
        if len(answers) == len(contexts):
            groups.setdefault(tuple(answers), []).append(combo)
        else:
            failed.append(concrete_name(action, combo))
    report: dict[str, Any] = {"input": text, "queries": table, "behaviour_classes": len(groups)}
    if failed:
        return report | {"not_compared": failed} | ({"stopped": stopped} if stopped else {}) | {
            "note": "No groups are suggested: a query of each input in not_compared failed or was not sent, which says "
                    "nothing about how its class behaves. behaviour_classes counts the others. Remove the reason and "
                    "probe again."}
    proposal = {}
    for alike in groups.values():
        name = "_".join(combo_name(combo) for combo in alike[:3])
        proposal[f"{name}_etc" if len(alike) > 3 else name] = alike
    return report | {"suggested_groups": proposal,
                     "note": _probe_note(text, len(groups), project.output_mapper_id is not None)}


def _probe_answer(project: Project, result: dict[str, Any], skip: int) -> dict[str, Any]:
    """What one probe query answers from the probed input on.

    :param project: Project that ran it.
    :param result: The query.
    :param skip: Number of steps before the probed input.
    :return: ``outputs``, as symbols or without an output mapper as raw observations; ``error`` when the input
        mapper or the output mapper
        failed.
    """
    if result["status"] != "complete":
        return {"error": str(result["error"]).splitlines()[0]}
    raws = [step["raw"] for step in result["steps"][skip:]]
    if project.output_mapper_id is None:
        return {"outputs": [clip(raw, 300) for raw in raws]}
    try:
        return {"outputs": project.map_raws(raws)}
    except (WorkerError, WorkerTimeout) as exc:
        return {"error": str(exc).splitlines()[0]}


def _probe_note(text: str, groups: int, mapped: bool) -> str:
    """Say how to read the groups of a parameter probe.

    :param text: The probed input.
    :param groups: Number of groups.
    :param mapped: Whether outputs were compared through an output mapper.
    :return: The note.
    """
    note = "Combinations in one group behaved identically on every prefix and suffix tried. "
    if groups == 1:
        note += "One group: no evidence to split yet; try prefixes that reach other states."
    else:
        note += (f"Pass suggested_groups (renamed as you like) to input_partitioning(split={text!r}, groups=...). "
                 "Each combination ran once per context: if the system may be nondeterministic, probe again "
                 "before you split.")
    if mapped:
        return note + (
            " Behaviour is compared through the current output mapper: classes it maps alike are grouped, even if "
            "the system treats them differently in what the output mapper leaves out, such as a stored size."
        )
    return note + " Outputs are raw: no output mapper is set yet."
