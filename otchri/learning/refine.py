"""Evidence for abstraction refinement: what the agent is shown when the abstraction breaks.

Three situations, each turned into a report built from stored concrete traces:
  conflict        the same abstract input word gave two abstract outputs (abstraction too coarse, or a reset/adapter
                  that leaks state between queries);
  output_variety  too many distinct output symbols (abstraction too fine: an id, timestamp or counter leaked in);
  state_budget    the hypothesis outgrew the state budget: outputs too fine (symbols seen only once), a system that
                  counts without bound (a segment repeated back to back in the deepest access words), or a small budget.

A conflict whose two runs chose different parameter classes for the same abstract input points at the input
side: that input stands for classes that behave differently and should be split (``split_input``).
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from otchri.core.inputs import combo_name, concrete_name
from otchri.core.obstree import Conflict
from otchri.core.project import Project, View

VALUE_LIMIT = 120


def _short(v: Any) -> Any:
    text = json.dumps(v)
    return v if len(text) <= VALUE_LIMIT else text[:VALUE_LIMIT] + "…"


def json_diff(a: Any, b: Any, path: str = "") -> list[dict[str, Any]]:
    """Paths (dotted, list indices as [i]) where two JSON values differ."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b), key=str):
            p = f"{path}.{k}" if path else str(k)
            if k not in a or k not in b:
                out.append({"path": p, "a": _short(a.get(k, "<absent>")), "b": _short(b.get(k, "<absent>"))})
            else:
                out += json_diff(a[k], b[k], p)
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [d for i, (x, y) in enumerate(zip(a, b, strict=True)) for d in json_diff(x, y, f"{path}[{i}]")]
    return [] if a == b else [{"path": path or "<root>", "a": _short(a), "b": _short(b)}]


def _clip(raw: Any, limit: int = 1500) -> Any:
    text = json.dumps(raw)
    return raw if len(text) <= limit else {"__truncated__": True, "head": text[:limit]}


def volatility(project: Project, inputs: list[str], repeats: int = 3) -> dict[str, Any]:
    """Run the same word ``repeats`` times; report, per step, the raw fields whose values change between runs.

    Those fields cannot carry behavior: a mapper that keeps them makes every output unique. Every repeat uses the
    same concrete steps (parameter classes drawn once), so a class that behaves differently is not taken for noise.
    """
    ab = project.input_abstraction()
    steps = [ab.parse(a, project.rng) for a in inputs]
    runs = [project.execute(steps, purpose="probe", abstraction=ab) for _ in range(max(2, repeats))]
    failed = [r for r in runs if r["status"] != "complete"]
    if failed:
        return {"error": failed[0]["error"], "run_ids": [r["run_id"] for r in runs]}
    steps = []
    for i, a in enumerate(inputs):
        first = runs[0]["steps"][i]["raw"]
        paths: dict[str, list[Any]] = {}
        for other in runs[1:]:
            for d in json_diff(first, other["steps"][i]["raw"]):
                paths.setdefault(d["path"], [d["a"]]).append(d["b"])
        steps.append({"step": i, "input": a, "volatile": {p: vals[:3] for p, vals in paths.items()}})
    report: dict[str, Any] = {"run_ids": [r["run_id"] for r in runs], "steps": steps}
    if project.mapper_id:
        symbols = [project.map_raws([s["raw"] for s in r["steps"]]) for r in runs]
        report["mapper_stable"] = all(s == symbols[0] for s in symbols)
        if not report["mapper_stable"]:
            report["mapper_symbols"] = symbols
    return report


