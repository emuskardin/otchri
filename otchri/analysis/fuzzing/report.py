"""Group what fuzzing showed, save it as suspected bugs, and say what to do with it."""

from __future__ import annotations

import re
from typing import Any

from otchri.analysis.confirming.observed import from_fuzz
from otchri.analysis.fuzzing.plan import Test, show
from otchri.analysis.fuzzing.run import Fuzzer, Result

VERDICTS = ("error", "deviation", "other_class", "same_class", "skipped")  # a test has the first that one query shows
_WHERE = re.compile(r"^(step \d+ \([^)]*\)|after \d+ steps|reset): ")


class Findings:
    """What the tests of one call showed: counts, and groups of results with the same effect."""

    def __init__(self, fuzzer: Fuzzer, experiment_id: str):
        """Start empty.

        :param fuzzer: The fuzzer, for predictions.
        :param experiment_id: The model's experiment.
        """
        self.fuzzer, self.experiment_id = fuzzer, experiment_id
        self.groups: dict[tuple, dict[str, Any]] = {}
        self.counts = dict.fromkeys(VERDICTS, 0)  # tests per verdict
        self.skipped: set[str] = set()  # why tests were skipped

    def add(self, test: Test, results: list[Result]) -> None:
        """Count a test, and save what it showed.

        :param test: The test.
        :param results: Its results.
        :return: None.
        """
        verdicts = {result.verdict for result in results}
        for verdict in VERDICTS:
            if verdict in verdicts:  # a test counts once: an error in one suffix before a deviation in another
                self.counts[verdict] += 1
                break
        shown_in = set()
        for result in results:
            if result.verdict == "skipped":
                self.skipped.add(result.query["skipped"])
            elif result.verdict != "same_class":
                shown_in.add(self._save(test, result))
        for key in shown_in:
            self.groups[key]["tests"] += 1  # once per group, however many suffixes show its effect

    def _save(self, test: Test, result: Result) -> tuple:
        """Save a result as a suspected bug, and add it to the group with the same effect of one class's values.

        :param test: The test.
        :param result: What it showed.
        :return: Key of the group.
        """
        spec = test.spec
        example, effect, words = self._effect(test, result)
        key = (result.verdict, spec.param, spec.cls, effect)
        group = self.groups.setdefault(key, {
            "verdict": result.verdict, "param": spec.param, "class": spec.cls, "fuzz": [], "inputs": [], "states": [],
            "tests": 0, "example": example})
        _add_once(group["fuzz"], _value_name(test))
        _add_once(group["inputs"], spec.symbol)
        _add_once(group["states"], test.state)
        bug = from_fuzz(self.fuzzer.project, self.experiment_id, result.verdict, group, example, words)
        if bug is not None:
            by_category = group.setdefault("suspected_bugs", {})
            _add_once(by_category.setdefault(bug["category"] or "to_judge", []), bug["id"])
        return key

    def _effect(self, test: Test, result: Result) -> tuple[dict[str, Any], tuple, list[list[str]]]:
        """Describe what a result shows.

        :param test: The test.
        :param result: What it showed.
        :return: The example for the report, the effect that puts it in a group, and the words that show it, cut after
            the deviation when the rest is as expected.
        """
        query, words = result.query, result.words
        example: dict[str, Any] = {"state": test.state, "word": words[-1], "value": show(query.get("value")),
                                   "query_ids": query["query_ids"]}
        for field in ("reproduced", "confirmation_unavailable"):
            if field in query:
                example[field] = query[field]
        if result.verdict == "error":
            example["error"] = query["error"][:300]
            # the same failure at another step is the same failure
            return example, (_WHERE.sub("", query["error"])[:80],), words
        if "suffix_matches" in query:
            example["suffix_matches"] = query["suffix_matches"]
            effect = tuple((tuple(one["suffix"]), tuple(one["matches"])) for one in query["suffix_matches"])
            return example, effect, words
        at, want, got = self._add_divergence(example, test, query)
        if result.verdict == "other_class":
            example["behaves_like"] = result.matches
            # one group per mutation: a value that is meant to be like the class (long, for a long class) and one that
            # is not (a short text with a line break) must not share an example
            return example, (tuple(result.matches), _value_name(test)), words
        steps = example["diverges_at"] + 1
        after = steps - (len(query["observed"]) - len(example["observed"]))  # both lists start at an earlier step
        if got is not None and example["observed"][after:] == example["expected"][after:]:
            words = [word[:steps] for word in words]  # the rest is as expected, whatever suffix it comes from
        if got is not None and got not in self.fuzzer.outputs:
            example["new_output"] = got
            return example, (at, got), words  # one group whatever each state expected
        return example, (at, want, got), words

    def _add_divergence(self, example: dict[str, Any], test: Test, query: dict[str, Any]
                        ) -> tuple[str | None, str | None, str | None]:
        """Add where a query first differs from the same word with its class's own value to a group's example.

        :param example: The example; gets ``diverges_at``, ``expected``, ``observed`` and, at an output,
            ``output_at_divergence`` and ``class_value_gives``.
        :param test: The test.
        :param query: Its deciding query.
        :return: The input at the divergence, the class value's output there and the query's.
        """
        expected = (self.fuzzer.predictions(test, query).get(test.spec.cls)
                    or self.fuzzer.predict(query["symbols"]))
        observed = query["observed"]
        step = 0
        while step < min(len(observed), len(expected)) and observed[step] == expected[step]:
            step += 1
        if step == len(expected):
            step = len(observed)
        diverges = step < len(observed)
        at = example["word"][step] if diverges else None
        first = min(step, query["fuzzed"][0])
        example |= {"diverges_at": step, "input_at_divergence": at, "expected": expected[first:],
                    "observed": observed[first:]}
        if not diverges:
            return None, None, None
        # the same word with the class's own value gives `expected`: the value made the difference
        example["output_at_divergence"] = observed[step]
        example["class_value_gives"] = expected[step]
        return at, expected[step], observed[step]

    def report(self, limit: int) -> dict[str, Any]:
        """Arrange the groups by verdict: new outputs first, then the groups with most tests.

        :param limit: Most groups listed per verdict.
        :return: Report fields: ``counts`` (tests per verdict), ``groups`` (groups per verdict) and the groups.
        """
        out: dict[str, Any] = {"counts": self.counts, "groups": {}}
        for verdict, name in (("deviation", "deviations"), ("error", "errors"), ("other_class", "other_class")):
            rows = []
            for group in self.groups.values():
                if group["verdict"] == verdict:
                    row = {field: value for field, value in group.items() if field != "verdict"}
                    row["states"] = sorted(group["states"], key=lambda state: (len(state), state))
                    rows.append(row)
            if not rows:
                continue
            rows.sort(key=lambda row: ("new_output" not in row["example"], -row["tests"]))
            out["groups"][name] = len(rows)
            out[name] = rows[:limit]
            if len(rows) > limit:
                out[f"more_{name}"] = len(rows) - limit
        return out


