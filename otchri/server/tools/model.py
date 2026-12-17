"""Tools on learned models: read and label them, navigate them, check them for bugs, and fuzz values from their
states. All but fuzz_values answer from the model, without querying the system."""

from __future__ import annotations

from typing import Any, Literal

from otchri.analysis import fuzz as fuzzing
from otchri.analysis import model as analysis
from otchri.analysis import properties, replay, structure
from otchri.core.candidates import Candidates, decision
from otchri.learning.jobs.job import LearningJob
from otchri.learning.jobs.registry import differences
from otchri.server.context import Tools, need

PROPERTY_KINDS = ("never", "requires", "absent_after")


def candidate_fields(candidates: Candidates, candidate: dict[str, Any]) -> dict[str, Any]:
    """Show a witness's candidate ID, any prior decision, and the decisions on earlier candidates with its word."""
    fields: dict[str, Any] = {"candidate": candidate["id"]}
    if decided := decision(candidate):
        fields["decision"] = decided
    if same := candidates.same_word(candidate):
        fields["same_word_as"] = same
    return fields


def provisional(res: dict[str, Any], *read: LearningJob) -> dict[str, Any]:
    """Name the models read whose jobs did not finish their checks: such a model can disagree with the system.

    :param res: The tool's result, extended in place.
    :param read: The jobs whose models the tool read.
    :return: The result.
    """
    marks = [mark for job in read if (mark := job.provisional())]
    if marks:
        res["provisional"] = marks
    return res


