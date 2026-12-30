"""Evidence for abstraction refinement: what the agent is shown when the abstraction breaks.

Three situations, each turned into a report built from stored concrete traces:
  conflict        the same abstract input word gave two abstract outputs: input classes that behave differently, a
                  modelling problem or the system's own nondeterminism (which ``determinism`` tells apart by
                  replaying the queries);
  output_variety  too many distinct output symbols: an id, timestamp or counter leaked in (most seen once), or a
                  feature with more outputs than the budget (they repeat);
  state_budget    the hypothesis outgrew the state budget: outputs too fine (symbols seen only once), a system that
                  counts without bound (a pump chain: repeating a segment keeps reaching new states), or a small budget.

A conflict whose two queries chose different parameter classes for the same abstract input points at the input
side, once both queries repeat their outputs: that input stands for classes that behave differently and should be split
(``input_partitioning``).

Two raw observations behind two symbols are shown by the changes that decide the symbol: each changed field whose
value alone changes what the output mapper gives either observation. Fields the output mapper ignores are only counted.
"""

from __future__ import annotations

import itertools
from collections import Counter
from collections.abc import Callable
from typing import Any

from otchri.core.obstree import Conflict
from otchri.core.project.project import Project
from otchri.core.project.view import View
from otchri.learning.growth import growth
from otchri.learning.refinement.raw_diff import DIFF_LIMIT, clip, symbol_diff, walk


def _conflict_side(project: Project, query_id: int | None, symbol: str, step: int
                   ) -> tuple[dict[str, Any] | None, Any, dict[str, Any]]:
    """Read one of the two queries of a conflict.

    :param project: Project whose store holds the query.
    :param query_id: The query, if known.
    :param symbol: Its output at the conflict.
    :param step: Step of the conflict.
    :return: The query, its raw observation at the conflict, and both as the report shows them.
    """
    query = project.store.query(query_id) if query_id is not None else None
    raw = query["steps"][step]["raw"] if query and len(query["steps"]) > step else None
    return query, raw, {"query_id": query_id, "symbol": symbol, "raw": clip(raw)}


def _different_classes(conflict: Conflict, query_a: dict[str, Any], query_b: dict[str, Any]) -> list[dict[str, Any]]:
    """:return: The steps of a conflict at which its two queries sent different parameter classes."""
    different = []
    for step, letter in enumerate(conflict.inputs):
        a, b = query_a["steps"][step].get("params", {}), query_b["steps"][step].get("params", {})
        if a != b:
            different.append({"step": step, "input": letter, "a": a, "b": b})
    return different


def conflict_report(project: Project, conflict: Conflict) -> dict[str, Any]:
    """Align conflicting concrete traces and highlight differences in their inputs and outputs.

    :param project: Project whose store holds the traces.
    :param conflict: Conflict carrying the abstract word and paired query IDs.
    :return: Refinement report describing the disagreement and its likely cause.
    """
    step = len(conflict.inputs) - 1
    query_a, raw_a, side_a = _conflict_side(project, conflict.known_query, conflict.known, step)
    query_b, raw_b, side_b = _conflict_side(project, conflict.observed_query, conflict.observed, step)
    diff: dict[str, Any] = {"raw_diff": None}
    if raw_a is not None and raw_b is not None:
        # clip returns the original object when it fits in the report.
        clipped = raw_a is not side_a["raw"] or raw_b is not side_b["raw"]
        diff = symbol_diff(project.map_raws, raw_a, raw_b, limit=DIFF_LIMIT if clipped else None)
    report = {"kind": "conflict", "inputs": list(conflict.inputs), "step": step, "a": side_a, "b": side_b, **diff}
    classes = _different_classes(conflict, query_a, query_b) if query_a and query_b else []
    if classes:
        report["cause"] = "input"
        report["parameter_classes_differ"] = classes
        report["explanation"] = ("The two queries gave the same abstract inputs but chose different parameter classes "
                                 "for them (parameter_classes_differ). The abstract input stands for classes that "
                                 "behave differently.")
        report["next"] = ("Split it: probe(kind='params') shows which classes behave alike, then "
                          "input_partitioning(split=...) groups them. Stored traces are re-abstracted, so nothing is "
                          "re-queried; then start_learning again.")
    else:
        report["cause"] = "output_or_reset"
        report["explanation"] = (
            "The same abstract input word, with the same parameter classes, produced two "
            "different abstract outputs. Either the output mapper drops something that matters here, "
            "the input mapper's concretization differs between queries in a way it does not declare "
            "as a parameter, or reset() does not fully restore the initial state."
        )
        report["next"] = (
            "Fix the output mapper (set_output_mapper), the input mapper (set_input_mapper, declaring what varies "
            "as @action params), or reset; then start_learning again. Stored traces are re-abstracted, "
            "so nothing is re-queried."
        )
    return report


