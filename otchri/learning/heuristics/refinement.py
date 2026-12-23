"""Evidence for abstraction refinement: what the agent is shown when the abstraction breaks.

Three situations, each turned into a report built from stored concrete traces:
  conflict        the same abstract input word gave two abstract outputs: input classes that behave differently, a
                  modelling problem or the system's own nondeterminism (which ``determinism`` tells apart by
                  replaying the runs);
  output_variety  too many distinct output symbols: an id, timestamp or counter leaked in (most seen once), or a
                  feature with more outputs than the budget (they repeat);
  state_budget    the hypothesis outgrew the state budget: outputs too fine (symbols seen only once), a system that
                  counts without bound (a pump chain: repeating a segment keeps reaching new states), or a small budget.

A conflict whose two runs chose different parameter classes for the same abstract input points at the input
side, once both runs repeat their outputs: that input stands for classes that behave differently and should be split
(``input_partitioning``).

Two raw observations behind two symbols are shown by the changes that decide the symbol: each changed field whose
value alone changes what the mapper gives either observation. Fields the mapper ignores are only counted.
"""

from __future__ import annotations

import copy
import itertools
import json
from collections import Counter
from collections.abc import Callable, Iterator
from typing import Any

from otchri.adapter.host import AdapterError, AdapterTimeout
from otchri.core.inputs import combo_name, concrete_name
from otchri.core.obstree import Conflict
from otchri.core.project import NoMapper, Project, View
from otchri.learning.heuristics import growth

VALUE_LIMIT = 120
DIFF_LIMIT = 20


class _Index(int):
    """A list position in a path to a raw field, written ``[i]``."""


_ABSENT = object()  # the value of a key that only the other observation has


def _short(v: Any) -> Any:
    """Keep small JSON values intact and shorten larger ones for display.

    :param v: JSON-compatible value, or the marker of an absent key.
    :return: Original value, its truncated serialization, or ``<absent>``.
    """
    if v is _ABSENT:
        return "<absent>"
    text = json.dumps(v)
    return v if len(text) <= VALUE_LIMIT else text[:VALUE_LIMIT] + "…"


def _walk(a: Any, b: Any, keys: tuple = ()) -> Iterator[tuple[tuple, Any, Any]]:
    """Yield each changed field of two JSON values, in path order, as its key path and both values.

    A key that only one side has, a list whose length changed, or a value of another type is one change.
    """
    if a == b:  # skips equal subtrees without recursing into them
        return
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b), key=str):
            if key in a and key in b:
                yield from _walk(a[key], b[key], (*keys, key))
            else:
                yield (*keys, key), a.get(key, _ABSENT), b.get(key, _ABSENT)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            yield from _walk(x, y, (*keys, _Index(i)))
    else:
        yield keys, a, b


def _change(keys: tuple, a: Any, b: Any) -> dict[str, Any]:
    """Show one change as its dotted path and both values, shortened."""
    path = ""
    for k in keys:
        path += f"[{k}]" if isinstance(k, _Index) else (f".{k}" if path else str(k))
    return {"path": path or "<root>", "a": _short(a), "b": _short(b)}


def json_diff(a: Any, b: Any) -> list[dict[str, Any]]:
    """Compare two JSON values recursively and report changed paths.

    :param a: First JSON-compatible value.
    :param b: Second JSON-compatible value.
    :return: Changed paths with their before and after values.
    """
    return [_change(*c) for c in _walk(a, b)]


def _replace(raw: Any, keys: tuple, value: Any) -> Any:
    """Copy a raw observation with the value at a key path replaced, or removed when it is absent."""
    if not keys:
        return value
    out = copy.copy(raw)
    if len(keys) > 1:
        out[keys[0]] = _replace(raw[keys[0]], keys[1:], value)
    elif value is _ABSENT:
        del out[keys[0]]
    else:
        out[keys[0]] = value
    return out


