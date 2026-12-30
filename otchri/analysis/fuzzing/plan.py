"""Which values to fuzz, and from which states: the tests of one fuzzing plan, in the order they run."""

from __future__ import annotations

import itertools
import json
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from otchri.analysis.model import model_from_dict
from otchri.core.bounds import Bounds
from otchri.core.inputs import Combo, InputAbstraction
from otchri.input_mapper.host import WorkerError, WorkerTimeout

LONG = 1000  # characters the `long` mutation appends

Mutation = tuple[str, Callable[[Any], Any]]
MUTATIONS: dict[str, list[Mutation]] = {
    "str": [("empty", lambda s: ""), ("padded", lambda s: f" {s} "), ("case", lambda s: s.swapcase()),
            ("long", lambda s: s + "x" * LONG), ("unicode", lambda s: s + "é中😀"), ("nul", lambda s: s + "\x00"),
            ("newline", lambda s: s + "\r\nX"), ("special", lambda s: s + "'\"<>;&|%`${}"),
            ("path", lambda s: "../" + s), ("null", lambda s: None)],
    "int": [("zero", lambda n: 0), ("negative", lambda n: -abs(n) or -1), ("plus_one", lambda n: n + 1),
            ("minus_one", lambda n: n - 1), ("int32_max", lambda n: 2**31 - 1), ("int32_overflow", lambda n: 2**31),
            ("int64_overflow", lambda n: 2**63), ("int64_underflow", lambda n: -2**63 - 1),
            ("fraction", lambda n: n + 0.5), ("string", lambda n: str(n)), ("null", lambda n: None)],
    "float": [("zero", lambda x: 0.0), ("negative", lambda x: -abs(x) or -1.0), ("huge", lambda x: 1e308),
              ("tiny", lambda x: 5e-324), ("nan", lambda x: math.nan), ("infinity", lambda x: math.inf),
              ("string", lambda x: str(x)), ("null", lambda x: None)],
    "bool": [("flip", lambda b: not b), ("string", lambda b: str(b).lower()), ("int", lambda b: int(b)),
             ("null", lambda b: None)],
    "null": [("empty_string", lambda v: ""), ("zero", lambda v: 0)],
    "list": [("empty", lambda v: []), ("doubled", lambda v: v + v), ("null_item", lambda v: [*v, None]),
             ("null", lambda v: None)],
    "dict": [("empty", lambda v: {}), ("extra_key", lambda v: {**v, "otchri_extra": "x"}), ("null", lambda v: None)],
}
MUTATION_NAMES = sorted({name for ms in MUTATIONS.values() for name, _ in ms})


def kind_of(value: Any) -> str | None:
    """Name the mutation family for a class value.

    :param value: A concrete class value.
    :return: Key of ``MUTATIONS``, or None for a value no family covers.
    """
    for kind, cls in (("bool", bool), ("int", int), ("float", float), ("str", str), ("list", list), ("dict", dict)):
        if isinstance(value, cls):
            return kind
    return "null" if value is None else None


def mutate(kind: str, name: str, value: Any) -> Any:
    """Apply a mutation.

    :param kind: Mutation family.
    :param name: Mutation name.
    :param value: A class's value.
    :return: The mutated value. Raises OverflowError when the kind cannot represent it.
    """
    return dict(MUTATIONS[kind])[name](value)


def spelling(value: Any) -> str:
    """Compare values by their JSON spelling (NaN included).

    :param value: A JSON value.
    :return: Its canonical spelling.
    """
    return json.dumps(value, sort_keys=True)


def show(value: Any, limit: int = 80) -> str:
    """Spell a value for reports, shortened.

    :param value: A JSON value.
    :param limit: Most characters.
    :return: JSON spelling, cut with a note of the value's length.
    """
    text = json.dumps(value, ensure_ascii=False)
    size = len(value) if isinstance(value, str) else len(text)  # a string's own length, without the quotes
    return text if len(text) <= limit else f"{text[:limit]}… ({size} chars)"


@dataclass
class Spec:
    """What one test fuzzes: an input of the model, one of its parameters, and the value to send."""

    symbol: str
    action: str
    param: str
    cls: str  # the class whose value is replaced, here and at its later uses in the episode
    combo: Combo  # classes of the fuzzed step
    kind: str | None  # mutation family of the class value; None for a value the agent gave
    mutation: str | None  # mutation name; None for a value the agent gave
    value: Any = None  # the value the agent gave

    @property
    def label(self) -> str:
        """Name the fuzzed value: ``class~mutation`` or the given value."""
        return f"{self.cls}~{self.mutation}" if self.mutation else show(self.value, 40)


@dataclass
class Test:
    state: str
    access: list[str]
    spec: Spec


