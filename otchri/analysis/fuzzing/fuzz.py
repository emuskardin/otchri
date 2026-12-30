"""Value fuzzing after learning: from every state of a finished model, one parameter value outside its classes.

A test follows a state's access word, sends one input with a value no declared class has (a mutation of a class's
value, or a value the agent gives), then a separating suffix of the model. The value is used consistently for the
whole episode, access word included: every step that uses the same class of the same parameter gets it. Otherwise
the system would see two entities where learning used one (a user connected as ``John``, later ``John\\n``), and the
input semantics between states would break. A divergence can therefore show already in the access word.

For every class the value could stand for, the model predicts the query's outputs. A query that no class predicts is a
deviation: the value needs a class of its own, or the system mishandles it. A value that behaves like another class
(a huge quantity treated as a negative one) is reported too. Every deviating query is saved as a suspected bug; the
report groups them by effect. Fuzz queries are stored with status ``fuzz`` and are never learning evidence.
"""

from __future__ import annotations

from hashlib import sha256
from typing import Any

from otchri.analysis.fuzzing.plan import Test, plan, spelling
from otchri.analysis.fuzzing.report import Findings, advice
from otchri.analysis.fuzzing.run import Fuzzer, Result, confirm_query, run_test
from otchri.analysis.model import model_from_dict
from otchri.core.bounds import Bounds
from otchri.core.inputs import unknown_inputs
from otchri.core.project.budget import BudgetExceeded

MAX_QUERIES = 500  # most queries one call may make


def suffixes(model: dict[str, Any], which: str | list[list[str]] = "w") -> list[list[str]]:
    """Pick the words sent after the fuzzed step.

    :param model: Persisted model snapshot.
    :param which: ``"w"`` for the model's characterizing set, ``"none"`` for no suffix, or explicit words.
    :return: Suffix words; one query per suffix.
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


def fuzz(project: Any, model: dict[str, Any], *, experiment_id: str, bounds: Bounds | None = None,
         inputs: list[str] | None = None,
         states: list[str] | None = None, mutations: list[str] | None = None,
         values: dict[str, list[Any]] | None = None, suffix: str | list[list[str]] = "w", start: int = 0,
         max_queries: int = 100, confirm: bool = True, seed: int = 0, limit: int = 10) -> dict[str, Any]:
    """Fuzz parameter values from the states of a learned model and report what the model does not predict.

    :param project: Project whose input mapper and output mapper run the tests.
    :param model: The learned model.
    :param experiment_id: The model's experiment, for the report.
    :param bounds: The model's learning bounds, applied to each episode.
    :param inputs: Model inputs or actions to fuzz.
    :param states: States to fuzz from.
    :param mutations: Mutation names to use.
    :param values: Extra values by parameter name.
    :param suffix: Words after the fuzzed step: ``"w"``, ``"none"``, or explicit words.
    :param start: First test to run (``next_start`` of an earlier call).
    :param max_queries: Most queries this call makes.
    :param confirm: Recheck individual deviations and errors when the same concrete test value is available.
    :param seed: Seed for the classes chosen along access words and suffixes.
    :param limit: Most groups listed per verdict.
    :return: Counts, grouped deviations, values that behave like another class, errors, and where to continue.
    """
    if not 1 <= max_queries <= MAX_QUERIES:
        raise ValueError(f"max_queries must be between 1 and {MAX_QUERIES}")
    if start < 0:
        raise ValueError("start must be non-negative")
    words = suffixes(model, suffix)
    per_test = len(words) * (2 if confirm else 1)
    if per_test > max_queries:
        raise ValueError(f"one test takes up to {per_test} queries ({len(words)} suffixes"
                         f"{', each sent again when it deviates' if confirm else ''}): raise max_queries or use fewer "
                         "suffixes")
    ab = project.input_abstraction()
    terminal = project.terminal_outputs()
    # A numeric cursor refers to the plan made with the original class samples. Episode samples can still be fresh.
    parameters = (
        experiment_id,
        project.input_mapper_id,
        project.output_mapper_id,
        model,
        ab.partition,
        sorted(terminal),
        inputs,
        states,
        mutations,
        values,
        words,
        seed,
    )
    if bounds:
        parameters += (bounds.specs,)
    plan_key = "fuzz_plan:" + sha256(spelling(parameters).encode()).hexdigest()
    saved_samples = project.store.get_meta(plan_key)
    samples = (saved_samples or {}) if start else {}
    tests, notes = plan(model, ab, project.sample_value, terminal=terminal, bounds=bounds, inputs=inputs,
                        states=states, mutations=mutations, values=values, samples=samples)
    if start > len(tests):
        raise ValueError(f"start {start} is past the end of the plan ({len(tests)} tests)")
    fuzzer = Fuzzer(project, model, ab, seed, bounds)
    findings = Findings(fuzzer, experiment_id)
    index, stop = start, None
    while index < len(tests) and stop is None:
        if fuzzer.queries + per_test > max_queries:
            stop = "max_queries"
            break
        results, stop = run_test(fuzzer, tests[index], words, index)
        finished = stop is None
        if confirm:
            stop = _confirm_all(fuzzer, tests[index], results, index, stop)
        findings.add(tests[index], results)
        if finished:  # a test that the budget cut short runs again, with every suffix
            index += 1
    if findings.skipped:
        notes["skipped_tests"] = sorted(findings.skipped)
    next_start = index if index < len(tests) else None
    report = findings.report(limit) | {
        "experiment_id": experiment_id, "tests": len(tests), "start": start, "ran": index - start,
        "queries": fuzzer.queries, "suffixes": words, "next_start": next_start, **notes}
    unsent = {id(test.spec) for test in tests[index:]} - {id(test.spec) for test in tests[:index]}
    if unsent:
        report["values_not_sent"] = len(unsent)  # fuzz values not yet sent from any state
    if stop:
        report["stopped"] = stop
    if next_start is not None or (not start and saved_samples is not None):
        project.store.set_meta(plan_key, samples)
    report["next"] = advice(report)
    project.store.log_event("fuzz", {"experiment_id": experiment_id, "start": start, "next_start": next_start,
                                     "queries": fuzzer.queries, "counts": findings.counts})
    return report


def _confirm_all(fuzzer: Fuzzer, test: Test, results: list[Result], index: int, stop: str | None) -> str | None:
    """Send the errors and deviations of a test once more, while the project budget lasts.

    :param fuzzer: The fuzzer.
    :param test: The test.
    :param results: Its results; their queries get what the confirmation showed, or why there was none.
    :param index: Test number.
    :param stop: Why fuzzing stops already, if it does.
    :return: Why fuzzing stops, or None.
    """
    for result in results:
        if result.verdict not in ("error", "deviation"):
            continue
        if stop is None:
            try:
                confirm_query(fuzzer, test, result.query, index)
            except BudgetExceeded as exc:
                stop = f"budget: {exc}"
        if stop:
            result.query["confirmation_unavailable"] = stop
    return stop
