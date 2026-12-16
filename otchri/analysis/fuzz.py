"""Value fuzzing after learning: from every state of a finished model, one parameter value outside its classes.

A test follows a state's access word, sends one input with a value no declared class has (a mutation of a class's
value, or a value the agent gives), then a separating suffix of the model. The value is used consistently for the
whole episode, access word included: every step that uses the same class of the same parameter gets it. Otherwise
the system would see two entities where learning used one (a user connected as ``John``, later ``John\\n``), and the
input semantics between states would break. A divergence can therefore show already in the access word.

For every class the value could stand for, the model predicts the run's outputs. A run that no class predicts is a
deviation: the value needs a class of its own, or the system mishandles it. A value that behaves like another class
(a huge quantity treated as a negative one) is reported too. Fuzz runs are stored with status ``fuzz`` and are never
learning evidence.
"""

from __future__ import annotations

import itertools
import json
import math
import random
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from otchri.adapter.host import AdapterError, AdapterTimeout
from otchri.analysis.model import model_from_dict
from otchri.core.inputs import Combo, InputAbstraction, unknown_inputs
from otchri.core.project import BudgetExceeded
from otchri.learning.heuristics.bounds import Bounds

MAX_RUNS = 500  # most runs one call may make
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


def _kind(value: Any) -> str | None:
    """Name the mutation family for a class value.

    :param value: A concrete class value.
    :return: Key of ``MUTATIONS``, or None for a value no family covers.
    """
    for kind, cls in (("bool", bool), ("int", int), ("float", float), ("str", str), ("list", list), ("dict", dict)):
        if isinstance(value, cls):
            return kind
    return "null" if value is None else None


def _mutation(kind: str, name: str) -> Callable[[Any], Any]:
    """Look up a mutation function.

    :param kind: Mutation family.
    :param name: Mutation name.
    :return: The function.
    """
    return dict(MUTATIONS[kind])[name]


def _key(value: Any) -> str:
    """Compare values by their JSON spelling (NaN included).

    :param value: A JSON value.
    :return: Its canonical spelling.
    """
    return json.dumps(value, sort_keys=True)


def _show(value: Any, limit: int = 80) -> str:
    """Spell a value for reports, shortened.

    :param value: A JSON value.
    :param limit: Most characters.
    :return: JSON spelling, cut with a note of the value's length.
    """
    text = json.dumps(value, ensure_ascii=False)
    size = len(value) if isinstance(value, str) else len(text)  # a string's own length, without the quotes
    return text if len(text) <= limit else f"{text[:limit]}… ({size} chars)"


@dataclass
class _Spec:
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
        return f"{self.cls}~{self.mutation}" if self.mutation else _show(self.value, 40)


@dataclass
class _Test:
    state: str
    access: list[str]
    spec: _Spec