def symbol_diff(map_raws: Callable[[list[Any]], list[str]], raw_a: Any, raw_b: Any, *,
                limit: int | None = None) -> dict[str, Any]:
    """Show what tells two raw observations apart for the mapper.

    Each changed field gets the other observation's value alone, in ``raw_a`` and in ``raw_b``; the fields whose value
    changes the symbol the mapper gives either one decide it (a field can matter only in one of them, as when another
    field selects what the mapper reads). When no field decides alone (the symbol depends on several together), or the
    mapper fails on a changed observation, every change is shown.

    :param map_raws: The mapper over a batch of raw observations.
    :param raw_a: First raw observation.
    :param raw_b: Second raw observation.
    :param limit: Most changes to show, or None for all.
    :return: ``raw_diff`` with the deciding changes and ``changes_mapper_ignores`` counting the others, or
        ``raw_diff`` with every change.
    """
    changes = list(_walk(raw_a, raw_b))
    try:
        base_a, base_b, *symbols = map_raws([raw_a, raw_b, *(_replace(raw_a, keys, b) for keys, _, b in changes),
                                             *(_replace(raw_b, keys, a) for keys, a, _ in changes)])
    except (AdapterError, AdapterTimeout, NoMapper):
        decides = []
    else:
        in_a, in_b = symbols[:len(changes)], symbols[len(changes):]
        decides = [c for c, sa, sb in zip(changes, in_a, in_b, strict=True) if sa != base_a or sb != base_b]
    diff: dict[str, Any] = {"raw_diff": [_change(*c) for c in itertools.islice(decides or changes, limit)]}
    if decides:
        diff["changes_mapper_ignores"] = len(changes) - len(decides)
    return diff


def _clip(raw: Any, limit: int = 1500) -> Any:
    """Limit the size of a JSON observation in a report.

    :param raw: Raw JSON-compatible observation.
    :param limit: Maximum serialized length to keep.
    :return: Original observation or a preview marked as truncated.
    """
    text = json.dumps(raw)
    return raw if len(text) <= limit else {"__truncated__": True, "head": text[:limit]}


def volatility(project: Project, inputs: list[str], repeats: int = 3) -> dict[str, Any]:
    """Repeat one set of concrete inputs to find raw fields that change between runs.

    :param project: Project used to run and map the experiment.
    :param inputs: Input word to resolve once and replay.
    :param repeats: Requested repetitions, with a minimum of two.
    :return: Volatile fields and run IDs, or the first execution error.
    """
    ab = project.input_abstraction()
    sent = [ab.parse(a, project.rng) for a in inputs]  # drawn once: every repeat sends the same concrete inputs
    runs = [project.execute(sent, purpose="probe", abstraction=ab) for _ in range(max(2, repeats))]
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
        step = {"step": i, "input": a, "volatile": {p: vals[:3] for p, vals in paths.items()}}
        if ab.params.get(sent[i][0]):
            step["sent"] = concrete_name(*sent[i])  # the class drawn for an input that stands for several
        steps.append(step)
    report: dict[str, Any] = {"run_ids": [r["run_id"] for r in runs], "steps": steps,
                              "note": "only the responses of these steps are compared; error responses can carry "
                                      "their own changing fields (a request counter), so include a rejected input"}
    if project.mapper_id:
        symbols = [project.map_raws([s["raw"] for s in r["steps"]]) for r in runs]
        report["mapper_stable"] = all(s == symbols[0] for s in symbols)
        if not report["mapper_stable"]:
            report["mapper_symbols"] = symbols
    return report


