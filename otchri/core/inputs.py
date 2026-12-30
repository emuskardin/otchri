"""Input abstraction: which concrete parameter classes an abstract input stands for.

An input mapper action may declare parameters with named value classes (``qty: one | zero | negative``). A concrete
step is an action plus one class per parameter; the store keeps both. The *partition* says how the class
combinations of each action are grouped into abstract inputs:

- not partitioned (the default): the action is one abstract input, ``add_item``, and every step picks a class
  combination at random. If the classes behave differently, the same abstract word gives different outputs and
  the learner stops with a conflict whose two queries used different classes.
- partitioned: one abstract input per group, ``add_item[valid]``, ``add_item[invalid]``; a step picks a class
  combination at random within its group.

Changing the partition re-abstracts the stored traces (their concrete classes are known) without new queries,
exactly as an output mapper change re-abstracts outputs. This module owns the spelling of inputs: ``add_item`` (coarse),
``add_item[valid]`` (a group) and ``add_item(qty=zero)`` (one concrete combination).
"""

from __future__ import annotations

import itertools
import random
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

Combo = dict[str, str]  # parameter -> class name


@dataclass(frozen=True)
class Scenario:
    """An abstract test word with optional concrete choices at particular positions."""

    inputs: tuple[str, ...]
    choices: dict[int, tuple[tuple[str, Combo], ...]]


_CONCRETE = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s*\((.*)\)\s*$", re.DOTALL)
_GROUP_NAME = re.compile(r"[\w.-]+")


