"""Is a conflict the system's own nondeterminism? Replay the same concrete inputs and look.

A conflict is one abstract input word with two abstract outputs. When the two runs chose different parameter classes,
either the classes behave differently (the input abstraction is too coarse) or the system answered differently by
itself. Each run is replayed with its own classes: only when both repeat their outputs are the classes the cause.

Otherwise the same concrete inputs gave different outputs. On a deterministic target the same concrete inputs from
reset give the same raw outputs, so a mapper that merges too much makes the model smaller but never causes a
conflict. What is left:

  modelling   the mapper keeps a value that is new in every run (an id, a timestamp, a counter), the adapter varies
              its concrete inputs without declaring them as parameters, or reset() does not restore the initial state
  system      the target answers identical inputs differently: a bug (a race, a timing dependence, state that leaks
              between sessions) or nondeterminism it documents

``check`` replays the concrete steps from reset on one worker, groups the recorded outputs, and compares raw
observations at the first differing symbol. A value that is new in every run points at modelling. A few outcomes
that recur point at the system. Replays that all agree against a run made next to other workers point at the
workers: they share something. When a full check reproduces only one side, the other trace can be excluded from this
adapter's evidence and remains available for inspection.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection
from typing import Any

from otchri.adapter.host import AdapterError, AdapterTimeout
from otchri.core.inputs import Combo, concrete_name
from otchri.core.obstree import Conflict
from otchri.core.project import TARGET_CHANGED, BudgetExceeded, Project, Run
from otchri.core.store import INTERFERED, NOT_REPRODUCED
from otchri.learning.checks.pipeline import Stop

REPLAYS = 6  # replays of each concrete word in a conflict: one word, or one per run when the classes differ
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


def _replay(project: Project, steps: list[tuple[str, Combo]], mapper_id: str,
            check_running: Callable[[], None] | None, job_id: str | None) -> tuple[int, list[str], list[Any]]:
    """Run concrete steps from reset on the project's own worker and record the run.

    :param project: Project that runs and records the query.
    :param steps: Actions and parameter classes in order.
    :param mapper_id: Version that produced the output symbols.
    :param check_running: Optional callback that raises when the job must stop.
    :param job_id: Job that asked for the replay.
    :return: Run ID, abstract outputs, and raw outputs.
    """
    with Run(project, "determinism", job_id=job_id) as run:
        if check_running:
            check_running()
        run.reset(required_steps=len(steps))
        for action, combo in steps:
            if check_running:
                check_running()
            run.step(action, combo)
        run_id = run.finish()
        outputs = project.map_raws(run.raws)
        project.remember_symbols(mapper_id, run_id, outputs)
        return run_id, outputs, run.raws


def _raw_difference(runs: list[dict[str, Any]], step: int) -> dict[str, Any] | None:
    """Describe raw differences where the abstract output first disagrees.

    :param runs: Runs with ``raws``, all of the same length.
    :param step: Index of the first differing abstract symbol.
    :return: Differing paths and whether each value was new in every run, or None when the raw observations agree.
    """
    flat = [_flatten(r["raws"][step]) for r in runs]
    paths = sorted({p for f in flat for p in f if len({g.get(p) for g in flat}) > 1})
    if not paths:
        return None
    described = []
    for p in paths:
        values = [f.get(p, "<absent>") for f in flat]
        distinct = list(dict.fromkeys(values))
        described.append({"path": p, "distinct_values": len(distinct),
                          "examples": [_short(v) for v in distinct[:VALUES_LIMIT]],
                          "new_in_every_run": len(runs) >= 3 and len(distinct) == len(runs)})
    return {"step": step, "paths": described[:PATHS_LIMIT], "paths_total": len(described),
            "all_new_in_every_run": all(d["new_in_every_run"] for d in described)}


def _replayed(project: Project, stored: list[dict[str, Any]], replays: int, mapper_id: str,
              check_running: Callable[[], None] | None, job_id: str | None
              ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Replay the concrete inputs that some stored runs share, and group all their runs by outputs.

    :param project: Project that runs and records the queries.
    :param stored: Stored runs of the same concrete inputs.
    :param replays: How many times to replay them.
    :param mapper_id: Version that produced the output symbols.
    :param check_running: Optional callback that raises when the job must stop; that ends the replays early too.
    :param job_id: Job that asked for the replays.
    :return: The stored runs followed by the replays, and the evidence: the replays made and planned, the outcomes
        with the most frequent first, and what stopped the replays early, if anything.
    """
    runs, error = list(stored), None
    for _ in range(replays):
        try:
            run_id, outputs, raws = _replay(project, stored[0]["steps"], mapper_id, check_running, job_id)
        except (BudgetExceeded, AdapterError, AdapterTimeout) as exc:
            error = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"[:200]
            break
        except Stop as stop:
            error = "the job reached its time limit" if stop.kind == "time_limit" else "the job was stopped"
            break
        runs.append({"run_id": run_id, "replay": True, "raws": raws, "outputs": tuple(outputs)})
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for r in runs:
        groups.setdefault(r["outputs"], []).append(r)
    first = _first_difference(list(groups))
    outcomes = [{"outputs_from_step": first, "outputs": list(k[first:]), "runs": len(rs),
                 "run_ids": [r["run_id"] for r in rs], "replays": sum(r["replay"] for r in rs)}
                for k, rs in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
    evidence: dict[str, Any] = {"replays": len(runs) - len(stored), "replays_planned": replays, "outcomes": outcomes}
    if error:
        evidence["replays_stopped"] = error
    return runs, evidence


def _first_difference(outputs: list[tuple[str, ...]]) -> int:
    """The first step where output words of one length differ, or the last step when they are all equal."""
    n = len(outputs[0])
    return next((i for i in range(n) if len({o[i] for o in outputs}) > 1), n - 1)


def check(project: Project, conflict: Conflict, report: dict[str, Any], *,
          check_running: Callable[[], None] | None = None, job_id: str | None = None,
          replays: int = REPLAYS, parallel: Collection[int] = ()) -> dict[str, Any]:
    """Replay a conflict's runs with their own concrete inputs, and say whether it is the system's.

    Runs that sent the same concrete inputs are replayed as one word. Runs that drew different parameter classes are
    replayed one after the other, those made next to other workers first: the classes explain the conflict only when
    both runs repeat their outputs. The first run that does not is diagnosed like a conflict between identical inputs.

    Replays cut short, also by ``check_running``, give a report that leaves the cause open (``replays_stopped``).

    :param project: Project holding the conflicting runs.
    :param conflict: Abstract word and the two runs that disagree on it.
    :param report: The conflict report to extend (``conflict_report``).
    :param check_running: Optional callback that raises when the job must stop.
    :param job_id: Job that met the conflict.
    :param replays: How many times to replay each concrete word: the one both runs sent, or each run's own.
    :param parallel: IDs of the job's runs made next to other workers and not accepted as evidence yet. The replays
        run alone, so when they all agree against such a run, the workers interfere and all these runs are discarded.
    :return: The conflict report with replay evidence and the resulting diagnosis, when available.
    """
    n = len(conflict.inputs)
    mapper_id = project._require_mapper()
    stored: list[dict[str, Any]] = []
    for run_id, symbol in ((conflict.known_run, conflict.known), (conflict.observed_run, conflict.observed)):
        if run_id is None:
            return report
        record = project.store.run(run_id)
        outputs = project.remembered_symbols(mapper_id, run_id)[:n]
        if record is None or len(record["steps"]) < n or len(outputs) < n or outputs[-1] != symbol:
            return report
        prefix = record["steps"][:n]
        stored.append({"run_id": run_id, "adapter_id": record["adapter_id"], "replay": False,
                       "older": record.get("job_id") != job_id,
                       "raws": [s["raw"] for s in prefix], "outputs": outputs,
                       "steps": [(s["input"], s.get("params", {})) for s in prefix]})
    shared = any(run["run_id"] in parallel for run in stored)
    if report["cause"] != "input":
        runs, evidence = _replayed(project, stored, replays, mapper_id, check_running, job_id)
        if "replays_stopped" in evidence:
            return _incomplete(report, evidence, shared)
        return _diagnose(project, runs, report, evidence, parallel)

    planned = replays * len(stored)
    stored.sort(key=lambda run: run["run_id"] not in parallel)
    for i, run in enumerate(stored):
        runs, evidence = _replayed(project, [run], replays, mapper_id, check_running, job_id)
        repeats = len(evidence["outcomes"]) == 1
        if "replays_stopped" in evidence:
            evidence |= {"replays": i * replays + evidence["replays"], "replays_planned": planned}
        if repeats and "replays_stopped" in evidence:
            del evidence["outcomes"]  # every replay so far repeated its run: nothing to show
            return _incomplete(report, evidence, shared)
        if repeats:
            continue
        evidence["inputs"] = [concrete_name(*step) for step in run["steps"]]
        unexplained = {k: v for k, v in report.items() if k != "parameter_classes_differ"}
        if "replays_stopped" in evidence:
            return _incomplete(unexplained | {"cause": "output_or_reset", "explanation": _not_the_classes(run)},
                               evidence, shared)
        out = _diagnose(project, runs, unexplained, evidence, parallel)
        left = [r["run_id"] for r in stored[i + 1:] if r["run_id"] in parallel]
        if left and out["kind"] != "interference":
            evidence["not_replayed"] = left
            out["explanation"] += (f" Run {left[0]} was made next to other workers and was not replayed, so this job's "
                                   "parallel runs stay out of the evidence.")
        return out
    return report | {
        "determinism_check": {"replays": planned, "replays_planned": planned},
        "explanation": report["explanation"] + (f" Each run was replayed {replays} times from reset with its "
                                                "own classes and gave its own outputs every time."),
    }


def _not_the_classes(run: dict[str, Any]) -> str:
    """Say that different parameter classes are not shown to be a conflict's cause, since one run does not repeat."""
    return (f"The conflicting runs drew different parameter classes, but run {run['run_id']} does not repeat its "
            "outputs with its own, so the classes are not shown to be the cause: do not split them on this.")


def _incomplete(report: dict[str, Any], evidence: dict[str, Any], shared: bool) -> dict[str, Any]:
    """Say what a conflict's replays showed before they were cut short, and what that leaves open.

    :param report: The conflict report to extend. Cause ``input`` means that no replay contradicted the classes.
    :param evidence: The replays made and planned, and what stopped them.
    :param shared: Whether a conflicting run was made next to other workers.
    :return: The report with the evidence and the next step.
    """
    explanation, split = report["explanation"], ""
    if report["cause"] == "input":
        explanation = ("The two runs gave the same abstract inputs but chose different parameter classes for them "
                       "(parameter_classes_differ). That is the likely cause, not a proven one: the system's own "
                       "nondeterminism is not ruled out.")
        split = ("If the specification says these classes differ, split the input now: input_partitioning(split=...) "
                 "re-abstracts the stored traces without a query, and probe(kind='params') shows which classes behave "
                 "alike. To prove the cause first: ")
    explanation += (" The replay check was incomplete. A conflicting run was made next to other workers, which may "
                    "share something, so this job's parallel runs stay out of the evidence." if shared else
                    " The replay check was incomplete, so both original traces remain evidence.")
    return report | {
        "determinism_check": evidence,
        "explanation": explanation,
        "next": (split + "Resolve what stopped the replays (determinism_check.replays_stopped): an adapter or mapper "
                 "error, the project budget, or the job's time limit. Then restart learning"
                 + (" with one worker." if shared else ".")),
    }


def _interference(project: Project, report: dict[str, Any], run: dict[str, Any], replayed: list[dict[str, Any]],
                  parallel: Collection[int]) -> dict[str, Any]:
    """Report workers that disturb each other, and discard what the job ran in parallel.

    :param project: Project holding the runs.
    :param report: The conflict report, for its inputs.
    :param run: A run made next to other workers that no replay repeated.
    :param replayed: The replays of its concrete inputs, made alone, which all agree.
    :param parallel: IDs of the job's parallel runs.
    :return: The interference report.
    """
    project.discard_runs(list(parallel), INTERFERED)
    alone = replayed[0]["outputs"]
    step = _first_difference([run["outputs"], alone])
    return {
        "kind": "interference",
        "cause": "workers",
        "inputs": report["inputs"][:step + 1],
        "parallel_run": {"run_id": run["run_id"], "output": run["outputs"][step]},
        "alone": {"run_ids": [r["run_id"] for r in replayed], "output": alone[step]},
        "parallel_runs_discarded": len(parallel),
        "explanation": (f"A run made next to other workers disagreed with the same inputs run {len(replayed)} times "
                        "on one worker, and those lone runs all agree: the workers share something (a directory, an "
                        "account, server-side data, a reset that clears what another uses). The independence check "
                        "before the job did not catch it."),
        "next": ("Give each worker its own resources (self.worker in the adapter), or learn with workers=1. Every "
                 "run this job made in parallel is marked interfered and no longer counts; runs made on one "
                 "worker are kept, so restarting re-queries only what the parallel runs answered."),
    }


def _diagnose(project: Project, runs: list[dict[str, Any]], report: dict[str, Any],
              evidence: dict[str, Any], parallel: Collection[int]) -> dict[str, Any]:
    """Say why runs of the same concrete inputs gave different outputs.

    :param project: Project holding the runs.
    :param runs: One or two conflicting runs, then their replays.
    :param report: The conflict report to extend.
    :param evidence: The runs grouped by outcome; extended with what the diagnosis found.
    :param parallel: IDs of the job's runs made next to other workers.
    :return: The report with its cause, explanation and next step.
    """
    out = report | {"determinism_check": evidence}
    replayed = [r for r in runs if r["replay"]]
    outcomes = evidence["outcomes"]
    first = outcomes[0]["outputs_from_step"]
    other = next(r for r in runs if r["outputs"] != runs[0]["outputs"])
    step = _first_difference([runs[0]["outputs"], other["outputs"]])
    same_raw = json.dumps(runs[0]["raws"][step], sort_keys=True) == json.dumps(other["raws"][step], sort_keys=True)
    agreed = replayed[0]["outputs"]
    recurring = not same_raw and all(r["outputs"] == agreed for r in replayed)
    odd_runs = [r for r in runs if r["outputs"] != agreed]
    if recurring and all(r["run_id"] in parallel for r in odd_runs):
        return _interference(project, report, odd_runs[0], replayed, parallel)
    if recurring and len(odd_runs) == 1:
        odd = odd_runs[0]
        odd_id = odd["run_id"]
        if odd["adapter_id"] != project.adapter_id:
            excluded = project.revoke_inherited_run(odd_id)
            evidence["inherited_run"] = {"run_id": odd_id, "adapter_id": odd["adapter_id"], "excluded": excluded}
            return out | {
                "cause": "inherited_evidence_mismatch",
                "explanation": (f"All {len(replayed)} replays on the current adapter gave the same outputs. Inherited "
                                f"run {odd_id} gave a different output for the same inputs under an earlier adapter."),
                "next": ("Restart learning. The current adapter has stopped reusing that run. Use runs(run_id) to "
                         "inspect the original and review the adapter change before reusing earlier traces. "
                         + TARGET_CHANGED
                         if excluded else "Recheck the adapter's inheritance with set_input_adapter and same_as."),
            }
        project.discard_runs([odd_id], NOT_REPRODUCED)
        out["cause"] = "not_reproduced"
        out["lean"] = "unclear"
        evidence["not_reproduced"] = [odd_id]
        evidence["set_aside"] = [odd_id]
        out["explanation"] = (
            f"The concrete inputs of run {odd_id}, replayed {len(replayed)} times from reset, always gave the same "
            f"other outputs. Run {odd_id} did not recur. Either the target is nondeterministic "
            "but rarely (a race that seldom fires, which can be a bug), or that run started from state an earlier "
            "query left behind (a reset that does not restore everything)"
            + (", or the target changed since that run, which is older than this job." if odd["older"] else "."))
        out["next"] = (
            "The run that did not recur is set aside (status not_reproduced): it no longer counts as evidence, and "
            "runs(run_id) still shows it. "
            + (f"{TARGET_CHANGED} Otherwise restart learning. " if odd["older"] else "Restart learning. ")
            + "Compare it with a replay (runs(run_id)) to see what "
            "differed; if it looks like a real behaviour, replay the word more often with run_word and "
            "record_finding when it comes back. If it followed a particular other query, check reset().")
        return out

    diff = _raw_difference(runs, first)
    evidence["first_raw_difference"] = diff
    out["cause"] = "nondeterministic"
    stored = len(runs) - len(replayed)
    conflicting = "the two conflicting runs" if stored == 2 else f"run {runs[0]['run_id']}"
    head = "" if stored == 2 else _not_the_classes(runs[0]) + " "
    head += (f"The same concrete inputs from reset gave {len(outcomes)} different outcomes in {len(runs)} runs "
             f"({conflicting} and {len(replayed)} replays). This is not an abstraction that merges too much: on a "
             "deterministic target identical inputs give identical outputs. It is either a modelling problem (the "
             "mapper keeps a value that changes by itself, the adapter varies concrete inputs it does not declare, "
             "or reset() leaves state behind) or the target's own nondeterminism, which can be a bug (a race, a "
             "timing dependence, state that leaks) or behaviour it documents. ")
    if same_raw or diff is None:
        out["lean"] = "modelling"
        out["explanation"] = head + ("The same raw observation produced different symbols at the conflict. "
                                     "Check the mapper for state, randomness or I/O.")
        out["next"] = ("Make the mapper deterministic (no state, randomness or I/O), set_output_mapper, and restart "
                       "learning.")
    elif diff["all_new_in_every_run"]:
        out["lean"] = "modelling"
        out["explanation"] = head + (f"At step {diff['step']} every differing value is new in every run (see "
                                     "first_raw_difference): ids, timestamps or counters, which a mapper should not "
                                     "keep.")
        out["next"] = ("Drop or normalize those fields in the mapper (set_output_mapper; stored traces are "
                       "re-abstracted). If they are values the adapter chose, declare them as @action params or "
                       "choose them deterministically. Then restart learning.")
    else:
        out["lean"] = "system"
        out["explanation"] = head + (f"The runs fall into {len(outcomes)} recurring outcomes, first differing at step "
                                     f"{diff['step']} (see first_raw_difference): the target, or a reset that leaks "
                                     "state, chooses between behaviours for identical inputs.")
        out["next"] = (
            "Read first_raw_difference and the outcomes (runs(run_id) on their run_ids). If the target behaves "
            "differently for identical inputs, decide whether its specification allows each outcome; if not, it "
            "is a bug: record_finding(candidate_id=...) with this report's candidate. If the difference is "
            "in what the adapter sent or in state left from an earlier query, fix the adapter or reset() instead. "
            "To go on learning, make the adapter control the cause (wait until the target settles, fix an order) "
            "or merge the outcomes in the mapper and report that the model no longer tells them apart; then "
            "restart learning.")
    return out
