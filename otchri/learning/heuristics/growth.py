"""Why a hypothesis keeps growing: find the input segment that counts, confirm it on the system, name what counts.

Learning assumes a finite-state (regular) system. A system that counts without bound (one value up per repetition
of some input segment v) has no finite model: every repetition is a new state, and the hypothesis grows with the
state budget. Such a counter shows up in a hypothesis as a pump chain: from some state q (access word u), the
states reached by u, u·v, u·v·v, ... are all distinct. Shortest access words hide the repetition (they are shortest
paths, and the segment is often interleaved with other inputs), so chains are searched in the transition graph.

Four steps:
  pumps     (no queries) for candidate segments v, the longest chain of distinct states that repeating v drives;
  confirm   (queries) whether the system tells u·v^k apart from u·v^(k+1) beyond what the hypothesis has seen,
            with the hypothesis's separating suffixes, extended where they grow with k;
  fields    which numeric raw fields, or differences of two, change steadily with k (what is being counted), and
            whether the output symbols follow them;
  nesting   whether another segment w takes the count back step by step (u·v^k·w^k behaves like u): balanced,
            context-free behaviour (a stack or a depth) rather than a plain counter.

The confirmation is a finite probe. It can find evidence of continued counting, but a system with a higher
limit can give the same answers. For behavior that depends on a genuinely unbounded count, drop the inputs
that drive it or bound the count.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from otchri.analysis.model import model_from_dict
from otchri.learning.heuristics.bounds import Bounds

MAX_SEGMENT = 8  # longest arbitrary substring sampled from the deepest access words
DEEPEST = 10  # access words the candidate segments are taken from
DEFAULT_MAX_QUERIES = 300  # words a counter confirmation may run: diagnose_growth's and a job's default
SUSPECT = 5  # a chain whose tail (new states before it loops) is at least this long is a counter candidate
MAX_K = 40  # most repetitions tried on the system


class _Graph:
    """A serialized hypothesis as integer tables: delta[state][input] = (output, successor)."""

    def __init__(self, model: dict[str, Any]):
        """Index a model snapshot.

        :param model: Serialized hypothesis (model_to_dict).
        :return: None.
        """
        self.model = model
        self._machine: Any = None  # AALpy machine, built when a separating word is first needed
        self.ids = [st["id"] for st in model["states"]]
        index = {sid: i for i, sid in enumerate(self.ids)}
        self.access = [list(st["access"]) for st in model["states"]]
        self.inputs = list(model["inputs"])
        self.delta: list[dict[str, tuple[str, int]]] = [{} for _ in self.ids]
        for t in model["transitions"]:
            self.delta[index[t["src"]]][t["input"]] = (t["output"], index[t["dst"]])

    def run(self, q: int, word: list[str] | tuple[str, ...]) -> tuple[list[str], int]:
        """Follow a word from a state.

        :param q: Start state index.
        :param word: Input word.
        :return: Outputs and the state reached.
        """
        outs = []
        for a in word:
            o, q = self.delta[q][a]
            outs.append(o)
        return outs, q

    def separate(self, p: int, q: int) -> list[str] | None:
        """Shortest input word on which two states give different outputs (AALpy's breadth-first search).

        :param p: First state index.
        :param q: Second state index.
        :return: The separating word, or None when the states are equivalent.
        """
        if self._machine is None:
            self._machine = model_from_dict(self.model)
            self._states = {st.state_id: st for st in self._machine.states}
        a, b = self._states[self.ids[p]], self._states[self.ids[q]]
        return self._machine.find_distinguishing_seq(a, b, self.inputs)


def _short_words(inputs: list[str]) -> list[tuple[str, ...]]:
    """Every input, then every pair of inputs.

    :param inputs: Input alphabet.
    :return: Words of length one and two.
    """
    return [(a,) for a in inputs] + [(a, b) for a in inputs for b in inputs]


def _canonical(seg: tuple[str, ...]) -> tuple[str, ...] | None:
    """The least rotation of a primitive segment; None for a power of a shorter one (that one is tried instead).

    :param seg: Input segment.
    :return: Canonical rotation or None.
    """
    n = len(seg)
    for d in range(1, n):
        if n % d == 0 and seg == seg[:d] * (n // d):
            return None
    return min(seg[i:] + seg[:i] for i in range(n))


def _candidates(g: _Graph) -> set[tuple[str, ...]]:
    """Sample short segments and explicit repetitions from the deepest access words.

    :param g: Indexed hypothesis.
    :return: Canonical candidate segments.
    """
    raw = set(_short_words(g.inputs))
    for word in sorted(g.access, key=len, reverse=True)[:DEEPEST]:
        for size in range(1, MAX_SEGMENT + 1):
            raw.update(tuple(word[i:i + size]) for i in range(len(word) - size + 1))
        # A tandem repeat at the end exposes a longer candidate without scanning every long substring.
        for size in range(1, len(word) // 2 + 1):
            if word[-1] == word[-size - 1] and word[-size:] == word[-2 * size:-size]:
                if size > MAX_SEGMENT:
                    raw.add(tuple(word[-size:]))
                break
    return {c for s in raw if (c := _canonical(s)) is not None}


def _rho(f: list[int]) -> tuple[list[int], list[int]]:
    """Tail and cycle length of every state under a state map (iterate f until a state repeats).

    :param f: Successor of each state under one repetition of the segment.
    :return: Tail lengths and cycle lengths per state.
    """
    n = len(f)
    tail, cyc = [-1] * n, [0] * n
    for s in range(n):
        if tail[s] >= 0:
            continue
        path, pos, x = [], {}, s
        while tail[x] < 0 and x not in pos:
            pos[x] = len(path)
            path.append(x)
            x = f[x]
        if tail[x] < 0:  # a new cycle, entered at x
            i = pos[x]
            for y in path[i:]:
                tail[y], cyc[y] = 0, len(path) - i
            path = path[:i]
        for y in reversed(path):
            tail[y], cyc[y] = tail[f[y]] + 1, cyc[f[y]]
    return tail, cyc


def _chain(g: _Graph, seg: tuple[str, ...], q: int) -> dict[str, Any]:
    """Describe the pump chain of a segment from a state.

    :param g: Indexed hypothesis.
    :param seg: Pumped segment.
    :param q: Start state index.
    :return: Chain states, tail and cycle lengths, and the segment's outputs along it.
    """
    seen, states, outs = {}, [], []
    while q not in seen:
        seen[q] = len(states)
        states.append(q)
        o, q = g.run(q, seg)
        outs.append(" ".join(o))
    tail = seen[q]
    return {"states": states, "tail": tail, "cycle": len(states) - tail, "outputs": outs}


def _undo(g: _Graph, states: list[int], seg: tuple[str, ...]) -> list[str] | None:
    """A segment that walks a pump chain back (pop after push): from chain state k it reaches state k-1.

    :param g: Indexed hypothesis.
    :param states: The chain's states, in pumping order.
    :param seg: The pumped segment.
    :return: The shortest undoing segment (one input or two), or None.
    """
    if len(states) < 3:
        return None
    best, score = None, 1
    for w in _short_words(g.inputs):
        if w == seg:
            continue
        hits = sum(g.run(states[k], w)[1] == states[k - 1] for k in range(1, len(states)))
        if hits > score and hits >= (len(states) - 1) // 2:
            best, score = list(w), hits
    return best


def _pumps(g: _Graph, top: int, segments: list[list[str]] | None) -> list[tuple[tuple[str, ...], int, dict]]:
    """The segments whose repetition drives the longest chains of distinct states, as indices.

    :param g: Indexed hypothesis.
    :param top: Number of chains to keep.
    :param segments: Segments to try instead of the automatic candidates.
    :return: (segment, start state index, chain) per chain, longest tail first.
    """
    if segments:
        unknown = sorted({a for seg in segments for a in seg} - set(g.inputs))
        if unknown:
            raise ValueError(f"inputs outside the hypothesis alphabet: {unknown}")
    cands = {tuple(s) for s in segments} if segments else _candidates(g)
    best: list[tuple[tuple[int, int, int, int], tuple[str, ...], int]] = []
    for seg in cands:
        f = [g.run(q, seg)[1] for q in range(len(g.ids))]
        tail, cyc = _rho(f)
        # a counter cut off by the hypothesis is a long tail (new states, then a loop); a pure cycle is periodic
        q = min(range(len(f)), key=lambda q: (-tail[q], len(g.access[q]), -cyc[q]))
        if tail[q] < 2 and not segments:
            continue
        best.append(((-tail[q], len(g.access[q]), len(seg), -cyc[q]), seg, q))  # ties: nearest the start
    best.sort()
    return [(seg, q, _chain(g, seg, q)) for _, seg, q in best[:top]]


def _describe(g: _Graph, seg: tuple[str, ...], q: int, ch: dict[str, Any]) -> dict[str, Any]:
    """A pump chain for reports.

    :param g: Indexed hypothesis.
    :param seg: Pumped segment.
    :param q: Start state index.
    :param ch: The chain (_chain).
    :return: Segment, start state and access word, length, tail, cycle, chain states, whether the segment's
        outputs stay the same along the chain (a hidden counter) or change (a visible one), and the undoing segment.
    """
    steady = len(set(ch["outputs"][1:])) <= 1
    return {"segment": list(seg), "start": g.ids[q], "access": g.access[q], "length": len(ch["states"]),
            "tail": ch["tail"], "cycle": ch["cycle"], "chain": [g.ids[s] for s in ch["states"]],
            "segment_outputs": "steady" if steady else "changing", "outputs_along": ch["outputs"][:6],
            "undone_by": _undo(g, ch["states"], seg)}


def pumps(model: dict[str, Any], top: int = 3, segments: list[list[str]] | None = None) -> list[dict[str, Any]]:
    """Find the segments whose repetition drives the longest chains of distinct states (no queries).

    :param model: Serialized hypothesis.
    :param top: Number of chains to report.
    :param segments: Segments to try instead of the automatic candidates.
    :return: Chains, longest tail first (_describe).
    """
    g = _Graph(model)
    return [_describe(g, *found) for found in _pumps(g, top, segments)]


def counting(history: list[dict[tuple[str, ...], int]], rounds: int) -> list[tuple[tuple[str, ...], list[int]]]:
    """Segments whose pump chain grew in each of the last hypotheses: the model is counting them.

    How many states a hypothesis gains in a round says little (KV adds a few, L# many); a chain that gets longer
    every round is what a count looks like.

    :param history: Pump chain tails by segment, one entry per hypothesis, oldest first.
    :param rounds: Hypotheses in a row over which the chain must grow.
    :return: Each such segment with its tails over those rounds, longest current tail first.
    """
    if len(history) < rounds:
        return []
    window = history[-rounds:]
    found = []
    for seg, tail in window[-1].items():
        tails = [h[seg] for h in window if seg in h]
        if tail >= SUSPECT and len(tails) == rounds and all(b > a for a, b in zip(tails, tails[1:], strict=False)):
            found.append((seg, tails))
    return sorted(found, key=lambda st: -st[1][-1])


def _extend(d_prev: list[str], d_last: list[str], max_insert: int = 6) -> tuple[list[str], list[str], list[str]] | None:
    """Recognize a separating suffix that grows by one inserted block per repetition (x·w^k·y).

    :param d_prev: Suffix separating the chain's last-but-one pair.
    :param d_last: Suffix separating the chain's last pair.
    :param max_insert: Longest inserted block.
    :return: (x, w, y) with d_last = x·w·y and d_prev = x·y, or None.
    """
    extra = len(d_last) - len(d_prev)
    if not 0 < extra <= max_insert:
        return None
    for i in range(len(d_prev) + 1):
        if d_last[:i] == d_prev[:i] and d_last[i + extra:] == d_prev[i:]:
            return d_last[:i], d_last[i:i + extra], d_last[i + extra:]
    return None


def _flatten(raw: Any, prefix: str = "", out: dict[str, float] | None = None, depth: int = 6) -> dict[str, float]:
    """Numeric leaves of a JSON observation, by path (booleans excluded).

    :param raw: Raw observation.
    :param prefix: Path so far.
    :param out: Accumulator.
    :param depth: Remaining nesting depth.
    :return: Path to number.
    """
    out = {} if out is None else out
    if isinstance(raw, bool) or depth < 0:
        return out
    if isinstance(raw, (int, float)):
        out[prefix or "<root>"] = raw
    elif isinstance(raw, dict):
        for k, v in raw.items():
            _flatten(v, f"{prefix}.{k}" if prefix else str(k), out, depth - 1)
    elif isinstance(raw, list):
        for i, v in enumerate(raw[:50]):
            _flatten(v, f"{prefix}[{i}]", out, depth - 1)
    return out


def _period(observations: list[Any]) -> int | None:
    """Find a recurring pattern in the observations across repetition counts.

    :param observations: Raw values or separating output witnesses, by repetition count.
    :return: Smallest period seen repeating in full at least once, or None.
    """
    keys = [json.dumps(r, sort_keys=True, default=str) for r in observations]
    if len(set(keys)) < 2:
        return None  # nothing visible changes: the raw observations cannot tell a period from a hidden counter
    for p in range(1, len(keys) // 2 + 1):
        if all(keys[i] == keys[i - p] for i in range(p, len(keys))):
            return p
    return None


def _steady(xs: list[float]) -> bool:
    """Whether a series only ever moves one way and is still moving in its second half (it counts, perhaps once
    every few repetitions, rather than settling).

    :param xs: Values by repetition count.
    :return: True for a monotone series with at least three values that has not levelled off.
    """
    diffs = [b - a for a, b in zip(xs, xs[1:], strict=False)]
    if len(set(xs)) < 3 or not (all(d >= 0 for d in diffs) or all(d <= 0 for d in diffs)):
        return False
    return xs[len(xs) // 2] != xs[-1]


def counting_fields(raws: list[Any], symbols: list[str], top: int = 6) -> dict[str, Any]:
    """Numeric raw fields, and differences of two, that keep changing one way with the repetition count.

    Fields with the same series are one entry. A difference of two fields is reported when it counts and the two
    fields either both count, at different rates (one falls behind the other), or neither counts alone.

    :param raws: Raw observation after u·v^k, by k.
    :param symbols: Output symbol at the same step, by k.
    :param top: Most entries to report.
    :return: Counting fields with their series, and whether the output symbols follow the count.
    """
    flat = [_flatten(r) for r in raws]
    common = [p for p in flat[0] if all(p in f for f in flat)] if flat else []
    varying = {p: s for p in common if len(set(s := [f[p] for f in flat])) > 1}
    steady = {p: _steady(ser) for p, ser in varying.items()}
    groups: dict[tuple[float, ...], list[str]] = {}
    for p, ser in varying.items():
        if steady[p]:
            groups.setdefault(tuple(ser), []).append(p)
    found = [{"field": " = ".join(names[:4]) + (f" (+{len(names) - 4} more)" if len(names) > 4 else ""),
              "values": list(ser)} for ser, names in groups.items()]
    pairs: dict[tuple[float, ...], str] = {}
    names = sorted(varying)
    for i, x in enumerate(names):
        for y in names[i + 1:]:
            if steady[x] != steady[y]:
                continue  # a count minus a small varying value: the count itself, already reported
            diff = tuple(a - b for a, b in zip(varying[x], varying[y], strict=True))
            if _steady(list(diff)) and diff not in groups and diff not in pairs:
                pairs[diff] = f"{x} - {y}"
    found += [{"field": f, "values": list(d)} for d, f in pairs.items()]
    tail = symbols[2:]
    follow = ("hidden" if len(set(tail)) <= 1 else
              "visible" if len(set(symbols)) == len(symbols) else "partly visible")
    return {"fields": found[:top], "fields_found": len(found), "symbols": follow}


def diagnose(model: dict[str, Any], run: Callable[[list[str]], tuple[list[str], list[Any]] | None],
             segment: list[str] | None = None, prefix: list[str] | None = None,
             max_queries: int = DEFAULT_MAX_QUERIES) -> dict[str, Any]:
    """Confirm a counter candidate on the system and name what it counts.

    :param model: Serialized hypothesis.
    :param run: Runs an abstract word on the system: (output symbols, raw observations), or None on failure.
        Every word counts against max_queries, cached or not.
    :param segment: Segment to pump instead of the best automatic candidate.
    :param prefix: Access word to pump from instead of the candidate's.
    :param max_queries: Most words to run.
    :return: Diagnosis: the chain, the confirmation per repetition, counting fields, cause and next step.
    """
    if max_queries < 1:
        raise ValueError("max_queries must be positive")
    g = _Graph(model)
    unknown = sorted(set(prefix or []) - set(g.inputs))
    if unknown:
        raise ValueError(f"inputs outside the hypothesis alphabet: {unknown}")
    found = _pumps(g, 3, [segment] if segment else None)
    if not found:
        return {"cause": "no_pump", "explanation": "No input segment drives a chain of distinct states in the "
                "hypothesis.", "next": "Pass segment= with the inputs you suspect."}
    pumped, q, ch = found[0]
    if prefix is not None:
        q = g.run(0, prefix)[1]
        ch = _chain(g, pumped, q)
    best = _describe(g, pumped, q, ch)
    seg, u, states = best["segment"], list(prefix) if prefix is not None else best["access"], ch["states"]
    seps = [g.separate(a, b) for a, b in zip(states, states[1:], strict=False)]
    seps = [s for s in seps if s]
    # the last pairs' suffixes can be artifacts of where the hypothesis cut the count off: anchor the growth on the
    # last consecutive pair that shows it
    growth, anchor = None, 0
    for i in range(len(seps) - 2, -1, -1):
        if (growth := _extend(seps[i], seps[i + 1])) is not None:
            anchor = i + 1
            break
    length = len(states)
    ran = 0

    def ask(word: list[str]) -> tuple[list[str], list[Any]] | None:
        nonlocal ran
        if ran >= max_queries:
            return None
        ran += 1
        return run(word)

    def suffix_for(k: int) -> list[list[str]]:
        tried = []
        if growth and k > anchor:
            x, w, y = growth
            tried.append(x + w * (k - anchor + 1) + y)
        if k < len(seps) and seps[k] not in tried:
            tried.append(seps[k])
        tried += [s for s in sorted(seps, key=len, reverse=True)[:3] if s not in tried]
        return tried

    k_max = min(MAX_K, max(3 * length, 24))  # beyond the hypothesis, and long enough to see a short period twice
    steps, raws, symbols, witnesses, stopped, error = [], [], [], [], None, None
    for k in range(k_max):
        base = u + seg * k
        separated = None
        for d in suffix_for(k):
            a, b = ask(base + d), ask(base + seg + d)
            if a is None or b is None:
                error = "query budget spent" if ran >= max_queries else "a query failed"
                break
            if not raws and base:
                raws.append(a[1][len(base) - 1])
                symbols.append(a[0][len(base) - 1])
            before, after = a[0][len(base):], b[0][len(base) + len(seg):]
            if before != after:
                i = next(i for i, (x, y) in enumerate(zip(before, after, strict=True)) if x != y)
                witnesses.append((d[:i + 1], before[:i + 1], after[:i + 1]))
                raws.append(b[1][len(base) + len(seg) - 1])
                symbols.append(b[0][len(base) + len(seg) - 1])
                separated = d
                break
        if error:
            break
        steps.append({"k": k, "separated_by": separated})
        if separated is None:
            stopped = k
            break
    confirmed_to = stopped if stopped is not None else len(steps)
    distinct = confirmed_to + 1
    growing = stopped is None and error is None and distinct > length
    pop = best["undone_by"] or (growth[1] if growth else None)
    fields = counting_fields(raws, symbols) if len(raws) >= 3 else {"fields": [], "fields_found": 0,
                                                                    "symbols": "unknown"}
    seen = _period(raws)
    # Raw fields can cycle over a hidden counter, or stay constant over an observable cycle.
    raw_period_refuted = seen is not None and error is None and _period_refuted(ask, u, seg, seen, steps)
    period = None if raw_period_refuted else seen
    period_source = "raw observations"
    if period is None and error is None:
        candidate = _period(witnesses)
        if candidate is not None and candidate != seen and not _period_refuted(ask, u, seg, candidate, steps):
            period, period_source = candidate, "separating outputs"
    balanced = _balanced(ask, u, seg, pop, seps, min(confirmed_to, 10)) if pop and growing and period is None else None
    report: dict[str, Any] = {
        "segment": seg, "access": u, "model_chain": length, "separating_suffixes": seps[:6],
        "suffix_growth": {"prefix": growth[0], "block": growth[1], "suffix": growth[2]} if growth else None,
        "distinct_on_system": distinct, "tried": len(steps), "queries": ran,
        "per_k": steps[-6:], "counting": fields, "undone_by": pop, "balanced": balanced,
        "other_candidates": [_describe(g, *other) for other in found[1:]]}
    if error:
        report["stopped_by"] = error
    if raw_period_refuted:
        report["raw_period_refuted"] = seen
    inputs = sorted(set(seg))
    if period is not None:
        report["cause"] = "periodic"
        report["period"] = period
        report["explanation"] = (
            f"The {period_source} after repeating {seg} come back every {period} repetitions, and the sampled "
            "suffixes did not rule out a cycle.")
        report["next"] = ("Let learning continue or raise max_states to cover the cycle; if the hypothesis keeps "
                          "growing, try the other candidates (segment=).")
    elif growing and balanced and balanced["balanced"]:
        report["cause"] = "nesting"
        report["explanation"] = (
            f"The system distinguished every consecutive pair up to {distinct - 1} repetitions of {seg} from "
            f"{u or 'the initial state'} (the hypothesis has a chain of {length} states), and {pop} undoes them: "
            f"after {seg} k times and {pop} k times the system behaves as before, for every k tried "
            f"(1..{balanced['tried']}). This suggests nesting or a stack with no bound in the tested range.")
        report["next"] = (
            f"Either drop the nesting (leave {inputs} or {sorted(set(pop))} out of the alphabet), or bound "
            f"the depth. {_bound_option(seg, pop)}The adapter can track the depth and skip inputs that "
            "would exceed the chosen limit. Then set_input_adapter and start_learning again.")
    elif growing:
        what = ", ".join(f["field"] for f in fields["fields"][:3]) or "a value the raw observations do not show"
        report["cause"] = "counter"
        report["explanation"] = (
            f"The system distinguished every consecutive pair up to {distinct - 1} repetitions of {seg} from "
            f"{u or 'the initial state'} (the hypothesis has a chain of {length} states). This suggests a counter "
            f"with no bound in the tested range ({what}; the count is {fields['symbols']} in the output symbols).")
        report["next"] = (
            f"Either drop the behaviour that counts (leave {inputs} out of the alphabet, or change how the adapter "
            f"concretizes them so repeating them changes nothing), or bound it. {_bound_option(seg, pop)}"
            f"A count of observed values ({what}) can be bounded in the adapter. Track the count, skip inputs "
            "that would exceed the chosen limit, then set_input_adapter and start_learning again.")
    elif error:
        report["cause"] = "inconclusive"
        report["explanation"] = f"The check of {seg} ended before the planned repetitions finished: {error}."
        report["next"] = "Let learning continue, or run diagnose_growth with a larger query budget."
    elif stopped is not None and stopped < length - 1:
        report["cause"] = "model_ahead"
        report["explanation"] = (f"The system no longer separates {stopped} and {stopped + 1} repetitions of {seg}, "
                                 "although the hypothesis does: the hypothesis may be wrong there, or the separating "
                                 "suffix depends on more than the count.")
        report["next"] = ("Check with run_word and query_model(kind='predict') on the word below; try another "
                          "segment or prefix.")
    elif stopped is not None:
        report["cause"] = "bounded"
        report["explanation"] = (
            f"The tested suffixes stopped distinguishing {seg} after {stopped} repetitions. The count may have "
            "reached a limit, or the suffixes may need to change.")
        report["next"] = ("This segment does not explain the growth; try the other candidates (segment=), or a "
                          "prefix where the count starts elsewhere (prefix=).")
    else:
        report["cause"] = "inconclusive"
        report["explanation"] = f"The check of {seg} did not reach beyond the hypothesis's chain of {length} states."
        report["next"] = "Let learning continue or check another segment (segment=)."
    return report


def _bound_option(up: list[str], down: list[str] | None) -> str:
    """Suggest an input bound when each segment is a single, distinct input.

    :param up: Pumped segment.
    :param down: Segment that counts down, if any.
    :return: Suggested call and when it applies, or an empty string.
    """
    if len(up) != 1 or (down and (len(down) != 1 or up == down)):
        return ""
    spec: dict[str, Any] = {"up": up}
    if down:
        spec["down"] = down
    return (f"Use start_learning(checks={{'bounds': [{json.dumps(spec | {'max': 3})}]}}) if these inputs change "
            "the count by one whenever taken and no other input changes it. ")


def _period_refuted(ask: Callable[[list[str]], tuple[list[str], list[Any]] | None], u: list[str],
                    seg: list[str], period: int, steps: list[dict[str, Any]], checks: int = 3) -> bool:
    """Whether the system tells u·v^k from u·v^(k+period) apart with a suffix that separated k from k+1.

    :param ask: Word runner within the query budget.
    :param u: Access word of the chain's start.
    :param seg: Pumped segment.
    :param period: Period seen in the raw observations.
    :param steps: Per-repetition results of the confirmation, with their separating suffixes.
    :param checks: Most repetition counts to check.
    :return: True when some suffix gives different outputs after k and k+period repetitions.
    """
    separated = [s for s in steps if s["separated_by"] is not None]
    for s in separated[:checks - 1] + separated[-1:]:
        k, d = s["k"], s["separated_by"]
        a, b = ask(u + seg * k + d), ask(u + seg * (k + period) + d)
        if a is None or b is None:
            return False  # out of budget: keep what the raw observations show
        if a[0][len(u) + len(seg) * k:] != b[0][len(u) + len(seg) * (k + period):]:
            return True
    return False


def _balanced(ask: Callable[[list[str]], tuple[list[str], list[Any]] | None], u: list[str], seg: list[str],
              pop: list[str], seps: list[list[str]], k_max: int) -> dict[str, Any] | None:
    """Whether pushing and popping k times restores the outputs on the probes.

    :param ask: Word runner within the query budget.
    :param u: Access word of the chain's start.
    :param seg: Pushing segment.
    :param pop: Popping segment.
    :param seps: Separating suffixes from the hypothesis (used as probes).
    :param k_max: Largest depth to try.
    :return: Per-depth result: balanced (all depths return to the start), the depths tried, the first that did not.
    """
    probes = [seg, pop] + [s for s in seps[:3] if s not in (seg, pop)]
    base = {}
    for p in probes:
        r = ask(u + p)
        if r is None:
            return None
        base[tuple(p)] = r[0][len(u):]
    tried = 0
    for k in range(1, k_max + 1):
        for p in probes:
            word = u + seg * k + pop * k
            r = ask(word + p)
            if r is None:
                return {"balanced": tried >= 2, "tried": tried, "stopped_by": "query budget spent"}
            if r[0][len(word):] != base[tuple(p)]:
                return {"balanced": False, "tried": tried, "differs_at": k, "probe": p}
        tried = k
    return {"balanced": tried >= 2, "tried": tried}


class _Runner:
    """Runs abstract words for diagnose: from stored traces when one covers the word, otherwise on the system. Every
    answer is kept, so a word asked again (the confirmation asks many twice) does not run again."""

    def __init__(self, project: Any, bounds: Bounds | None):
        """Read the project's stored traces once.

        :param project: Project with an adapter and a mapper.
        :param bounds: The job's bounds, if any.
        :return: None.
        """
        view = project.view()
        self.project, self.bounds, self.tree = project, bounds, view.tree
        self.raws = {r.trace.run_id: r.trace.raws for r in view.runs}
        self.terminal = project.terminal_outputs() if bounds else frozenset()
        self.seen: dict[tuple[str, ...], tuple[list[str], list[Any]]] = {}

    def __call__(self, word: list[str]) -> tuple[list[str], list[Any]] | None:
        """Answer a word.

        :param word: Abstract input word.
        :return: Output symbols and raw observations, or None when the run failed.
        """
        key = tuple(word)
        if key not in self.seen:
            got = self._bounded(list(word)) if self.bounds else self._real(list(word))
            if got is None:
                return None
            self.seen[key] = got
        return self.seen[key]

    def _bounded(self, word: list[str]) -> tuple[list[str], list[Any]] | None:
        """Answer a word of the bounded system: inputs not taken are answered as in learning, the raw observation
        staying the previous one (nothing changed).

        :param word: Abstract input word.
        :return: Output symbols and raw observations, or None.
        """
        real, mask = self.bounds.split(word)
        got = self._real(list(real))
        if got is None:
            return None
        raws, it, last = [], iter(got[1]), {}
        for blocked in mask:
            if not blocked:
                last = next(it)
            raws.append(last)
        return Bounds.merge(mask, got[0], self.terminal), raws

    def _real(self, word: list[str]) -> tuple[list[str], list[Any]] | None:
        """Answer a word of the real system, from the stored trace that covers it if there is one.

        :param word: Abstract input word.
        :return: Output symbols and raw observations, or None.
        """
        node, outs = self.tree.root, []
        for a in word:
            node = node.children.get(a)
            if node is None:
                break
            outs.append(node.output)
        else:  # the run that first reached the last node covers the whole word
            raws = self.raws.get(node.run_id)
            if raws is not None and len(raws) >= len(word):
                return outs, list(raws[:len(word)])
        res = self.project.run_word(word, purpose="diagnose")
        if res["status"] != "complete":
            return None
        raws = [st["raw"] for st in res["steps"]]
        return self.project.map_raws(raws), raws


def project_runner(project: Any, bounds: Bounds | None = None) -> _Runner:
    """Run abstract words on a project's target, answering from stored traces when one already covers the word.

    :param project: Project with an adapter and a mapper.
    :param bounds: The job's Bounds, if it had any: inputs not taken are answered as in learning (BOUNDED, or the
        terminal output after one), the raw observation staying the previous one.
    :return: Word runner for diagnose.
    """
    return _Runner(project, bounds)