def plan(model: dict[str, Any], ab: InputAbstraction, sample: Callable[[str, str, str], dict[str, Any]], *,
         terminal: frozenset[str] = frozenset(), bounds: Bounds | None = None,
         inputs: list[str] | None = None, states: list[str] | None = None,
         mutations: list[str] | None = None, values: dict[str, list[Any]] | None = None,
         samples: dict[str, dict[str, Any] | str] | None = None,
         ) -> tuple[list[_Test], dict[str, Any]]:
    """List the tests: every fuzz value of every parametrized input, from every state.

    The given values come first, then the mutations. The parameters take turns by name, so none waits for another's
    mutations, and each mutation of a parameter is tried once before it repeats on another input (inputs of
    several entities share parameter names) or class. Every value is sent once, each from the next state, before
    any is sent from a second state: a budget that ends early still covers many values and many states.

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
    unknown = sorted(set(mutations or ()) - set(MUTATION_NAMES))
    if unknown:
        raise ValueError(f"unknown mutations {unknown}; mutations: {MUTATION_NAMES}")
    known_params = {p for ps in ab.params.values() for p in ps}
    if values and set(values) - known_params:
        raise ValueError(f"no input has parameters {sorted(set(values) - known_params)}; "
                         f"parameters: {sorted(known_params)}")
    if inputs is not None:
        names = set(model["inputs"]) | {ab.resolve(a)[0] for a in model["inputs"]}
        if set(inputs) - names:
            raise ValueError(f"inputs {sorted(set(inputs) - names)} are not in the model; inputs: "
                             f"{sorted(model['inputs'])}")
    notes: dict[str, Any] = {}
    if samples is None:
        samples = {}

    def draw(action: str, param: str, cls: str) -> dict[str, Any] | str:
        key = _key((action, param, cls))
        if key not in samples:
            try:
                samples[key] = sample(action, param, cls)
            except (AdapterError, AdapterTimeout) as exc:
                samples[key] = str(exc).partition("\n")[0]
        return samples[key]

    # the mutations of each parameter name (inputs of several entities share them), with how often the same mutation
    # of that parameter came before, on another input or class
    streams: dict[str, list[tuple[int, _Spec]]] = {}
    tried: Counter[tuple[str, str]] = Counter()
    given: list[_Spec] = []  # the agent's own values: every state gets them before any mutation
    for symbol in model["inputs"]:
        action, combos = ab.resolve(symbol)
        if action not in ab.params or (inputs is not None and symbol not in inputs and action not in inputs):
            continue
        for param in sorted(ab.params[action]):
            classes = list(dict.fromkeys(c[param] for c in combos))
            in_class = set()
            for cls in ab.params[action][param]:
                drawn = draw(action, param, cls)
                if isinstance(drawn, dict):
                    in_class.add(_key(drawn["value"]))
            for cls in classes:
                combo = next(c for c in combos if c[param] == cls)
                drawn = draw(action, param, cls)
                if isinstance(drawn, str):
                    notes.setdefault("class_value_errors", {})[f"{action}.{param}={cls}"] = drawn
                    continue
                kind = _kind(drawn["value"])
                if kind is None:
                    notes.setdefault("no_mutations", []).append(f"{action}.{param}={cls}")
                    continue
                seen = set(in_class)
                for name, fn in MUTATIONS[kind]:
                    if mutations is not None and name not in mutations:
                        continue
                    try:
                        key = _key(fn(drawn["value"]))
                    except OverflowError:
                        notes.setdefault("unavailable_mutations", []).append(f"{action}.{param}={cls}~{name}")
                        continue
                    if key not in seen:  # a mutation that gives a class value (or an earlier mutation's) is no test
                        seen.add(key)
                        streams.setdefault(param, []).append(
                            (tried[param, name], _Spec(symbol, action, param, cls, dict(combo), kind, name)))
                        tried[param, name] += 1
            for value in (values or {}).get(param, []):
                if _key(value) not in in_class:
                    given.append(_Spec(symbol, action, param, classes[0],
                                       dict(next(c for c in combos if c[param] == classes[0])), None, None, value))
    machine = model_from_dict(model)
    chosen = []
    for st in model["states"]:
        if states is not None and st["id"] not in states:
            continue
        machine.reset_to_initial()
        if terminal and any(machine.step(a) in terminal for a in st["access"]):
            notes.setdefault("terminal_states", []).append(st["id"])  # every later output is the terminal one
            continue
        chosen.append(st)
    if states is not None and set(states) - {s["id"] for s in model["states"]}:
        raise ValueError(f"no states {sorted(set(states) - {s['id'] for s in model['states']})} in the model")
    # each mutation of a parameter is tried once before it repeats on another input or class
    ordered = [[spec for _, spec in sorted(stream, key=lambda r: r[0])] for stream in streams.values()]
    specs = [s for turn in itertools.zip_longest(*ordered) for s in turn if s is not None]
    n = len(chosen)
    tests = [_Test(chosen[(i + r) % n]["id"], list(chosen[(i + r) % n]["access"]), spec)
             for group in (given, specs) for r in range(n) for i, spec in enumerate(group)]
    if bounds:
        symbols = {test.spec.symbol for test in tests}
        blocked = set()
        for st in chosen:
            tracker = bounds.tracker()
            for letter in st["access"]:
                tracker.blocked(letter)
            blocked.update((st["id"], symbol) for symbol in symbols if bounds.advance(tracker.depth, symbol) is None)
        eligible = [test for test in tests if (test.state, test.spec.symbol) not in blocked]
        if len(eligible) != len(tests):
            notes["bounded_tests_skipped"] = len(tests) - len(eligible)
        tests = eligible
    return tests, notes


def suffixes(model: dict[str, Any], which: str | list[list[str]] = "w") -> list[list[str]]:
    """Pick the words sent after the fuzzed step.

    :param model: Persisted model snapshot.
    :param which: ``"w"`` for the model's characterizing set, ``"none"`` for no suffix, or explicit words.
    :return: Suffix words; one run per suffix.
    """
    if isinstance(which, list):
        unknown = sorted({a for w in which for a in w} - set(model["inputs"]))
        if unknown:
            raise ValueError(f"suffix: {unknown_inputs(unknown, model['inputs'])}")
        return [list(w) for w in which] or [[]]
    if which == "none":
        return [[]]
    if which != "w":
        raise ValueError("suffixes must be 'w', 'none', or a list of input words")
    if len(model["states"]) < 2:
        return [[]]
    w = model_from_dict(model).compute_characterization_set(raise_warning=False) or []
    return sorted((list(s) for s in w), key=lambda s: (len(s), s)) or [[]]


class _Fuzzer:
    """Runs tests on the system and compares each run with the model's predictions per class."""

    def __init__(self, project: Any, model: dict[str, Any], ab: InputAbstraction, seed: int,
                 bounds: Bounds | None):
        self.project, self.model, self.ab, self.seed = project, model, ab, seed
        self.bounds = bounds
        self.machine = model_from_dict(model)
        self.alphabet = set(model["inputs"])
        self.outputs = {t["output"] for t in model["transitions"]}
        self.runs = 0

    def predict(self, word: list[str]) -> list[str]:
        self.machine.reset_to_initial()
        return [self.machine.step(a) for a in word]

    def test_value(self, spec: _Spec) -> dict[str, Any]:
        """Resolve the concrete value once for all suffixes of a test."""
        if spec.mutation is None:
            return {"value": spec.value}
        label = f"{spec.action}.{spec.param}={spec.cls}"
        try:
            base = self.project.sample_value(spec.action, spec.param, spec.cls)["value"]
        except (AdapterError, AdapterTimeout) as exc:
            message = str(exc).partition("\n")[0][:200]
            return {"skipped": f"{label}: {message}"}
        if _kind(base) != spec.kind:
            return {"skipped": f"{label} now gives a {type(base).__name__}"}
        try:
            value = _mutation(spec.kind, spec.mutation)(base)
        except OverflowError:
            return {"skipped": f"{label} cannot represent {spec.mutation} for this sample"}
        if _key(value) == _key(base):
            return {"skipped": f"{label} is unchanged by {spec.mutation} for this sample"}
        return {"value": value}

    def episode(self, test: _Test, suffix: list[str], index: int, value: Any) -> dict[str, Any]:
        """Run one test with one suffix.

        :param test: What to fuzz and from where.
        :param suffix: Inputs after the fuzzed step.
        :param index: Test number, for a reproducible choice of classes.
        :param value: The concrete value chosen for the test.
        :return: Run ID, concrete steps, the classes that predict the run, and any error.
        """
        spec, ab = test.spec, self.ab
        rng = random.Random(f"{self.seed}:{index}:{suffix}")
        steps: list[tuple[str, Combo]] = []
        vals: list[dict[str, Any] | None] = []
        symbols: list[str] = []
        tracker = self.bounds.tracker() if self.bounds else None

        def add(sym: str, combo: Combo | None = None) -> None:
            if tracker is not None and tracker.blocked(sym):
                return
            action, combos = ab.resolve(sym)
            if combo is None:  # where the input allows it, use the fuzzed entity: one entity for the whole episode
                combo = rng.choice([c for c in combos if c.get(spec.param) == spec.cls] or combos)
            steps.append((action, dict(combo)))
            vals.append({spec.param: value} if combo.get(spec.param) == spec.cls else None)
            symbols.append(sym)

        for sym in test.access:
            add(sym)
        add(spec.symbol, spec.combo)
        for sym in suffix:
            add(sym)
        res = self.project.execute(steps, purpose="fuzz", abstraction=ab, values=vals)
        self.runs += 1
        out: dict[str, Any] = {"run_id": res["run_id"], "value": value, "symbols": symbols, "steps": steps,
                               "fuzzed": [i for i, v in enumerate(vals) if v]}
        if res["error"]:
            out["error"] = str(res["error"]).partition("\n")[0]
            return out
        try:
            out["observed"] = self.project.map_raws([s["raw"] for s in res["steps"]])
        except (AdapterError, AdapterTimeout) as exc:
            out["error"] = "mapper: " + str(exc).partition("\n")[0]
            return out
        out["matches"] = [k for k, pred in self.candidates(test, out).items() if pred == out["observed"]]
        return out

    def candidates(self, test: _Test, run: dict[str, Any]) -> dict[str, list[str]]:
        """Predict the run once per class the fuzzed value could stand for.

        :param test: The test that ran.
        :param run: Its steps and fuzzed positions.
        :return: Predicted outputs by class; classes the model cannot predict are left out.
        """
        spec, out = test.spec, {}
        for k in self.ab.params[spec.action][spec.param]:
            word = list(run["symbols"])
            for i in run["fuzzed"]:
                action, combo = run["steps"][i]
                if k not in self.ab.params.get(action, {}).get(spec.param, ()):
                    break
                word[i] = self.ab.abstract(action, {**combo, spec.param: k})
            else:
                if all(a in self.alphabet for a in word) and not (self.bounds and any(self.bounds.mask(word))):
                    out[k] = self.predict(word)
        return out


