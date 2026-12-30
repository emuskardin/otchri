"""Confirm on the system that a segment counts, and name what it counts.

Three steps, for a pump chain that ``growth`` found (u its access word, v the segment):
  confirm   whether the system tells u·v^k apart from u·v^(k+1) beyond what the hypothesis has seen,
            with the hypothesis's separating suffixes, extended where they grow with k, and then the last
            repetition from every earlier one: consecutive ones differ in a cycle too;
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
from dataclasses import dataclass, field
from typing import Any

from otchri.learning.growth.counting_fields import counting_fields
from otchri.learning.growth.growth import Graph, chain_from, describe, longest_chains

DEFAULT_MAX_QUERIES = 300  # words a counter confirmation may run: diagnose_growth's and an experiment's default
MAX_K = 40  # most repetitions tried on the system

Answer = tuple[list[str], list[Any]]  # output symbols and raw observations of a word


class _NotAnswered(Exception):
    """A query failed, or the budget is used up."""


class _Questions:
    """Asks the system words, each only once, within a budget."""

    def __init__(self, run: Callable[[list[str]], Answer | None], max_queries: int):
        """Start with the whole budget.

        :param run: Runs a word on the system; None when that failed.
        :param max_queries: Most different words to run.
        """
        self.run, self.max_queries = run, max_queries
        self.answers: dict[tuple[str, ...], Answer | None] = {}

    def __call__(self, word: list[str]) -> Answer:
        """Answer a word.

        :param word: Abstract input word.
        :return: Its answer. Raises _NotAnswered with the reason when there is none.
        """
        key = tuple(word)
        if key not in self.answers:
            if len(self.answers) >= self.max_queries:
                raise _NotAnswered("query budget spent")
            self.answers[key] = self.run(word)
        answer = self.answers[key]
        if answer is None:
            raise _NotAnswered("query budget spent" if len(self.answers) >= self.max_queries else "a query failed")
        return answer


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


class _Suffixes:
    """Words that tell k repetitions of a segment from k+gap: read off the hypothesis, and extended beyond it when they
    grow with k."""

    def __init__(self, g: Graph, states: list[int], gap: int):
        """Separate the states of a pump chain that are ``gap`` repetitions apart.

        :param g: Hypothesis.
        :param states: States of the chain, by repetition count.
        :param gap: How many repetitions apart.
        :return: None.
        """
        found = [g.separate(a, b) for a, b in zip(states, states[gap:], strict=False)]
        self.known = [suffix for suffix in found if suffix]
        # the last pairs' suffixes can be artifacts of where the hypothesis cut the count off: anchor the growth on
        # the last consecutive pair that shows it
        self.growth, self.anchor = None, 0
        for i in range(len(self.known) - 2, -1, -1):
            if (growth := _extend(self.known[i], self.known[i + 1])) is not None:
                self.growth, self.anchor = growth, i + 1
                break

    def at(self, k: int) -> list[list[str]]:
        """The suffixes to try after k repetitions, the most promising first.

        :param k: Repetition count.
        :return: Different suffixes.
        """
        tried = []
        if self.growth and k > self.anchor:
            x, w, y = self.growth
            tried.append(x + w * (k - self.anchor + 1) + y)
        if k < len(self.known) and self.known[k] not in tried:
            tried.append(self.known[k])
        return tried + [s for s in sorted(self.known, key=len, reverse=True)[:3] if s not in tried]


# -- on the system ----------------------------------------------------------------------------------------------------
@dataclass
class _Repetitions:
    """What repeating a segment showed on the system."""

    separated_by: list[list[str] | None] = field(default_factory=list)  # by count: what told it from the next one
    raws: list[Any] = field(default_factory=list)  # the observation after each count
    symbols: list[str] = field(default_factory=list)  # and its output symbol
    stopped_by: str | None = None  # why not every count was tried

    @property
    def looks_the_same_after(self) -> int | None:
        """The count from which on one more repetition changes nothing, or None."""
        if self.separated_by and self.separated_by[-1] is None:
            return len(self.separated_by) - 1
        return None

    @property
    def told_apart(self) -> int:
        """How many repetitions each changed something."""
        return len([suffix for suffix in self.separated_by if suffix is not None])

    def observed(self, answer: Answer, steps: int) -> None:
        """Keep the observation after the first steps of a word."""
        symbols, raws = answer
        self.raws.append(raws[steps - 1])
        self.symbols.append(symbols[steps - 1])


def _repeat(ask: _Questions, access: list[str], segment: list[str], suffixes: _Suffixes, times: int) -> _Repetitions:
    """Repeat a segment for as long as the system tells each count from the next one.

    :param ask: Asks the system.
    :param access: Access word of the chain's start.
    :param segment: Pumped segment.
    :param suffixes: What can tell two counts apart.
    :param times: Most repetitions.
    :return: What it showed.
    """
    out = _Repetitions()
    for k in range(times):
        here, further = access + segment * k, access + segment * (k + 1)
        separated_by = None
        for suffix in suffixes.at(k):
            try:
                after_here, after_further = ask(here + suffix), ask(further + suffix)
            except _NotAnswered as exc:
                out.stopped_by = str(exc)
                return out
            if here and not out.raws:
                out.observed(after_here, len(here))
            if after_here[0][len(here):] != after_further[0][len(further):]:
                out.observed(after_further, len(further))
                separated_by = suffix
                break
        out.separated_by.append(separated_by)
        if separated_by is None:
            break
    return out


def _cycle(ask: _Questions, g: Graph, states: list[int], access: list[str], segment: list[str],
           consecutive: list[list[str]]) -> int | None:
    """Look for an earlier repetition count after which the system behaves as after the last one.

    If the last one differs from all earlier ones, all of them differ from each other: were two of them the same
    state, repeating the segment from both would make the last one the same as an earlier one.

    :param ask: Asks the system. Raises _NotAnswered when it cannot.
    :param g: Hypothesis.
    :param states: States of its pump chain, by repetition count.
    :param access: Access word of the chain's start.
    :param segment: Pumped segment.
    :param consecutive: For each repetition count but the last, the suffix that told it from the next one.
    :return: How many repetitions the cycle has, or None when there is none.
    """
    last = len(consecutive)
    useful: list[_Suffixes] = []  # what told counts apart that the consecutive suffixes did not, latest first
    for k in range(last - 2, -1, -1):  # the last two are told apart already
        here, end = access + segment * k, access + segment * last
        to_try = [consecutive[k]]
        for suffixes in useful:
            to_try += suffixes.at(k)
        if _differ(ask, here, end, to_try):
            continue
        wider = _Suffixes(g, states, last - k)  # an output that alternates hides a count from the suffixes above
        if not _differ(ask, here, end, wider.at(k)):
            return last - k
        useful.insert(0, wider)
    return None


def _differ(ask: _Questions, a: list[str], b: list[str], suffixes: list[list[str]]) -> bool:
    """Whether the system answers one of the suffixes differently after two words.

    :param ask: Asks the system. Raises _NotAnswered when it cannot.
    :param a: First word.
    :param b: Second word.
    :param suffixes: Suffixes to try.
    :return: True or False.
    """
    return any(ask(a + suffix)[0][len(a):] != ask(b + suffix)[0][len(b):] for suffix in suffixes)


def _balanced(ask: _Questions, access: list[str], push: list[str], pop: list[str], suffixes: list[list[str]],
              deepest: int) -> dict[str, Any] | None:
    """Whether pushing and popping equally often restores the outputs on the probes.

    :param ask: Asks the system.
    :param access: Access word of the chain's start.
    :param push: Pushing segment.
    :param pop: Popping segment.
    :param suffixes: Separating suffixes from the hypothesis (used as probes).
    :param deepest: Largest depth to try.
    :return: Whether all depths return to the start, the depths tried, and the first that did not. None when the start
        itself could not be probed.
    """
    probes = [push, pop] + [suffix for suffix in suffixes[:3] if suffix not in (push, pop)]
    try:
        at_start = [ask(access + probe)[0][len(access):] for probe in probes]
    except _NotAnswered:
        return None
    tried = 0
    try:
        for depth in range(1, deepest + 1):
            word = access + push * depth + pop * depth
            for probe, expected in zip(probes, at_start, strict=True):
                if ask(word + probe)[0][len(word):] != expected:
                    return {"balanced": False, "tried": tried, "differs_at": depth, "probe": probe}
            tried = depth
    except _NotAnswered:
        return {"balanced": tried >= 2, "tried": tried, "stopped_by": "query budget spent"}
    return {"balanced": tried >= 2, "tried": tried}


# -- the diagnosis ----------------------------------------------------------------------------------------------------
def diagnose(model: dict[str, Any], run: Callable[[list[str]], Answer | None], segment: list[str] | None = None,
             prefix: list[str] | None = None, max_queries: int = DEFAULT_MAX_QUERIES) -> dict[str, Any]:
    """Confirm a counter candidate on the system and name what it counts.

    :param model: Serialized hypothesis.
    :param run: Runs an abstract word on the system: (output symbols, raw observations), or None on failure.
        Every different word counts against max_queries, stored or not.
    :param segment: Segment to pump instead of the best automatic candidate.
    :param prefix: Access word to pump from instead of the candidate's.
    :param max_queries: Most words to run.
    :return: Diagnosis: the chain, the confirmation per repetition, counting fields, cause and next step.
    """
    if max_queries < 1:
        raise ValueError("max_queries must be positive")
    g = Graph(model)
    unknown = sorted(set(prefix or []) - set(g.inputs))
    if unknown:
        raise ValueError(f"inputs outside the hypothesis alphabet: {unknown}")
    found = longest_chains(g, 3, [segment] if segment else None)
    if not found:
        return {"cause": "no_pump", "explanation": "No input segment drives a chain of distinct states in the "
                "hypothesis.", "next": "Pass segment= with the inputs you suspect."}
    pumped, start, chain = found[0]
    if prefix is not None:
        start = g.run(0, prefix)[1]
        chain = chain_from(g, pumped, start)
    candidate = describe(g, pumped, start, chain)
    access = list(prefix) if prefix is not None else candidate["access"]
    states = chain["states"]

    ask = _Questions(run, max_queries)
    suffixes = _Suffixes(g, states, 1)
    # beyond the hypothesis, and enough to come back in a short cycle
    repeated = _repeat(ask, access, candidate["segment"], suffixes, min(MAX_K, max(3 * len(states), 24)))
    check = _Check(candidate["segment"], access, len(states), repeated,
                   undone_by=candidate["undone_by"] or (suffixes.growth[1] if suffixes.growth else None))
    if len(repeated.raws) >= 3:
        check.fields = counting_fields(repeated.raws, repeated.symbols)
    check.look_for_an_end(ask, g, states, suffixes.known)
    growth = dict(zip(("prefix", "block", "suffix"), suffixes.growth, strict=True)) if suffixes.growth else None
    steps = [{"k": k, "separated_by": suffix} for k, suffix in enumerate(repeated.separated_by)]
    report: dict[str, Any] = {
        "segment": check.segment, "access": access, "model_chain": len(states),
        "separating_suffixes": suffixes.known[:6], "suffix_growth": growth,
        "distinct_on_system": check.distinct, "tried": len(steps), "queries": len(ask.answers),
        "per_k": steps[-6:], "counting": check.fields, "undone_by": check.undone_by, "balanced": check.balanced,
        "other_candidates": [describe(g, *other) for other in found[1:]]}
    if repeated.stopped_by:
        report["stopped_by"] = repeated.stopped_by
    cause, explanation, advice = check.conclusion()
    report["cause"] = cause
    if check.period is not None:
        report["period"] = check.period
    return report | {"explanation": explanation, "next": advice}


@dataclass
class _Check:
    """Everything the check of one segment showed, and what follows from it."""

    segment: list[str]
    access: list[str]
    model_chain: int  # distinct states in the hypothesis
    repeated: _Repetitions
    undone_by: list[str] | None  # segment that may take the count back
    fields: dict[str, Any] = field(
        default_factory=lambda: {"fields": [], "fields_found": 0, "symbols": "unknown"})
    growing: bool = False  # the system went on counting beyond the hypothesis
    period: int | None = None  # after this many repetitions it is back where it was
    balanced: dict[str, Any] | None = None

    @property
    def distinct(self) -> int:
        """How many repetition counts, zero included, the system told from the next one or ended at."""
        return self.repeated.told_apart + 1

    def look_for_an_end(self, ask: _Questions, g: Graph, states: list[int], suffixes: list[list[str]]) -> None:
        """When the system went on counting: is it a cycle, and does another segment take the count back?

        :param ask: Asks the system.
        :param g: Hypothesis.
        :param states: States of the pump chain.
        :param suffixes: Separating suffixes of the hypothesis.
        :return: None.
        """
        repeated = self.repeated
        if repeated.looks_the_same_after is not None or repeated.stopped_by or self.distinct <= self.model_chain:
            return
        try:
            self.period = _cycle(ask, g, states, self.access, self.segment, repeated.separated_by)
        except _NotAnswered as exc:
            repeated.stopped_by = str(exc)
            return
        self.growing = self.period is None
        if self.growing and self.undone_by:
            self.balanced = _balanced(ask, self.access, self.segment, self.undone_by, suffixes,
                                      min(repeated.told_apart, 10))

    def conclusion(self) -> tuple[str, str, str]:
        """:return: The cause, its explanation, and what to do."""
        seg, same_after = self.segment, self.repeated.looks_the_same_after
        if self.period is not None:
            tried = len(self.repeated.separated_by)
            return ("periodic",
                    f"The system answered every tested suffix alike after {tried - self.period} and {tried} "
                    f"repetitions of {seg}. This suggests a cycle of {self.period} repetitions, not a count.",
                    "Let learning continue or raise max_states to cover the cycle; if the hypothesis keeps "
                    "growing, try the other candidates (segment=).")
        if self.growing and self.balanced and self.balanced["balanced"]:
            return self._nesting()
        if self.growing:
            return self._counter()
        if self.repeated.stopped_by:
            return ("inconclusive",
                    f"The check of {seg} ended before the planned repetitions finished: {self.repeated.stopped_by}.",
                    "Let learning continue, or run diagnose_growth with a larger query budget.")
        if same_after is None:
            return ("inconclusive",
                    f"The check of {seg} did not reach beyond the hypothesis's chain of {self.model_chain} states.",
                    "Let learning continue or check another segment (segment=).")
        if same_after < self.model_chain - 1:
            return ("model_ahead",
                    f"The system no longer separates {same_after} and {same_after + 1} repetitions of {seg}, "
                    "although the hypothesis does: the hypothesis may be wrong there, or the separating "
                    "suffix depends on more than the count.",
                    "Check with query_sul and query_model(kind='predict') on the word below; try another "
                    "segment or prefix.")
        return ("bounded",
                f"The tested suffixes stopped distinguishing {seg} after {same_after} repetitions. The count may have "
                "reached a limit, or the suffixes may need to change.",
                "This segment does not explain the growth; try the other candidates (segment=), or a "
                "prefix where the count starts elsewhere (prefix=).")

    def _told_apart(self) -> str:
        """:return: What the system did, as both kinds of unbounded growth start with it."""
        return (f"The system distinguished every consecutive pair up to {self.distinct - 1} repetitions of "
                f"{self.segment} from {self.access or 'the initial state'} (the hypothesis has a chain of "
                f"{self.model_chain} states)")

    def _nesting(self) -> tuple[str, str, str]:
        """:return: The conclusion for a count that another segment takes back."""
        seg, pop = self.segment, self.undone_by
        return ("nesting",
                f"{self._told_apart()}, and {pop} undoes them: "
                f"after {seg} k times and {pop} k times the system behaves as before, for every k tried "
                f"(1..{self.balanced['tried']}). This suggests nesting or a stack with no bound in the tested range.",
                f"Either drop the nesting (leave {sorted(set(seg))} or {sorted(set(pop))} out of the alphabet), or "
                f"bound the depth. {_bound_option(seg, pop)}The input mapper can track the depth and skip inputs that "
                "would exceed the chosen limit. Then set_input_mapper and start_learning again.")

    def _counter(self) -> tuple[str, str, str]:
        """:return: The conclusion for a count that nothing takes back."""
        named = ", ".join(entry["field"] for entry in self.fields["fields"][:3])
        what = named or "a value the raw observations do not show"
        return ("counter",
                f"{self._told_apart()}. This suggests a counter "
                f"with no bound in the tested range ({what}; the count is {self.fields['symbols']} in the output "
                "symbols).",
                f"Either drop the behaviour that counts (leave {sorted(set(self.segment))} out of the alphabet, or "
                "change how the input mapper concretizes them so repeating them changes nothing), or bound it. "
                f"{_bound_option(self.segment, self.undone_by)}"
                f"A count of observed values ({what}) can be bounded in the input mapper. Track the count, skip inputs "
                "that would exceed the chosen limit, then set_input_mapper and start_learning again.")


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