def conflict_report(project: Project, conflict: Conflict) -> dict[str, Any]:
    """The two concrete traces behind a conflict, aligned at the step where they disagree, and the parameter
    classes in which the two runs differ."""
    i = len(conflict.inputs) - 1
    sides, runs = [], []
    for run_id, sym in ((conflict.known_run, conflict.known), (conflict.observed_run, conflict.observed)):
        run = project.store.run(run_id) if run_id is not None else None
        runs.append(run)
        raw = run["steps"][i]["raw"] if run and len(run["steps"]) > i else None
        sides.append({"run_id": run_id, "symbol": sym, "raw": _clip(raw)})
    raw_a = sides[0]["raw"]
    raw_b = sides[1]["raw"]
    classes = []
    if all(runs):
        for j in range(i + 1):
            pa, pb = runs[0]["steps"][j].get("params", {}), runs[1]["steps"][j].get("params", {})
            if pa != pb:
                classes.append({"step": j, "input": conflict.inputs[j], "a": pa, "b": pb})
    report = {
        "kind": "conflict",
        "inputs": list(conflict.inputs),
        "step": i,
        "a": sides[0],
        "b": sides[1],
        "raw_diff": json_diff(raw_a, raw_b) if raw_a is not None and raw_b is not None else None,
    }
    if classes:
        report["cause"] = "input"
        report["parameter_classes_differ"] = classes
        report["explanation"] = ("The two runs gave the same abstract inputs but chose different parameter classes "
                                 "for them (parameter_classes_differ). The abstract input stands for classes that "
                                 "behave differently.")
        report["next"] = ("Split it: probe_params shows which classes behave alike, then split_input groups them. "
                          "Stored traces are re-abstracted, so nothing is re-queried; then start_learning again.")
    else:
        report["cause"] = "output_or_reset"
        report["explanation"] = ("The same abstract input word, with the same parameter classes, produced two "
                                 "different abstract outputs. Either the mapper drops something that matters here, "
                                 "the adapter's concretization differs between runs in a way it does not declare "
                                 "as a parameter, or reset() does not fully restore the initial state.")
        report["next"] = ("Fix the mapper (set_mapper), the adapter (load_adapter, declaring what varies as "
                          "@action params), or reset; then start_learning again. Stored traces are re-abstracted, "
                          "so nothing is re-queried.")
    return report


def terminal_report(project: Project, detail: dict[str, Any]) -> dict[str, Any]:
    """A declared terminal output that was followed by a different one: during learning (``run_id``) or in the
    stored traces (``terminal_run``, ``observed_run``)."""
    run_id = detail.get("run_id", detail.get("observed_run"))
    run = project.store.run(run_id) if run_id is not None else None
    observed = detail["outputs"][-1] if "outputs" in detail else detail["observed"]
    i = len(detail["inputs"]) - 1
    return {
        "kind": "terminal_violation",
        "cause": "output",
        "inputs": detail["inputs"],
        "terminal": detail["terminal"],
        "observed": observed,
        "run_id": run_id,
        "raw": _clip(run["steps"][i]["raw"]) if run and len(run["steps"]) > i else None,
        "explanation": (f"The mapper declares {detail['terminal']!r} terminal (TERMINAL): nothing but it can follow. "
                        f"Run {run_id} saw {observed!r} after it. Learning would have assumed {detail['terminal']!r} "
                        "there without asking."),
        "next": ("Take the symbol out of TERMINAL, or make the mapper tell the absorbing case apart from the others "
                 "(e.g. 'connection closed' from 'no reply yet'); then set_mapper and start_learning again. Stored "
                 "traces are re-abstracted, so nothing is re-queried."),
    }