def conflict_report(project: Project, conflict: Conflict) -> dict[str, Any]:
    """Align conflicting concrete traces and highlight differences in their inputs and outputs.

    :param project: Project whose store holds the traces.
    :param conflict: Conflict carrying the abstract word and paired run IDs.
    :return: Refinement report describing the disagreement and its likely cause.
    """
    i = len(conflict.inputs) - 1
    sides, runs, raws = [], [], []
    for run_id, sym in ((conflict.known_run, conflict.known), (conflict.observed_run, conflict.observed)):
        run = project.store.run(run_id) if run_id is not None else None
        runs.append(run)
        raw = run["steps"][i]["raw"] if run and len(run["steps"]) > i else None
        raws.append(raw)
        sides.append({"run_id": run_id, "symbol": sym, "raw": _clip(raw)})
    raw_a, raw_b = raws
    # _clip returns the original object when it fits in the report.
    clipped = raw_a is not sides[0]["raw"] or raw_b is not sides[1]["raw"]
    diff: dict[str, Any] = {"raw_diff": None}
    if raw_a is not None and raw_b is not None:
        diff = symbol_diff(project.map_raws, raw_a, raw_b, limit=DIFF_LIMIT if clipped else None)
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
        **diff,
    }
    if classes:
        report["cause"] = "input"
        report["parameter_classes_differ"] = classes
        report["explanation"] = ("The two runs gave the same abstract inputs but chose different parameter classes "
                                 "for them (parameter_classes_differ). The abstract input stands for classes that "
                                 "behave differently.")
        report["next"] = ("Split it: probe(kind='params') shows which classes behave alike, then "
                          "input_partitioning(split=...) groups them. Stored traces are re-abstracted, so nothing is "
                          "re-queried; then start_learning again.")
    else:
        report["cause"] = "output_or_reset"
        report["explanation"] = ("The same abstract input word, with the same parameter classes, produced two "
                                 "different abstract outputs. Either the mapper drops something that matters here, "
                                 "the adapter's concretization differs between runs in a way it does not declare "
                                 "as a parameter, or reset() does not fully restore the initial state.")
        report["next"] = ("Fix the mapper (set_output_mapper), the adapter (set_input_adapter, declaring what varies "
                          "as @action params), or reset; then start_learning again. Stored traces are re-abstracted, "
                          "so nothing is re-queried.")
    return report


def terminal_report(project: Project, detail: dict[str, Any]) -> dict[str, Any]:
    """Report evidence against a mapper's terminal declaration.

    :param project: Project whose store holds the failing run.
    :param detail: Terminal symbol, observed mismatch, and run and input details.
    :return: Refinement report with the input prefix and conflicting observation.
    """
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
                 "(e.g. 'connection closed' from 'no reply yet'); then set_output_mapper and start_learning again. "
                 "Stored traces are re-abstracted, so nothing is re-queried."),
    }


def unbounded_report(detail: dict[str, Any]) -> dict[str, Any]:
    """Report a job stopped because the system was confirmed to count (or nest) without bound while learning.

    :param detail: Hypothesis size at the stop and the growth diagnosis (growth.diagnose).
    :return: Refinement report: the cause (counter or nesting), why there is no finite model, the two fixes, and
        the diagnosis behind it.
    """
    diagnosis = detail["diagnosis"]
    return {"kind": "unbounded_state", "cause": diagnosis["cause"], "states": detail["states"],
            "explanation": f"Learning stopped at {detail['states']} states. " + diagnosis["explanation"],
            "next": diagnosis["next"], "diagnosis": diagnosis}


def _nearest(raws: dict[str, Any]) -> tuple[str, str]:
    """Find the two symbols whose raw observations differ in the fewest fields: what changes between them is what
    the mapper reads.

    :param raws: One raw observation per symbol, at least two.
    :return: The first such pair of symbols.
    """
    best, fewest = None, None
    for pair in itertools.combinations(raws, 2):
        n = sum(1 for _ in itertools.islice(_walk(raws[pair[0]], raws[pair[1]]), fewest))  # stops at the best so far
        if fewest is None or n < fewest:
            best, fewest = pair, n
    return best


