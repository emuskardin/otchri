"""Is a conflict the system's own nondeterminism? Replay the same concrete inputs and look.

A conflict is one abstract input word with two abstract outputs. When the two runs chose different parameter classes,
the input abstraction is the cause, and ``refine.conflict_report`` says so. When they chose the same classes, the
concrete inputs were the same. On a deterministic target the same concrete inputs from reset give the same raw
outputs, so a mapper that merges too much makes the model smaller but never causes a conflict. What is left:

  modelling   the mapper keeps a value that is new in every run (an id, a timestamp, a counter), the adapter varies
              its concrete inputs without declaring them as parameters, or reset() does not restore the initial state
  system      the target answers identical inputs differently: a bug (a race, a timing dependence, state that leaks
              between sessions) or nondeterminism it documents

``check`` replays the conflicting word's concrete steps from reset a few times on one worker, groups all runs (the
two conflicting ones and the replays) by their outputs, and finds the first step where their raw outputs differ. A
value that is new in every run points at modelling; a few outcomes that recur point at the system. If every replay
agrees with one side, the other run is not reproduced: it is set aside (status ``not_reproduced``) so that learning can
go on, and the report keeps it for inspection.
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


def _replay(project: Project, steps: list[tuple[str, Combo]], check_running: Callable[[], None] | None,
            job_id: str | None) -> tuple[int, list[str], list[Any]]:
    """Run concrete steps from reset on the project's own worker and record the run.

    :param project: Project that runs and records the query.
    :param steps: Actions and parameter classes in order.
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
        return run.finish(), project.map_raws(run.raws), list(run.raws)


