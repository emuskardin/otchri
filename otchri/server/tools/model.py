"""Tools on learned models: read and label them, navigate them, check and compare them, and fuzz values from their
states. What a check or comparison finds is sent to the system, every place of it; what holds is answered from the model
alone."""

from __future__ import annotations

from typing import Any, Literal

from otchri.analysis import model as analysis
from otchri.analysis import structure
from otchri.analysis.checks import ModelChecks
from otchri.analysis.comparison import Learned, compare, distinguish
from otchri.analysis.confirming.confirm import confirm_places
from otchri.analysis.confirming.predictor import Predictor
from otchri.analysis.fuzzing import fuzz as fuzzing
from otchri.core.project.project import TARGET_CHANGED
from otchri.learning.experiments.experiment import Experiment
from otchri.learning.experiments.registry import differences
from otchri.server.context import Tools, label, need

PROPERTY_KINDS = ("never", "requires", "absent_after")


def what_next(listed: dict[str, Any]) -> dict[str, Any]:
    """Say what to do with what a check found.

    :param listed: The result of ``confirm_places``, or a part of a tool result with the same fields.
    :return: A ``next`` field, or nothing when there is nothing to do.
    """
    places = [place for group in listed["found"] for place in group["places"]]
    not_seen = listed.get("not_seen_last_time", [])
    parts = []
    if any("suspected_bug" in place and place["suspected_bug"] not in not_seen for place in places):
        parts.append("The system does this: look up in the specification what it should do, and call "
                     "judge_suspected_bug for every ID.")
    if not_seen:
        parts.append(f"When last sent, the system did not do {', '.join(not_seen)}: query_sul(suspected_bug=...) sends "
                     f"one again. {TARGET_CHANGED}")
    if any("model_error" in place for place in places):
        parts.append("The model is wrong where it says model_error. The queries are stored, so start_learning with the "
                     f"same alphabet learns a model that agrees with them; then check again. {TARGET_CHANGED}")
    if any("not_confirmed" in place for place in places):
        parts.append("What is not_confirmed proves nothing yet: remove the reason and check again.")
    if listed["to_judge"] > len(places):
        parts.append(f"{listed['to_judge'] - len(places)} more places are not listed: judge these and repeat the call, "
                     "or raise limit.")
    otherwise = [category for category in listed.get("judged", ()) if category != "bug"]
    if "holds" in listed and otherwise:
        parts.append(f"The system also breaks this property in places judged {', '.join(otherwise)}. They may have "
                     "been judged against another requirement: project_summary(section='suspected_bugs', category=...) "
                     "lists them, and judging again replaces the category.")
    return {"next": " ".join(parts)} if parts else {}


def shown_on_the_system(listed: dict[str, Any]) -> bool:
    """:return: Whether the system did at least one of the things a check found, when that was last sent."""
    saved = [place for group in listed["found"] for place in group["places"] if "suspected_bug" in place]
    return sum(listed.get("judged", {}).values()) + len(saved) > len(listed.get("not_seen_last_time", []))


def provisional(res: dict[str, Any], *read: Experiment) -> dict[str, Any]:
    """Name the models read whose experiments did not finish their checks: such a model can disagree with the system.

    :param res: The tool's result, extended in place.
    :param read: The experiments whose models the tool read.
    :return: The result.
    """
    marks = [mark for experiment in read if (mark := experiment.provisional())]
    if marks:
        res["provisional"] = marks
    return res


