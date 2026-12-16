"""Candidates on the system: the runs that would show one, and replaying them.

A replay sends the same concrete inputs every time: the classes drawn on the first replay are kept with the
candidate, and fuzz values are sent again as they were. An expected run on another adapter version runs on that
version (``Project.execute(adapter_id=...)``).
"""

from __future__ import annotations

from typing import Any

from otchri.core.candidates import NOT_REPRODUCED, OPEN, REPRODUCED
from otchri.core.project import Project
from otchri.learning.heuristics.bounds import BOUNDED


def expected_run(adapter_id: str, word: list[str], outputs: list[str], **extra: Any) -> dict[str, Any]:
    """One run that shows a candidate. Inputs the bounds did not take are left out: the system never saw them.

    :param adapter_id: Adapter version to run it on.
    :param word: Input word from reset.
    :param outputs: Outputs that confirm the candidate.
    :param extra: Concrete ``steps`` and fuzz ``values``, by step, or ``error`` when the run must fail.
    :return: The expected run.
    """
    keep = [i for i, out in enumerate(outputs) if out != BOUNDED]
    out = {"adapter_id": adapter_id, "word": [word[i] for i in keep], "outputs": [outputs[i] for i in keep]}
    for key in ("steps", "values"):
        if key in extra:
            out[key] = [extra.pop(key)[i] for i in keep]
    return out | extra


def replay(project: Project, cid: str, raw: bool = False) -> dict[str, Any]:
    """Run every expected run of a candidate and update its status.

    An open or not reproduced candidate becomes reproduced when every run gives the expected outputs (or fails,
    where a failure is expected), and not reproduced otherwise. A reproduced one stays reproduced.

    :param project: The project.
    :param cid: Candidate ID.
    :param raw: Add each run's raw observations.
    :return: The candidate's status and each run's expected and observed outputs.
    """
    c = project.candidates.get(cid)
    expect = [dict(e) for e in c["expect"]]
    runs = []
    with project.target_access():
        ab = project.input_abstraction()
        for e in expect:
            if "steps" not in e:  # the first replay draws the classes; later ones send the same
                e["steps"] = [list(ab.parse(symbol, project.rng)) for symbol in e["word"]]
            res = project.execute([(action, combo) for action, combo in e["steps"]], purpose="candidate",
                                  abstraction=ab, values=e.get("values"), adapter_id=e["adapter_id"])
            observed = project.map_raws([step["raw"] for step in res["steps"]])
            # a run expected to fail must fail after the same outputs; any other must give exactly the outputs
            matches = (res["error"] is not None) is bool(e.get("error")) and observed == e["outputs"]
            run = {"adapter_id": e["adapter_id"], "word": e["word"], "run_id": res["run_id"],
                   "expected": e["outputs"], "observed": observed, "matches": matches}
            if raw:
                run["raw"] = [step["raw"] for step in res["steps"]]
            if res["error"]:
                run["error"] = res["error"].splitlines()[0][:300]
            runs.append(run)
    status = c["status"]
    if status in (OPEN, NOT_REPRODUCED):
        status = REPRODUCED if all(r["matches"] for r in runs) else NOT_REPRODUCED
    project.candidates.update(cid, status=status, expect=expect, replays=c["replays"] + 1,
                              run_ids=c["run_ids"] + [r["run_id"] for r in runs])
    out = {"candidate": cid, "title": c["title"], "status": status, "runs": runs}
    if status == REPRODUCED:
        out["next"] = (f"The system shows it. If the specification does not allow it, "
                       f"record_finding(candidate_id='{cid}'); otherwise record_finding(candidate_id='{cid}', "
                       "kind='retracted') with why it is allowed.")
    elif status == NOT_REPRODUCED:
        out["next"] = ("The system did not do what the model predicted, so the model is wrong there: the new runs are "
                       "evidence, and learning again corrects the model. Replay again to rule out a rare race.")
    return out


# -- detectors: what makes a candidate ------------------------------------------------------------------------------
def from_property(project: Project, kind: str, target: str, job_id: str, adapter_id: str,
                  witness: dict[str, Any]) -> dict[str, Any]:
    """A property the model breaks: its witness, with the outputs the model predicts.

    :param project: The project.
    :param kind: Property kind.
    :param target: Its target pattern.
    :param job_id: The model's job.
    :param adapter_id: The job's adapter.
    :param witness: ``properties.check``'s witness.
    :return: The candidate record.
    """
    outputs = [step["output"] for step in witness["steps"]]
    expect = [expected_run(adapter_id, witness["word"], outputs)]
    title = f"{kind} {target!r} broken by {' '.join(witness['word'])}"
    return project.candidates.add(f"check_model:{kind}", title, expect, job_ids=[job_id])


