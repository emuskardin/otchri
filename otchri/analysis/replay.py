"""Candidates on the system: the runs that would show one, and replaying them.

A replay uses the saved adapter, mapper, and input groups for each expected run. It keeps the concrete choices
made on the first replay of a model witness and reuses the concrete choices and values in recorded evidence.
"""

from __future__ import annotations

from contextlib import ExitStack
from typing import Any

from otchri.adapter.host import ADAPTER_CODE, AdapterError, AdapterTimeout, MapperHost
from otchri.core.candidates import (
    NOT_REPRODUCED,
    OPEN,
    REPLAY_CONTEXT,
    REPRODUCED,
    require_comparable_runs,
    was_reproduced,
)
from otchri.core.inputs import InputAbstraction
from otchri.core.project import TARGET_CHANGED, Project
from otchri.core.store import adapter_id
from otchri.learning.heuristics.bounds import BOUNDED, Bounds


def _context(params: dict[str, Any], aid: str | None = None) -> dict[str, Any]:
    """Copy the replay context from job parameters, optionally for the adapter that produced the concrete run."""
    return {"adapter_id": aid or params["adapter_id"], **{key: params[key] for key in REPLAY_CONTEXT if key in params}}


def _blocked(params: dict[str, Any], word: list[str], outputs: list[str]) -> list[bool]:
    """Identify virtual steps, using the output symbol when the saved bounds are unavailable.

    :param params: Job parameters with optional bounds.
    :param word: Input word from reset.
    :param outputs: Outputs aligned with the word.
    :return: True for each step that did not reach the adapter.
    """
    specs = params.get("bounds")
    return Bounds(specs).mask(word) if specs else [out == BOUNDED for out in outputs]


def expected_run(params: dict[str, Any], word: list[str], outputs: list[str]) -> dict[str, Any]:
    """One run that shows a candidate. Inputs the bounds did not take are left out: the system never saw them.

    :param params: Job parameters containing the saved abstraction and optional bounds.
    :param word: Input word from reset.
    :param outputs: Outputs that confirm the candidate.
    :return: The expected run.
    """
    blocked = _blocked(params, word, outputs)
    return _context(params) | {"word": [a for a, skip in zip(word, blocked, strict=True) if not skip],
                                "outputs": [out for out, skip in zip(outputs, blocked, strict=True) if not skip]}