def _raw_difference(runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Find the first step where the runs' raw outputs differ, and describe the differing values.

    :param runs: Runs with ``raws``, all of the same length.
    :return: The step, its differing paths with their distinct values, and whether each value was new in every
        run; None when all raw outputs are equal.
    """
    for step in range(min(len(r["raws"]) for r in runs)):
        flat = [_flatten(r["raws"][step]) for r in runs]
        paths = sorted({p for f in flat for p in f if len({g.get(p) for g in flat}) > 1})
        if not paths:
            continue
        described = []
        for p in paths:
            values = [f.get(p, "<absent>") for f in flat]
            distinct = list(dict.fromkeys(values))
            described.append({"path": p, "distinct_values": len(distinct),
                              "examples": [_short(v) for v in distinct[:VALUES_LIMIT]],
                              "new_in_every_run": len(runs) >= 3 and len(distinct) == len(runs)})
        return {"step": step, "paths": described[:PATHS_LIMIT], "paths_total": len(described),
                "all_new_in_every_run": all(d["new_in_every_run"] for d in described)}
    return None


def check(project: Project, conflict: Conflict, report: dict[str, Any], *,
          check_running: Callable[[], None] | None = None, job_id: str | None = None,
          stops: tuple[type[BaseException], ...] = (), replays: int = REPLAYS) -> dict[str, Any]:
    """Replay a conflict whose runs used the same concrete inputs, and say whether it is the system's.

    :param project: Project holding the conflicting runs.
    :param conflict: Abstract word and the two runs that disagree on it.
    :param report: The ``output_or_reset`` conflict report to extend.
    :param check_running: Optional callback that raises when the job must stop.
    :param job_id: Job that met the conflict.
    :param stops: Exceptions ``check_running`` raises; they end the replays early, like a spent budget.
    :param replays: How many times to replay the word.
    :return: The report, with cause ``nondeterministic`` or ``not_reproduced`` and the replay evidence.
    """
    n = len(conflict.inputs)
    runs: list[dict[str, Any]] = []
    for run_id in (conflict.known_run, conflict.observed_run):
        record = project.store.run(run_id) if run_id is not None else None
        if record is None or len(record["steps"]) < n:
            continue
        raws = [s["raw"] for s in record["steps"][:n]]
        runs.append({"run_id": run_id, "adapter_id": record["adapter_id"], "replay": False, "raws": raws,
                     "outputs": project.map_raws(raws),
                     "steps": [(s["input"], s.get("params", {})) for s in record["steps"][:n]]})
    if not runs:
        return report
    steps = runs[0]["steps"]
    error = None
    for _ in range(replays):
        try:
            run_id, outputs, raws = _replay(project, steps, check_running, job_id)
        except (BudgetExceeded, AdapterError, AdapterTimeout, *stops) as exc:
            error = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"[:200]
            break
        runs.append({"run_id": run_id, "replay": True, "raws": raws, "outputs": outputs})

    replayed = [r for r in runs if r["replay"]]
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for r in runs:
        groups.setdefault(tuple(r["outputs"]), []).append(r)
    first = next((i for i in range(n) if len({k[i] for k in groups}) > 1), n - 1)
    outcomes = [{"outputs_from_step": first, "outputs": list(k[first:]), "runs": len(rs),
                 "run_ids": [r["run_id"] for r in rs], "replays": sum(r["replay"] for r in rs)}
                for k, rs in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
    evidence: dict[str, Any] = {"replays": len(replayed), "outcomes": outcomes}
    if error:
        evidence["replays_stopped"] = error
    out = dict(report)
    out["determinism_check"] = evidence
    if not replayed:
        out["explanation"] += " The replays meant to tell modelling from the system's own nondeterminism did not run."
        return out

    replay_outcomes = {tuple(r["outputs"]) for r in replayed}
    agreed = next(iter(replay_outcomes))
    original_outcomes = {tuple(r["outputs"]) for r in runs if not r["replay"]}
    if len(replay_outcomes) == 1 and len(groups) <= 2 and agreed in original_outcomes:
        odd = [r for r in runs if not r["replay"] and tuple(r["outputs"]) != agreed]
        # a run inherited from an earlier adapter version stays as it is: this replay used the current version
        current = project._require_adapter()
        set_aside = [r["run_id"] for r in odd if r["adapter_id"] == current]
        if set_aside:
            project.discard_runs(set_aside, NOT_REPRODUCED)
        out["cause"] = "not_reproduced"
        out["lean"] = "unclear"
        evidence["not_reproduced"] = [r["run_id"] for r in odd]
        evidence["set_aside"] = set_aside
        out["explanation"] = (
            f"The same concrete inputs, replayed {len(replayed)} times from reset, always gave the outputs of the "
            f"other run; run(s) {evidence['not_reproduced']} did not recur. Either the target is nondeterministic "
            "but rarely (a race that seldom fires, which can be a bug), or that run started from state an earlier "
            "query left behind (a reset that does not restore everything).")
        out["next"] = (
            "The run that did not recur is set aside (status not_reproduced): it no longer counts as evidence, and "
            "get_run still shows it. Restart learning. Compare it with a replay (get_run) to see what differed; if "
            "it looks like a real behaviour, replay the word more often with run_word and record_finding when it "
            "comes back. If it followed a particular other query, check reset().")
        return out

    diff = _raw_difference(runs)
    evidence["first_raw_difference"] = diff
    out["cause"] = "nondeterministic"
    head = (f"The same concrete inputs from reset gave {len(groups)} different outcomes in {len(runs)} runs (the two "
            f"conflicting runs and {len(replayed)} replays). This is not an abstraction that merges too much: on a "
            "deterministic target identical inputs give identical outputs. It is either a modelling problem (the "
            "mapper keeps a value that changes by itself, the adapter varies concrete inputs it does not declare, "
            "or reset() leaves state behind) or the target's own nondeterminism, which can be a bug (a race, a "
            "timing dependence, state that leaks) or behaviour it documents. ")
    if diff is None:
        out["lean"] = "modelling"
        out["explanation"] = head + ("The raw outputs are identical in every run, but their symbols differ: the "
                                     "mapper is not a pure function of the raw output.")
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
            "Read first_raw_difference and the outcomes (get_run on their run_ids). If the target behaves "
            "differently for identical inputs, decide whether its specification allows each outcome; if not, it "
            "is a bug: record_finding with the input word, the outcomes and their run ids. If the difference is "
            "in what the adapter sent or in state left from an earlier query, fix the adapter or reset() instead. "
            "To go on learning, make the adapter control the cause (wait until the target settles, fix an order) "
            "or merge the outcomes in the mapper and report that the model no longer tells them apart; then "
            "restart learning.")
    return out
