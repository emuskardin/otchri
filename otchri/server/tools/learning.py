"""Learning experiments: start, follow, stop, and diagnose a growing hypothesis."""

from __future__ import annotations

import time
from typing import Any

import anyio
from mcp.server.mcpserver import Context

from otchri.learning.checks.hypothesis import DEFAULT_COUNTER_ROUNDS
from otchri.learning.experiments.batch import Batch
from otchri.learning.experiments.experiment import DEFAULT_MAX_OUTPUTS, DEFAULT_MAX_STATES, Experiment
from otchri.learning.experiments.progress import DEFAULT_LIKELY_FINAL_FACTOR, DEFAULT_LIKELY_FINAL_MIN_TESTS
from otchri.learning.experiments.registry import differences
from otchri.learning.growth import counter_check, growth
from otchri.learning.growth.word_runner import project_runner
from otchri.learning.system.sul import DEFAULT_TERMINAL_AUDIT_EVERY
from otchri.server.context import Tools

# the nested start_learning options and the experiment parameters they set
OPTIONS = {"oracle": {"kind": "oracle", "walks_per_state": "walks_per_state", "walk_len": "walk_len",
                      "workers": "workers", "seed": "seed"},
           "limits": {"max_states": "max_states", "max_outputs": "max_outputs", "time_limit_s": "time_limit_s",
                      "likely_final_factor": "likely_final_factor", "likely_final_min_tests": "likely_final_min_tests"},
           "checks": {"properties": "properties", "bounds": "bounds", "stop_on_counter": "stop_on_counter",
                      "counter_rounds": "counter_rounds", "counter_queries": "counter_queries",
                      "terminal_audit_every": "terminal_audit_every"}}


def current(monitored: Experiment | Batch) -> Experiment | None:
    """:return: The experiment that runs now: of a batch, the active one, if one has started."""
    return monitored.current() if isinstance(monitored, Batch) else monitored


def started(monitored: Experiment | Batch) -> list[Experiment]:
    """:return: The experiment, or every experiment that a batch has started."""
    if isinstance(monitored, Batch):
        return [item["experiment"] for item in monitored.items if "experiment" in item]
    return [monitored]


async def wait_for_news(monitored: Experiment | Batch, wait_s: float, ctx: Context | None) -> None:
    """Wait until an experiment ends, warns, or confirms a new property violation, and report progress meanwhile.

    :param monitored: Experiment or batch.
    :param wait_s: Maximum wait in seconds.
    :param ctx: MCP context for progress notifications.
    :return: None.
    """
    deadline = time.monotonic() + max(wait_s, 0)
    first = current(monitored)
    warned_before = first if first and "warning" in first.progress() else None
    reported = None
    while monitored.status == "running" and time.monotonic() < deadline:
        active = current(monitored)
        progress = active.progress() if active else {"summary": "loading input mapper"}
        if active and active.status == "running" and active is not warned_before and "warning" in progress:
            return
        if any(len(one.violations) > one.violations_reported for one in started(monitored)):
            return
        summary = progress["summary"]
        if active and active is not monitored:
            summary = f"{active.id}: {summary}"
        if ctx is not None and summary != reported:
            await ctx.report_progress(active.round if active else 0, None, summary)
            reported = summary
        await anyio.sleep(min(0.5, max(0, deadline - time.monotonic())))


