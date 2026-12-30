"""Is a conflict the system's own nondeterminism? Replay the same concrete inputs and look.

A conflict is one abstract input word with two abstract outputs. When the two queries chose different parameter classes,
either the classes behave differently (the input abstraction is too coarse) or the system answered differently by
itself. Each query is replayed with its own classes: only when both repeat their outputs are the classes the cause.
When the classes differ at several steps, a few more queries then find one that makes the difference
(``deciding_class``).

Otherwise the same concrete inputs gave different outputs. On a deterministic target the same concrete inputs from
reset give the same raw outputs, so an output mapper that merges too much makes the model smaller but never causes a
conflict. What is left:

  modelling   the output mapper keeps a value that is new in every query (an id, a timestamp, a counter), the input
  mapper varies
              its concrete inputs without declaring them as parameters, or reset() does not restore the initial state
  system      the target answers identical inputs differently: a bug (a race, a timing dependence, state that leaks
              between sessions) or nondeterminism it documents

``check`` replays the concrete steps from reset on one worker, groups the recorded outputs, and compares raw
observations at the first differing symbol. A value that is new in every query points at modelling. A few outcomes
that recur point at the system. Replays that all agree against a query made next to other workers point at the
workers: they share something. When a full check reproduces only one side, the other trace can be excluded from this
input mapper's evidence and remains available for inspection.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection
from typing import Any

from otchri.core.inputs import Combo, concrete_name
from otchri.core.obstree import Conflict
from otchri.core.project.budget import BudgetExceeded
from otchri.core.project.current import require_output_mapper
from otchri.core.project.project import TARGET_CHANGED, Project
from otchri.core.store import INTERFERED, NOT_REPRODUCED
from otchri.input_mapper.host import WorkerError, WorkerTimeout
from otchri.learning.checks.pipeline import Stop
from otchri.learning.refinement.deciding_class import narrow

REPLAYS = 6  # replays of each concrete word in a conflict: one word, or one per query when the classes differ
PATHS_LIMIT = 12  # differing raw paths shown in a report
VALUES_LIMIT = 3  # example values shown per path


def _flatten(value: Any, path: str = "", out: dict[str, str] | None = None) -> dict[str, str]:
    """Map every leaf of a JSON value to its path, as canonical JSON text.

    :param value: JSON-compatible value.
    :param path: Path of ``value`` within the whole.
    :param out: Mapping to fill.
    :return: Leaf paths and their values.
    """
    out = {} if out is None else out
    if isinstance(value, dict) and value:
        for key, child in value.items():
            _flatten(child, f"{path}.{key}" if path else str(key), out)
    elif isinstance(value, list) and value:
        for i, child in enumerate(value):
            _flatten(child, f"{path}[{i}]", out)
    else:
        out[path or "(value)"] = json.dumps(value, sort_keys=True, default=str)
    return out


def _short(text: str, limit: int = 80) -> str:
    """Clip a value's JSON text for a report.

    :param text: JSON text.
    :param limit: Maximum length.
    :return: The text, clipped with an ellipsis when longer.
    """
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _replay(project: Project, steps: list[tuple[str, Combo]], output_mapper_id: str,
            check_running: Callable[[], None] | None, experiment_id: str | None) -> tuple[int, list[str], list[Any]]:
    """Run concrete steps from reset on the project's own worker and record the query.

    :param project: Project that runs and records the query.
    :param steps: Actions and parameter classes in order.
    :param output_mapper_id: Version that produced the output symbols.
    :param check_running: Optional callback that raises when the experiment must stop.
    :param experiment_id: Experiment that asked for the replay.
    :return: Query ID, abstract outputs, and raw outputs.
    """
    with project.new_query("determinism", experiment_id=experiment_id) as query:
        if check_running:
            check_running()
        query.reset(required_steps=len(steps))
        for action, combo in steps:
            if check_running:
                check_running()
            query.step(action, combo)
        query_id = query.finish()
        outputs = project.map_raws(query.raws)
        project.evidence.remember_symbols(output_mapper_id, query_id, outputs)
        return query_id, outputs, query.raws


def _raw_difference(queries: list[dict[str, Any]], step: int) -> dict[str, Any] | None:
    """Describe raw differences where the abstract output first disagrees.

    :param queries: Queries with ``raws``, all of the same length.
    :param step: Index of the first differing abstract symbol.
    :return: Differing paths and whether each value was new in every query, or None when the raw observations agree.
    """
    observed = [_flatten(query["raws"][step]) for query in queries]
    described = []
    for path in sorted({path for fields in observed for path in fields}):
        distinct = list(dict.fromkeys(fields.get(path, "<absent>") for fields in observed))
        if len(distinct) > 1:
            described.append({"path": path, "distinct_values": len(distinct),
                              "examples": [_short(value) for value in distinct[:VALUES_LIMIT]],
                              "new_in_every_query": len(queries) >= 3 and len(distinct) == len(queries)})
    if not described:
        return None
    return {"step": step, "paths": described[:PATHS_LIMIT], "paths_total": len(described),
            "all_new_in_every_query": all(field["new_in_every_query"] for field in described)}


CUT_SHORT = (BudgetExceeded, WorkerError, WorkerTimeout, Stop)


def _reason(exc: Exception) -> str:
    """:return: What kept a replay from being made, in one line."""
    if isinstance(exc, Stop):
        return "the experiment " + ("reached its time limit" if exc.kind == "time_limit" else "was stopped")
    return f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"[:200]


def _replayed(project: Project, stored: list[dict[str, Any]], replays: int, output_mapper_id: str,
              check_running: Callable[[], None] | None, experiment_id: str | None
              ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Replay the concrete inputs that some stored queries share, and group all their queries by outputs.

    :param project: Project that runs and records the queries.
    :param stored: Stored queries of the same concrete inputs.
    :param replays: How many times to replay them.
    :param output_mapper_id: Version that produced the output symbols.
    :param check_running: Optional callback that raises when the experiment must stop; that ends the replays early too.
    :param experiment_id: Experiment that asked for the replays.
    :return: The stored queries followed by the replays, and the evidence: the replays made and planned, the outcomes
        with the most frequent first, and what stopped the replays early, if anything.
    """
    queries, error = list(stored), None
    for _ in range(replays):
        try:
            query_id, outputs, raws = _replay(
                project, stored[0]["steps"], output_mapper_id, check_running, experiment_id
            )
        except CUT_SHORT as exc:
            error = _reason(exc)
            break
        queries.append({"query_id": query_id, "replay": True, "raws": raws, "outputs": tuple(outputs)})
    evidence: dict[str, Any] = {"replays": len(queries) - len(stored), "replays_planned": replays,
                                "outcomes": _outcomes(queries)}
    if error:
        evidence["replays_stopped"] = error
    return queries, evidence