def terminal_report(project: Project, detail: dict[str, Any]) -> dict[str, Any]:
    """Report evidence against an output mapper's terminal declaration.

    :param project: Project whose store holds the failing query.
    :param detail: Terminal symbol, observed mismatch, and query and input details.
    :return: Refinement report with the input prefix and conflicting observation.
    """
    query_id = detail.get("query_id", detail.get("observed_query"))
    query = project.store.query(query_id) if query_id is not None else None
    observed = detail["outputs"][-1] if "outputs" in detail else detail["observed"]
    i = len(detail["inputs"]) - 1
    return {
        "kind": "terminal_violation",
        "cause": "output",
        "inputs": detail["inputs"],
        "terminal": detail["terminal"],
        "observed": observed,
        "query_id": query_id,
        "raw": clip(query["steps"][i]["raw"]) if query and len(query["steps"]) > i else None,
        "explanation": (
            f"The output mapper declares {detail['terminal']!r} terminal (TERMINAL): nothing but it can follow. "
            f"Query {query_id} saw {observed!r} after it. Learning would have assumed "
            f"{detail['terminal']!r} there without asking."
        ),
        "next": (
            "Take the symbol out of TERMINAL, or make the output mapper tell the absorbing case apart from the others "
            "(e.g. 'connection closed' from 'no reply yet'); then set_output_mapper and start_learning again. "
            "Stored traces are re-abstracted, so nothing is re-queried."
        ),
    }


def unbounded_report(detail: dict[str, Any]) -> dict[str, Any]:
    """Report an experiment stopped because the system was confirmed to count (or nest) without bound while learning.

    :param detail: Hypothesis size at the stop and the growth diagnosis (counter_check.diagnose).
    :return: Refinement report: the cause (counter or nesting), why there is no finite model, the two fixes, and
        the diagnosis behind it.
    """
    diagnosis = detail["diagnosis"]
    return {"kind": "unbounded_state", "cause": diagnosis["cause"], "states": detail["states"],
            "explanation": f"Learning stopped at {detail['states']} states. " + diagnosis["explanation"],
            "next": diagnosis["next"], "diagnosis": diagnosis}


def _nearest(raws: dict[str, Any]) -> tuple[str, str]:
    """Find the two symbols whose raw observations differ in the fewest fields: what changes between them is what
    the output mapper reads.

    :param raws: One raw observation per symbol, at least two.
    :return: The first such pair of symbols.
    """
    best, fewest = None, None
    for pair in itertools.combinations(raws, 2):
        n = sum(1 for _ in itertools.islice(walk(raws[pair[0]], raws[pair[1]]), fewest))  # stops at the best so far
        if fewest is None or n < fewest:
            best, fewest = pair, n
    return best


