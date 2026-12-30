"""Run the tests of a fuzzing plan on the system, and compare each query with what the model predicts per class."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from otchri.analysis.fuzzing.plan import Spec, Test, kind_of, mutate, spelling
from otchri.analysis.model import model_from_dict
from otchri.core.bounds import Bounds
from otchri.core.inputs import Combo, InputAbstraction
from otchri.core.project.budget import BudgetExceeded
from otchri.input_mapper.host import WorkerError, WorkerTimeout


class Fuzzer:
    """Runs tests on the system and compares each query with the model's predictions per class."""

    def __init__(self, project: Any, model: dict[str, Any], ab: InputAbstraction, seed: int,
                 bounds: Bounds | None):
        self.project, self.model, self.ab, self.seed = project, model, ab, seed
        self.bounds = bounds
        self.machine = model_from_dict(model)
        self.alphabet = set(model["inputs"])
        self.outputs = {t["output"] for t in model["transitions"]}
        self.queries = 0  # sent so far

    def predict(self, word: list[str]) -> list[str]:
        """:return: The model's outputs for a word from reset."""
        return self.machine.compute_output_seq(self.machine.initial_state, word)

    def test_value(self, spec: Spec) -> dict[str, Any]:
        """Resolve the concrete value once for all suffixes of a test.

        :param spec: What to fuzz.
        :return: The ``value``, or why the test is ``skipped``.
        """
        if spec.mutation is None:
            return {"value": spec.value}
        label = f"{spec.action}.{spec.param}={spec.cls}"
        try:
            base = self.project.sample_value(spec.action, spec.param, spec.cls)["value"]
        except (WorkerError, WorkerTimeout) as exc:
            message = str(exc).partition("\n")[0][:200]
            return {"skipped": f"{label}: {message}"}
        if kind_of(base) != spec.kind:
            return {"skipped": f"{label} now gives a {type(base).__name__}"}
        try:
            value = mutate(spec.kind, spec.mutation, base)
        except OverflowError:
            return {"skipped": f"{label} cannot represent {spec.mutation} for this sample"}
        if spelling(value) == spelling(base):
            return {"skipped": f"{label} is unchanged by {spec.mutation} for this sample"}
        return {"value": value}

    def episode(self, test: Test, suffix: list[str], index: int, value: Any) -> dict[str, Any]:
        """Run one test with one suffix.

        :param test: What to fuzz and from where.
        :param suffix: Inputs after the fuzzed step.
        :param index: Test number, for a reproducible choice of classes.
        :param value: The concrete value chosen for the test.
        :return: Query ID, concrete steps, the classes that predict the query, and any error.
        """
        symbols, steps = self._steps(test, suffix, random.Random(f"{self.seed}:{index}:{suffix}"))
        param, cls = test.spec.param, test.spec.cls
        values = [{param: value} if combo.get(param) == cls else None for _, combo in steps]
        res = self.project.execute(steps, purpose="fuzz", abstraction=self.ab, values=values)
        self.queries += 1
        out: dict[str, Any] = {"query_id": res["query_id"], "value": value, "symbols": symbols, "steps": steps,
                               "fuzzed": [i for i, sent in enumerate(values) if sent]}
        if res["error"]:
            out["error"] = str(res["error"]).partition("\n")[0]
            return out
        try:
            out["observed"] = self.project.map_raws([step["raw"] for step in res["steps"]])
        except (WorkerError, WorkerTimeout) as exc:
            out["error"] = "output mapper: " + str(exc).partition("\n")[0]
            return out
        out["matches"] = [name for name, outputs in self.predictions(test, out).items() if outputs == out["observed"]]
        return out

    def _steps(self, test: Test, suffix: list[str], rng: random.Random) -> tuple[list[str], list[tuple[str, Combo]]]:
        """Choose the classes along a test's word, without the inputs that a bound blocks.

        :param test: The test.
        :param suffix: Inputs after the fuzzed step.
        :param rng: Chooses among the classes an input stands for.
        :return: The inputs, and the action and classes of each.
        """
        spec = test.spec
        tracker = self.bounds.tracker() if self.bounds else None
        symbols, steps = [], []
        for position, symbol in enumerate([*test.access, spec.symbol, *suffix]):
            if tracker is not None and tracker.blocked(symbol):
                continue
            action, combos = self.ab.resolve(symbol)
            if position == len(test.access):
                combo = spec.combo
            else:  # where the input allows it, use the fuzzed entity: one entity for the whole episode
                combo = rng.choice([combo for combo in combos if combo.get(spec.param) == spec.cls] or combos)
            symbols.append(symbol)
            steps.append((action, dict(combo)))
        return symbols, steps

    def predictions(self, test: Test, query: dict[str, Any]) -> dict[str, list[str]]:
        """Predict the query once per class the fuzzed value could stand for.

        :param test: The test that ran.
        :param query: Its steps and fuzzed positions.
        :return: Predicted outputs by class; classes the model cannot predict are left out.
        """
        predicted = {}
        for cls in self.ab.params[test.spec.action][test.spec.param]:
            word = self._word_with(cls, test.spec.param, query)
            if word is None or not self.alphabet.issuperset(word) or (self.bounds and any(self.bounds.mask(word))):
                continue
            predicted[cls] = self.predict(word)
        return predicted

    def _word_with(self, cls: str, param: str, query: dict[str, Any]) -> list[str] | None:
        """Spell a query as if the fuzzed value were of a class.

        :param cls: The class.
        :param param: The fuzzed parameter.
        :param query: Its steps and fuzzed positions.
        :return: The abstract word, or None when a fuzzed step's action does not have the class.
        """
        word = list(query["symbols"])
        for i in query["fuzzed"]:
            action, combo = query["steps"][i]
            if cls not in self.ab.params.get(action, {}).get(param, ()):
                return None
            word[i] = self.ab.abstract(action, {**combo, param: cls})
        return word


