"""Input abstraction: which concrete parameter classes an abstract input stands for.

An adapter action may declare parameters with named value classes (``qty: one | zero | negative``). A concrete
step is an action plus one class per parameter; the store keeps both. The *partition* says how the class
combinations of each action are grouped into abstract inputs:

- not partitioned (the default): the action is one abstract input, ``add_item``, and every step picks a class
  combination at random. If the classes behave differently, the same abstract word gives different outputs and
  the learner stops with a conflict whose two runs used different classes.
- partitioned: one abstract input per group, ``add_item[valid]``, ``add_item[invalid]``; a step picks a class
  combination at random within its group.

Changing the partition re-abstracts the stored traces (their concrete classes are known) without new queries,
exactly as a mapper change re-abstracts outputs. This module owns the spelling of inputs: ``add_item`` (coarse),
``add_item[valid]`` (a group) and ``add_item(qty=zero)`` (one concrete combination).
"""

from __future__ import annotations

import itertools
import random
import re
from typing import Any

Combo = dict[str, str]  # parameter -> class name

_CONCRETE = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s*\((.*)\)\s*$")
_GROUP_NAME = re.compile(r"[\w.-]+")


class InputAbstraction:
    def __init__(self, docs: dict[str, str], params: dict[str, dict[str, list[str]]],
                 partition: dict[str, dict[str, Any]] | None = None):
        self.docs = docs  # action -> doc
        self.params = params  # action -> {param: [class names]}, only actions that have parameters
        self.partition: dict[str, dict[str, list[Combo]]] = {}  # action -> {group: combos}
        self.dropped: list[str] = []  # partitioned actions whose classes this adapter does not have (or not all)
        for action, groups in (partition or {}).items():
            try:
                self.partition[action] = self._groups(action, groups, self.all_combos(action))
            except ValueError:
                self.dropped.append(action)
        self._combos: dict[str, tuple[str, list[Combo]]] = {}  # abstract input -> (action, combos)
        self._symbol: dict[tuple[str, tuple], str] = {}  # (action, combo key) -> abstract input
        for action in docs:
            groups = self.partition.get(action) or {None: self.all_combos(action)}
            for group, combos in groups.items():
                sym = action if group is None else f"{action}[{group}]"
                self._combos[sym] = (action, combos)
                for c in combos:
                    self._symbol[(action, _key(c))] = sym

    # -- spelling ----------------------------------------------------------------------------------------------
    def resolve(self, text: str) -> tuple[str, list[Combo]]:
        """The action and class combinations an input stands for: an abstract input (``add_item``,
        ``add_item[valid]``), an action name (all its classes, even when split), or one concrete combination
        (``add_item(qty=zero)``)."""
        if text in self._combos:
            return self._combos[text]
        if text in self.docs:
            return text, self.all_combos(text)
        m = _CONCRETE.match(text)
        if not m:
            raise ValueError(f"unknown input {text!r}; the alphabet is {sorted(self._combos)}")
        action = m.group(1)
        if action not in self.docs:
            raise ValueError(f"unknown action {action!r}; actions: {sorted(self.docs)}")
        combo: Combo = {}
        for part in filter(None, (s.strip() for s in m.group(2).split(","))):
            p, _, c = (x.strip() for x in part.partition("="))
            if c not in self.params.get(action, {}).get(p, []):
                raise ValueError(f"{text!r}: {p!r} has no class {c!r}; classes: {self.params.get(action, {})}")
            combo[p] = c
        return action, [self.complete(action, combo)]

    def parse(self, text: str, rng: random.Random) -> tuple[str, Combo]:
        """One concrete step for an input: its classes are drawn with ``rng`` when it stands for several."""
        action, combos = self.resolve(text)
        return action, (dict(rng.choice(combos)) if len(combos) > 1 else dict(combos[0]))

    def symbols(self) -> dict[str, str]:
        """Abstract inputs and their docs (with the classes a split input stands for)."""
        out = {}
        for sym, (action, combos) in self._combos.items():
            doc = self.docs.get(action, "")
            if action in self.params:
                doc += f" [{_describe(self.params[action], combos)}]"
            out[sym] = doc.strip()
        return out

    def abstract(self, action: str, combo: Combo) -> str:
        """The abstract input of a concrete step."""
        return self._symbol.get((action, _key(self.complete(action, combo))), action)

    def complete(self, action: str, combo: Combo) -> Combo:
        """Every parameter's class: unchosen parameters take their first class."""
        return {p: combo.get(p, classes[0]) for p, classes in self.params.get(action, {}).items()}

    def all_combos(self, action: str) -> list[Combo]:
        ps = self.params.get(action, {})
        names = sorted(ps)
        return [dict(zip(names, values, strict=True)) for values in itertools.product(*(ps[p] for p in names))]

    # -- refinement ----------------------------------------------------------------------------------------------
    def split(self, text: str, groups: dict[str, Any] | None) -> dict[str, Any]:
        """A new partition in which the abstract input ``text`` is split into ``groups`` (default: one group per
        class combination). Other inputs of the same action keep their groups, minus the combinations split off."""
        action, combos = self.resolve(text)
        if action not in self.params:
            raise ValueError(f"{action!r} has no parameter classes to split on; actions with parameters: "
                             f"{sorted(self.params)}. Declare them with @action(params=...) in the adapter.")
        if not groups:
            groups = {combo_name(c): [c] for c in combos}
        return self._regroup(action, combos, self._groups(action, groups, combos))

    def merge(self, texts: list[str], name: str | None = None) -> dict[str, Any]:
        """A new partition in which the given abstract inputs of one action become one. Merging all of them, or
        naming just the action, makes the action coarse again."""
        resolved = [self.resolve(t) for t in texts]
        actions = {a for a, _ in resolved}
        if len(actions) != 1:
            raise ValueError(f"merge inputs of one action at a time, got {sorted(actions)}")
        action = actions.pop()
        merged = list({_key(c): c for _, cs in resolved for c in cs}.values())
        if len(merged) == len(self.all_combos(action)):
            return self._with(action, {})
        name = name or "-".join(_label(t, cs) for t, (_, cs) in zip(texts, resolved, strict=True))
        return self._regroup(action, merged, self._groups(action, {name: merged}, merged))

    def _regroup(self, action: str, taken: list[Combo], new: dict[str, list[Combo]]) -> dict[str, Any]:
        """The partition with the combinations ``taken`` moved out of ``action``'s groups into the groups ``new``.
        Groups left empty disappear; every combination of the action must still be in exactly one group."""
        gone = {_key(c) for c in taken}
        kept = {g: rest for g, cs in self.partition.get(action, {}).items()
                if (rest := [c for c in cs if _key(c) not in gone])}
        clash = sorted(set(kept) & set(new))
        if clash:
            raise ValueError(f"group names {clash} are already used by {action!r}")
        groups = {**kept, **new}
        try:
            self._groups(action, groups, self.all_combos(action))
        except ValueError as exc:
            raise ValueError(f"{action!r} would no longer be partitioned into whole groups ({exc}); split the "
                             f"coarse input {action!r} itself, or the group the classes belong to") from None
        return self._with(action, groups)

    def _with(self, action: str, groups: dict[str, list[Combo]]) -> dict[str, Any]:
        out = {a: g for a, g in self.partition.items() if a != action}
        if groups:
            out[action] = groups
        return out

    def _groups(self, action: str, groups: dict[str, Any], cover: list[Combo]) -> dict[str, list[Combo]]:
        """Validate ``groups`` (name -> ``{param: [classes]}`` or a list of combinations): every combination in
        ``cover`` in exactly one group, nothing else."""
        out, seen = {}, {}
        for name, spec in groups.items():
            if not _GROUP_NAME.fullmatch(name):
                raise ValueError(f"group name {name!r}: use letters, digits, _ . -")
            out[name] = self._expand(action, spec)
            if not out[name]:
                raise ValueError(f"group {name!r} of {action!r} has no class combinations")
            for c in out[name]:
                k = _key(c)
                if k in seen:
                    raise ValueError(f"classes {c} are in both {seen[k]!r} and {name!r}")
                seen[k] = name
        want = {_key(c) for c in cover}
        if set(seen) != want:
            missing = [dict(k) for k in want - set(seen)]
            extra = [dict(k) for k in set(seen) - want]
            raise ValueError(f"groups must cover exactly the classes being split; missing {missing[:5]}, "
                             f"not part of it {extra[:5]}")
        return out

    def _expand(self, action: str, spec: dict[str, list[str]] | list[Combo]) -> list[Combo]:
        """A group's class combinations: ``{param: [classes]}`` (omitted parameters: all classes), or an explicit
        list of ``{param: class}`` combinations."""
        ps = self.params.get(action, {})
        if isinstance(spec, list):
            out = []
            for c in spec:
                full = self.complete(action, c)
                if set(c) - set(ps) or any(full[p] not in ps[p] for p in ps):
                    raise ValueError(f"{action!r}: {c} is not a combination of its classes {ps}")
                out.append(full)
            return out
        unknown = sorted(set(spec) - set(ps))
        if unknown:
            raise ValueError(f"{action!r} has no parameters {unknown}; parameters: {ps}")
        for p, classes in spec.items():
            bad = [c for c in classes if c not in ps[p]]
            if bad:
                raise ValueError(f"{action!r}.{p} has no classes {bad}; classes: {ps[p]}")
        return [c for c in self.all_combos(action) if all(c[p] in spec[p] for p in spec)]


def combo_name(combo: Combo) -> str:
    return "_".join(combo[p] for p in sorted(combo))


def concrete_name(action: str, combo: Combo) -> str:
    """The run_word spelling of a concrete input, ``add_item(qty=zero)``."""
    return f"{action}({', '.join(f'{p}={c}' for p, c in sorted(combo.items()))})" if combo else action


def _label(text: str, combos: list[Combo]) -> str:
    """A group name for an input being merged: its group, its one class combination, or the text itself."""
    return text.partition("[")[2].rstrip("]") or (combo_name(combos[0]) if len(combos) == 1 else text)


def _key(combo: Combo) -> tuple[tuple[str, str], ...]:
    return tuple(sorted(combo.items()))


def _describe(params: dict[str, list[str]], combos: list[Combo]) -> str:
    return "; ".join(f"{p}: {', '.join(sorted({c[p] for c in combos}, key=params[p].index))}" for p in sorted(params))