def _marked(run: dict[str, Any], spec: _Spec) -> list[str]:
    """Spell a fuzz run's inputs, the fuzzed steps marked with the class they replace and how.

    :param run: Episode result.
    :param spec: What was fuzzed.
    :return: Input spellings.
    """
    word = list(run["symbols"])
    for i in run["fuzzed"]:
        action, combo = run["steps"][i]
        parts = [f"{p}={spec.label if p == spec.param else c}" for p, c in sorted(combo.items())]
        word[i] = f"{action}({', '.join(parts)})"
    return word


def fuzz(project: Any, model: dict[str, Any], *, job_id: str, bounds: Bounds | None = None,
         inputs: list[str] | None = None,
         states: list[str] | None = None, mutations: list[str] | None = None,
         values: dict[str, list[Any]] | None = None, suffix: str | list[list[str]] = "w", start: int = 0,
         max_runs: int = 100, confirm: bool = True, seed: int = 0, limit: int = 10) -> dict[str, Any]:
    """Fuzz parameter values from the states of a learned model and report what the model does not predict.

    :param project: Project whose adapter and mapper run the tests.
    :param model: The learned model.
    :param job_id: The model's job, for the report.
    :param bounds: The model's learning bounds, applied to each episode.
    :param inputs: Model inputs or actions to fuzz.
    :param states: States to fuzz from.
    :param mutations: Mutation names to use.
    :param values: Extra values by parameter name.
    :param suffix: Words after the fuzzed step: ``"w"``, ``"none"``, or explicit words.
    :param start: First test to run (``next_start`` of an earlier call).
    :param max_runs: Most runs this call makes.
    :param confirm: Recheck individual deviations and errors when the same concrete test value is available.
    :param seed: Seed for the classes chosen along access words and suffixes.
    :param limit: Most groups listed per verdict.
    :return: Counts, grouped deviations, values that behave like another class, errors, and where to continue.
    """
    if not 1 <= max_runs <= MAX_RUNS:
        raise ValueError(f"max_runs must be between 1 and {MAX_RUNS}")
    if start < 0:
        raise ValueError("start must be non-negative")
    words = suffixes(model, suffix)
    if len(words) + (1 if confirm else 0) > max_runs:
        raise ValueError(f"one test takes up to {len(words) + (1 if confirm else 0)} runs ({len(words)} suffixes"
                         f"{' and a replay' if confirm else ''}): raise max_runs or use fewer suffixes")
    ab = project.input_abstraction()
    terminal = project.terminal_outputs()
    # A numeric cursor refers to the plan made with the original class samples. Episode samples can still be fresh.
    parameters = (job_id, project.adapter_id, project.mapper_id, model, ab.partition, sorted(terminal),
                  inputs, states, mutations, values, words, seed)
    if bounds:
        parameters += (bounds.specs,)
    plan_key = "fuzz_plan:" + sha256(_key(parameters).encode()).hexdigest()
    saved_samples = project.store.get_meta(plan_key)
    samples = (saved_samples or {}) if start else {}
    tests, notes = plan(model, ab, project.sample_value, terminal=terminal, bounds=bounds, inputs=inputs,
                        states=states, mutations=mutations, values=values, samples=samples)
    if start > len(tests):
        raise ValueError(f"start {start} is past the end of the plan ({len(tests)} tests)")
    fz = _Fuzzer(project, model, ab, seed, bounds)
    groups: dict[tuple, dict[str, Any]] = {}
    counts = {"same_class": 0, "other_class": 0, "deviation": 0, "error": 0, "skipped": 0}
    index, stop = start, None
    while index < len(tests):
        test = tests[index]
        if fz.runs + len(words) + (1 if confirm else 0) > max_runs:
            stop = "max_runs"
            break
        try:
            verdict, run, matches = _run_test(fz, test, words, index)
        except BudgetExceeded as exc:
            stop = f"budget: {exc}"
            break
        if confirm and verdict in ("deviation", "error"):
            try:
                _confirm(fz, test, run, index)
            except BudgetExceeded as exc:
                stop = f"budget: {exc}"
                run["confirmation_unavailable"] = stop
        counts[verdict] += 1
        index += 1
        if verdict == "skipped":
            notes.setdefault("skipped_tests", set()).add(run["skipped"])
        if verdict not in ("same_class", "skipped"):
            _group(groups, test, verdict, run, matches, fz)
        if stop:
            break
    if "skipped_tests" in notes:
        notes["skipped_tests"] = sorted(notes["skipped_tests"])
    report = _report(groups, counts, limit)
    report.update({"job_id": job_id, "tests": len(tests), "start": start, "ran": index - start, "runs": fz.runs,
                   "suffixes": words, "next_start": index if index < len(tests) else None, **notes})
    unsent = len({id(t.spec) for t in tests[index:]} - {id(t.spec) for t in tests[:index]})
    if unsent:
        report["values_not_sent"] = unsent  # fuzz values not yet sent from any state
    if stop:
        report["stopped"] = stop
    if report["next_start"] is not None or (not start and saved_samples is not None):
        project.store.set_meta(plan_key, samples)
    report["next"] = _next(report)
    project.store.log_event("fuzz", {"job_id": job_id, "start": start, "next_start": report["next_start"],
                                     "runs": fz.runs, "counts": counts})
    return report