def register(t: Tools) -> None:
    """Register the model tools.

    :param t: Shared tool context.
    :return: None.
    """
    project, experiments = t.project, t.experiments

    @t.tool("The learned model of an experiment (or its latest hypothesis while running). format: 'text' (compact "
            "listing per state), 'json', or 'dot'. `labels` ({state: name}, not while the experiment runs) gives "
            "states short meaningful names first; they show in the text and in replays, and are kept.")
    def get_hypothesis(experiment_id: str | None = None, format: str = "text",  # noqa: A002
                       labels: dict[str, str] | None = None) -> Any:
        """Render the latest hypothesis for an experiment, after saving any new state labels.

        :param experiment_id: Learning experiment ID.
        :param format: Text, JSON, or DOT.
        :param labels: Names for states of the model of an experiment that is not running.
        :return: The rendered hypothesis.
        """
        experiment = experiments.get(experiment_id)
        if format not in ("text", "json", "dot"):
            raise ValueError("format must be text, json or dot")
        if labels:
            experiment.label_states(labels)
        model = t.model(experiment.id)
        if format == "json":
            return model | ({"labels": experiment.labels} if experiment.labels else {})
        if format == "dot":
            return analysis.to_dot(model)
        return analysis.to_text(model, experiment.labels)

    @t.tool("Navigate a learned model (no system query). `predict`: outputs and states for the word `inputs`; "
            "compare with query_sul to check a prediction on the system. `path`: shortest word whose last output "
            "contains `output` (a regex with `regex=true`). `distinguish`: shortest words that tell states "
            "`state_a` and `state_b` apart, e.g. to see why the learner separated them. `start` (predict, path) "
            "starts from that state instead of the initial one.")
    def query_model(kind: Literal["predict", "path", "distinguish"], experiment_id: str | None = None,
                    inputs: list[str] | None = None, output: str | None = None, regex: bool = False,
                    state_a: str | None = None, state_b: str | None = None, start: str | None = None,
                    limit: int = 3) -> dict[str, Any]:
        """Answer one question about a learned model.

        :param kind: predict, path, or distinguish.
        :param experiment_id: Learning experiment ID.
        :param inputs: Word to predict.
        :param output: Output substring or regular expression to reach.
        :param regex: Treat the output as a regex.
        :param state_a: First state to tell apart.
        :param state_b: Second state to tell apart.
        :param start: Starting state for predict and path.
        :param limit: Most distinguishing words.
        :return: The prediction, the path, or the distinguishing words.
        """
        model = t.model(experiment_id)
        if kind == "predict":
            need(kind, inputs=inputs)
            return analysis.run(model, inputs, start)
        if kind == "path":
            need(kind, output=output)
            found = analysis.shortest_path(model, output, regex=regex, start=start)
            return found if found is not None else {"word": None, "reason": f"no reachable output matches {output!r}"}
        need(kind, state_a=state_a, state_b=state_b)
        return distinguish(model, state_a, state_b, limit)

    @t.tool("Check a learned model for bugs, and confirm what it finds on the system. The search is complete: `found` "
            "has every place (a state and an input) where the model breaks the property or looks suspicious, grouped "
            "by what they show, and each is sent with its own word. The result says for each place: "
            "`suspected_bug`: the system did it. Judge it against the specification with judge_suspected_bug; `seen` "
            "says how often it did when not every time. `model_error`: the system never answered as the model "
            "predicts, so the model is wrong there. `not_confirmed`: the word could not be sent, and why (an "
            "experiment is running, the budget is used up). `not_seen_last_time` names saved ones that the "
            "system did not do when `query_sul` last sent them, for example after a fix. `judged_alike` names earlier "
            "ones per category that end with the same input and output: a hint, since the same answer can be right "
            "after one word and wrong after "
            "another. "
            "A call sends and lists at most `limit` places; `to_judge` counts all without a category, and `judged` "
            "the others. Judge, and repeat the call until `to_judge` is 0. "
            "Properties are regexes searched in each step written 'input / output'. `never`: `target` never happens. "
            "`requires`: every `target` is preceded by `requires` since the last `reset`; a step that is both "
            "`requires` and `reset` counts as `requires`. `absent_after`: after `trigger`, `target` does not happen "
            "until `release`; a step that is both `target` and `release` is a violation, so leave the releasing step "
            "out of `target`, and one that is both `trigger` and `release` releases. `holds` is null while the system "
            "has shown no violation, or did not show it the last time. "
            "`suspicious`: without a property, inputs that answer with an error (`error` regex; default: error words "
            "or a 4xx/5xx status, never an output that starts with a 1xx-3xx status, ok or success) yet change the "
            "state, or that leave a different state when repeated; two words show each. An error that leaves the state "
            "as it was, such as a server error or a crash, is not listed: ask for it with `never`. `same_state`: do "
            "`history_a` and `history_b` (from `start`; [] is the state itself) reach the same state? e.g. "
            "['login', 'logout'] vs [] asks whether logout ends the session. If not, `found` has everything that "
            "differs after the two, first differences in front (see compare_models for `after_a_difference`): one can "
            "be harmless and another a bug. Use it for a `suspicious` place too, whose `then` is only one example of "
            "what changed: pass its `word` and `compare_with` as the histories. "
            "A model whose experiment has not finished its checks is named in `provisional`: it is wrong more often.")
    def check_model(kind: Literal["never", "requires", "absent_after", "suspicious", "same_state"],
                    experiment_id: str | None = None, target: str | None = None, requires: str | None = None,
                    reset: str | None = None, trigger: str | None = None, release: str | None = None,
                    error: str = structure.ERROR, history_a: list[str] | None = None,
                    history_b: list[str] | None = None, start: str | None = None, limit: int = 20) -> dict[str, Any]:
        """Run one check on a learned model and confirm what it finds.

        :param kind: A property kind (never, requires, absent_after), suspicious, or same_state.
        :param experiment_id: Learning experiment ID.
        :param target: Pattern for the outcome under test (properties).
        :param requires: Pattern for a required earlier event (requires).
        :param reset: Pattern that clears the requirement (requires).
        :param trigger: Pattern that enables an absence check (absent_after).
        :param release: Pattern that ends the check (absent_after).
        :param error: Regular expression that recognizes error outputs (suspicious).
        :param history_a: First input word (same_state).
        :param history_b: Second input word (same_state).
        :param start: Starting state (same_state).
        :param limit: Most places to send and list in this call.
        :return: The check's verdict, with what the system did in each place it found.
        """
        experiment = experiments.get(experiment_id)
        model = t.model(experiment.id)
        checks = ModelChecks(model, experiment.id, Predictor(project, experiment.params, model))
        if kind == "suspicious":
            res, places = checks.suspicious(error)
        elif kind == "same_state":
            need(kind, history_a=history_a, history_b=history_b)
            res, places = checks.same_state(history_a, history_b, start)
        else:
            need(kind, target=target)
            res, places = checks.broken_property(kind, target, requires=requires, reset=reset, trigger=trigger,
                                                 release=release)
        if not places:
            return provisional(res, experiment)
        listed = confirm_places(project, places, limit)
        if "holds" in res and not shown_on_the_system(listed):
            res["holds"] = None  # the model breaks the property, and the system has not shown it
        res |= listed
        return provisional(res | what_next(res), experiment)

    @t.tool(
        "Compare the models of two or more implementations on the inputs they share, and confirm each difference "
        "by sending its word to every implementation. Learn them with the same alphabet and output mapper first: with "
        "`different_output_mappers`, two names for one answer look like a difference. The search is "
        "complete: for every two implementations, each input they answer differently in every combination of their "
        "states. `found` groups the places by the `answers` to the last input (the experiments per output); each "
        "place has its `word` and a `suspected_bug`, a `model_error` or `not_confirmed`, as in check_model. The "
        "first differences come first. A place with `after_a_difference` comes only after the implementations have "
        "answered differently earlier in the word: often a consequence of that, but another bug can hide there. "
        "Of these, only those are listed that show an answer (of one implementation, in one state, to one input) "
        "that no listed place shows; `only_repeat_answers` counts the others. "
        "A call sends and lists at most `limit` places; `to_judge` counts all without a category. Judge them with "
        "judge_suspected_bug and repeat the call until `to_judge` is 0."
    )
    def compare_models(experiment_ids: list[str], limit: int = 20) -> dict[str, Any]:
        """Compare learned models and confirm their differences on the implementations.

        :param experiment_ids: One finished learning experiment per implementation, at least two.
        :param limit: Most places to send and list in this call.
        :return: Whether the models are equivalent, and the differences to judge.
        """
        compared = [experiments.get(experiment_id) for experiment_id in dict.fromkeys(experiment_ids)]
        if len(compared) < 2:
            raise ValueError("compare_models needs the experiments of at least two implementations")
        versions = [project.store.input_mapper(experiment.params["input_mapper_id"]) for experiment in compared]
        names = [label(version["origin"], version["config"]) for version in versions]
        if len(set(names)) < len(names):  # the same file under different paths, or an edited file
            names = [f"{name} ({version['id']})" for name, version in zip(names, versions, strict=True)]
        res = compare(project, {experiment.id: Learned(t.model(experiment.id), experiment.params, name)
                                for experiment, name in zip(compared, names, strict=True)}, limit)
        output_mappers = {experiment.id: experiment.params["output_mapper_id"] for experiment in compared}
        if len(set(output_mappers.values())) > 1:
            res["different_output_mappers"] = {
                id_: project.store.output_mapper_origin(output_mapper) for id_, output_mapper in output_mappers.items()
            }
        return provisional(res | what_next(res), *compared)

    @t.tool(
        "Optional, after learning: fuzz parameter values from eligible states of a finished model. Each test "
        "reaches a state by its access word, sends one input with a value outside the declared classes "
        "(`mutations` of a class's value: empty, padded, long, unicode, nul, newline, special, path, null for "
        "strings; zero, negative, off by one, 32/64-bit overflow, fraction, string for numbers; or `values` "
        "you give per parameter, sent from every state before any mutation; `mutations=[]` sends only "
        "them), then each suffix (`suffix`: 'w' the model's characterizing set, 'none', or "
        "words, each a list of inputs: [['publish']]). The value is used for the whole episode, access word "
        "included: every step using the same "
        "class of that parameter gets it, so the system sees one entity (not John, later John\\n). Queries no "
        "class's prediction matches are deviations: a missing class or a bug; each names the model's output for "
        "the same word with the class's own value (`class_value_gives`). Results are grouped by parameter "
        "class and effect, with the `suspected_bugs` of every deviating word (`to_judge`, or their category). "
        "`other_class`: values the system treated like another class (`behaves_like`), one "
        "group per mutation, each one suspected bug: a bug when the value does not belong to that class. For "
        "fuzzing, drop size classes and echoes of the value from the output mapper. Keep relations such as whether a "
        "published copy is equal in size or shorter. Episodes apply the model's bounds. "
        "`bounded_tests_skipped` counts tests whose fuzzed input is blocked. Output mapper errors keep their query IDs "
        "in `errors` for inspecting the raw observations. Fuzz queries are stored, never evidence. A model whose "
        "experiment did not finish its checks is named in `provisional`: a deviation from it can be a learning gap "
        "rather than a fuzz finding. The parameters take turns by name, each mutation is tried once before it "
        "repeats on another input, and every value is sent once, from rotating states, before any is sent from "
        "a second state; `values_not_sent` counts the values no state has received yet. At most 500 queries per "
        "call; continue with `start`.",
        target=True,
    )
    def fuzz_values(
        experiment_id: str | None = None,
        inputs: list[str] | None = None,
        states: list[str] | None = None,
        mutations: list[str] | None = None,
        values: dict[str, list[Any]] | None = None,
        suffix: str | list[list[str]] = "w",
        start: int = 0,
        max_queries: int = 100,
        confirm: bool = True,
        seed: int = 0,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Fuzz parameter values from the states of a learned model.

        :param experiment_id: Learning experiment whose model to use.
        :param inputs: Model inputs or actions to fuzz; default every input with parameters.
        :param states: State IDs to fuzz from; default every state.
        :param mutations: Mutation names; default all; [] for only `values`.
        :param values: Extra concrete values by parameter name, tested before the mutations.
        :param suffix: Words after the fuzzed step: 'w', 'none', or a list of words, each a list of inputs.
        :param start: First test to run: `next_start` of the previous call.
        :param max_queries: Most queries in this call.
        :param confirm: Recheck individual deviations and errors when the same concrete test value is available.
        :param seed: Seed for the classes chosen along access words and suffixes.
        :param limit: Most groups listed per verdict. The suspected bugs of the others are saved too.
        :return: Tests per verdict (`counts`), groups per verdict (`groups`), the grouped deviations, errors and
            values that behave like another class, and `next_start`.
        """
        experiment = experiments.get(experiment_id)
        model = t.model(experiment.id)
        changed = differences(project, experiment, input_mapper=False)
        if changed:
            raise ValueError("fuzzing compares queries with the model's outputs, so the project must map them as it "
                             f"did for {experiment.id} (or learn again under the current setup): " + "; ".join(changed))
        missing = sorted(set(model["inputs"]) - project.inputs().keys())
        if missing:
            raise ValueError(f"the model's inputs {missing} are not in the current input mapper's alphabet")
        report = fuzzing.fuzz(project, model, experiment_id=experiment.id, bounds=experiment.bounds, inputs=inputs,
                              states=states,
                              mutations=mutations, values=values, suffix=suffix, start=start, max_queries=max_queries,
                              confirm=confirm, seed=seed, limit=limit)
        provisional(report, experiment)
        if experiment.params["input_mapper_id"] != project.input_mapper_id:
            report["warnings"] = [f"the current input mapper {project.input_mapper_id} is not the experiment's "
                                  f"{experiment.params['input_mapper_id']}"]
        return report