class InputAbstraction:
    def __init__(self, docs: dict[str, str], params: dict[str, dict[str, list[str]]],
                 partition: dict[str, dict[str, Any]] | None = None):
        """Build input symbols and drop partitions incompatible with the current input mapper.

        :param docs: Action descriptions by name.
        :param params: Parameter classes by action and parameter.
        :param partition: Optional groups by action.
        :return: None.
        """
        self.docs = docs  # action -> doc
        self.params = params  # action -> {param: [class names]}, only actions that have parameters
        self.partition: dict[str, dict[str, list[Combo]]] = {}  # action -> {group: combos}
        self.dropped: list[str] = []  # partitioned actions whose groups do not fit this input mapper's classes
        self.fitted: dict[str, list[str]] = {}  # action -> groups made for classes the saved partition lacks
        for action, groups in (partition or {}).items():
            if action not in docs:  # groups of an action this input mapper does not have
                continue
            try:
                self.partition[action] = self._groups(action, groups, self.all_combos(action))
            except ValueError:
                fitted = self._fit(action, groups)
                if fitted is None:
                    self.dropped.append(action)
                else:
                    self.partition[action], self.fitted[action] = fitted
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
        """Resolve an input spelling without drawing parameter classes.

        :param text: Abstract symbol, action name, or concrete spelling such as ``add_item(qty=zero)``.
        :return: Action name and possible class combinations.
        """
        if text in self._combos:
            return self._combos[text]
        if text in self.docs:
            return text, self.all_combos(text)
        m = _CONCRETE.match(text)
        if not m:
            action, _, inner = text.partition("[")
            named = {p: inner.rstrip("]") for p, cs in self.params.get(action, {}).items() if inner.rstrip("]") in cs}
            example = (f"; to choose classes without groups, spell it "
                       f"{concrete_name(action, self.complete(action, named))}" if action in self.params else "")
            raise ValueError(f"unknown input {text!r}; the alphabet is {sorted(self._combos)}{example}")
        action = m.group(1)
        if action not in self.docs:
            raise ValueError(f"unknown action {action!r}; actions: {sorted(self.docs)}")
        combo: Combo = {}
        for part in filter(None, (s.strip() for s in m.group(2).split(","))):
            p, _, c = (x.strip() for x in part.partition("="))
            if "~" in c:
                raise ValueError(f"{text!r}: {c!r} is a fuzzed value, not a class; query_sul(suspected_bug=...) with "
                                 "the fuzz group's suspected bug sends it again")
            if c not in self.params.get(action, {}).get(p, []):
                raise ValueError(f"{text!r}: {p!r} has no class {c!r}; classes: {self.params.get(action, {})}")
            combo[p] = c
        return action, [self.complete(action, combo)]

    def groups_in(self, word: list[str]) -> dict[str, list[Combo]]:
        """The parameter classes behind each input group of a word: the same name can stand for others after a split.

        :param word: Abstract input word.
        :return: Class combinations by group symbol; empty when the word uses no group.
        """
        return {symbol: self.resolve(symbol)[1] for symbol in sorted(set(word)) if symbol.endswith("]")}

    def parse(self, text: str, rng: random.Random) -> tuple[str, Combo]:
        """Select one concrete step for an input.

        :param text: Abstract symbol, action name, or concrete spelling.
        :param rng: Random source for choosing among equivalent combinations.
        :return: Action name and a copy of the selected combination.
        """
        action, combos = self.resolve(text)
        return action, (dict(rng.choice(combos)) if len(combos) > 1 else dict(combos[0]))

    def symbols(self) -> dict[str, str]:
        """Describe the current abstract alphabet.

        :return: Descriptions keyed by abstract symbol, with parameter classes where applicable.
        """
        out = {}
        for sym, (action, combos) in self._combos.items():
            doc = self.docs.get(action, "")
            if action in self.params:
                doc += f" [{_describe(self.params[action], combos)}]"
            out[sym] = doc.strip()
        return out

    def abstract(self, action: str, combo: Combo) -> str:
        """Map a concrete step to its abstract input.

        :param action: Input mapper action name.
        :param combo: Chosen classes by parameter.
        :return: The matching group symbol or the action name.
        """
        return self._symbol.get((action, _key(self.complete(action, combo))), action)

    def complete(self, action: str, combo: Combo) -> Combo:
        """Fill in the first declared class for each omitted parameter.

        :param action: Input mapper action name.
        :param combo: Partial parameter class selection.
        :return: The class for every parameter of the action.
        """
        return {p: combo.get(p, classes[0]) for p, classes in self.params.get(action, {}).items()}

    def all_combos(self, action: str) -> list[Combo]:
        """Enumerate the Cartesian product of an action's parameter classes.

        :param action: Input mapper action name.
        :return: All combinations, including one empty combination for an unparameterized action.
        """
        ps = self.params.get(action, {})
        names = sorted(ps)
        return [dict(zip(names, values, strict=True)) for values in itertools.product(*(ps[p] for p in names))]

    # -- refinement ----------------------------------------------------------------------------------------------
    def split(self, text: str, groups: dict[str, Any] | None) -> dict[str, Any]:
        """Move the selected combinations into new groups and keep the remaining groups.

        :param text: Input symbol, action name, or concrete spelling to subdivide.
        :param groups: Group definitions, or ``None`` to create one per combination.
        :return: The proposed partition.
        """
        action, combos = self.resolve(text)
        if action not in self.params:
            raise ValueError(f"{action!r} has no parameter classes to split on; actions with parameters: "
                             f"{sorted(self.params)}. Declare them with @action(params=...) in the input mapper.")
        if groups is None or groups == {}:
            groups = {combo_name(c): [c] for c in combos}
        return self._regroup(action, combos, self._groups(action, groups, combos))

    def merge(self, texts: list[str], name: str | None = None) -> dict[str, Any]:
        """Group the selected combinations from one action and restore a coarse input when they cover it.

        :param texts: Input spellings to merge.
        :param name: Optional name for the merged group.
        :return: The proposed partition.
        """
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

    def _fit(self, action: str, groups: Any) -> tuple[dict[str, list[Combo]], list[str]] | None:
        """Fit groups saved under another input mapper version to this one's classes: classes it no longer has leave
        their group, and each class the groups do not cover gets a group of its own.

        :param action: Input mapper action name.
        :param groups: Saved groups, by name, as lists of class combinations.
        :return: The fitted groups and the names of the new ones, or None when they cannot be fitted.
        """
        ps = self.params.get(action, {})
        if not ps or not isinstance(groups, dict) or not all(isinstance(g, list) for g in groups.values()):
            return None
        valid = {_key(c) for c in self.all_combos(action)}
        out: dict[str, list[Combo]] = {}
        seen: set[tuple] = set()
        for name, combos in groups.items():
            kept = []
            for c in combos:
                if isinstance(c, dict) and set(c) <= set(ps):
                    full = self.complete(action, c)
                    if _key(full) in valid and _key(full) not in seen:
                        seen.add(_key(full))
                        kept.append(full)
            if kept:
                out[name] = kept
        new = []
        for c in self.all_combos(action):
            if _key(c) not in seen:
                name = combo_name(c)
                if name in out:
                    return None
                out[name] = [c]
                new.append(name)
        return (out, new) if len(out) > 1 else None

    def _regroup(self, action: str, taken: list[Combo], new: dict[str, list[Combo]]) -> dict[str, Any]:
        """Move selected combinations between groups and validate complete, disjoint coverage.

        :param action: Action whose groups are changing.
        :param taken: Combinations being moved.
        :param new: Replacement groups for those combinations.
        :return: The proposed partition.
        """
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
        """Replace one action's groups in a copy of the partition.

        :param action: Action whose groups are changing.
        :param groups: Replacement groups, or an empty mapping for a coarse action.
        :return: The revised partition.
        """
        out = {a: g for a, g in self.partition.items() if a != action}
        if groups:
            out[action] = groups
        return out

    def _groups(self, action: str, groups: dict[str, Any], cover: list[Combo]) -> dict[str, list[Combo]]:
        """Expand and validate a disjoint cover of the requested combinations.

        :param action: Input mapper action name.
        :param groups: Class filters or explicit combinations keyed by group name.
        :param cover: Exactly the combinations that this grouping must cover.
        :return: Expanded combinations keyed by group name.
        """
        if not isinstance(groups, dict):
            raise ValueError(f"{action!r} groups must be an object keyed by group name")
        out, seen = {}, {}
        for name, spec in groups.items():
            if not isinstance(name, str) or not _GROUP_NAME.fullmatch(name):
                raise ValueError(f"group name {name!r}: use letters, digits, _ . -")
            out[name] = self._expand(action, name, spec)
            if not out[name]:
                raise ValueError(f"group {name!r} of {action!r} has no class combinations")
            for c in out[name]:
                k = _key(c)
                if k in seen:
                    raise ValueError(f"classes {c} are in both {seen[k]!r} and {name!r}")
                seen[k] = name
        want = {_key(c) for c in cover}
        if set(seen) != want:
            missing = sorted((dict(k) for k in want - set(seen)), key=str)
            extra = sorted((dict(k) for k in set(seen) - want), key=str)
            parts = []
            if missing:
                parts.append(f"no group has {len(missing)} combination(s) of the classes being split: {missing}")
            if extra:
                parts.append(f"{len(extra)} combination(s) are not among them: {extra}")
            ps = self.params.get(action, {})
            left_out = {name: sorted(set(ps) - set(c)) for name, spec in groups.items() if isinstance(spec, list)
                        for c in spec if set(ps) - set(c)}
            hint = ""
            if left_out:
                name, params = next(iter(left_out.items()))
                hint = (f". A combination in a list names one class of every parameter: group {name!r} left out "
                        f"{params}, which take their first class. For every class of a parameter, give the group as "
                        f"an object, such as {{{', '.join(repr(q) + ': [...]' for q in ps)}}}")
            raise ValueError("every combination of the classes being split must be in exactly one group: "
                             + "; ".join(parts) + hint)
        return out

    def _expand(self, action: str, name: str, spec: Any) -> list[Combo]:
        """Expand a group definition for an action.

        :param action: Input mapper action name.
        :param name: Group name used in shape errors.
        :param spec: Class filters or a list of explicit combinations.
        :return: The concrete combinations in the group.
        """
        ps = self.params.get(action, {})
        if isinstance(spec, list):
            out = []
            for c in spec:
                if not isinstance(c, dict):
                    raise ValueError(f"group {name!r}: each combination must be an object mapping "
                                     "parameters to class names")
                full = self.complete(action, c)
                if set(c) - set(ps) or any(full[p] not in ps[p] for p in ps):
                    raise ValueError(f"{action!r}: {c} is not a combination of its classes {ps}")
                out.append(full)
            return out
        if not isinstance(spec, dict):
            raise ValueError(f"group {name!r}: give a parameter-to-classes object or a list of combinations")
        unknown = sorted(set(spec) - set(ps))
        if unknown:
            raise ValueError(f"{action!r} has no parameters {unknown}; parameters: {ps}")
        for p, classes in spec.items():
            if not isinstance(classes, list) or not all(isinstance(c, str) for c in classes):
                raise ValueError(f"group {name!r}: {p!r} must be a list of class names")
            bad = [c for c in classes if c not in ps[p]]
            if bad:
                raise ValueError(f"{action!r}.{p} has no classes {bad}; classes: {ps[p]}")
        return [c for c in self.all_combos(action) if all(c[p] in spec[p] for p in spec)]