def _outcomes(queries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group queries of the same inputs by their outputs.

    :param queries: The queries.
    :return: Each outcome from the first step where any two differ, the most frequent first.
    """
    by_outputs: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for query in queries:
        by_outputs.setdefault(query["outputs"], []).append(query)
    first = _first_difference(list(by_outputs))
    outcomes = []
    for outputs, same in by_outputs.items():
        outcomes.append({"outputs_from_step": first, "outputs": list(outputs[first:]), "queries": len(same),
                         "query_ids": [query["query_id"] for query in same],
                         "replays": sum(query["replay"] for query in same)})
    return sorted(outcomes, key=lambda outcome: -outcome["queries"])


def _first_difference(outputs: list[tuple[str, ...]]) -> int:
    """The first step where output words of one length differ, or the last step when they are all equal."""
    n = len(outputs[0])
    return next((i for i in range(n) if len({o[i] for o in outputs}) > 1), n - 1)


def check(project: Project, conflict: Conflict, report: dict[str, Any], *,
          check_running: Callable[[], None] | None = None, experiment_id: str | None = None,
          replays: int = REPLAYS, parallel: Collection[int] = ()) -> dict[str, Any]:
    """Replay a conflict's queries with their own concrete inputs, and say whether it is the system's.

    Queries that sent the same concrete inputs are replayed as one word. Queries that drew different parameter classes
    are replayed one after the other, those made next to other workers first: the classes explain the conflict only when
    both queries repeat their outputs. The first query that does not is diagnosed like a conflict between identical
    inputs.

    Replays cut short, also by ``check_running``, give a report that leaves the cause open (``replays_stopped``).

    :param project: Project holding the conflicting queries.
    :param conflict: Abstract word and the two queries that disagree on it.
    :param report: The conflict report to extend (``conflict_report``).
    :param check_running: Optional callback that raises when the experiment must stop.
    :param experiment_id: Experiment that met the conflict.
    :param replays: How many times to replay each concrete word: the one both queries sent, or each query's own.
    :param parallel: IDs of the experiment's queries made next to other workers and not accepted as evidence yet. The
        replays run alone, so when they all agree against such a query, the workers interfere and all these queries are
        discarded.
    :return: The conflict report with replay evidence and the resulting diagnosis, when available.
    """
    output_mapper_id = require_output_mapper(project.store)
    stored: list[dict[str, Any]] = []
    for query_id, symbol in ((conflict.known_query, conflict.known), (conflict.observed_query, conflict.observed)):
        query = _stored_query(project, query_id, len(conflict.inputs), output_mapper_id, experiment_id)
        if query is None or query["outputs"][-1] != symbol:
            return report
        stored.append(query)
    shared = any(query["query_id"] in parallel for query in stored)
    if report["cause"] != "input":
        queries, evidence = _replayed(project, stored, replays, output_mapper_id, check_running, experiment_id)
        if "replays_stopped" in evidence:
            return _incomplete(report, evidence, shared)
        return _diagnose(project, queries, report, evidence, parallel)

    planned = replays * len(stored)
    known, observed = stored
    stored.sort(key=lambda query: query["query_id"] not in parallel)
    for i, query in enumerate(stored):
        queries, evidence = _replayed(project, [query], replays, output_mapper_id, check_running, experiment_id)
        repeats = len(evidence["outcomes"]) == 1
        if "replays_stopped" in evidence:
            evidence |= {"replays": i * replays + evidence["replays"], "replays_planned": planned}
        if repeats and "replays_stopped" in evidence:
            del evidence["outcomes"]  # every replay so far repeated its query: nothing to show
            return _incomplete(report, evidence, shared)
        if repeats:
            continue
        evidence["inputs"] = [concrete_name(*step) for step in query["steps"]]
        unexplained = {k: v for k, v in report.items() if k != "parameter_classes_differ"}
        if "replays_stopped" in evidence:
            return _incomplete(unexplained | {"cause": "output_or_reset", "explanation": _not_the_classes(query)},
                               evidence, shared)
        out = _diagnose(project, queries, unexplained, evidence, parallel)
        left = [r["query_id"] for r in stored[i + 1:] if r["query_id"] in parallel]
        if left and out["kind"] != "interference":
            evidence["not_replayed"] = left
            out["explanation"] += (f" Query {left[0]} was made next to other workers and was not replayed, so this "
                                   "experiment's parallel queries stay out of the evidence.")
        return out
    report = report | {
        "determinism_check": {"replays": planned, "replays_planned": planned},
        "explanation": report["explanation"] + (f" Each query was replayed {replays} times from reset with its "
                                                "own classes and gave its own outputs every time."),
    }
    return report | _deciding_class(project, conflict, report, known, observed, output_mapper_id, check_running,
                                    experiment_id)


def _deciding_class(project: Project, conflict: Conflict, report: dict[str, Any], known: dict[str, Any],
                    observed: dict[str, Any], output_mapper_id: str, check_running: Callable[[], None] | None,
                    experiment_id: str | None) -> dict[str, Any]:
    """Find one step of a conflict whose class alone changes the outputs.

    :param project: Project that runs and records the queries.
    :param conflict: Abstract word and the two queries that disagree on it.
    :param report: The conflict report, for its explanation.
    :param known: The query stored first; it repeats its outputs.
    :param observed: The query that disagrees; it repeats its outputs too.
    :param output_mapper_id: Version that produced the output symbols.
    :param check_running: Optional callback that raises when the experiment must stop.
    :param experiment_id: Experiment that met the conflict.
    :return: ``deciding_class``, and the explanation and next step that name it; when the queries were cut short, the
        steps that are left and the reason.
    """
    stopped = []

    def send(steps: list[tuple[str, Combo]]) -> dict[str, Any] | None:
        try:
            query_id, outputs, _ = _replay(project, steps, output_mapper_id, check_running, experiment_id)
        except CUT_SHORT as exc:
            stopped.append(_reason(exc))
            return None
        return {"query_id": query_id, "steps": steps, "outputs": tuple(outputs)}

    a, b, left = narrow(known, observed, send)
    if stopped:
        return {"deciding_class": {"one_of_steps": left, "stopped": stopped[0]}}
    step, = left
    letter = conflict.inputs[step]
    changed = _first_difference([a["outputs"], b["outputs"]])
    sent = [concrete_name(*concrete) for concrete in a["steps"]]
    return {
        "deciding_class": {
            "step": step, "input": letter,
            "a": {"params": a["steps"][step][1], "query_id": a["query_id"], "output": a["outputs"][changed]},
            "b": {"params": b["steps"][step][1], "query_id": b["query_id"], "output": b["outputs"][changed]},
            "output_step": changed, "before": sent[:step], "after": sent[step + 1:]},
        "explanation": report["explanation"] + (
            f" The class of {letter!r} at step {step} makes the difference: the two queries in deciding_class differ "
            "in nothing else."),
        "next": (f"Split {letter!r}: probe(kind='params', input={letter!r}, prefixes=[before], suffixes=[after]), with "
                 "the words of deciding_class, shows which classes behave alike there; then "
                 "input_partitioning(split=...) groups them. Do not split the other inputs in parameter_classes_differ "
                 "yet: if one of them matters too, the next experiment reports it. Stored traces are re-abstracted, so "
                 "nothing is re-queried; then start_learning again."),
    }


def _stored_query(project: Project, query_id: int | None, steps: int, output_mapper_id: str, experiment_id: str | None
                  ) -> dict[str, Any] | None:
    """Read a conflicting query up to the conflict.

    :param project: Project holding the query.
    :param query_id: The query, if known.
    :param steps: Number of steps up to the conflict.
    :param output_mapper_id: Version that produced the output symbols.
    :param experiment_id: Experiment that met the conflict.
    :return: Its concrete steps, observations and outputs, or None when they are not all stored.
    """
    record = project.store.query(query_id) if query_id is not None else None
    if record is None:
        return None
    outputs = project.evidence.symbols(output_mapper_id, query_id)[:steps]
    if len(record["steps"]) < steps or len(outputs) < steps:
        return None
    prefix = record["steps"][:steps]
    return {"query_id": query_id, "input_mapper_id": record["input_mapper_id"], "replay": False,
            "older": record.get("experiment_id") != experiment_id,
            "raws": [step["raw"] for step in prefix], "outputs": outputs,
            "steps": [(step["input"], step.get("params", {})) for step in prefix]}


def _not_the_classes(query: dict[str, Any]) -> str:
    """Say that different parameter classes are not shown to be a conflict's cause, since one query does not repeat."""
    return (f"The conflicting queries drew different parameter classes, but query {query['query_id']} does not repeat "
            "its outputs with its own, so the classes are not shown to be the cause: do not split them on this.")


def _incomplete(report: dict[str, Any], evidence: dict[str, Any], shared: bool) -> dict[str, Any]:
    """Say what a conflict's replays showed before they were cut short, and what that leaves open.

    :param report: The conflict report to extend. Cause ``input`` means that no replay contradicted the classes.
    :param evidence: The replays made and planned, and what stopped them.
    :param shared: Whether a conflicting query was made next to other workers.
    :return: The report with the evidence and the next step.
    """
    explanation, split = report["explanation"], ""
    if report["cause"] == "input":
        explanation = ("The two queries gave the same abstract inputs but chose different parameter classes for them "
                       "(parameter_classes_differ). That is the likely cause, not a proven one: the system's own "
                       "nondeterminism is not ruled out.")
        split = ("If the specification says these classes differ, split the input now: input_partitioning(split=...) "
                 "re-abstracts the stored traces without a query, and probe(kind='params') shows which classes behave "
                 "alike. To prove the cause first: ")
    explanation += (" The replay check was incomplete. A conflicting query was made next to other workers, which may "
                    "share something, so this experiment's parallel queries stay out of the evidence." if shared else
                    " The replay check was incomplete, so both original traces remain evidence.")
    return report | {
        "determinism_check": evidence,
        "explanation": explanation,
        "next": (
            split
            + "Resolve what stopped the replays (determinism_check.replays_stopped): an input mapper or output mapper "
            "error, the project budget, or the experiment's time limit. Then restart learning"
            + (" with one worker." if shared else ".")
        ),
    }


def _interference(project: Project, report: dict[str, Any], query: dict[str, Any], replayed: list[dict[str, Any]],
                  parallel: Collection[int]) -> dict[str, Any]:
    """Report workers that disturb each other, and discard what the experiment ran in parallel.

    :param project: Project holding the queries.
    :param report: The conflict report, for its inputs.
    :param query: A query made next to other workers that no replay repeated.
    :param replayed: The replays of its concrete inputs, made alone, which all agree.
    :param parallel: IDs of the experiment's parallel queries.
    :return: The interference report.
    """
    project.evidence.discard(list(parallel), INTERFERED)
    alone = replayed[0]["outputs"]
    step = _first_difference([query["outputs"], alone])
    return {
        "kind": "interference",
        "cause": "workers",
        "inputs": report["inputs"][:step + 1],
        "parallel_query": {"query_id": query["query_id"], "output": query["outputs"][step]},
        "alone": {"query_ids": [r["query_id"] for r in replayed], "output": alone[step]},
        "parallel_queries_discarded": len(parallel),
        "explanation": (f"A query made next to other workers disagreed with the same inputs run {len(replayed)} times "
                        "on one worker, and those lone queries all agree: the workers share something (a directory, an "
                        "account, server-side data, a reset that clears what another uses). The independence check "
                        "before the experiment did not catch it."),
        "next": ("Give each worker its own resources (self.worker in the input mapper), or learn with workers=1. Every "
                 "query this experiment made in parallel is marked interfered and no longer counts; queries made on "
                 "one worker are kept, so restarting re-queries only what the parallel queries answered."),
    }


def _diagnose(project: Project, queries: list[dict[str, Any]], report: dict[str, Any],
              evidence: dict[str, Any], parallel: Collection[int]) -> dict[str, Any]:
    """Say why queries of the same concrete inputs gave different outputs.

    :param project: Project holding the queries.
    :param queries: One or two conflicting queries, then their replays.
    :param report: The conflict report to extend.
    :param evidence: The queries grouped by outcome; extended with what the diagnosis found.
    :param parallel: IDs of the experiment's queries made next to other workers.
    :return: The report with its cause, explanation and next step.
    """
    report = report | {"determinism_check": evidence}
    replayed = [query for query in queries if query["replay"]]
    other = next(query for query in queries if query["outputs"] != queries[0]["outputs"])
    step = _first_difference([queries[0]["outputs"], other["outputs"]])
    same_raw = json.dumps(queries[0]["raws"][step], sort_keys=True) == json.dumps(other["raws"][step], sort_keys=True)
    agreed = replayed[0]["outputs"]
    if not same_raw and all(query["outputs"] == agreed for query in replayed):
        odd = [query for query in queries if query["outputs"] != agreed]
        if all(query["query_id"] in parallel for query in odd):
            return _interference(project, report, odd[0], replayed, parallel)
        if len(odd) == 1:
            if odd[0]["input_mapper_id"] != project.input_mapper_id:
                return report | _inherited_mismatch(project, odd[0], len(replayed), evidence)
            return report | _not_reproduced(project, odd[0], len(replayed), evidence)
    difference = _raw_difference(queries, evidence["outcomes"][0]["outputs_from_step"])
    evidence["first_raw_difference"] = difference
    return report | _nondeterministic(queries, len(replayed), len(evidence["outcomes"]), difference, same_raw)


def _inherited_mismatch(project: Project, odd: dict[str, Any], replays: int, evidence: dict[str, Any]
                        ) -> dict[str, Any]:
    """Stop reusing a query of an earlier input mapper version that the current one does not repeat.

    :param project: Project holding the query.
    :param odd: The query.
    :param replays: Number of replays, which all agree.
    :param evidence: The determinism check, extended in place.
    :return: Cause, explanation and next step.
    """
    odd_id = odd["query_id"]
    excluded = project.evidence.revoke_inherited(odd_id)
    evidence["inherited_query"] = {"query_id": odd_id, "input_mapper_id": odd["input_mapper_id"], "excluded": excluded}
    if excluded:
        advice = ("Restart learning. The current input mapper has stopped reusing that query. Use queries(query_id) "
                  "to inspect the original and review the input mapper change before reusing earlier traces. "
                  + TARGET_CHANGED)
    else:
        advice = "Recheck the input mapper's inheritance with set_input_mapper and same_as."
    return {"cause": "inherited_evidence_mismatch",
            "explanation": (f"All {replays} replays on the current input mapper gave the same outputs. Inherited "
                            f"query {odd_id} gave a different output for the same inputs under an earlier "
                            "input mapper."),
            "next": advice}


def _not_reproduced(project: Project, odd: dict[str, Any], replays: int, evidence: dict[str, Any]) -> dict[str, Any]:
    """Set aside the one query that no replay repeats.

    :param project: Project holding the query.
    :param odd: The query.
    :param replays: Number of replays, which all agree.
    :param evidence: The determinism check, extended in place.
    :return: Cause, explanation and next step.
    """
    odd_id = odd["query_id"]
    project.evidence.discard([odd_id], NOT_REPRODUCED)
    evidence["not_reproduced"] = [odd_id]
    evidence["set_aside"] = [odd_id]
    if odd["older"]:
        or_changed = ", or the target changed since that query, which is older than this experiment."
        restart = f"{TARGET_CHANGED} Otherwise restart learning. "
    else:
        or_changed, restart = ".", "Restart learning. "
    return {"cause": "not_reproduced", "lean": "unclear",
            "explanation": (
                f"The concrete inputs of query {odd_id}, replayed {replays} times from reset, always gave the same "
                f"other outputs. Query {odd_id} did not recur. Either the target is nondeterministic "
                "but rarely (a race that seldom fires, which can be a bug), or that query started from state an "
                f"earlier query left behind (a reset that does not restore everything){or_changed}"),
            "next": (
                "The query that did not recur is set aside (status not_reproduced): it no longer counts as evidence, "
                f"and queries(query_id) still shows it. {restart}Compare it with a replay (queries(query_id)) to see "
                "what differed; if it looks like a real behaviour, send the word more often with query_sul, and when "
                "it comes back add it with judge_suspected_bug(query_id=...). If it followed a particular other "
                "query, check reset().")}


def _nondeterministic(queries: list[dict[str, Any]], replays: int, outcomes: int, difference: dict[str, Any] | None,
                      same_raw: bool) -> dict[str, Any]:
    """Explain outputs that differ between queries of the same inputs, and say whether the output mapper or the
    system is
    the likelier reason.

    :param queries: The conflicting queries, then their replays.
    :param replays: Number of replays.
    :param outcomes: Number of different outcomes.
    :param difference: What differs in the raw observations, if anything.
    :param same_raw: Whether the conflicting outputs come from the same raw observation.
    :return: Cause, lean, explanation and next step.
    """
    if len(queries) - replays == 2:
        head, conflicting = "", "the two conflicting queries"
    else:
        head, conflicting = _not_the_classes(queries[0]) + " ", f"query {queries[0]['query_id']}"
    head += (
        f"The same concrete inputs from reset gave {outcomes} different outcomes in {len(queries)} queries "
        f"({conflicting} and {replays} replays). This is not an abstraction that merges too much: on a "
        "deterministic target identical inputs give identical outputs. It is either a modelling problem (the "
        "output mapper keeps a value that changes by itself, the input mapper varies concrete inputs it does "
        "not declare, "
        "or reset() leaves state behind) or the target's own nondeterminism, which can be a bug (a race, a "
        "timing dependence, state that leaks) or behaviour it documents. "
    )
    if same_raw or difference is None:
        lean = "modelling"
        why = (
            "The same raw observation produced different symbols at the conflict. Check the output mapper for state, "
            "randomness or I/O."
        )
        advice = (
            "Make the output mapper deterministic (no state, randomness or I/O), set_output_mapper, and restart "
            "learning."
        )
    elif difference["all_new_in_every_query"]:
        lean = "modelling"
        why = (f"At step {difference['step']} every differing value is new in every query (see "
               "first_raw_difference): ids, timestamps or counters, which an output mapper should not keep.")
        advice = ("Drop or normalize those fields in the output mapper (set_output_mapper; stored traces are "
                  "re-abstracted). If they are values the input mapper chose, declare them as @action params or "
                  "choose them deterministically. Then restart learning.")
    else:
        lean = "system"
        why = (f"The queries fall into {outcomes} recurring outcomes, first differing at "
               f"step {difference['step']} (see first_raw_difference): the target, or a reset that "
               "leaks state, chooses between behaviours for identical inputs.")
        advice = (
            "Read first_raw_difference and the outcomes (queries(query_id) on their query_ids). If the target behaves "
            "differently for identical inputs, compare each outcome with its specification and call "
            "judge_suspected_bug with this report's suspected_bug. If the difference is in what the input mapper "
            "sent or in state left from an earlier query, fix the input mapper or reset() instead. "
            "To go on learning, make the input mapper control the cause (wait until the target settles, fix an order) "
            "or merge the outcomes in the output mapper and report that the model no longer tells them apart; then "
            "restart learning.")
    return {"cause": "nondeterministic", "lean": lean, "explanation": head + why, "next": advice}