def variety_report(view: View, kind: str, detail: dict[str, Any],
                   map_raws: Callable[[list[Any]], list[str]]) -> dict[str, Any]:
    """Explain why the available evidence exceeds a state or output limit.

    :param view: Abstracted observation view.
    :param kind: Refinement reason, either output_variety or state_budget.
    :param detail: Additional evidence such as the allowed limit or hypothesis.
    :param map_raws: The view's mapper over a batch of raw observations, to show what decides each example's symbols.
    :return: Refinement report with examples and suggested investigation.
    """
    ranked = sorted(view.per_input().items(), key=lambda kv: -len(kv[1]))
    shown = {a: syms for a, syms in ranked[:3] if len(syms) > 1}
    raws: dict[tuple[str, str], Any] = {}  # the first raw observation of each symbol of a shown input
    for r in view.runs:
        for inp, sym, raw in zip(r.inputs, r.outputs, r.trace.raws, strict=True):
            if inp in shown:
                raws.setdefault((inp, sym), raw)
        if len(raws) == sum(map(len, shown.values())):
            break
    examples = []
    for a, syms in shown.items():
        x, y = _nearest({sym: raws[a, sym] for sym in syms})
        examples.append({"input": a, "distinct_symbols": len(syms), "symbols": [x, y],
                         **symbol_diff(map_raws, raws[a, x], raws[a, y], limit=DIFF_LIMIT)})
    counts = view.symbol_counts()
    detail = dict(detail)
    bounded_output = detail.get("bounded_output")
    if bounded_output:
        counts.setdefault(bounded_output, 0)
    singletons = sum(1 for n in counts.values() if n == 1)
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
        report["pumps"] = growth.pumps(model)
    # leaked ids, tokens or timestamps show up as symbols seen only once; a counter as a pump chain: a segment whose
    # repetition keeps reaching new states (diagnose_growth confirms it on the system and names what counts)
    chains = [c for c in report.get("pumps", []) if c["tail"] >= growth.SUSPECT]
    leaks = singletons >= max(2, len(counts) // 5)  # ids, tokens or timestamps in the symbols: many seen once
    if bounded_output and counts[bounded_output] == 0 and len(counts) == detail["max_outputs"] + 1:
        return report | {"cause": "output_budget",
                         "explanation": "The output budget also counts the symbol for an input skipped at the bound.",
                         "next": f"Use limits={{'max_outputs': {len(counts)}}} or higher to include that symbol."}
    if leaks:
        report["cause"] = "outputs_too_fine"
        report["explanation"] = (
            "The abstraction is probably too fine: some per-request value (id, token, timestamp, counter, "
            "free-text message) reaches the output symbols, so the learner sees ever new outputs and keeps "
            "splitting states. Unbounded counters (cart size, history length) do the same: map them to classes "
            "(0 / 1 / many) or drop them.")
        report["next"] = ("Use probe(kind='volatility') on a short word to see which fields change between "
                          "identical runs, then fix the mapper (set_output_mapper) and start_learning again.")
    elif kind == "output_variety":
        report["cause"] = "output_budget"
        report["explanation"] = (
            f"{len(counts)} distinct outputs, more than max_outputs ({detail['max_outputs']}), {singletons} of them "
            "seen once: the outputs repeat, so no per-request value (id, token, timestamp) seems to reach them. "
            "Either the feature has this many outputs, or a symbol carries a count that grows as inputs repeat.")
        report["next"] = (
            "Read the symbols with observations(top=None). If one carries a count, map it to a few classes in the "
            "mapper (set_output_mapper): a larger budget only lets it grow. If they are a fixed set, start_learning "
            f"again with limits={{'max_outputs': ...}} above {len(counts)}. Stored traces are reused.")
    elif chains:
        top = chains[0]
        report["cause"] = "unbounded_state"
        report["explanation"] = (
            f"The outputs look stable ({len(counts)} symbols, {singletons} seen only once), yet repeating "
            f"{top['segment']} from {top['access'] or 'the initial state'} reaches {top['length']} distinct states "
            f"in a row (segment outputs {top['segment_outputs']}): the system, as the adapter drives it, probably "
            "counts something without bound"
            + (f", and {top['undone_by']} takes it back one step at a time (balanced push/pop: context-free "
               "behaviour, a stack or a depth)" if top.get("undone_by") else "")
            + ". Learning assumes a finite-state (regular) system; a counter or a stack is not one, so a larger "
            "state budget or a coarser mapper will not converge.")
        report["next"] = (
            "Run diagnose_growth(job_id) to confirm the counter on the system and see which raw field counts. A "
            "counter or stack has two fixes: drop the inputs that drive it, or bound it. Use "
            "start_learning(checks={'bounds': [...]}) when individual inputs determine the count. Otherwise track "
            "the count in the adapter and skip the input past a small bound, then set_input_adapter and "
            "start_learning.")
    else:
        report["cause"] = "budget"
        report["explanation"] = (f"The outputs look stable and no input segment drives a long chain of distinct "
                                 f"states: the system probably has more than {detail.get('max_states')} states.")
        report["next"] = ("start_learning again with a larger limits.max_states, or "
                          "diagnose_growth(job_id, segment=...) with inputs you suspect of counting.")
    return report


def _deepest(model: dict[str, Any], n: int = 3) -> dict[str, Any]:
    """Summarize the longest access words and their repeated input patterns.

    :param model: Serialized hypothesis with access words for its states.
    :param n: Number of deepest access words to inspect.
    :return: Selected words, input frequencies, and repeated segments.
    """
    states = sorted(model["states"], key=lambda st: -len(st["access"]))[:n]
    counts = Counter(a for st in states for a in st["access"])
    repeated: dict[str, int] = {}
    for st in states:
        for seg, k in _runs(st["access"]):
            repeated[seg] = max(repeated.get(seg, 0), k)
    return {"access_words": [st["access"] for st in states], "input_counts": dict(counts.most_common()),
            "repeated": repeated}


def _runs(word: list[str], min_times: int = 3, max_len: int = 3) -> list[tuple[str, int]]:
    """Find short input segments repeated consecutively in a word.

    :param word: Input sequence to inspect.
    :param min_times: Minimum consecutive repetitions.
    :param max_len: Maximum input length of a repeated segment.
    :return: Repeated segments and their observed repetition counts.
    """
    out = []
    length = len(word)
    for size in range(1, max_len + 1):
        if length < size * min_times:
            break
        matches = []
        matched = 0
        required = size * (min_times - 1)
        # Matching the word against its shifted copy gives one extra repeat per full segment.
        for i in range(length - size, -1, -1):
            following = i + size
            matched = matched + 1 if following < length and word[i] == word[following] else 0
            if matched >= required:
                matches.append((" ".join(word[i:i + size]), 1 + matched // size))
        out.extend(reversed(matches))
    return out


def probe_params(project: Project, text: str, prefixes: list[list[str]] | None = None,
                 suffixes: list[list[str]] | None = None) -> dict[str, Any]:
    """Compare concrete parameter choices in fixed prefix and suffix contexts.

    :param project: Project used to run the experiment.
    :param text: Input symbol or action whose classes should be compared.
    :param prefixes: Optional words used to reach the state under test.
    :param suffixes: Optional words used to observe behavior after the input.
    :return: Per-class runs and a proposed grouping by observed behavior.
    """
    ab = project.input_abstraction()
    action, combos = ab.resolve(text)
    if action not in ab.params:
        raise ValueError(f"{action!r} has no parameter classes; actions with parameters: {sorted(ab.params)}")
    prefixes, suffixes = prefixes or [[]], suffixes or [[]]
    if len(combos) * len(prefixes) * len(suffixes) > 200:
        raise ValueError("more than 200 runs: use fewer prefixes or suffixes")
    mapper = project.mapper_id is not None
    contexts = [(pre, suf, [ab.parse(a, project.rng) for a in pre], [ab.parse(a, project.rng) for a in suf])
                for pre in prefixes for suf in suffixes]
    table, groups = [], {}
    for combo in combos:
        sig = []
        for pre, suf, before, after in contexts:
            res = project.execute(before + [(action, combo)] + after, purpose="probe", abstraction=ab)
            raws = [st["raw"] for st in res["steps"][len(pre):]]
            if res["status"] != "complete":
                out: Any = f"error: {str(res['error']).splitlines()[0]}"
            else:
                out = project.map_raws(raws) if mapper else [_clip(r, 300) for r in raws]
            sig.append(json.dumps(out))
            row = {"prefix": pre, "input": concrete_name(action, combo), "suffix": suf,
                   "outputs": out, "run_id": res["run_id"]}
            for field, word, steps in (("prefix", pre, before), ("suffix", suf, after)):
                sent = [concrete_name(*step) for step in steps]
                if sent != list(word):  # an input that stands for several classes: the one drawn, same for all rows
                    row[f"{field}_sent"] = sent
            table.append(row)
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
                    f"Pass suggested_groups (renamed as you like) to input_partitioning(split={text!r}, groups=...). "
                    "Each combination ran once per context: if the system may be nondeterministic, probe again "
                    "before you split."))
                + (" Behaviour is compared through the current mapper: classes it maps alike are grouped, even if "
                   "the system treats them differently in what the mapper leaves out, such as a stored size."
                   if mapper else " Outputs are raw: no mapper is set yet."),
    }
