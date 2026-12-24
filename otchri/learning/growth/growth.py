"""Why a hypothesis keeps growing: find the input segment that counts.

Learning assumes a finite-state (regular) system. A system that counts without bound (one value up per repetition
of some input segment v) has no finite model: every repetition is a new state, and the hypothesis grows with the
state budget. Such a counter shows up in a hypothesis as a pump chain: from some state q (access word u), the
states reached by u, u·v, u·v·v, ... are all distinct. Shortest access words hide the repetition (they are shortest
paths, and the segment is often interleaved with other inputs), so chains are searched in the transition graph.

This module only reads hypotheses. ``counter_check`` confirms a chain on the system and names what counts.
"""

from __future__ import annotations

from typing import Any

from otchri.analysis.model import model_from_dict

MAX_SEGMENT = 8  # longest arbitrary substring sampled from the deepest access words
DEEPEST = 10  # access words the candidate segments are taken from
SUSPECT = 5  # a chain whose tail (new states before it loops) is at least this long is a counter candidate


class Graph:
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


def _candidates(g: Graph) -> set[tuple[str, ...]]:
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


def chain_from(g: Graph, seg: tuple[str, ...], q: int) -> dict[str, Any]:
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


def _undo(g: Graph, states: list[int], seg: tuple[str, ...]) -> list[str] | None:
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


def longest_chains(g: Graph, top: int, segments: list[list[str]] | None) -> list[tuple[tuple[str, ...], int, dict]]:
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
    return [(seg, q, chain_from(g, seg, q)) for _, seg, q in best[:top]]


def describe(g: Graph, seg: tuple[str, ...], q: int, ch: dict[str, Any]) -> dict[str, Any]:
    """A pump chain for reports.

    :param g: Indexed hypothesis.
    :param seg: Pumped segment.
    :param q: Start state index.
    :param ch: The chain (chain_from).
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
    :return: Chains, longest tail first (describe).
    """
    g = Graph(model)
    return [describe(g, *found) for found in longest_chains(g, top, segments)]


def counting(history: list[dict[tuple[str, ...], int]], rounds: int) -> list[tuple[tuple[str, ...], list[int]]]:
    """Segments whose pump chain grew in each of the last hypotheses: the model is counting them.

    How many states a hypothesis gains in a learning round says little (KV adds a few, L# many); a chain that gets
    longer every learning round is what a count looks like.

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