def variety_report(view: View, kind: str, detail: dict[str, Any],
                   map_raws: Callable[[list[Any]], list[str]]) -> dict[str, Any]:
    """Explain why the available evidence exceeds a state or output limit.

    :param view: Abstracted observation view.
    :param kind: Refinement reason, either output_variety or state_budget.
    :param detail: Additional evidence such as the allowed limit or hypothesis.
    :param map_raws: The view's output mapper over a batch of raw observations, to show what decides each example's
        symbols.
    :return: Refinement report with examples and suggested investigation.
    """
    detail = dict(detail)
    model = detail.pop("model", None)
    counts = view.symbol_counts()
    bounded_output = detail.get("bounded_output")
    if bounded_output:
        counts.setdefault(bounded_output, 0)
    seen_once = sum(1 for times in counts.values() if times == 1)
    ranked = sorted(view.per_input().items(), key=lambda entry: -len(entry[1]))
    report: dict[str, Any] = {
        "kind": kind,
        **detail,
        "distinct_outputs": len(counts),
        "outputs_seen_once": seen_once,
        "symbols_per_input": {letter: len(symbols) for letter, symbols in ranked},
        "examples": _varied_inputs(view, dict(ranked[:3]), map_raws),
    }
    chains = []
    if model:
        report["deepest_states"] = _deepest(model)
        report["pumps"] = growth.pumps(model)
        # a counter shows as a pump chain: a segment whose repetition keeps reaching new states (diagnose_growth
        # confirms it on the system and names what counts)
        chains = [chain for chain in report["pumps"] if chain["tail"] >= growth.SUSPECT]
    if bounded_output and counts[bounded_output] == 0 and len(counts) == detail["max_outputs"] + 1:
        return report | {"cause": "output_budget",
                         "explanation": "The output budget also counts the symbol for an input skipped at the bound.",
                         "next": f"Use limits={{'max_outputs': {len(counts)}}} or higher to include that symbol."}
    if seen_once >= max(2, len(counts) // 5):  # ids, tokens or timestamps in the symbols: many seen once
        return report | _OUTPUTS_TOO_FINE
    if kind == "output_variety":
        return report | _too_many_outputs(len(counts), detail["max_outputs"], seen_once)
    if chains:
        return report | _counting(chains[0], len(counts), seen_once)
    return report | {
        "cause": "budget",
        "explanation": ("The outputs look stable and no input segment drives a long chain of distinct "
                        f"states: the system probably has more than {detail.get('max_states')} states."),
        "next": ("start_learning again with a larger limits.max_states, or "
                 "diagnose_growth(experiment_id, segment=...) with inputs you suspect of counting.")}


_OUTPUTS_TOO_FINE = {
    "cause": "outputs_too_fine",
    "explanation": (
        "The abstraction is probably too fine: some per-request value (id, token, timestamp, counter, "
        "free-text message) reaches the output symbols, so the learner sees ever new outputs and keeps "
        "splitting states. Unbounded counters (cart size, history length) do the same: map them to classes "
        "(0 / 1 / many) or drop them."),
    "next": ("Use probe(kind='volatility') on a short word to see which fields change between "
             "identical queries, then fix the output mapper (set_output_mapper) and start_learning again.")}


def _varied_inputs(view: View, symbols_by_input: dict[str, list[str]], map_raws: Callable[[list[Any]], list[str]]
                   ) -> list[dict[str, Any]]:
    """Show for inputs with several output symbols what tells two of them apart.

    :param view: Abstracted observation view.
    :param symbols_by_input: The inputs to show, with their output symbols.
    :param map_raws: The view's output mapper over a batch of raw observations.
    :return: One example per input that has more than one symbol.
    """
    shown = {letter: symbols for letter, symbols in symbols_by_input.items() if len(symbols) > 1}
    raws: dict[tuple[str, str], Any] = {}  # the first raw observation of each symbol of a shown input
    for query in view.queries:
        for letter, symbol, raw in zip(query.inputs, query.outputs, query.trace.raws, strict=True):
            if letter in shown:
                raws.setdefault((letter, symbol), raw)
    examples = []
    for letter, symbols in shown.items():
        x, y = _nearest({symbol: raws[letter, symbol] for symbol in symbols})
        examples.append({"input": letter, "distinct_symbols": len(symbols), "symbols": [x, y],
                         **symbol_diff(map_raws, raws[letter, x], raws[letter, y], limit=DIFF_LIMIT)})
    return examples


def _too_many_outputs(outputs: int, max_outputs: int, seen_once: int) -> dict[str, str]:
    """Explain more outputs than allowed when they repeat.

    :param outputs: Number of distinct outputs.
    :param max_outputs: The limit.
    :param seen_once: Number of outputs seen only once.
    :return: Cause, explanation and next step.
    """
    return {
        "cause": "output_budget",
        "explanation": (
            f"{outputs} distinct outputs, more than max_outputs ({max_outputs}), {seen_once} of them "
            "seen once: the outputs repeat, so no per-request value (id, token, timestamp) seems to reach them. "
            "Either the feature has this many outputs, or a symbol carries a count that grows as inputs repeat."),
        "next": (
            "Read the symbols with observations(top=None). If one carries a count, map it to a few classes in the "
            "output mapper (set_output_mapper): a larger budget only lets it grow. If they are a fixed set, "
            "start_learning "
            f"again with limits={{'max_outputs': ...}} above {outputs}. Stored traces are reused.")}


def _counting(chain: dict[str, Any], outputs: int, seen_once: int) -> dict[str, str]:
    """Explain too many states when an input segment drives a long chain of them.

    :param chain: The longest pump chain.
    :param outputs: Number of distinct outputs.
    :param seen_once: Number of outputs seen only once.
    :return: Cause, explanation and next step.
    """
    undone = ""
    if chain.get("undone_by"):
        undone = (f", and {chain['undone_by']} takes it back one step at a time (balanced push/pop: context-free "
                  "behaviour, a stack or a depth)")
    return {
        "cause": "unbounded_state",
        "explanation": (
            f"The outputs look stable ({outputs} symbols, {seen_once} seen only once), yet repeating "
            f"{chain['segment']} from {chain['access'] or 'the initial state'} reaches {chain['length']} distinct "
            f"states in a row (segment outputs {chain['segment_outputs']}): the system, as the input mapper drives it, "
            f"probably counts something without bound{undone}. Learning assumes a finite-state (regular) system; a "
            "counter or a stack is not one, so a larger state budget or a coarser output mapper will not converge."),
        "next": (
            "Run diagnose_growth(experiment_id) to confirm the counter on the system and see which raw field counts. A "
            "counter or stack has two fixes: drop the inputs that drive it, or bound it. Use "
            "start_learning(checks={'bounds': [...]}) when individual inputs determine the count. Otherwise track "
            "the count in the input mapper and skip the input past a small bound, then set_input_mapper and "
            "start_learning.")}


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
        for seg, k in _queries(st["access"]):
            repeated[seg] = max(repeated.get(seg, 0), k)
    return {"access_words": [st["access"] for st in states], "input_counts": dict(counts.most_common()),
            "repeated": repeated}


def _queries(word: list[str], min_times: int = 3, max_len: int = 3) -> list[tuple[str, int]]:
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
