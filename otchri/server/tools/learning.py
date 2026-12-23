"""Learning jobs: start, follow, stop, and diagnose a growing hypothesis."""

from __future__ import annotations

import time
from typing import Any

import anyio
from mcp.server.mcpserver import Context

from otchri.learning.checks.hypothesis import DEFAULT_COUNTER_ROUNDS
from otchri.learning.heuristics import growth
from otchri.learning.jobs.job import DEFAULT_MAX_OUTPUTS, DEFAULT_MAX_STATES, LearningJob
from otchri.learning.jobs.progress import DEFAULT_LIKELY_FINAL_FACTOR, DEFAULT_LIKELY_FINAL_MIN_TESTS
from otchri.learning.jobs.registry import differences
from otchri.learning.system.sul import DEFAULT_TERMINAL_AUDIT_EVERY
from otchri.server.context import Tools

# the nested start_learning options and the job parameters they set
OPTIONS = {"oracle": {"kind": "oracle", "walks_per_state": "walks_per_state", "walk_len": "walk_len",
                      "walks_per_scenario": "walks_per_scenario", "workers": "workers", "seed": "seed"},
           "limits": {"max_states": "max_states", "max_outputs": "max_outputs", "time_limit_s": "time_limit_s",
                      "likely_final_factor": "likely_final_factor", "likely_final_min_tests": "likely_final_min_tests"},
           "checks": {"properties": "properties", "bounds": "bounds", "stop_on_counter": "stop_on_counter",
                      "counter_rounds": "counter_rounds", "counter_queries": "counter_queries",
                      "terminal_audit_every": "terminal_audit_every"}}