def _confirm(fz: _Fuzzer, test: _Test, run: dict[str, Any], index: int) -> None:
    """Confirm an individual outcome when the same concrete test value is available."""
    run["reproduced"] = None
    if "suffix_matches" in run:
        run["confirmation_unavailable"] = "the deviation depends on multiple suffixes"
        return
    drawn = fz.test_value(test.spec)
    if "skipped" in drawn:
        run["confirmation_unavailable"] = drawn["skipped"]
        return
    if _key(drawn["value"]) != _key(run["value"]):
        run["confirmation_unavailable"] = "the new class sample produced a different value"
        return
    again = fz.episode(test, run["suffix"], index, drawn["value"])
    run["run_ids"].append(again["run_id"])
    if "error" in run:
        run["reproduced"] = again.get("error") == run["error"]
    elif "error" in again:
        run["confirmation_unavailable"] = "the confirmation run ended with an error"
    else:
        run["reproduced"] = again["observed"] == run["observed"] and not again["matches"]


def _run_test(fz: _Fuzzer, test: _Test, words: list[list[str]], index: int
              ) -> tuple[str, dict[str, Any], list[str]]:
    """Run one value with the suffixes until an error or no class predicts all runs.

    :param fz: The fuzzer.
    :param test: Test to run.
    :param words: Suffixes.
    :param index: Test number.
    :return: Verdict, the deciding run, and the classes that predict every run.
    """
    drawn = fz.test_value(test.spec)
    if "skipped" in drawn:
        return "skipped", drawn, []
    matches: set[str] | None = None
    suffix_matches = []
    for w in words:
        run = fz.episode(test, w, index, drawn["value"])
        run["suffix"], run["run_ids"] = w, [run["run_id"]]
        if "error" in run or not run["matches"]:
            return ("error" if "error" in run else "deviation"), run, []
        suffix_matches.append({"suffix": w, "run_id": run["run_id"], "matches": run["matches"]})
        matches = set(run["matches"]) if matches is None else matches & set(run["matches"])
        if not matches:
            run["suffix_matches"] = suffix_matches
            run["run_ids"] = [s["run_id"] for s in suffix_matches]
            return "deviation", run, []
    ordered = [k for k in fz.ab.params[test.spec.action][test.spec.param] if k in (matches or ())]
    return ("same_class" if test.spec.cls in ordered else "other_class"), run, ordered