def register(t: Tools) -> None:
    """Register the learning-experiment tools.

    :param t: Shared tool context.
    :return: None.
    """
    project, experiments = t.project, t.experiments

    @t.tool(
        "Start a background experiment that learns the feature inputs in `alphabet` (default: all) with `kv` or "
        "`lsharp`. `oracle={kind, walks_per_state, walk_len, workers, seed}`: `random_w` tests each hypothesis "
        "with AALpy's random-W method; `scenarios` runs only the proposed scenarios, on the finished model; "
        "`combined` does both; `auto` picks `combined` when scenarios exist and `random_w` otherwise. A finished "
        "model must also agree with the stored traces and `properties`; one that does not is learned again with "
        "the word it got wrong. `workers` runs the tests on several input mapper copies, after a check that the "
        "copies do not influence each other. `limits` accepts `max_states`, `max_outputs`, "
        f"and `time_limit_s`. `max_states` defaults to {DEFAULT_MAX_STATES} and can be null for no state cap; "
        f"`max_outputs` (distinct output symbols) defaults to {DEFAULT_MAX_OUTPUTS}. `time_limit_s` stops "
        "the experiment and reports whether the latest hypothesis is likely final: it passed at least "
        f"`likely_final_factor` (default {DEFAULT_LIKELY_FINAL_FACTOR}) times the tests any earlier learning round "
        f"needed for its counterexample, and at least `likely_final_min_tests` (default "
        f"{DEFAULT_LIKELY_FINAL_MIN_TESTS})."
        " `checks={properties, bounds, stop_on_counter, counter_rounds, counter_queries, terminal_audit_every}`: "
        "`properties=[{name, kind, target, ...}]` take check_model's arguments. Every place "
        "where the finished model breaks one is compared with a stored query of the same word or a live one, and "
        "is a suspected bug when the system does it. "
        "`bounds=[{up, down, max}]` skips `up` past `max` and supplies `(bounded)` or the terminal output. "
        "`stop_on_counter` (default true) stops with an `unbounded_state` report when the system counts or "
        "nests without bound: a pump chain that grew over `counter_rounds` hypotheses in a row (default "
        f"{DEFAULT_COUNTER_ROUNDS}) is checked with at most `counter_queries` words (default "
        f"{counter_check.DEFAULT_MAX_QUERIES}). `terminal_audit_every` (default "
        f"{DEFAULT_TERMINAL_AUDIT_EVERY}): one in this many queries cut at a terminal output runs to the end. "
        "`input_mappers=[{path, config, same_as}]` learns a batch in sequence. "
        "`verify=experiment_id` runs experiment setup and checks that experiment's saved model with its saved "
        "bounds and, unless given, its `max_states` and `max_outputs`. It first loads the input mapper version the "
        "model was learned with, which stays current; `input_mapper_loaded` in the result says when that is "
        "another one "
        "than before. `verify=[experiment_id, ...]` verifies several models in one "
        "batch, those of one input mapper version together. Leave `checks.bounds` out when verifying, "
        "and `seed` too: verify then draws tests no experiment has run. A passing check ends `verified`, or "
        "`not_tested` when stored traces answered every test and none reached the system. A counterexample ends "
        "`refuted` and is available for the next experiment. "
        "`stored_conflicts` in the result means the stored traces already conflict: the experiment replays those "
        "queries and stops without learning."
    )
    def start_learning(
        alphabet: list[str] | None = None,
        algorithm: str = "kv",
        oracle: dict[str, Any] | None = None,
        limits: dict[str, Any] | None = None,
        checks: dict[str, Any] | None = None,
        input_mappers: list[dict[str, Any]] | None = None,
        verify: str | list[str] | None = None,
    ) -> dict[str, Any]:
        """Start a background learning experiment, an input mapper batch, or a check of a finished model.

        :param alphabet: Feature inputs to learn.
        :param algorithm: AALpy learning algorithm.
        :param oracle: Equivalence-test strategy and its budget.
        :param limits: Caps on states, distinct outputs and time.
        :param checks: Properties, bounds, and the counter check.
        :param input_mappers: Optional input mappers to learn in sequence.
        :param verify: A finished experiment whose model to test instead of learning one, or several.
        :return: A brief status with the experiment or batch ID.
        """
        kw: dict[str, Any] = {"algorithm": algorithm, "alphabet": alphabet}
        for name, given in (("oracle", oracle), ("limits", limits), ("checks", checks)):
            given = dict(given or {})
            unknown = sorted(set(given) - set(OPTIONS[name]))
            if unknown:
                raise ValueError(f"{name} has no option {unknown}; options: {list(OPTIONS[name])}")
            kw |= {OPTIONS[name][k]: v for k, v in given.items()}
        if verify is not None:
            if input_mappers is not None:
                raise ValueError("verify loads the input mapper version of each model: leave input_mappers out")
            if isinstance(verify, list):
                return experiments.verify_batch(verify, **kw).brief()
            kw["verify"] = verify
        if input_mappers is not None:
            return experiments.start_batch(input_mappers, **kw).brief()
        before = project.input_mapper_id
        experiment = experiments.start(**kw)
        out = experiment.brief() | {"oracle": experiment.params["oracle"]}
        if verify is not None and (loaded := project.loaded_instead_of(before)):
            out["input_mapper_loaded"] = loaded
        if experiment.stored_conflicts:
            out["stored_conflicts"] = {
                "count": experiment.stored_conflicts,
                "next": "The stored traces already conflict under this output mapper and input groups, so the "
                        "experiment "
                        "replays the conflicting queries and stops with a conflict report instead of learning. "
                        "observations() lists the conflicts; change the output mapper (set_output_mapper) "
                        "or the input groups (input_partitioning) first, unless you want that replay."}
        return out

    @t.tool("Read progress, warnings, reports, and merge candidates for an experiment or batch. Defaults "
            "to the latest; after a server restart that is the latest experiment, since batches are not kept. "
            "`wait_s` caps the wait for completion, a new warning, or a newly "
            "confirmed property violation. Property verdicts are `violated` (seen on the system), "
            "`holds` (on the final model), or `open`. A finished model adds `suspicious` (counts per rule), "
            "`suspected_bugs` (how many of the experiment's have each category, `to_judge` for those without one), and "
            "`next_tools`. `stored_evidence_only` marks a model learned without a query to the system: it is as old as "
            "the stored traces. "
            "`model_status` describes the latest snapshot and its completed comparisons. `verbose=true` adds "
            "live queries by purpose, parameters, and states per learning round. `include_phases=true` adds completed "
            "phase intervals and costs to an experiment's detailed status.")
    async def experiment_status(experiment_id: str | None = None, wait_s: float = 0, verbose: bool = False,
                                include_phases: bool = False, ctx: Context | None = None) -> dict[str, Any]:
        """Read progress, optionally waiting for completion, a new warning, or a new property violation.

        :param experiment_id: Experiment or batch ID. Defaults to the latest.
        :param wait_s: Maximum wait in seconds.
        :param verbose: Include detailed counters and parameters for an experiment.
        :param include_phases: Include detailed status and the timing and costs of completed phases for an experiment.
        :param ctx: MCP context for progress notifications.
        :return: Current experiment or batch status.
        """
        selected = experiment_id or experiments.latest
        batch = experiments.get_batch(selected) if selected and selected.startswith("batch_") else None
        experiment = None if batch else experiments.get(experiment_id)
        monitored = batch or experiment

        await wait_for_news(monitored, wait_s, ctx)
        for one in started(monitored):
            one.violations_reported = len(one.violations)
        if batch:
            return batch.brief()
        if verbose or include_phases:
            return experiment.status_dict(include_phases=include_phases)
        return experiment.brief()

    @t.tool("Ask a running learning experiment to stop at its next query.")
    def stop_experiment(experiment_id: str | None = None) -> dict[str, Any]:
        """Ask an experiment or batch to stop and briefly wait for it.

        :param experiment_id: Experiment or batch ID. Defaults to the latest.
        :return: Current status after the stop request.
        """
        if (experiment_id or experiments.latest or "").startswith("batch_"):
            batch = experiments.get_batch(experiment_id or experiments.latest)
            batch.stop()
            batch.thread.join(timeout=30)
            return batch.brief()
        experiment = experiments.get(experiment_id)
        if experiment.status == "running":
            experiment.stop_event.set()
            experiment.thread.join(timeout=30)
        return experiment.brief()

    @t.tool("Find repeated inputs that drive hypothesis growth and test for counting or nesting. "
            "Override the candidate with `segment` and its starting word with `prefix`. Live "
            "checks require the experiment's input mapper, output mapper, and input partition. Use `confirm=false` "
            "to inspect the hypothesis alone.")
    def diagnose_growth(experiment_id: str | None = None, segment: list[str] | None = None,
                        prefix: list[str] | None = None, confirm: bool = True,
                        max_queries: int = counter_check.DEFAULT_MAX_QUERIES) -> dict[str, Any]:
        """Find, confirm and explain a counter behind a growing hypothesis.

        :param experiment_id: Learning experiment ID.
        :param segment: Segment to pump instead of the automatic candidates.
        :param prefix: Word to pump from instead of the candidate's access word.
        :param confirm: Run words on the system; without, report the hypothesis's pump chains only.
        :param max_queries: Most words to check on the system.
        :return: Pump chains, or the confirmation with counting fields, cause and next step.
        """
        experiment = experiments.get(experiment_id)
        model = experiment.latest_model
        if model is None:
            raise ValueError("the experiment has no hypothesis yet")
        if not confirm:
            return {"pumps": growth.pumps(model, top=5, segments=[segment] if segment else None)}
        with project.target.access():
            changed = differences(project, experiment)
            if changed:
                raise ValueError("live growth diagnosis needs the project to answer as it did for the experiment: "
                                 + "; ".join(changed))
            runner = project_runner(project, experiment.bounds)
            return counter_check.diagnose(model, runner, segment, prefix, max_queries)