def marked(query: dict[str, Any], spec: Spec) -> list[str]:
    """Spell a fuzz query's inputs, the fuzzed steps marked with the class they replace and how.

    :param query: Episode result.
    :param spec: What was fuzzed.
    :return: Input spellings.
    """
    word = list(query["symbols"])
    for i in query["fuzzed"]:
        action, combo = query["steps"][i]
        shown = combo | {spec.param: spec.label}
        word[i] = f"{action}({', '.join(f'{param}={cls}' for param, cls in sorted(shown.items()))})"
    return word


def confirm_query(fuzzer: Fuzzer, test: Test, query: dict[str, Any], index: int) -> None:
    """Send a query that shows something once more, if the same concrete value is available.

    :param fuzzer: The fuzzer.
    :param test: Its test.
    :param query: The query; gets ``reproduced``, and ``confirmation_unavailable`` with the reason when it is None.
    :param index: Test number.
    :return: None.
    """
    query["reproduced"] = None
    if "suffix_matches" in query:
        query["confirmation_unavailable"] = "the deviation depends on multiple suffixes"
        return
    drawn = fuzzer.test_value(test.spec)
    if "skipped" in drawn:
        query["confirmation_unavailable"] = drawn["skipped"]
        return
    if spelling(drawn["value"]) != spelling(query["value"]):
        query["confirmation_unavailable"] = "the new class sample produced a different value"
        return
    again = fuzzer.episode(test, query["suffix"], index, drawn["value"])
    query["query_ids"].append(again["query_id"])
    if "error" in query:
        query["reproduced"] = again.get("error") == query["error"]
    elif "error" in again:
        query["confirmation_unavailable"] = "the confirmation query ended with an error"
    else:
        query["reproduced"] = again["observed"] == query["observed"] and not again["matches"]


@dataclass
class Result:
    """What one test showed: for the whole test, or for one of its suffixes."""

    verdict: str
    query: dict[str, Any]
    matches: list[str]  # classes that predict every query of the test
    words: list[list[str]]  # the inputs of each query that shows it


def run_test(fuzzer: Fuzzer, test: Test, words: list[list[str]], index: int) -> tuple[list[Result], str | None]:
    """Run one value with every suffix, also after one of them has deviated: the next may show something else.

    :param fuzzer: The fuzzer.
    :param test: Test to run.
    :param words: Suffixes.
    :param index: Test number.
    :return: One result per suffix that failed or that no class predicts, and one for the other suffixes together. That
        one is left out when they are as the class predicts and there is another result, or when the project budget ran
        out before the last suffix. Then also the reason.
    """
    drawn = fuzzer.test_value(test.spec)
    if "skipped" in drawn:
        return [Result("skipped", drawn, [], [])], None
    predicted, results = [], []
    for suffix in words:
        try:
            query = fuzzer.episode(test, suffix, index, drawn["value"])
        except BudgetExceeded as exc:
            return results, f"budget: {exc}"
        query["suffix"], query["query_ids"] = suffix, [query["query_id"]]
        if "error" in query:
            results.append(Result("error", query, [], [marked(query, test.spec)]))
        elif not query["matches"]:
            results.append(Result("deviation", query, [], [marked(query, test.spec)]))
        else:
            predicted.append(query)
    together = _together(fuzzer, test, predicted) if predicted else None
    if together and (together.verdict != "same_class" or not results):
        results.append(together)
    return results, None


def _together(fuzzer: Fuzzer, test: Test, predicted: list[dict[str, Any]]) -> Result:
    """Say what the queries that some class predicts show together.

    :param fuzzer: The fuzzer.
    :param test: The test.
    :param predicted: These queries, one per suffix.
    :return: The result for all of them.
    """
    spec = test.spec
    common = [cls for cls in fuzzer.ab.params[spec.action][spec.param]
              if all(cls in query["matches"] for query in predicted)]
    if not common:  # each of these suffixes alone looks like some class, and no class looks like all of them
        last = predicted[-1]
        last["suffix_matches"] = [{field: query[field] for field in ("suffix", "query_id", "matches")}
                                  for query in predicted]
        last["query_ids"] = [query["query_id"] for query in predicted]
        return Result("deviation", last, [], [marked(query, spec) for query in predicted])
    if spec.cls in common:
        return Result("same_class", predicted[-1], common, [])
    different = next(query for query in predicted if spec.cls not in query["matches"])
    return Result("other_class", different, common, [marked(different, spec)])