class _Samples:
    """One concrete value of each parameter class."""

    def __init__(self, sample: Callable[[str, str, str], dict[str, Any]], drawn: dict[str, dict[str, Any] | str]):
        """Start with the values that are drawn already.

        :param sample: Draws a concrete value of ``(action, param, class)``.
        :param drawn: The values so far by their class, or the error in place of one; extended in place.
        """
        self.sample, self.drawn = sample, drawn

    def draw(self, action: str, param: str, cls: str) -> dict[str, Any] | str:
        """:return: The value of a class, drawn at its first use, or why it could not be drawn."""
        key = spelling((action, param, cls))
        if key not in self.drawn:
            try:
                self.drawn[key] = self.sample(action, param, cls)
            except (WorkerError, WorkerTimeout) as exc:
                self.drawn[key] = str(exc).partition("\n")[0]
        return self.drawn[key]


def plan(model: dict[str, Any], ab: InputAbstraction, sample: Callable[[str, str, str], dict[str, Any]], *,
         terminal: frozenset[str] = frozenset(), bounds: Bounds | None = None,
         inputs: list[str] | None = None, states: list[str] | None = None,
         mutations: list[str] | None = None, values: dict[str, list[Any]] | None = None,
         samples: dict[str, dict[str, Any] | str] | None = None,
         ) -> tuple[list[Test], dict[str, Any]]:
    """List the tests: every fuzz value of every parametrized input, from every state.

    The given values come first, then the mutations. Every value is sent once, each from the next state, before any
    is sent from a second state: a budget that ends early still covers many values and many states.

    :param model: Persisted model snapshot.
    :param ab: Input abstraction the model's inputs are spelled in.
    :param sample: Draws a concrete value of ``(action, param, class)``.
    :param terminal: Terminal outputs: states reached through one are left out.
    :param bounds: Saved learning bounds. Omit tests whose target input would be blocked.
    :param inputs: Model inputs or actions to fuzz; default every input with parameters.
    :param states: State IDs to fuzz from; default every state.
    :param mutations: Mutation names to use; default all; ``[]`` for only the given values.
    :param values: Extra values to send, by parameter name.
    :param samples: Optional class samples to keep the plan stable across pages.
    :return: Tests in run order, and notes on what was left out.
    """
    _validate(model, ab, inputs, states, mutations, values or {})
    notes: dict[str, Any] = {}
    drawn = _Samples(sample, {} if samples is None else samples)
    given, mutated = _fuzz_values(model, ab, drawn, inputs, mutations, values or {}, notes)
    start_from = _usable_states(model, states, terminal, notes)
    tests = []
    for specs in (given, mutated):
        for shift in range(len(start_from)):
            for i, spec in enumerate(specs):
                state = start_from[(i + shift) % len(start_from)]
                tests.append(Test(state["id"], list(state["access"]), spec))
    if bounds:
        blocked = _blocked_inputs(start_from, {test.spec.symbol for test in tests}, bounds)
        allowed = [test for test in tests if (test.state, test.spec.symbol) not in blocked]
        if len(allowed) != len(tests):
            notes["bounded_tests_skipped"] = len(tests) - len(allowed)
        tests = allowed
    return tests, notes


def _validate(model: dict[str, Any], ab: InputAbstraction, inputs: list[str] | None, states: list[str] | None,
              mutations: list[str] | None, values: dict[str, list[Any]]) -> None:
    """Refuse names that nothing has.

    :param model: Persisted model snapshot.
    :param ab: Input abstraction the model's inputs are spelled in.
    :param inputs: Model inputs or actions to fuzz.
    :param states: States to fuzz from.
    :param mutations: Mutation names.
    :param values: Extra values by parameter name.
    :return: None.
    """
    unknown = sorted(set(mutations or ()) - set(MUTATION_NAMES))
    if unknown:
        raise ValueError(f"unknown mutations {unknown}; mutations: {MUTATION_NAMES}")
    known_params = {param for params in ab.params.values() for param in params}
    if set(values) - known_params:
        raise ValueError(f"no input has parameters {sorted(set(values) - known_params)}; "
                         f"parameters: {sorted(known_params)}")
    names = set(model["inputs"]) | {ab.resolve(symbol)[0] for symbol in model["inputs"]}
    if set(inputs or ()) - names:
        raise ValueError(f"inputs {sorted(set(inputs) - names)} are not in the model; inputs: "
                         f"{sorted(model['inputs'])}")
    unknown = sorted(set(states or ()) - {state["id"] for state in model["states"]})
    if unknown:
        raise ValueError(f"no states {unknown} in the model")