def from_suspicious(project: Project, job_id: str, adapter_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    """An input that changes state although it reports an error, or again when repeated: the two words that
    should end in the same state, each with the suffix that tells them apart in the model.

    :param project: The project.
    :param job_id: The model's job.
    :param adapter_id: The job's adapter.
    :param entry: One ``structure.suspicious`` entry.
    :return: The candidate record.
    """
    ex = entry["example"]
    word, other, then = ex["word"], ex["compare_with"], ex["then"]
    expect = [expected_run(adapter_id, word + then, ex["outputs"] + ex["outputs_after_word"]),
              expected_run(adapter_id, other + then, ex["outputs"][:len(other)] + ex["outputs_after_compare_with"])]
    title = f"{entry['rule']}: {entry['input']} after {' '.join(word[:-1]) or 'reset'}"
    return project.candidates.add("check_model:suspicious", title, expect, job_ids=[job_id])


def from_difference(project: Project, a: dict[str, str], b: dict[str, str],
                    diff: dict[str, Any]) -> dict[str, Any] | None:
    """Two adapter versions that answer one word differently. Two models of one adapter that differ disagree
    about the same system (learning or abstraction), which is not a candidate.

    :param project: The project.
    :param a: First job and adapter.
    :param b: Second job and adapter.
    :param diff: One ``differences`` witness.
    :return: The candidate record, or None.
    """
    if a["adapter_id"] == b["adapter_id"]:
        return None
    expect = [expected_run(a["adapter_id"], diff["word"], diff["outputs_a"]),
              expected_run(b["adapter_id"], diff["word"], diff["outputs_b"])]
    title = (f"{' '.join(diff['word'])}: {diff['output_a']} on {a['adapter_id']}, {diff['output_b']} on "
             f"{b['adapter_id']}")
    return project.candidates.add("check_model:equivalent", title, expect, job_ids=[a["job_id"], b["job_id"]])


def from_fuzz_group(project: Project, job_id: str, verdict: str, group: dict[str, Any]) -> str | None:
    """A fuzz deviation or error: the example's run, with its concrete values, to send again.

    :param project: The project.
    :param job_id: The fuzzed model's job.
    :param verdict: ``deviation`` or ``error``.
    :param group: One group of the fuzz report.
    :return: Candidate ID, or None when the example has no run.
    """
    ex = group["example"]
    record = project.store.run(ex["run_ids"][0]) if ex.get("run_ids") else None
    if record is None or "suffix_matches" in ex:  # several suffixes together make the deviation: no single run
        return None
    steps = record["steps"]
    outputs = project.map_raws([step["raw"] for step in steps])
    sent = steps + ([record["failed_step"]] if "failed_step" in record else [])  # the step that failed, too
    expect = [{"adapter_id": record["adapter_id"], "word": ex["word"][:len(sent)], "outputs": outputs,
               "steps": [[step["input"], step.get("params", {})] for step in sent],
               "values": [step.get("values") for step in sent], **({"error": True} if verdict == "error" else {})}]
    effect = ex.get("error") or f"{ex.get('input_at_divergence')}: {ex.get('output_at_divergence', '?')}"
    title = f"fuzz {group['param']}={ex['value']!r} ({group['class']}): {effect}"[:200]
    status = REPRODUCED if ex.get("reproduced") else OPEN
    return project.candidates.add(f"fuzz:{verdict}", title, expect, job_ids=[job_id], status=status,
                                  run_ids=ex["run_ids"])["id"]


def from_violation(project: Project, job_id: str, name: str, word: list[str], outputs: list[str],
                   run_id: int | None) -> str:
    """A property violation the system confirmed while learning.

    :param project: The project.
    :param job_id: The job that confirmed it.
    :param name: Property name.
    :param word: Violating word.
    :param outputs: Outputs the system gave.
    :param run_id: Run that holds them.
    :return: Candidate ID.
    """
    record = project.store.run(run_id) if run_id is not None else None
    adapter = record["adapter_id"] if record else project.adapter_id
    expect = [expected_run(adapter, word, outputs)]
    return project.candidates.add("property", f"property {name!r} violated by {' '.join(word)}", expect,
                                  job_ids=[job_id], status=REPRODUCED,
                                  run_ids=[run_id] if run_id is not None else [])["id"]


def from_nondeterminism(project: Project, job_id: str, report: dict[str, Any]) -> str | None:
    """Identical concrete inputs that gave different outputs, which the replays put on the system: the rarer
    outcome, sent again with the same concrete inputs.

    :param project: The project.
    :param job_id: The job that met the conflict.
    :param report: A determinism report with ``lean: system``.
    :return: Candidate ID, or None when the report has fewer than two outcomes.
    """
    outcomes = report.get("determinism_check", {}).get("outcomes", [])
    if len(outcomes) < 2:
        return None
    rare = outcomes[-1]
    record = project.store.run(rare["run_ids"][0])
    n = rare["outputs_from_step"] + len(rare["outputs"])
    steps = record["steps"][:n]
    outputs = project.map_raws([step["raw"] for step in steps])
    expect = [{"adapter_id": record["adapter_id"], "word": report.get("inputs", [s["input"] for s in steps])[:n],
               "outputs": outputs, "steps": [[s["input"], s.get("params", {})] for s in steps]}]
    run_ids = [r for o in outcomes for r in o["run_ids"]]
    title = f"same inputs, {len(outcomes)} outcomes: {' '.join(expect[0]['word'])}"
    return project.candidates.add("nondeterminism", title, expect, job_ids=[job_id], status=REPRODUCED,
                                  run_ids=run_ids)["id"]