def variety_report(view: View, kind: str, detail: dict[str, Any]) -> dict[str, Any]:
    """Too many symbols or states: show which inputs produce many symbols and what differs between two of them,
    and tell leaked per-request values (outputs too fine) from a system that counts without bound."""
    ranked = sorted(view.per_input().items(), key=lambda kv: -len(kv[1]))
    examples = []
    for a, syms in ranked[:3]:
        if len(syms) < 2:
            continue
        pair, raws = syms[:2], {}
        for r in view.runs:
            for inp, sym, raw in zip(r.inputs, r.outputs, r.trace.raws, strict=True):
                if inp == a and sym in pair and sym not in raws:
                    raws[sym] = raw
            if len(raws) == 2:
                examples.append({"input": a, "distinct_symbols": len(syms), "symbols": pair,
                                 "raw_diff": json_diff(raws[pair[0]], raws[pair[1]])[:20]})
                break
    counts = view.symbol_counts()
    singletons = sum(1 for n in counts.values() if n == 1)
    detail = dict(detail)
    model = detail.pop("model", None)
    report: dict[str, Any] = {
        "kind": kind,
        **detail,
        "distinct_outputs": len(counts),
        "outputs_seen_once": singletons,
        "symbols_per_input": {a: len(s) for a, s in ranked},
        "examples": examples,
    }
    if model:
        report["deepest_states"] = _deepest(model)
    # leaked ids, tokens or timestamps show up as symbols seen only once; a counter as a segment repeated back to
    # back in the deepest access words; with neither, the system may simply have more states than the budget
    repeated = report.get("deepest_states", {}).get("repeated", {})
    if kind == "output_variety" or singletons >= max(2, len(counts) // 5):
        report["cause"] = "outputs_too_fine"
        report["explanation"] = (
            "The abstraction is probably too fine: some per-request value (id, token, timestamp, counter, "
            "free-text message) reaches the output symbols, so the learner sees ever new outputs and keeps "
            "splitting states. Unbounded counters (cart size, history length) do the same: map them to classes "
            "(0 / 1 / many) or drop them.")
        report["next"] = ("Use probe_volatility on a short word to see which fields change between identical runs, "
                          "then fix the mapper (set_mapper) and start_learning again.")
    elif repeated:
        report["cause"] = "unbounded_state"
        report["explanation"] = (
            f"The outputs look stable ({len(counts)} symbols, {singletons} seen only once), yet the deepest states "
            f"are reached by repeating {sorted(repeated)} back to back: the system, as the adapter drives it, "
            "counts something without bound and the outputs depend on that count. Learning assumes a finite-state "
            "(regular) system; counting or balanced add/remove behaviour is not. Typical causes: an input that "
            "writes the same content again and again (so 'equal or not' depends on how many times it ran), a "
            "counter the outputs compare against, or reset() leaking state. A larger state budget will not "
            "converge.")
        report["next"] = (
            "Change how the adapter concretizes the repeated input (fresh content each time, a bounded set of "
            "values declared as @action params) or leave it out of the alphabet; load_adapter, then "
            "start_learning again.")
    else:
        report["cause"] = "budget"
        report["explanation"] = (f"The outputs look stable and no input repeats along the deepest access words: "
                                 f"the system probably has more than {detail.get('max_states')} states.")
        report["next"] = "start_learning again with a larger max_states."
    return report


def _deepest(model: dict[str, Any], n: int = 3) -> dict[str, Any]:
    """The states with the longest access words, how often each input occurs in them, and the segments that
    repeat back to back in them (``inc inc inc``, ``change checkout change checkout ...``): a counter's signature."""
    states = sorted(model["states"], key=lambda st: -len(st["access"]))[:n]
    counts = Counter(a for st in states for a in st["access"])
    repeated: dict[str, int] = {}
    for st in states:
        for seg, k in _runs(st["access"]):
            repeated[seg] = max(repeated.get(seg, 0), k)
    return {"access_words": [st["access"] for st in states], "input_counts": dict(counts.most_common()),
            "repeated": repeated}


def _runs(word: list[str], min_times: int = 3, max_len: int = 3) -> list[tuple[str, int]]:
    """Segments of up to ``max_len`` inputs that occur at least ``min_times`` times in a row in ``word``."""
    out = []
    for size in range(1, max_len + 1):
        for i in range(len(word) - size * min_times + 1):
            seg, k = word[i:i + size], 1
            while word[i + k * size:i + (k + 1) * size] == seg:
                k += 1
            if k >= min_times:
                out.append((" ".join(seg), k))
    return out


def probe_params(project: Project, text: str, prefixes: list[list[str]] | None = None,
                 suffixes: list[list[str]] | None = None) -> dict[str, Any]:
    """Run ``prefix + input(class combination) + suffix`` for every class combination the input stands for, and
    group the combinations that behave alike on every (prefix, suffix) pair: a proposal for split_input."""
    ab = project.input_abstraction()
    action, combos = ab.resolve(text)
    if action not in ab.params:
        raise ValueError(f"{action!r} has no parameter classes; actions with parameters: {sorted(ab.params)}")
    prefixes, suffixes = prefixes or [[]], suffixes or [[]]
    if len(combos) * len(prefixes) * len(suffixes) > 200:
        raise ValueError("more than 200 runs: use fewer prefixes or suffixes")
    mapper = project.mapper_id is not None
    table, groups = [], {}
    for combo in combos:
        sig = []
        for pre in prefixes:
            for suf in suffixes:
                steps = ([ab.parse(a, project.rng) for a in pre] + [(action, combo)]
                         + [ab.parse(a, project.rng) for a in suf])
                res = project.execute(steps, purpose="probe", abstraction=ab)
                raws = [st["raw"] for st in res["steps"][len(pre):]]
                if res["status"] != "complete":
                    out: Any = f"error: {str(res['error']).splitlines()[0]}"
                else:
                    out = project.map_raws(raws) if mapper else [_clip(r, 300) for r in raws]
                sig.append(json.dumps(out))
                table.append({"prefix": pre, "input": concrete_name(action, combo), "suffix": suf,
                              "outputs": out, "run_id": res["run_id"]})
        groups.setdefault(tuple(sig), []).append(combo)
    proposal = {"_".join(combo_name(c) for c in cs[:3]) + ("_etc" if len(cs) > 3 else ""): cs
                for cs in groups.values()}
    return {
        "input": text,
        "runs": table,
        "behaviour_classes": len(groups),
        "suggested_groups": proposal,
        "note": ("Combinations in one group behaved identically on every prefix and suffix tried. "
                 + ("One group: no evidence to split yet; try prefixes that reach other states."
                    if len(groups) == 1 else
                    f"Pass suggested_groups (renamed as you like) to split_input({text!r}, ...)."))
                + ("" if mapper else " Outputs are raw: no mapper is set yet."),
    }