def register(t: Tools) -> None:
    """Register the learning-job tools.

    :param t: Shared tool context.
    :return: None.
    """
    project, jobs = t.project, t.jobs

    @t.tool("Start a background job that learns the feature inputs in `alphabet` (default: all) with `kv` or "
            "`lsharp`. `oracle={kind, walks_per_state, walk_len, walks_per_scenario, workers, seed}`: `kind=auto` "
            "picks `combined` when scenarios exist and `random_w` otherwise; `scenarios` replays scenarios only; "
            "`combined` runs scenarios, scenario-seeded walks, and random-W tests in that order. `workers` requests "
            "parallel equivalence tests after worker isolation checks. `limits` accepts `max_states`, `max_outputs`, "
            f"and `time_limit_s`. `max_states` defaults to {DEFAULT_MAX_STATES} and can be null for no state cap; "
            f"`max_outputs` (distinct output symbols) defaults to {DEFAULT_MAX_OUTPUTS}. `time_limit_s` stops "
            "the job and reports whether the latest hypothesis is likely final: it passed at least "
            f"`likely_final_factor` (default {DEFAULT_LIKELY_FINAL_FACTOR}) times the tests any earlier round needed "
            f"for its counterexample, and at least `likely_final_min_tests` (default {DEFAULT_LIKELY_FINAL_MIN_TESTS})."
            " `checks={properties, bounds, stop_on_counter, counter_rounds, counter_queries, terminal_audit_every}`: "
            "`properties=[{name, kind, target, ...}]` take check_model's arguments. Each witness "
            "is compared with exact stored evidence or a live run. "
            "`bounds=[{up, down, max}]` skips `up` past `max` and supplies `(bounded)` or the terminal output. "
            "`stop_on_counter` (default true) stops with an `unbounded_state` report when the system counts or "
            "nests without bound: a pump chain that grew over `counter_rounds` hypotheses in a row (default "
            f"{DEFAULT_COUNTER_ROUNDS}) is checked with at most `counter_queries` words (default "
            f"{growth.DEFAULT_MAX_QUERIES}). `terminal_audit_every` (default {DEFAULT_TERMINAL_AUDIT_EVERY}): one in "
            "this many queries cut at a terminal output runs to the end. "
            "`adapters=[{path, config, same_as}]` learns a batch in sequence. "
            "`verify=job_id` runs job setup and checks that job's saved model with its saved bounds. "
            "Leave `checks.bounds` out when verifying, and `seed` too: verify then draws tests no job has run. A "
            "passing check ends `verified`, or `not_tested` when stored traces answered every test and none reached "
            "the system. A counterexample ends `refuted` and is available for the next job. `stored_conflicts` in "
            "the result means the stored traces already conflict: the job replays those runs and stops without "
            "learning.")
    def start_learning(alphabet: list[str] | None = None, algorithm: str = "kv",
                       oracle: dict[str, Any] | None = None, limits: dict[str, Any] | None = None,
                       checks: dict[str, Any] | None = None, adapters: list[dict[str, Any]] | None = None,
                       verify: str | None = None) -> dict[str, Any]:
        """Start a background learning job, an adapter batch, or a check of a finished model.

        :param alphabet: Feature inputs to learn.
        :param algorithm: AALpy learning algorithm.
        :param oracle: Equivalence-test strategy and its budget.
        :param limits: Caps on states, distinct outputs and time.
        :param checks: Properties, bounds, and the counter check, run while learning.
        :param adapters: Optional adapters to learn in sequence.
        :param verify: A finished job whose model to test instead of learning one.
        :return: A brief status with the job or batch ID.
        """
        kw: dict[str, Any] = {"algorithm": algorithm, "alphabet": alphabet}
        for name, given in (("oracle", oracle), ("limits", limits), ("checks", checks)):
            given = dict(given or {})
            unknown = sorted(set(given) - set(OPTIONS[name]))
            if unknown:
                raise ValueError(f"{name} has no option {unknown}; options: {list(OPTIONS[name])}")
            kw |= {OPTIONS[name][k]: v for k, v in given.items()}
        if verify is not None:
            if adapters is not None:
                raise ValueError("verify checks one job's model: leave adapters out")
            kw["verify"] = verify
        if adapters is not None:
            return jobs.start_batch(adapters, **kw).brief()
        job = jobs.start(**kw)
        out = job.brief() | {"oracle": job.params["oracle"]}
        if job.stored_conflicts:
            out["stored_conflicts"] = {
                "count": job.stored_conflicts,
                "next": "The stored traces already conflict under this mapper and input groups, so the job "
                        "replays the conflicting runs and stops with a conflict report instead of learning. "
                        "observations() lists the conflicts; change the mapper (set_output_mapper) "
                        "or the input groups (input_partitioning) first, unless you want that replay."}
        return out

    @t.tool("Read progress, warnings, reports, and merge candidates for a job or batch. Defaults "
            "to the latest; after a server restart that is the latest job, since batches are not kept. "
            "`wait_s` caps the wait for completion, a new warning, or a newly "
            "confirmed property violation. Property verdicts are `violated` (seen on the system), "
            "`holds` (on the final model), or `open`. A finished model adds `suspicious` (counts per rule), the "
            "job's undecided finding `candidates`, and `next_tools`. "
            "`model_status` describes the latest snapshot and its completed comparisons. `verbose=true` adds "
            "live runs by purpose, parameters, and states per round. `include_phases=true` adds completed "
            "phase intervals and costs to a job's detailed status.")
    async def job_status(job_id: str | None = None, wait_s: float = 0, verbose: bool = False,
                         include_phases: bool = False, ctx: Context | None = None) -> dict[str, Any]:
        """Read progress, optionally waiting for completion, a new warning, or a new property violation.

        :param job_id: Job or batch ID. Defaults to the latest.
        :param wait_s: Maximum wait in seconds.
        :param verbose: Include detailed counters and parameters for a job.
        :param include_phases: Include detailed status and the timing and costs of completed phases for a job.
        :param ctx: MCP context for progress notifications.
        :return: Current job or batch status.
        """
        selected = job_id or jobs.latest
        batch = jobs.get_batch(selected) if selected and selected.startswith("batch_") else None
        job = None if batch else jobs.get(job_id)
        monitored = batch or job

        def current() -> LearningJob | None:
            """Find the job currently being monitored.

            :return: The active job, if one has started.
            """
            return batch.current() if batch else job

        def started() -> list[LearningJob]:
            """List the jobs whose violations this call reports.

            :return: The job, or every job the batch has started.
            """
            return [item["job"] for item in batch.items if "job" in item] if batch else [job]

        deadline = time.monotonic() + max(wait_s, 0)
        initial = current()
        warned_job = initial if initial and "warning" in initial.progress() else None
        last = None
        while monitored.status == "running" and time.monotonic() < deadline:
            active = current()
            progress = active.progress() if active else None
            if active and active.status == "running" and active is not warned_job and "warning" in progress:
                break
            if any(len(j.violations) > j.violations_reported for j in started()):
                break
            summary = progress["summary"] if progress else "loading adapter"
            if batch and active:
                summary = f"{active.id}: {summary}"
            if ctx is not None and summary != last:
                await ctx.report_progress(active.round if active else 0, None, summary)
                last = summary
            await anyio.sleep(min(0.5, max(0, deadline - time.monotonic())))
        for j in started():
            j.violations_reported = len(j.violations)
        if batch:
            return batch.brief()
        return job.status_dict(include_phases=include_phases) if verbose or include_phases else job.brief()

    @t.tool("Ask a running learning job to stop at its next query.")
    def stop_job(job_id: str | None = None) -> dict[str, Any]:
        """Ask a job or batch to stop and briefly wait for it.

        :param job_id: Job or batch ID. Defaults to the latest.
        :return: Current status after the stop request.
        """
        if (job_id or jobs.latest or "").startswith("batch_"):
            batch = jobs.get_batch(job_id or jobs.latest)
            batch.stop()
            batch.thread.join(timeout=30)
            return batch.brief()
        job = jobs.get(job_id)
        if job.status == "running":
            job.stop_event.set()
            job.thread.join(timeout=30)
        return job.brief()

    @t.tool("Find repeated inputs that drive hypothesis growth and test for counting or nesting. "
            "Override the candidate with `segment` and its starting word with `prefix`. Live "
            "checks require the job's adapter, mapper, and input partition. Use `confirm=false` "
            "to inspect the hypothesis alone.")
    def diagnose_growth(job_id: str | None = None, segment: list[str] | None = None,
                        prefix: list[str] | None = None, confirm: bool = True,
                        max_queries: int = growth.DEFAULT_MAX_QUERIES) -> dict[str, Any]:
        """Find, confirm and explain a counter behind a growing hypothesis.

        :param job_id: Learning job ID.
        :param segment: Segment to pump instead of the automatic candidates.
        :param prefix: Word to pump from instead of the candidate's access word.
        :param confirm: Run words on the system; without, report the hypothesis's pump chains only.
        :param max_queries: Most words to check on the system.
        :return: Pump chains, or the confirmation with counting fields, cause and next step.
        """
        job = jobs.get(job_id)
        model = job.latest_model
        if model is None:
            raise ValueError("the job has no hypothesis yet")
        if not confirm:
            return {"pumps": growth.pumps(model, top=5, segments=[segment] if segment else None)}
        with project.target_access():
            changed = differences(project, job)
            if changed:
                raise ValueError("live growth diagnosis needs the project to answer as it did for the job: "
                                 + "; ".join(changed))
            runner = growth.project_runner(project, job.bounds)
            return growth.diagnose(model, runner, segment, prefix, max_queries)
