"""Whether a new input mapper version answers like an earlier one, so that it can reuse the earlier traces."""

from __future__ import annotations

import json
import logging
import random
from collections.abc import Callable
from typing import Any

from otchri.core.inputs import concrete_name
from otchri.core.store import COMPLETE, Trace, TraceStore
from otchri.input_mapper.host import InputMapperHost

log = logging.getLogger("otchri")


def inherit(store: TraceStore, host: InputMapperHost, execute: Callable[..., dict[str, Any]],
            map_raws: Callable[[list[Any]], list[str]], *, aid: str, old: str, output_mapper_id: str | None, sample: int
            ) -> dict[str, Any]:
    """Replay a sample of an earlier version's traces, and let the new version reuse them when it answers alike.
    With an output mapper, outputs are compared and the traces are reused under this output mapper only.

    :param store: Project trace store.
    :param host: Worker of the new version.
    :param execute: Runs concrete steps on it (``Project.execute``).
    :param map_raws: The current output mapper over a batch of raw observations.
    :param aid: New input mapper version, the current one.
    :param old: Earlier input mapper version.
    :param output_mapper_id: Current output mapper version, if any.
    :param sample: Maximum number of traces to replay.
    :return: The report, with the number of traces reused or the first mismatch.
    """
    if old == aid:
        return {"ok": True, "inherited_traces": 0, "note": "the same version: nothing to carry over"}
    info = store.input_mapper(old)
    if info is None:
        raise ValueError(f"no input mapper {old}: project_summary(section='input_mappers') shows the versions")
    reason = interface_change(info, store.input_mapper(aid))
    if reason:
        return {"ok": False, "reason": reason, "inherited_traces": 0}
    traces = store.traces(old, output_mapper=output_mapper_id)
    cuts: dict[int, int] = {}
    by_reusable_prefix = {}
    if host.info.get("reusable_prefix"):
        # the new version answers like the old one only up to some point: reuse each trace up to there
        stored = len(traces)
        traces, cuts = cut_traces(traces, host.reusable([trace.raws for trace in traces]))
        if not traces:
            return {"ok": False, "reason": "reusable_prefix keeps no step of any earlier trace",
                    "inherited_traces": 0}
        by_reusable_prefix = {"cut_by_reusable_prefix": len(cuts),
                              "dropped_by_reusable_prefix": stored - len(traces)}
    picks = pick(traces, sample)
    raw_verified = set()
    for checked, trace in enumerate(picks, 1):
        steps = list(zip(trace.actions, trace.params, strict=True))
        res = execute(steps, purpose="same_as_check")
        failure = {"ok": False, "inherited_traces": 0, "checked": checked, "old_query": trace.query_id,
                   "new_query": res["query_id"], "inputs": [concrete_name(*step) for step in steps]}
        if res["status"] != COMPLETE:
            return failure | {"reason": f"the new version failed: {res['error'].splitlines()[0]}"}
        new_raws = [step["raw"] for step in res["steps"]]
        mismatch = first_mismatch(trace, new_raws, map_raws if output_mapper_id is not None else None)
        if mismatch:
            return failure | mismatch
        if same_json(trace.raws, new_raws):
            raw_verified.add(trace.query_id)
    # without an output mapper only the replayed traces are known to be the same
    query_ids = [trace.query_id for trace in (traces if output_mapper_id is not None else picks)]
    store.set_inherits(aid, old, query_ids, output_mapper=output_mapper_id, raw_verified=raw_verified, prefixes=cuts)
    store.log_event("input_mapper_inherits", {"input_mapper_id": aid, "inherits": old, "checked": len(picks),
                                             "output_mapper_id": output_mapper_id, "inherited_traces": len(query_ids)})
    log.info("input mapper %s inherits %d traces from %s (%d replayed)", aid, len(query_ids), old, len(picks))
    return {"ok": True, "inherited_traces": len(query_ids), "checked": len(picks),
            "compared": "outputs" if output_mapper_id is not None else "raw", **by_reusable_prefix}