def _value_name(test: Test) -> str:
    """:return: The mutation of a test, or the value the agent gave."""
    return test.spec.mutation or f"value {test.spec.label}"


def _add_once(items: list[Any], item: Any) -> None:
    """Add an item to a list that does not have it."""
    if item not in items:
        items.append(item)


def advice(report: dict[str, Any]) -> str:
    """Say what to do with the report.

    :param report: The report so far.
    :return: Advice.
    """
    parts = []
    if report.get("deviations"):
        parts.append("Deviations: no class predicts these queries. Check each against the specification: either the "
                     "value needs a class of its own (add it to the input mapper's params, load with same_as, learn "
                     "again or probe(kind='params')), or the system mishandles it. Say which with "
                     "judge_suspected_bug for every ID in suspected_bugs: one per word that deviates, also when they "
                     "have the same effect. A new_output is an output the model never showed, often an error the "
                     "target should not give.")
    if report.get("errors"):
        parts.append(
            "Read errors with queries(query_id). For an output mapper error, check the raw observation and adjust "
            'the output mapper. An error that says "the input mapper\'s own code raised" failed on a line of your '
            "input mapper, not in the target, and has no suspected bug: make the input mapper send the value as it is "
            "(a class value is passed to the action unchanged, and so is its mutation). An input mapper that "
            "cannot send the value is the input mapper's limit. A target that hangs, drops the connection, or "
            "crashes is a suspected bug."
        )
    if report.get("other_class"):
        parts.append("other_class: the system treated the value like another class (behaves_like), one group per "
                     "mutation. That is right when the value belongs there (a long mutation like the long class) and "
                     "a bug when it does not (a short text with a line break published like the long text): "
                     "compare the value with the class's own and output_at_divergence with class_value_gives. Each "
                     "group is one suspected bug.")
    if report.get("values_not_sent"):
        parts.append(f"{report['values_not_sent']} fuzz values have not been sent from any state yet: continue with "
                     "start=next_start.")
    elif report["next_start"] is not None:
        parts.append("Every fuzz value was sent from some state; continue with start=next_start to send each from "
                     "the other states.")
    else:
        parts.append("Reached the end of the test plan.")
    parts.append("Fuzz queries are stored with status 'fuzz' and are never evidence.")
    return " ".join(parts)