_WHERE = re.compile(r"^(step \d+ \([^)]*\)|after \d+ steps|reset): ")


def _group(groups: dict[tuple, dict[str, Any]], test: _Test, verdict: str, run: dict[str, Any],
           matches: list[str], fz: _Fuzzer) -> None:
    """Add a test's outcome to its group: the same effect of one parameter class's values, wherever they were sent.

    :param groups: Groups so far.
    :param test: The test.
    :param verdict: Its verdict.
    :param run: The deciding run.
    :param matches: Classes that predicted every run.
    :param fz: The fuzzer (for predictions).
    :return: None.
    """
    spec = test.spec
    example: dict[str, Any] = {"state": test.state, "word": _marked(run, spec), "value": _show(run.get("value")),
                               "run_ids": run.get("run_ids", [])}
    for field in ("reproduced", "confirmation_unavailable"):
        if field in run:
            example[field] = run[field]
    effect: tuple = ()
    if verdict == "error":
        example["error"] = run["error"][:300]
        effect = (_WHERE.sub("", run["error"])[:80],)  # the same failure at another step is the same failure
    elif "suffix_matches" in run:
        example["suffix_matches"] = run["suffix_matches"]
        effect = tuple((tuple(s["suffix"]), tuple(s["matches"])) for s in run["suffix_matches"])
    elif verdict == "deviation":
        at, want, got = _divergence(example, test, run, fz)
        effect = (at, want, got)
        if got is not None and got not in fz.outputs:
            example["new_output"] = got
            effect = (at, got)  # an output the model never shows: one group whatever each state expected
    else:
        example["behaves_like"] = matches
        _divergence(example, test, run, fz)
        # one group per mutation: a value that is meant to be like the class (long, for a long class) and one that
        # is not (a short text with a line break) must not share an example
        effect = (tuple(matches), spec.mutation or f"value {spec.label}")
    key = (verdict, spec.param, spec.cls, effect)
    group = groups.setdefault(key, {"verdict": verdict, "param": spec.param, "class": spec.cls, "fuzz": [],
                                    "inputs": [], "states": [], "tests": 0, "example": example})
    group["tests"] += 1
    for field, item in (("fuzz", spec.mutation or f"value {spec.label}"), ("inputs", spec.symbol),
                        ("states", test.state)):
        if item not in group[field]:
            group[field].append(item)


