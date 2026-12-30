"""Bounds: make a counting or nesting system finite by not taking an input past a depth.

A bound ``{"up": [...], "down": [...], "max": N}`` keeps a depth per query: every ``up`` input that is taken adds
one, every ``down`` input takes one away (not below zero). Once the depth is N, an ``up`` input is not taken: it is
answered with BOUNDED without reaching the system, and nothing changes. A counter is a bound without ``down``; a
stack or nesting depth has both. Several bounds may apply at once; an input is not taken when any of its bounds is
full.

The bounded system is the real system behind a filter on words, so stored traces stay what they are: queries on the
real system. A query is filtered (inputs not taken are left out), the rest is answered from stored traces or run,
and BOUNDED is put back in place. Evidence from earlier experiments, bounded or not, answers bounded queries as before.

Bounds count inputs, so they suit plain counters and stacks. A count that depends on observed values (a term, a
lag between two parties) is bounded in the input mapper instead, which knows those values.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

from otchri.core.inputs import split_into

BOUNDED = "(bounded)"


class Bounds:
    """A set of bounds over abstract inputs."""

    def __init__(self, specs: list[dict[str, Any]], alphabet: Sequence[str] | None = None):
        """Validate bounds.

        :param specs: Bounds, each {"up": [inputs], "down": [inputs] (optional), "max": positive int}.
        :param alphabet: Inputs the bounds may name, when known.
        :return: None.
        """
        self.specs = []
        for spec in specs:
            unknown_keys = set(spec) - {"up", "down", "max"}
            if unknown_keys:
                raise ValueError(f"a bound has keys up, down and max, not {sorted(unknown_keys)}")
            up, down, top = spec.get("up", []), spec.get("down", []), spec.get("max")
            for name, inputs in (("up", up), ("down", down)):
                if not isinstance(inputs, list) or any(not isinstance(a, str) for a in inputs):
                    raise ValueError(f"a bound's {name!r} must be a list of input names")
                if len(inputs) != len(set(inputs)):
                    raise ValueError(f"a bound's {name!r} contains duplicate inputs")
            if not up:
                raise ValueError("a bound needs at least one 'up' input")
            if not isinstance(top, int) or isinstance(top, bool) or top < 1:
                raise ValueError(f"a bound's 'max' must be a positive integer, not {top!r}")
            if set(up) & set(down):
                raise ValueError(f"inputs {sorted(set(up) & set(down))} are both 'up' and 'down'")
            if alphabet is not None:
                unknown = sorted((set(up) | set(down)) - set(alphabet))
                if unknown:
                    raise ValueError(f"the bound names inputs outside the alphabet: {unknown}"
                                     f"{split_into(unknown, alphabet)}; the alphabet is {sorted(alphabet)}")
            self.specs.append({"up": list(up), "down": list(down), "max": top})
        # per input, the bounds it moves (+1 up, -1 down); trackers read this instead of scanning the specs
        self.limits = [s["max"] for s in self.specs]
        self.initial_depth = (0,) * len(self.limits)
        self.effects: dict[str, list[tuple[int, int]]] = {}
        for i, s in enumerate(self.specs):
            for a in s["up"]:
                self.effects.setdefault(a, []).append((i, 1))
            for a in s["down"]:
                self.effects.setdefault(a, []).append((i, -1))

    def advance(self, depth: tuple[int, ...], letter: str) -> tuple[int, ...] | None:
        """Return the depths after taking an input, or None if the input is blocked."""
        effects = self.effects.get(letter)
        if not effects:
            return depth
        updated = list(depth)
        for i, step in effects:
            if step > 0 and depth[i] >= self.limits[i]:
                return None
            updated[i] = max(0, depth[i] + step)
        return tuple(updated)

    def tracker(self) -> Tracker:
        """Start counting a new query.

        :return: A tracker at depth zero.
        """
        return Tracker(self)

    def mask(self, word: Sequence[str]) -> list[bool]:
        """Which inputs of a word are not taken.

        :param word: Abstract input word.
        :return: True at each input that is not taken.
        """
        t = self.tracker()
        return [t.blocked(a) for a in word]

    def split(self, word: Sequence[str]) -> tuple[tuple[str, ...], list[bool]]:
        """The word the real system sees (the inputs that are taken), and the mask that gives it.

        :param word: Abstract input word.
        :return: Its taken inputs in order, and True at each input that is not taken.
        """
        mask = self.mask(word)
        return tuple(taken(word, mask)), mask

    def prefix_length(self, word: Sequence[str]) -> int:
        """Length of a real trace's prefix before the first input this bound would skip.

        :param word: Abstract inputs of the stored trace.
        :return: Number of steps that can seed the bounded learner.
        """
        tracker = self.tracker()
        return next((i for i, a in enumerate(word) if tracker.blocked(a)), len(word))

    @staticmethod
    def merge(mask: Sequence[bool], real_outputs: Sequence[str], terminal: Collection[str] = ()) -> list[str]:
        """Put BOUNDED back in place among the real system's outputs; once a terminal output has been seen, an
        input that is not taken answers it instead (nothing follows a terminal output).

        :param mask: The word's mask (split or mask).
        :param real_outputs: Outputs of its taken inputs (a prefix of them is fine).
        :param terminal: Output symbols declared absorbing.
        :return: Outputs for the word, as long as the real outputs reach.
        """
        out, it, dead = [], iter(real_outputs), None
        for blocked in mask:
            if blocked:
                out.append(not_taken(dead))
                continue
            nxt = next(it, None)
            if nxt is None:
                break
            out.append(nxt)
            if dead is None and nxt in terminal:
                dead = nxt
        return out

    def describe(self) -> list[str]:
        """Human-readable bounds, for reports.

        :return: One line per bound.
        """
        return [f"{s['up']} taken at most {s['max']} deep" + (f" ({s['down']} take one back)" if s["down"] else "")
                for s in self.specs]


def taken(seq: Sequence[Any], mask: Sequence[bool]) -> list[Any]:
    """The items of a sequence at the inputs that are taken.

    :param seq: Inputs or outputs of a word.
    :param mask: The word's mask.
    :return: The items where the mask is False.
    """
    return [x for x, b in zip(seq, mask, strict=True) if not b]


def not_taken(dead: str | None) -> str:
    """The output of an input that is not taken.

    :param dead: Terminal output seen earlier in the query, if any.
    :return: That terminal output, or BOUNDED.
    """
    return dead if dead is not None else BOUNDED


class Tracker:
    """Depths of one query, input by input."""

    def __init__(self, bounds: Bounds):
        """Start at depth zero.

        :param bounds: Validated bounds.
        :return: None.
        """
        self.bounds = bounds
        self.depth = bounds.initial_depth

    def blocked(self, letter: str) -> bool:
        """Account for the next input.

        :param letter: Abstract input.
        :return: True when it is not taken and the depths stay the same.
        """
        updated = self.bounds.advance(self.depth, letter)
        if updated is None:
            return True
        self.depth = updated
        return False