def register(t: Tools) -> None:
    """Register the model tools.

    :param t: Shared tool context.
    :return: None.
    """
    project, jobs = t.project, t.jobs

    @t.tool("The learned model of a job (or its latest hypothesis while running). format: 'text' (compact listing "
            "per state), 'json', or 'dot'. `labels` ({state: name}, not while the job runs) gives states short "
            "meaningful names first; they show in the text and in replays, and are kept.")
    def get_hypothesis(job_id: str | None = None, format: str = "text",  # noqa: A002
                       labels: dict[str, str] | None = None) -> Any:
        """Render the latest hypothesis for a job, after saving any new state labels.

        :param job_id: Learning job ID.
        :param format: Text, JSON, or DOT.
        :param labels: Names for states of the model of a job that is not running.
        :return: The rendered hypothesis.
        """
        job = jobs.get(job_id)
        if format not in ("text", "json", "dot"):
            raise ValueError("format must be text, json or dot")
        if labels:
            job.label_states(labels)
        model = t.model(job.id)
        if format == "json":
            return model | ({"labels": job.labels} if job.labels else {})
        if format == "dot":
            return analysis.to_dot(model)
        return analysis.to_text(model, job.labels)

    @t.tool("Navigate a learned model (no system query). `predict`: outputs and states for the word `inputs`; "
            "compare with run_word to check a prediction on the system. `path`: shortest word whose last output "
            "contains `output` (a regex with `regex=true`). `distinguish`: shortest words that tell states "
            "`state_a` and `state_b` apart, e.g. to see why the learner separated them. `start` (predict, path) "
            "starts from that state instead of the initial one.")
    def query_model(kind: Literal["predict", "path", "distinguish"], job_id: str | None = None,
                    inputs: list[str] | None = None, output: str | None = None, regex: bool = False,
                    state_a: str | None = None, state_b: str | None = None, start: str | None = None,
                    limit: int = 3) -> dict[str, Any]:
        """Answer one question about a learned model.

        :param kind: predict, path, or distinguish.
        :param job_id: Learning job ID.
        :param inputs: Word to predict.
        :param output: Output substring or regular expression to reach.
        :param regex: Treat the output as a regex.
        :param state_a: First state to tell apart.
        :param state_b: Second state to tell apart.
        :param start: Starting state for predict and path.
        :param limit: Most distinguishing words.
        :return: The prediction, the path, or the distinguishing words.
        """
        model = t.model(job_id)
        if kind == "predict":
            need(kind, inputs=inputs)
            return analysis.run(model, inputs, start)
        if kind == "path":
            need(kind, output=output)
            found = analysis.shortest_path(model, output, regex=regex, start=start)
            return found if found is not None else {"word": None, "reason": f"no reachable output matches {output!r}"}
        need(kind, state_a=state_a, state_b=state_b)
        return analysis.distinguish(model, state_a, state_b, limit)

    @t.tool("Check a learned model for bugs (no system query). Replayable witnesses are kept as finding candidates "
            "(`candidate`): run_word(candidate=...) replays it on the system, record_finding(candidate_id=...) "
            "records it once reproduced. Decided candidates show a `decision` on the witness, such as 'recorded as "
            "f2' or 'dismissed'; `same_word_as` gives the decisions on earlier candidates with the same word. A "
            "model whose job has not finished its checks (running, time limit, stopped, needs refinement) is "
            "named in `provisional`: it can disagree with the system, so its candidates may not reproduce. Safety"
            " properties, patterns being regexes searched in each transition written 'input / output': `never`: "
            "`target` never happens. `requires`: every `target` is preceded by `requires` since the last `reset`; a "
            "step that is both `requires` and `reset` counts as `requires`. "
            "`absent_after`: after `trigger`, `target` does not happen until `release`; a step that is both `target` "
            "and `release` is a violation, so leave the releasing step out of `target`, and one that is both "
            "`trigger` and `release` releases. A violation comes with the shortest witness word. "
            "`suspicious`: without a property, inputs that answer with an error (`error` "
            "regex; default: error words or a 4xx/5xx status, never an output that starts with a 1xx-3xx status, ok "
            "or success) yet change the state, or that leave a different state when repeated; each entry is a "
            "question for the specification, with words to replay. An error that leaves the state as it was, such as"
            " a server error or a crash, is not listed: ask for it with `never`. `same_state`: do `history_a` and "
            "`history_b` (from `start`; [] is the state itself) reach the same state? e.g. ['login', 'logout'] vs []"
            " asks whether logout ends the session; if not, a shortest word that shows it and both words to replay. "
            "`equivalent`: run this job's model and `other_job`'s on the same words over their shared inputs. Each "
            "context is a pair of states both reach by a shortest word they answer alike, with every input that "
            "answers differently there (`differ`, both outputs). A candidate replays the word on both adapter "
            "versions when both bounds permit the same steps, including the differing input. Shortest word first, "
            "at most `limit` contexts; `contexts_total` and "
            "`differences_total` count all. The search stops at a difference: once you have explained one (an "
            "input one system refuses, say), pass its word in `known`, e.g. [['login']], to compare what lies "
            "behind it.")
    def check_model(kind: Literal["never", "requires", "absent_after", "suspicious", "same_state", "equivalent"],
                    job_id: str | None = None, target: str | None = None, requires: str | None = None,
                    reset: str | None = None, trigger: str | None = None, release: str | None = None,
                    error: str = structure.ERROR, history_a: list[str] | None = None,
                    history_b: list[str] | None = None, start: str | None = None,
                    other_job: str | None = None, known: list[list[str]] | None = None,
                    limit: int = 10) -> dict[str, Any]:
        """Run one check on a learned model.

        :param kind: A property kind (never, requires, absent_after), suspicious, same_state, or equivalent.
        :param job_id: Learning job ID.
        :param target: Pattern for the outcome under test (properties).
        :param requires: Pattern for a required earlier event (requires).
        :param reset: Pattern that clears the requirement (requires).
        :param trigger: Pattern that enables an absence check (absent_after).
        :param release: Pattern that ends the check (absent_after).
        :param error: Regular expression that recognizes error outputs (suspicious).
        :param history_a: First input word (same_state).
        :param history_b: Second input word (same_state).
        :param start: Starting state (same_state).
        :param other_job: Job whose model to compare with (equivalent).
        :param known: Words whose last input answers differently for a reason already explained; the comparison
            goes on behind it (equivalent).
        :param limit: Most entries (suspicious) or contexts (equivalent).
        :return: The check's verdict with words to replay.
        """
        job = jobs.get(job_id)
        model = t.model(job.id)
        read = [job]
        if kind in PROPERTY_KINDS:
            need(kind, target=target)
            res = properties.check(model, kind, target, requires=requires, reset=reset, trigger=trigger,
                                   release=release, bounds=job.bounds)
            if not res["holds"]:
                witness = res["witness"]
                candidate = replay.from_property(project, kind, target, job.id, job.params, witness)
                witness.update(candidate_fields(project.candidates, candidate))
        elif kind == "suspicious":
            res = structure.suspicious(model, error, limit)
            for entry in res["entries"]:
                entry.update(candidate_fields(project.candidates,
                                              replay.from_suspicious(project, job.id, job.params, entry)))
        elif kind == "same_state":
            need(kind, history_a=history_a, history_b=history_b)
            res = structure.compare_histories(model, history_a, history_b, start, bounds=job.bounds)
        else:
            need(kind, other_job=other_job)
            other = jobs.get(other_job)
            read.append(other)
            res = analysis.differences(model, t.model(other.id), limit=limit, known=known)
            res["a"] = {"job_id": job.id, "adapter_id": job.params["adapter_id"]}
            res["b"] = {"job_id": other.id, "adapter_id": other.params["adapter_id"]}
            for context in res["contexts"]:
                for entry in context["differ"]:
                    candidate = replay.from_difference(project, [job.id, other.id], job.params, other.params,
                                                       analysis.witness(context, entry))
                    if candidate is not None:
                        entry.update(candidate_fields(project.candidates, candidate))
        return provisional(res, *read)

    @t.tool("Optional, after learning: fuzz parameter values from eligible states of a finished model. Each test "
            "reaches a state by its access word, sends one input with a value outside the declared classes "
            "(`mutations` of a class's value: empty, padded, long, unicode, nul, newline, special, path, null for "
            "strings; zero, negative, off by one, 32/64-bit overflow, fraction, string for numbers; or `values` "
            "you give per parameter, sent from every state before any mutation; `mutations=[]` sends only "
            "them), then each suffix (`suffix`: 'w' the model's characterizing set, 'none', or "
            "words, each a list of inputs: [['publish']]). The value is used for the whole episode, access word "
            "included: every step using the same "
            "class of that parameter gets it, so the system sees one entity (not John, later John\\n). Runs no "
            "class's prediction matches are deviations: a missing class or a bug; each names the model's output for "
            "the same word with the class's own value (`class_value_gives`). Results are grouped by parameter "
            "class and effect. `other_class`: values the system treated like another class (`behaves_like`), one "
            "group per mutation, each a candidate: a bug when the value does not belong to that class. For "
            "fuzzing, drop size classes and echoes of the value from the mapper. Keep relations such as whether a "
            "published copy is equal in size or shorter. Episodes apply the model's bounds. "
            "`bounded_tests_skipped` counts tests whose fuzzed input is blocked. Mapper errors keep their run IDs "
            "in `errors` for inspecting the raw observations. Fuzz runs are stored, never evidence. A model whose job "
            "did not finish its checks is named in `provisional`: a deviation from it can be a learning gap "
            "rather than a fuzz finding. The parameters take turns by name, each mutation is tried once before it "
            "repeats on another input, and every value is sent once, from rotating states, before any is sent from "
            "a second state; `values_not_sent` counts the values no state has received yet. At most 500 runs per "
            "call; continue with `start`.", target=True)
    def fuzz_values(job_id: str | None = None, inputs: list[str] | None = None, states: list[str] | None = None,
                    mutations: list[str] | None = None, values: dict[str, list[Any]] | None = None,
                    suffix: str | list[list[str]] = "w", start: int = 0, max_runs: int = 100,
                    confirm: bool = True, seed: int = 0, limit: int = 10) -> dict[str, Any]:
        """Fuzz parameter values from the states of a learned model.

        :param job_id: Learning job whose model to use.
        :param inputs: Model inputs or actions to fuzz; default every input with parameters.
        :param states: State IDs to fuzz from; default every state.
        :param mutations: Mutation names; default all; [] for only `values`.
        :param values: Extra concrete values by parameter name, tested before the mutations.
        :param suffix: Words after the fuzzed step: 'w', 'none', or a list of words, each a list of inputs.
        :param start: First test to run: `next_start` of the previous call.
        :param max_runs: Most runs in this call.
        :param confirm: Recheck individual deviations and errors when the same concrete test value is available.
        :param seed: Seed for the classes chosen along access words and suffixes.
        :param limit: Most groups listed per verdict.
        :return: Tests per verdict (`counts`), groups per verdict (`groups`), the grouped deviations, errors and
            values that behave like another class, and `next_start`.
        """
        job = jobs.get(job_id)
        model = t.model(job.id)
        changed = differences(project, job, adapter=False)
        if changed:
            raise ValueError("fuzzing compares runs with the model's outputs, so the project must map them as it "
                             f"did for {job.id} (or learn again under the current setup): " + "; ".join(changed))
        missing = sorted(set(model["inputs"]) - project.inputs().keys())
        if missing:
            raise ValueError(f"the model's inputs {missing} are not in the current adapter's alphabet")
        report = fuzzing.fuzz(project, model, job_id=job.id, bounds=job.bounds, inputs=inputs, states=states,
                              mutations=mutations, values=values, suffix=suffix, start=start, max_runs=max_runs,
                              confirm=confirm, seed=seed, limit=limit)
        provisional(report, job)
        if job.params["adapter_id"] != project.adapter_id:
            report["warnings"] = [f"the current adapter {project.adapter_id} is not the job's "
                                  f"{job.params['adapter_id']}"]
        for verdict, name in (("deviation", "deviations"), ("error", "errors"), ("other_class", "other_class")):
            for group in report.get(name, ()):
                cid = replay.from_fuzz_group(project, job.id, verdict, group)
                if cid:
                    group["candidate"] = cid
        return report