def unknown_inputs(unknown: list[str], inputs: Iterable[str]) -> str:
    """Say which inputs are unknown, naming the groups of each that is an action split into groups.

    :param unknown: Inputs that are not in the alphabet.
    :param inputs: The current inputs.
    :return: The message.
    """
    inputs = sorted(inputs)
    return f"unknown inputs {unknown}{split_into(unknown, inputs)}; the inputs are {inputs}"


def split_into(names: list[str], inputs: Sequence[str]) -> str:
    """Name the groups of each action that is split, for a message about names that are no inputs any more.

    :param names: The names that are not inputs.
    :param inputs: The current inputs.
    :return: "; <action> is split into <groups>" for each such action, or an empty string.
    """
    groups = {name: sorted(i for i in inputs if i.startswith(f"{name}[")) for name in names}
    return "".join(f"; {name} is split into {', '.join(g)}" for name, g in groups.items() if g)


def combo_name(combo: Combo) -> str:
    """Build a default group label from class names in parameter order.

    :param combo: Chosen classes by parameter.
    :return: The underscore-separated label.
    """
    return "_".join(combo[p] for p in sorted(combo))


def concrete_name(action: str, combo: Combo) -> str:
    """Format a concrete step for ``query_sul`` and reports.

    :param action: Input mapper action name.
    :param combo: Chosen classes by parameter.
    :return: The concrete input spelling.
    """
    return f"{action}({', '.join(f'{p}={c}' for p, c in sorted(combo.items()))})" if combo else action


def _label(text: str, combos: list[Combo]) -> str:
    """Choose a base label for an input being merged.

    :param text: Original input spelling.
    :param combos: Combinations selected by the input.
    :return: The group label, combination label, or original text.
    """
    return text.partition("[")[2].rstrip("]") or (combo_name(combos[0]) if len(combos) == 1 else text)


def _key(combo: Combo) -> tuple[tuple[str, str], ...]:
    """Build a hashable key for a class combination.

    :param combo: Chosen classes by parameter.
    :return: Parameter and class pairs in parameter order.
    """
    return tuple(sorted(combo.items()))


def _describe(params: dict[str, list[str]], combos: list[Combo]) -> str:
    """Summarize the classes present in a group.

    :param params: Declared class names by parameter in display order.
    :param combos: Class combinations covered by the group.
    :return: A compact description for input listings.
    """
    return "; ".join(f"{p}: {', '.join(sorted({c[p] for c in combos}, key=params[p].index))}" for p in sorted(params))