def _fuzz_values(model: dict[str, Any], ab: InputAbstraction, samples: _Samples, inputs: list[str] | None,
                 mutations: list[str] | None, values: dict[str, list[Any]], notes: dict[str, Any]
                 ) -> tuple[list[Spec], list[Spec]]:
    """List the values to send, each with the input and the class it replaces.

    :param model: Persisted model snapshot.
    :param ab: Input abstraction the model's inputs are spelled in.
    :param samples: The classes' own values.
    :param inputs: Model inputs or actions to fuzz; None for all.
    :param mutations: Mutation names to use; None for all.
    :param values: The agent's own values by parameter name.
    :param notes: Notes on what was left out, extended in place.
    :return: The agent's own values, and the mutations in the order to try them.
    """
    given: list[Spec] = []
    # the mutations of each parameter name (inputs of several entities share them), with how often the same mutation
    # of that parameter came before, on another input or class
    mutated: dict[str, list[tuple[int, Spec]]] = {}
    tried: Counter[tuple[str, str]] = Counter()
    for symbol in model["inputs"]:
        action, combos = ab.resolve(symbol)
        if action not in ab.params or (inputs is not None and symbol not in inputs and action not in inputs):
            continue
        for param in sorted(ab.params[action]):
            drawn = {cls: samples.draw(action, param, cls) for cls in ab.params[action][param]}
            in_class = {spelling(one["value"]) for one in drawn.values() if isinstance(one, dict)}
            combo_with: dict[str, Combo] = {}  # the input's first combination with each class
            for combo in combos:
                combo_with.setdefault(combo[param], combo)
            for cls, combo in combo_with.items():
                label = f"{action}.{param}={cls}"
                for kind, name in _mutations_of(drawn[cls], in_class, mutations, label, notes):
                    spec = Spec(symbol, action, param, cls, dict(combo), kind, name)
                    mutated.setdefault(param, []).append((tried[param, name], spec))
                    tried[param, name] += 1
            cls, combo = next(iter(combo_with.items()))
            for value in values.get(param, []):
                if spelling(value) not in in_class:
                    given.append(Spec(symbol, action, param, cls, dict(combo), None, None, value))
    return given, _taking_turns(mutated)


def _mutations_of(drawn: dict[str, Any] | str, in_class: set[str], wanted: list[str] | None, label: str,
                  notes: dict[str, Any]) -> list[tuple[str, str]]:
    """Choose the mutations of a class's value that give a new value.

    :param drawn: The class's value, or why it could not be drawn.
    :param in_class: Spelling of every class's value: a mutation that gives one is no test.
    :param wanted: Mutation names to use; None for all.
    :param label: The class, for the notes.
    :param notes: Notes on what was left out, extended in place.
    :return: Family and name of each.
    """
    if isinstance(drawn, str):
        notes.setdefault("class_value_errors", {})[label] = drawn
        return []
    kind = kind_of(drawn["value"])
    if kind is None:
        notes.setdefault("no_mutations", []).append(label)
        return []
    seen, chosen = set(in_class), []
    for name, _ in MUTATIONS[kind]:
        if wanted is not None and name not in wanted:
            continue
        try:
            key = spelling(mutate(kind, name, drawn["value"]))
        except OverflowError:
            notes.setdefault("unavailable_mutations", []).append(f"{label}~{name}")
            continue
        if key not in seen:
            seen.add(key)
            chosen.append((kind, name))
    return chosen


def _taking_turns(mutated: dict[str, list[tuple[int, Spec]]]) -> list[Spec]:
    """Order the mutations so that none waits for another parameter's.

    :param mutated: Per parameter its mutations, each with how often the same one came before.
    :return: One of each parameter in turn. A parameter's mutations are all tried once before one repeats on another
        input or class.
    """
    streams = []
    for stream in mutated.values():
        streams.append([spec for _, spec in sorted(stream, key=lambda entry: entry[0])])
    return [spec for turn in itertools.zip_longest(*streams) for spec in turn if spec is not None]


def _usable_states(model: dict[str, Any], states: list[str] | None, terminal: frozenset[str],
                   notes: dict[str, Any]) -> list[dict[str, Any]]:
    """Choose the states to fuzz from.

    :param model: Persisted model snapshot.
    :param states: State IDs; None for all.
    :param terminal: Terminal outputs. After one, every later output is the same, so nothing would show.
    :param notes: Notes on what was left out, extended in place.
    :return: The states.
    """
    machine = model_from_dict(model)
    usable = []
    for state in model["states"]:
        if states is not None and state["id"] not in states:
            continue
        outputs = machine.compute_output_seq(machine.initial_state, state["access"])
        if terminal.isdisjoint(outputs):
            usable.append(state)
        else:
            notes.setdefault("terminal_states", []).append(state["id"])
    return usable


def _blocked_inputs(states: list[dict[str, Any]], symbols: set[str], bounds: Bounds) -> set[tuple[str, str]]:
    """Find the inputs that a bound keeps from the system.

    :param states: States of the model.
    :param symbols: Inputs.
    :param bounds: The bounds.
    :return: State ID and input of each.
    """
    blocked = set()
    for state in states:
        tracker = bounds.tracker()
        for letter in state["access"]:
            tracker.blocked(letter)
        blocked.update((state["id"], symbol) for symbol in symbols if bounds.advance(tracker.depth, symbol) is None)
    return blocked