def _divergence(example: dict[str, Any], test: _Test, run: dict[str, Any], fz: _Fuzzer
                ) -> tuple[str | None, str | None, str | None]:
    """Add where a run first differs from the same word with its class's own value to a group's example.

    :param example: The example; gets ``diverges_at``, ``expected``, ``observed`` and, at an output,
        ``output_at_divergence`` and ``class_value_gives``.
    :param test: The test.
    :param run: Its deciding run.
    :param fz: The fuzzer (for predictions).
    :return: The input at the divergence, the class value's output there and the run's.
    """
    expected = fz.candidates(test, run).get(test.spec.cls) or fz.predict(run["symbols"])
    observed = run["observed"]
    i = next((i for i, (o, e) in enumerate(zip(observed, expected, strict=False)) if o != e), len(observed))
    first = min(i, run["fuzzed"][0])
    at = example["word"][i] if i < len(observed) else None
    example.update({"diverges_at": i, "input_at_divergence": at,
                    "expected": expected[first:], "observed": observed[first:]})
    got, want = (observed[i], expected[i]) if i < len(observed) else (None, None)
    if got is not None:  # the same word with the class's own value gives `want`: the value made the difference
        example["output_at_divergence"] = got
        example["class_value_gives"] = want
    return at, want, got


def _report(groups: dict[tuple, dict[str, Any]], counts: dict[str, int], limit: int) -> dict[str, Any]:
    """Arrange the groups by verdict: new outputs first, then the groups with most tests.

    :param groups: Groups by key.
    :param counts: Tests per verdict.
    :param limit: Most groups listed per verdict.
    :return: Report fields: ``counts`` (tests per verdict), ``groups`` (groups per verdict) and the groups.
    """
    out: dict[str, Any] = {"counts": counts, "groups": {}}
    for verdict, name in (("deviation", "deviations"), ("error", "errors"), ("other_class", "other_class")):
        rows = [{k: v for k, v in g.items() if k != "verdict"} for g in groups.values() if g["verdict"] == verdict]
        if rows:
            out["groups"][name] = len(rows)
        for g in rows:
            g["states"] = sorted(g["states"], key=lambda st: (len(st), st))
        rows.sort(key=lambda g: ("new_output" not in g["example"], -g["tests"]))
        if rows:
            out[name] = rows[:limit]
            if len(rows) > limit:
                out[f"more_{name}"] = len(rows) - limit
    return out