def interface_change(old: dict[str, Any], new: dict[str, Any]) -> str | None:
    """Why the traces of one version cannot be replayed on another, or None if they can.

    :param old: Stored earlier input mapper version.
    :param new: Stored new version.
    :return: The reason, with what to do, or None.
    """
    missing = sorted(set(old["inputs"]) - set(new["inputs"]))
    if missing:
        return f"the new version has no input {missing}; inputs may be added, not removed or renamed"
    for action in old["inputs"]:
        reason = _params_change(action, old["params"].get(action, {}), new["params"].get(action, {}))
        if reason:
            return reason
    return None


def _params_change(action: str, previous: dict[str, list[str]], current: dict[str, list[str]]) -> str | None:
    """Why an action's earlier traces cannot be replayed on a new input mapper version, or None if they can.

    :param action: Input mapper action.
    :param previous: Its parameter classes in the earlier version.
    :param current: Its parameter classes in the new version.
    :return: The reason, with what to do, or None.
    """
    added, gone = sorted(current.keys() - previous.keys()), sorted(previous.keys() - current.keys())
    if added:
        return (f"{action!r} has new parameters {added}: its earlier traces sent no value for them, so they cannot "
                "be replayed")
    if gone:
        return f"{action!r} lost the parameters {gone} that its earlier traces sent"
    missing = {}
    for param, classes in previous.items():
        lost = sorted(set(classes) - set(current[param]))
        if lost:
            missing[param] = lost
    if missing:
        return (f"{action!r} no longer has the classes {missing} that its earlier traces used; classes may be "
                "added, not removed or renamed")
    return None


def cut_traces(traces: list[Trace], kept_steps: list[int]) -> tuple[list[Trace], dict[int, int]]:
    """Keep of each trace the steps that a version's ``reusable_prefix`` allows.

    :param traces: Earlier traces.
    :param kept_steps: How many steps of each to keep. A trace that keeps none is left out.
    :return: The traces, and the number of steps by query ID for those that were cut.
    """
    kept, cuts = [], {}
    for trace, steps in zip(traces, kept_steps, strict=True):
        if steps == 0:
            continue
        if steps < len(trace.raws):
            cuts[trace.query_id] = steps
        kept.append(trace.prefix(steps))
    return kept, cuts


def pick(traces: list[Trace], sample: int) -> list[Trace]:
    """Choose the traces to replay: half of them the longest, the rest at random.

    :param traces: Earlier traces.
    :param sample: Most traces to choose.
    :return: The traces to replay.
    """
    by_length = sorted(traces, key=lambda trace: (-len(trace.actions), trace.query_id))
    longest, rest = by_length[:sample // 2], by_length[sample // 2:]
    return longest + random.Random(0).sample(rest, min(len(rest), sample - len(longest)))


def same_json(a: Any, b: Any) -> bool:
    """:return: Whether two JSON values are equal, whatever the order of their keys."""
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def first_mismatch(trace: Trace, new_raws: list[Any], map_raws: Callable[[list[Any]], list[str]] | None
                   ) -> dict[str, Any] | None:
    """Find the first step that the new version answers differently.

    :param trace: Trace of the earlier version.
    :param new_raws: Raw observations of the new version for the same inputs.
    :param map_raws: The output mapper, or None to compare the raw observations.
    :return: The step, both answers and the reason to report, or None when there is no such step.
    """
    if map_raws is None:
        what, old, new = "raw observation", list(trace.raws), new_raws
    else:
        what, old, new = "output", map_raws(list(trace.raws)), map_raws(new_raws)
    for step, (before, after) in enumerate(zip(old, new, strict=True)):
        if not same_json(before, after):
            return {"step": step, "old": before, "new": after,
                    "reason": f"step {step} gives a different {what} than the old version's query "
                              f"{trace.query_id}. If the system is not deterministic there "
                              "(probe(kind='volatility')), abstract that field in the output mapper; otherwise "
                              "the change is not behaviour-preserving and the new version starts with its "
                              "own traces."}
    return None
