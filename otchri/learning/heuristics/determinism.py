"""Is a conflict the system's own nondeterminism? Replay the same concrete inputs and look.

A conflict is one abstract input word with two abstract outputs. When the two runs chose different parameter classes,
the input abstraction is the cause, and ``refine.conflict_report`` says so. When they chose the same classes, the
concrete inputs were the same. On a deterministic target the same concrete inputs from reset give the same raw
outputs, so a mapper that merges too much makes the model smaller but never causes a conflict. What is left:

  modelling   the mapper keeps a value that is new in every run (an id, a timestamp, a counter), the adapter varies
              its concrete inputs without declaring them as parameters, or reset() does not restore the initial state
  system      the target answers identical inputs differently: a bug (a race, a timing dependence, state that leaks
              between sessions) or nondeterminism it documents

``check`` replays the conflicting word's concrete steps from reset on one worker, groups the recorded outputs, and
compares raw observations at the first differing symbol. A value that is new in every run points at modelling. A
few outcomes that recur point at the system. When a full check reproduces only one side, the other trace can be
excluded from this adapter's evidence and remains available for inspection.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from otchri.adapter.host import AdapterError, AdapterTimeout
from otchri.core.inputs import Combo
from otchri.core.obstree import Conflict
from otchri.core.project import BudgetExceeded, Project, Run
from otchri.core.store import NOT_REPRODUCED

REPLAYS = 5  # replays of a conflicting word; with the two conflicting runs, 7 runs to group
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


def check(project: Project, conflict: Conflict, report: dict[str, Any], *,
          check_running: Callable[[], None] | None = None, job_id: str | None = None,
          replays: int = REPLAYS) -> dict[str, Any]:
    """Replay a conflict whose runs used the same concrete inputs, and say whether it is the system's.

    :param project: Project holding the conflicting runs.
    :param conflict: Abstract word and the two runs that disagree on it.
    :param report: The ``output_or_reset`` conflict report to extend.
    :param check_running: Optional callback that raises when the job must stop.
    :param job_id: Job that met the conflict.
    :param replays: How many times to replay the word.
    :return: The conflict report with replay evidence and the resulting diagnosis, when available.
    """
    n = len(conflict.inputs)
    mapper_id = project._require_mapper()
    runs: list[dict[str, Any]] = []
    for run_id, symbol in ((conflict.known_run, conflict.known), (conflict.observed_run, conflict.observed)):
        if run_id is None:
            return report
        record = project.store.run(run_id)
        outputs = project.remembered_symbols(mapper_id, run_id)[:n]
        if record is None or len(record["steps"]) < n or len(outputs) < n or outputs[-1] != symbol:
            return report
        prefix = record["steps"][:n]
        runs.append({"run_id": run_id, "adapter_id": record["adapter_id"], "replay": False,
                     "raws": [s["raw"] for s in prefix], "outputs": outputs,
                     "steps": [(s["input"], s.get("params", {})) for s in prefix]})
    steps = runs[0]["steps"]
    error = None
    for _ in range(replays):
        try:
            run_id, replay_outputs, raws = _replay(project, steps, mapper_id, check_running, job_id)
        except (BudgetExceeded, AdapterError, AdapterTimeout) as exc:
            error = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"[:200]
            break
        runs.append({"run_id": run_id, "replay": True, "raws": raws, "outputs": tuple(replay_outputs)})
    if check_running:
        check_running()

    replayed = [r for r in runs if r["replay"]]
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for r in runs:
        groups.setdefault(r["outputs"], []).append(r)
    first = next((i for i in range(n) if len({k[i] for k in groups}) > 1), n - 1)
    outcomes = [{"outputs_from_step": first, "outputs": list(k[first:]), "runs": len(rs),
                 "run_ids": [r["run_id"] for r in rs], "replays": sum(r["replay"] for r in rs)}
                for k, rs in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
    evidence: dict[str, Any] = {"replays": len(replayed), "replays_planned": replays, "outcomes": outcomes}
    if error:
        evidence["replays_stopped"] = error
    out = dict(report)
    out["determinism_check"] = evidence
    if error or not replayed:
        out["explanation"] += " The replay check was incomplete, so both original traces remain evidence."
        out["next"] = ("Inspect determinism_check and the stored runs. Resolve any adapter or mapper error, or give "
                       "the project more budget if it ran out, then retry the check by restarting learning.")
        return out

    same_raw = json.dumps(runs[0]["raws"][-1], sort_keys=True) == json.dumps(runs[1]["raws"][-1], sort_keys=True)
    agreed = replayed[0]["outputs"]
    if not same_raw and len(groups) == 2 and all(r["outputs"] == agreed for r in replayed):
        odd = next(r for r in runs[:2] if r["outputs"] != agreed)
        odd_id = odd["run_id"]
        if odd["adapter_id"] != project.adapter_id:
            excluded = project.revoke_inherited_run(odd_id)
            evidence["inherited_run"] = {"run_id": odd_id, "adapter_id": odd["adapter_id"], "excluded": excluded}
            return out | {
                "cause": "inherited_evidence_mismatch",
                "explanation": (f"All {len(replayed)} replays on the current adapter agreed with one side of the "
                                f"conflict. Inherited run {odd_id} gave a different output under an earlier adapter."),
                "next": ("Restart learning. The current adapter has stopped reusing that run. Use runs(run_id) to "
                         "inspect the original and review the adapter change before reusing earlier traces."
                         if excluded else "Recheck the adapter's inheritance with load_adapter and same_as."),
            }
        project.discard_runs([odd_id], NOT_REPRODUCED)
        out["cause"] = "not_reproduced"
        out["lean"] = "unclear"
        evidence["not_reproduced"] = [odd_id]
        evidence["set_aside"] = [odd_id]
        out["explanation"] = (
            f"The same concrete inputs, replayed {len(replayed)} times from reset, always gave the outputs of the "
            f"other run. Run {odd_id} did not recur. Either the target is nondeterministic "
            "but rarely (a race that seldom fires, which can be a bug), or that run started from state an earlier "
            "query left behind (a reset that does not restore everything).")
        out["next"] = (
            "The run that did not recur is set aside (status not_reproduced): it no longer counts as evidence, and "
            "runs(run_id) still shows it. Restart learning. Compare it with a replay (runs(run_id)) to see what "
            "differed; if it looks like a real behaviour, replay the word more often with run_word and "
            "record_finding when it comes back. If it followed a particular other query, check reset().")
        return out

    diff = _raw_difference(runs, first)
    evidence["first_raw_difference"] = diff
    out["cause"] = "nondeterministic"
    head = (f"The same concrete inputs from reset gave {len(groups)} different outcomes in {len(runs)} runs (the two "
            f"conflicting runs and {len(replayed)} replays). This is not an abstraction that merges too much: on a "
            "deterministic target identical inputs give identical outputs. It is either a modelling problem (the "
            "mapper keeps a value that changes by itself, the adapter varies concrete inputs it does not declare, "
            "or reset() leaves state behind) or the target's own nondeterminism, which can be a bug (a race, a "
            "timing dependence, state that leaks) or behaviour it documents. ")
    if same_raw or diff is None:
        out["lean"] = "modelling"
        out["explanation"] = head + ("The same raw observation produced different symbols at the conflict. "
                                     "Check the mapper for state, randomness or I/O.")
        out["next"] = "Make the mapper deterministic (no state, randomness or I/O), set_mapper, and restart learning."
    elif diff["all_new_in_every_run"]:
        out["lean"] = "modelling"
        out["explanation"] = head + (f"At step {diff['step']} every differing value is new in every run (see "
                                     "first_raw_difference): ids, timestamps or counters, which a mapper should not "
                                     "keep.")
        out["next"] = ("Drop or normalize those fields in the mapper (set_mapper; stored traces are re-abstracted). If "
                       "they are values the adapter chose, declare them as @action params or choose them "
                       "deterministically. Then restart learning.")
    else:
        out["lean"] = "system"
        out["explanation"] = head + (f"The runs fall into {len(groups)} recurring outcomes, first differing at step "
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