def _next(report: dict[str, Any]) -> str:
    """Say what to do with the report.

    :param report: The report so far.
    :return: Advice.
    """
    parts = []
    if report.get("deviations"):
        parts.append("Deviations: no class predicts these runs. Check each against the specification: either the "
                     "value needs a class of its own (add it to the adapter's params, load with same_as, learn "
                     "again or probe(kind='params')), or the system mishandles it: each group is a candidate; "
                     "run_word(candidate=...) sends the value again, record_finding(candidate_id=...) records it. A "
                     "new_output is an output the model never showed, often an error the target should not give.")
    if report.get("errors"):
        parts.append("Read errors with runs(run_id). For a mapper error, check the raw observation and adjust "
                     "the mapper. An error that says \"the adapter's own code raised\" failed on a line of your "
                     "adapter, not in the target, and has no candidate: make the adapter send the value as it is "
                     "(a class value is passed to the action unchanged, and so is its mutation). An adapter that "
                     "cannot send the value is the adapter's limit. A target that hangs, drops the connection, or "
                     "crashes is a finding candidate.")
    if report.get("other_class"):
        parts.append("other_class: the system treated the value like another class (behaves_like), one group per "
                     "mutation. That is right when the value belongs there (a long mutation like the long class) and "
                     "a bug when it does not (a short text with a line break published like the long text): "
                     "compare the value with the class's own and output_at_divergence with class_value_gives. Each "
                     "group is a candidate.")
    if report.get("values_not_sent"):
        parts.append(f"{report['values_not_sent']} fuzz values have not been sent from any state yet: continue with "
                     "start=next_start.")
    elif report["next_start"] is not None:
        parts.append("Every fuzz value was sent from some state; continue with start=next_start to send each from "
                     "the other states.")
    else:
        parts.append("Reached the end of the test plan.")
    parts.append("Fuzz runs are stored with status 'fuzz' and are never evidence.")
    return " ".join(parts)