def _concrete(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep the input classes and any concrete overrides from recorded steps."""
    values = [s.get("values") for s in steps]
    return {"steps": [[s["input"], s.get("params", {})] for s in steps], **({"values": values} if any(values) else {})}


def _prepare_run(project: Project, candidate: dict[str, Any], e: dict[str, Any],
                 mapper: MapperHost) -> InputAbstraction:
    """Resolve replay inputs against the saved adapter and groups before dispatching any run."""
    aid = e["adapter_id"]
    adapter = project.store.adapter(aid)
    if adapter is None or adapter_id(adapter["source"], adapter["config"]) != aid:
        raise ValueError(f"adapter version {aid} has no valid saved definition")
    path = project.root / "adapters" / f"{aid}.py"
    if not path.is_file():
        path.write_text(adapter["source"])
    elif path.read_text() != adapter["source"]:
        raise ValueError(f"adapter snapshot {aid} differs from its saved source")
    ab = InputAbstraction(adapter["inputs"], adapter["params"], e.get("input_partition"))
    if "steps" in e and not candidate["source"].startswith("check_model:"):
        return ab  # These inputs came from a recorded run, possibly on an inherited adapter.
    try:
        choices = [ab.resolve(symbol) for symbol in e["word"]]
    except ValueError as exc:
        groups = "saved input groups" if "input_partition" in e else "missing or ambiguous input groups"
        raise ValueError(f"cannot resolve inputs for adapter {aid} with {groups}: {exc}") from exc
    if "steps" in e:
        # Older replays could choose a class using whatever groups were active at the time.
        if len(e["steps"]) != len(choices) or any(
            a != action or combo not in combos for (a, combo), (action, combos) in zip(e["steps"], choices, strict=True)
        ):
            raise ValueError(f"concrete inputs for adapter {aid} do not match the saved input groups")
        return ab
    if candidate["source"] == "property":
        e.update(_legacy_property_steps(project, candidate, e, choices, mapper))
    if "steps" not in e:
        e["steps"] = [list(ab.parse(symbol, project.rng)) for symbol in e["word"]]
    return ab


def _legacy_property_steps(project: Project, candidate: dict[str, Any], e: dict[str, Any],
                           choices: list, mapper: MapperHost) -> dict[str, Any]:
    """Recover concrete choices from an older property's matching evidence, when available."""
    for run_id in candidate["run_ids"]:
        record = project.store.run(run_id)
        if record is None or record["adapter_id"] != e["adapter_id"] or record["purpose"] == "candidate":
            continue
        steps = record["steps"][:len(choices)]
        if len(steps) == len(choices) and all(
            s["input"] == a and s.get("params", {}) in combos for s, (a, combos) in zip(steps, choices, strict=True)
        ) and mapper.map([s["raw"] for s in steps]) == e["outputs"]:
            return _concrete(steps)
    return {}


def replay(project: Project, cid: str, raw: bool = False) -> dict[str, Any]:
    """Run every expected run of a candidate and update its status.

    An open or not reproduced candidate becomes reproduced when every run gives the expected outputs (or fails,
    where a failure is expected), and not reproduced otherwise. A reproduced one stays reproduced.

    :param project: The project.
    :param cid: Candidate ID.
    :param raw: Add each run's raw observations.
    :return: The candidate's status, whether this replay showed it (``matches``), and each run's expected and
        observed outputs.
    """
    runs = []
    with project.target_access(), ExitStack() as mappers:
        c = project.candidates.get(cid)
        require_comparable_runs(c)
        expect = project.candidates.expected_with_context(c)
        if not expect:
            raise ValueError(f"candidate {cid} has no expected runs to replay")
        for e in expect:
            if not e.get("mapper_id"):
                raise ValueError(f"candidate {cid} has missing or ambiguous mapper context "
                                 f"for adapter {e['adapter_id']}")
        mapper_ids = dict.fromkeys(e["mapper_id"] for e in expect)
        hosts = {mid: mappers.enter_context(project.mapper_for(mid)) for mid in mapper_ids}
        abstractions = [_prepare_run(project, c, e, hosts[e["mapper_id"]]) for e in expect]
        for e, ab in zip(expect, abstractions, strict=True):
            res = project.execute([(action, combo) for action, combo in e["steps"]], purpose="candidate",
                                  abstraction=ab, values=e.get("values"), adapter_id=e["adapter_id"])
            observed = hosts[e["mapper_id"]].map([step["raw"] for step in res["steps"]])
            # a run expected to fail must fail after the same outputs; any other must give exactly the outputs
            matches = (res["error"] is not None) is bool(e.get("error")) and observed == e["outputs"]
            run = {"adapter_id": e["adapter_id"], "mapper_id": e["mapper_id"], "word": e["word"],
                   "run_id": res["run_id"], "expected": e["outputs"], "observed": observed, "matches": matches}
            if raw:
                run["raw"] = [step["raw"] for step in res["steps"]]
            if res["error"]:
                run["error"] = res["error"].splitlines()[0][:300]
            runs.append(run)
        matches = all(r["matches"] for r in runs)
        saved = project.candidates.record_replay(cid, expect, [r["run_id"] for r in runs], matches)
    status = saved["status"]
    out = {"candidate": cid, "title": c["title"], "status": status, "matches": matches, "runs": runs}
    if not matches and was_reproduced(saved):
        out["next"] = ("This replay did not show it, an earlier run did, so its status stays. Replay it again: a rare "
                       "race can recur, a target that was changed or fixed no longer shows it.")
    elif status == REPRODUCED:
        out["next"] = (f"The system shows it. If the specification does not allow it, "
                       f"record_finding(candidate_id='{cid}'); otherwise record_finding(candidate_id='{cid}', "
                       "kind='retracted') with why it is allowed.")
    elif status == NOT_REPRODUCED:
        out["next"] = ("The system did not do what the model predicted, so the model is wrong there: the new runs are "
                       "evidence, and learning again corrects the model. Replay again to rule out a rare race. "
                       + TARGET_CHANGED)
    return out


# -- detectors: what makes a candidate ------------------------------------------------------------------------------
def from_property(project: Project, kind: str, target: str, job_id: str, params: dict[str, Any],
                  witness: dict[str, Any]) -> dict[str, Any]:
    """A property the model breaks: its witness, with the outputs the model predicts.

    :param project: The project.
    :param kind: Property kind.
    :param target: Its target pattern.
    :param job_id: The model's job.
    :param params: The job's saved learning configuration.
    :param witness: ``properties.check``'s witness.
    :return: The candidate record.
    """
    outputs = [step["output"] for step in witness["steps"]]
    expect = [expected_run(params, witness["word"], outputs)]
    title = f"{kind} '{target}' broken by {' '.join(witness['word'])}"  # the pattern as written, not its repr
    return project.candidates.add(f"check_model:{kind}", title, expect, job_ids=[job_id])


def from_suspicious(project: Project, job_id: str, params: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """An input that changes state although it reports an error, or again when repeated: the two words that
    should end in the same state, each with the suffix that tells them apart in the model.

    :param project: The project.
    :param job_id: The model's job.
    :param params: The job's saved learning configuration.
    :param entry: One ``structure.suspicious`` entry.
    :return: The candidate record.
    """
    ex = entry["example"]
    word, other, then = ex["word"], ex["compare_with"], ex["then"]
    expect = [expected_run(params, word + then, ex["outputs"] + ex["outputs_after_word"]),
              expected_run(params, other + then, ex["outputs"][:len(other)] + ex["outputs_after_compare_with"])]
    title = f"{entry['rule']}: {entry['input']} after {' '.join(word[:-1]) or 'reset'}"
    return project.candidates.add("check_model:suspicious", title, expect, job_ids=[job_id])


def from_difference(project: Project, job_ids: list[str], a: dict[str, Any], b: dict[str, Any],
                    diff: dict[str, Any]) -> dict[str, Any] | None:
    """Two adapter versions that answer one word differently. Two models of one adapter that differ disagree
    about the same system (learning or abstraction), which is not a candidate.

    :param project: The project.
    :param job_ids: The jobs whose models produced the witness, in comparison order.
    :param a: First job's saved learning configuration.
    :param b: Second job's saved learning configuration.
    :param diff: One differing input of a ``differences`` context, as ``witness`` gives it.
    :return: The candidate record, or None.
    """
    if a["adapter_id"] == b["adapter_id"]:
        return None
    word = diff["word"]
    left = _blocked(a, word, diff["outputs_a"])
    right = _blocked(b, word, diff["outputs_b"])
    if left != right or left[-1]:
        return None  # The same abstract witness must reach both adapters, including its differing step.
    expect = [expected_run(a, word, diff["outputs_a"]), expected_run(b, word, diff["outputs_b"])]
    title = (f"{' '.join(diff['word'])}: {diff['output_a']} on {a['adapter_id']}, {diff['output_b']} on "
             f"{b['adapter_id']}")
    return project.candidates.add("check_model:equivalent", title, expect, job_ids=job_ids)


def from_fuzz_group(project: Project, job_id: str, verdict: str, group: dict[str, Any]) -> str | None:
    """A fuzz deviation, error or other_class group: the example's run, with its concrete values, to send again.

    :param project: The project.
    :param job_id: The fuzzed model's job.
    :param verdict: ``deviation``, ``error`` or ``other_class``.
    :param group: One group of the fuzz report.
    :return: Candidate ID, or None when a run cannot provide mapped replay evidence.
    """
    ex = group["example"]
    record = project.store.run(ex["run_ids"][0]) if ex.get("run_ids") else None
    if record is None or "suffix_matches" in ex:  # several suffixes together make the deviation: no single run
        return None
    if verdict == "error" and record["error"] is None:  # the adapter ran successfully and the mapper failed
        return None
    if verdict == "error" and ADAPTER_CODE in record["error"]:  # the adapter, not the target, failed on the value
        return None
    steps = record["steps"]
    try:
        outputs = project.map_raws([step["raw"] for step in steps])
    except (AdapterError, AdapterTimeout):
        return None  # An adapter failure can also have an unmappable prefix.
    sent = steps + ([record["failed_step"]] if "failed_step" in record else [])  # the step that failed, too
    if not sent:  # the reset failed: no input reached the target, so there is nothing to send again
        return None
    expect = [{"adapter_id": record["adapter_id"], "mapper_id": project.mapper_id,
               "input_partition": project.input_abstraction().partition,
               "word": ex["word"][:len(sent)], "outputs": outputs, **_concrete(sent),
               **({"error": True} if verdict == "error" else {})}]
    effect = ex.get("error") or f"{ex.get('input_at_divergence')}: {ex.get('output_at_divergence', '?')}"
    if not ex.get("error") and ex.get("class_value_gives") is not None:
        effect += f", where the class value gives {ex['class_value_gives']}"
    if "behaves_like" in ex:
        effect = f"behaves like {', '.join(ex['behaves_like'])}, {effect}"
    value = ex["value"] if len(ex["value"]) <= 40 else f"{ex['value'][:40]}…"  # keep room for the effect
    title = f"fuzz {group['param']}={value} ({group['class']}): {effect}"[:300]
    status = REPRODUCED if ex.get("reproduced") else OPEN
    return project.candidates.add(f"fuzz:{verdict}", title, expect, job_ids=[job_id], status=status,
                                  run_ids=ex["run_ids"])["id"]


def from_violation(project: Project, job_id: str, params: dict[str, Any], name: str, word: list[str],
                   outputs: list[str], run_id: int | None) -> str:
    """A property violation the system confirmed while learning.

    :param project: The project.
    :param job_id: The job that confirmed it.
    :param params: The job's saved learning configuration.
    :param name: Property name.
    :param word: Violating word.
    :param outputs: Outputs the system gave.
    :param run_id: Run that holds them.
    :return: Candidate ID.
    """
    record = project.store.run(run_id) if run_id is not None else None
    expect = expected_run(params, word, outputs)
    if record is not None:
        steps = record["steps"][:len(expect["word"])]
        if len(steps) == len(expect["word"]):
            expect.update(_context(params, record["adapter_id"]) | _concrete(steps))
    return project.candidates.add("property", f"property '{name}' violated by {' '.join(word)}", [expect],
                                  job_ids=[job_id], status=REPRODUCED,
                                  run_ids=[run_id] if run_id is not None else [])["id"]


def from_nondeterminism(project: Project, job_id: str, params: dict[str, Any], report: dict[str, Any]) -> str | None:
    """Identical concrete inputs that gave different outputs, which the replays put on the system: the rarer
    outcome, sent again with the same concrete inputs.

    :param project: The project.
    :param job_id: The job that met the conflict.
    :param params: The job's saved learning configuration.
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
    expect = [_context(params, record["adapter_id"]) | _concrete(steps) |
              {"word": report.get("inputs", [s["input"] for s in steps])[:n], "outputs": outputs}]
    run_ids = [r for o in outcomes for r in o["run_ids"]]
    title = f"same inputs, {len(outcomes)} outcomes: {' '.join(expect[0]['word'])}"
    return project.candidates.add("nondeterminism", title, expect, job_ids=[job_id], status=REPRODUCED,
                                  run_ids=run_ids)["id"]
