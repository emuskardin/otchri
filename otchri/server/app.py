"""Otchri MCP server: adapter and mapper loading, concrete queries, learning jobs, refinement, model queries."""

from __future__ import annotations

import argparse
import functools
import inspect
import json
import logging
import sys
import time
from importlib import resources
from pathlib import Path
from typing import Annotated, Any

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from otchri.adapter.host import AdapterError, AdapterTimeout
from otchri.analysis import fuzz as fuzzing
from otchri.analysis import model as analysis
from otchri.analysis import properties, structure
from otchri.core.project import BudgetExceeded, NoAdapter, NoMapper, Project, ProjectBusy
from otchri.learning.heuristics import growth
from otchri.learning.jobs import DEFAULT_MAX_STATES, Job, Jobs
from otchri.learning.oracles import DEFAULT_WALK_LEN, DEFAULT_WALKS_PER_SCENARIO, DEFAULT_WALKS_PER_STATE
from otchri.learning.refine import probe_params as probe_param_classes
from otchri.learning.refine import volatility

INSTRUCTIONS = """\
Otchri uses AALpy to learn finite-state Mealy models under a supplied adapter and mapper. Queries start from reset.
Use the `playbook` tool or the `otchri_learn` prompt for the workflow. Call `project_summary` when resuming.
Replay model findings on the target before reporting them.
"""

MAPPER_CONTRACT = """\
A mapper is one Python file defining `abstract(raw) -> str`, where `raw` is exactly what an adapter action returned.
The string is the abstract output symbol the learner sees.

Rules:
- Start coarse: a coarse first mapper gives a small, readable model. Merging outputs never causes a conflict by
  itself (identical inputs give identical outputs on a deterministic target). A conflict means input classes that
  behave differently, or something that varies by itself: a value the mapper keeps (drop it) or the target's own
  nondeterminism, which can be a bug. Otchri replays the conflict and says which, with the concrete traces.
- Deterministic and pure: same raw, same symbol. No I/O, no randomness, no state between calls.
- Keep what reflects behavior: status codes, error codes, entity states, presence/absence of things.
- Drop per-request noise: ids, tokens, timestamps, request ids, free-text messages whose wording varies.
- Unbounded values (counters, list lengths, totals) become small classes ("empty" / "nonempty") or are dropped.
  Learning assumes a finite-state (regular) system: an output that depends on an unbounded count makes the learner
  see infinitely many states.
- Short, readable symbols help you read the model later, e.g. "200 cart", "401 unauthenticated".
- It runs in a separate process; it may import the standard library.
- Terminal outputs: if some symbol means the system will answer nothing else afterwards (a closed connection, a
  crashed process), list it in a module-level `TERMINAL = {"NO_CONN"}`. Once a query sees it, the rest of the query
  is not run and its outputs are taken to be the same symbol, which saves most queries on network protocols. A
  sample of such queries still runs to the end; a different output there stops learning with the evidence.

Example:
    def abstract(raw):
        body = raw["body"]
        if "error" in body:
            return f"{raw['status']} {body['error']['code']}"
        return f"{raw['status']} ok"
"""

log = logging.getLogger("otchri")

DEFAULT_RAW_LIMIT = 4000
DEFAULT_VALIDATE_RAW_LIMIT = 1000
RawLimit = Annotated[int, Field(ge=0)] | None


def _clip(raw: Any, limit: int | None) -> Any:
    """Clip a raw observation for display.

    :param raw: Raw JSON value.
    :param limit: Maximum displayed JSON length, or None for the full observation.
    :return: The value or a preview with truncation metadata.
    """
    if limit is None:
        return raw
    text = json.dumps(raw)
    if len(text) <= limit:
        return raw
    return {"__truncated__": True, "chars": len(text), "head": text[:limit],
            "whole": "get_run(run_id, raw_limit=null)"}


def _label(path: str | None, config: dict[str, Any] | None, full: bool = False) -> str:
    """Describe an adapter version by its filename and configuration.

    :param path: Original adapter path.
    :param config: Adapter configuration.
    :param full: Include the full path to disambiguate filenames.
    :return: Compact display label.
    """
    name = (path if full else Path(path).name) if path else "?"
    if not config:
        return name
    text = json.dumps(config, separators=(",", ":"))
    return f"{name} {text if len(text) <= 80 else text[:80] + '…'}"


def _summary(value: Any, limit: int = 3000) -> Any:
    """Bound an event log field by its serialized size.

    :param value: Value to display.
    :param limit: Maximum preview length.
    :return: The value or a shortened JSON preview.
    """
    text = json.dumps(value, default=str)
    return value if len(text) <= limit else text[:limit] + "…"


def build_server(project: Project) -> MCPServer:
    """Register Otchri's tools and prompt on an MCP server.

    :param project: Project shared by the tools.
    :return: The configured MCP server.
    """
    server = MCPServer(name="otchri", instructions=INSTRUCTIONS)
    jobs = Jobs(project)

    def guard(fn):
        """Log tool calls and translate expected errors into MCP tool errors.

        :param fn: Synchronous or asynchronous tool function.
        :return: The wrapped tool.
        """
        expected = (NoAdapter, NoMapper, BudgetExceeded, AdapterError, AdapterTimeout, ValueError, FileNotFoundError)

        def record(k, started, result=None, exc=None):
            """Record the outcome of one tool invocation.

            :param k: Tool keyword arguments.
            :param started: Start time in epoch seconds.
            :param result: Successful tool response.
            :param exc: Expected tool exception, if any.
            :return: The result on success. Raises a tool error on failure.
            """
            args = {a: v for a, v in k.items() if not isinstance(v, Context)}
            took = round(time.time() - started, 3)
            if exc is None:
                project.store.log_event("tool", {"name": fn.__name__, "args": _summary(args, 1000), "ok": True,
                                                 "result": _summary(result), "s": took,
                                                 "chars": len(json.dumps(result, default=str))})
                log.info("tool %s ok (%.1fs)", fn.__name__, took)
                return result
            project.store.log_event("tool", {"name": fn.__name__, "args": _summary(args, 1000), "ok": False,
                                             "error": f"{type(exc).__name__}: {exc}", "s": took})
            log.info("tool %s failed: %s: %s", fn.__name__, type(exc).__name__, str(exc)[:200])
            raise ToolError(f"{type(exc).__name__}: {exc}") from exc

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def wrapped_async(*a, **k):
                """Invoke and log an asynchronous tool.

                :param a: Positional tool arguments.
                :param k: Keyword tool arguments.
                :return: The tool response.
                """
                started = time.time()
                try:
                    result = await fn(*a, **k)
                except expected as exc:
                    return record(k, started, exc=exc)
                return record(k, started, result)

            return wrapped_async

        @functools.wraps(fn)
        def wrapped(*a, **k):
            """Invoke and log a synchronous tool.

            :param a: Positional tool arguments.
            :param k: Keyword tool arguments.
            :return: The tool response.
            """
            started = time.time()
            try:
                result = fn(*a, **k)
            except expected as exc:
                return record(k, started, exc=exc)
            return record(k, started, result)

        return wrapped

    def guard_target(fn):
        """Guard a synchronous tool that drives or changes the target.

        :param fn: Tool function requiring target access.
        :return: The wrapped tool.
        """
        @guard
        @functools.wraps(fn)
        def wrapped(*a, **k):
            """Run a tool with exclusive target access.

            :param a: Positional tool arguments.
            :param k: Keyword tool arguments.
            :return: The tool response.
            """
            with project.target_access():
                return fn(*a, **k)

        return wrapped

    shown_inputs: set[str] = set()  # adapter versions whose input descriptions load_adapter returned this session

    @server.tool(description="How to write an adapter: the contract, rules, and an example.")
    def adapter_contract() -> str:
        """Describe the adapter interface.

        :return: The adapter contract, rules, and example.
        """
        import otchri.adapter as contract

        rules = (
            "\n\nRules:\n"
            "- One file, exactly one Adapter subclass, at least one @action.\n"
            "- reset() must restore the target's initial state AND clear per-run state kept on self.\n"
            "- Each @action is one abstract input. Return the raw observation (JSON-serializable): status, body,\n"
            "  relevant headers. Do NOT abstract or filter here; the mapper does that later, re-appliable to\n"
            "  stored traces.\n"
            "- Behave like a real client: keep the credentials/ids you were given and keep using them (e.g. still\n"
            "  send the old token after logout); that is how state bugs become observable.\n"
            "- Target settings (base URL, credentials) go in `config`, passed to load_adapter, read via self.config.\n"
            "- When an input takes a value that may matter (a quantity, a role, a file content, a payload), declare\n"
            "  its classes with @action(params=...) instead of hard-coding one value: Otchri draws a class per\n"
            "  step, stores it, and reports a conflict when classes behave differently, which you resolve with\n"
            "  split_input.\n"
            "- Keep the system finite-state as the abstraction sees it (learning assumes a regular language). An\n"
            "  input whose effect depends on how often it ran, or that must be balanced by another (add/remove,\n"
            "  push/pop), makes behaviour counter-like or context-free, and the model never converges. Inputs that\n"
            "  write content should write fresh content each time (or one of a bounded set of classes): writing the\n"
            "  same content repeatedly makes 'equal or not' depend on a count.\n"
            "- When diagnose_growth confirms a counter or nesting the adapter must bound (a count of observed\n"
            "  values: a term, a lag, a depth), track it on self and, past a small bound (2 or 3), return a raw\n"
            "  observation saying the input was not taken, without sending it to the target. Load the new version\n"
            "  with same_as and override reusable_prefix(raws) -> int: the number of leading steps of an old trace\n"
            "  before the bound is reached. Otchri then reuses every old trace up to there.\n"
        )
        return (contract.__doc__ or "") + rules

    @server.tool(description="Load and version a Python adapter with its config. Returns its ID and inputs. "
                             "For a behavior-preserving revision, pass the previous adapter ID as `same_as`. "
                             "A matching replay sample allows trace reuse under the current mapper. Raw-verified "
                             "traces work with any mapper. See `adapter_contract` for `reusable_prefix`.")
    @guard_target
    def load_adapter(path: str, config: dict[str, Any] | None = None, same_as: str | None = None,
                     sample: int = 20) -> dict[str, Any]:
        """Install a versioned adapter and optionally verify trace inheritance.

        :param path: Adapter source file.
        :param config: Configuration supplied to the adapter.
        :param same_as: Earlier version whose evidence to verify.
        :param sample: Maximum traces to replay.
        :return: Adapter identity, inputs, and any inheritance result.
        """
        before = project.store.adapter(project.adapter_id) if project.adapter_id else None
        res = project.load_adapter(path, config, same_as=same_as, sample=sample)
        # the agent has seen these descriptions: this session's load_adapter returned them for the previous version
        if before is not None and before["id"] in shown_inputs and before["inputs"] == res["inputs"]:
            res["inputs"] = sorted(res["inputs"])
            res["inputs_unchanged"] = True
            if before["params"] == res.get("params"):
                res.pop("params", None)
        shown_inputs.add(res["adapter_id"])
        return res

    @server.tool(description="Every adapter version of this project, oldest first: id, the file it was loaded "
                             "from, config, inputs, its own stored traces, the version it inherits traces from "
                             "(load_adapter's same_as), the traces learning can use, and which one is current.")
    @guard
    def list_adapters() -> list[dict[str, Any]]:
        """List the project's adapter versions.

        :return: Adapter versions and usable trace counts.
        """
        return project.adapters()

    @server.tool(description="Run every input once from the initial state and report what each returns or why it "
                             "failed. Use after load_adapter, before learning. Set raw_limit to cap the characters "
                             "shown per observation or null to show the full observation.")
    @guard_target
    def validate_adapter(raw_limit: RawLimit = DEFAULT_VALIDATE_RAW_LIMIT) -> dict[str, Any]:
        """Try each action and parameter combination after reset.

        :param raw_limit: Preview characters per raw observation, or None for the full value.
        :return: Per-input observations or errors.
        """
        report = project.validate_adapter()
        for entry in report["inputs"].values():
            if "raw" in entry:
                entry["raw"] = _clip(entry["raw"], raw_limit)
        return report

    @server.tool(description="Run abstract or concrete inputs from reset and store the trace. Returns mapped "
                             "outputs, or raw observations with `raw=true` or before a mapper is loaded. "
                             "`raw_limit=null` shows full observations.")
    @guard_target
    def run_word(inputs: list[str], raw: bool = False, raw_limit: RawLimit = DEFAULT_RAW_LIMIT) -> dict[str, Any]:
        """Execute a word and store its concrete trace.

        :param inputs: Abstract or concrete input spellings.
        :param raw: Return raw observations instead of symbols.
        :param raw_limit: Preview characters per raw observation, or None for the full value.
        :return: The run ID, outcome, and observations.
        """
        res = project.run_word(inputs)
        if project.mapper_id and not raw:
            try:
                outputs = project.map_raws([step["raw"] for step in res["steps"]])
            except (AdapterError, AdapterTimeout):  # the mapper fails on this observation: show it raw
                outputs = None
            if outputs is not None and len(outputs) == len(res["steps"]):
                for step, out in zip(res["steps"], outputs, strict=True):
                    del step["raw"]
                    step["output"] = out
                return res
        for step in res["steps"]:
            step["raw"] = _clip(step["raw"], raw_limit)
        return res

    @server.tool(description="Recent stored runs (newest first), optionally only for the current adapter.")
    @guard
    def list_runs(limit: int = 20, current_adapter_only: bool = True) -> list[dict[str, Any]]:
        """List recent recorded runs.

        :param limit: Maximum runs to return.
        :param current_adapter_only: Restrict the results to the current adapter.
        :return: Run summaries in reverse chronological order.
        """
        return project.store.list_runs(project.adapter_id if current_adapter_only else None, limit)

    @server.tool(description="One stored run with its raw observations. Set raw_limit to cap the characters "
                             "shown per observation or null to show the full observation.")
    @guard
    def get_run(run_id: int, raw_limit: RawLimit = DEFAULT_RAW_LIMIT) -> dict[str, Any]:
        """Read a stored run.

        :param run_id: ID of the run to retrieve.
        :param raw_limit: Preview characters per raw observation, or None for the full value.
        :return: Run metadata and raw observations.
        """
        run = project.store.run(run_id)
        if run is None:
            raise ValueError(f"no run {run_id}")
        for step in run["steps"]:
            step["raw"] = _clip(step["raw"], raw_limit)
        return run

    @server.tool(description="Set budget limits (max_queries, max_steps, max_wall_s); null removes a limit.")
    @guard
    def set_budget(max_queries: int | None = None, max_steps: int | None = None,
                   max_wall_s: float | None = None) -> dict[str, Any]:
        """Update the project's execution limits.

        :param max_queries: Maximum reset queries, or None to remove the limit.
        :param max_steps: Maximum dispatched steps, or None to remove the limit.
        :param max_wall_s: Maximum cumulative run time, or None to remove the limit.
        :return: Current usage, limits, and remaining budget.
        """
        return project.set_budget(max_queries=max_queries, max_steps=max_steps, max_wall_s=max_wall_s)

    @server.tool(description="Queries, steps and wall time used so far, with limits and what remains.")
    def budget_status() -> dict[str, Any]:
        """Read the project's execution budget.

        :return: Usage, limits, and remaining budget.
        """
        return project.budget_status()

    @server.tool(description="How to write a mapper (concrete observation -> abstract output symbol).")
    def mapper_contract() -> str:
        """Describe how to map raw observations to output symbols.

        :return: Mapper rules and an example.
        """
        return MAPPER_CONTRACT

    @server.tool(description="Run the same input word several times and report, per step, which raw fields change "
                             "between identical runs (ids, tokens, timestamps, reworded messages). Those must not "
                             "reach the output symbols. With a mapper set, also says whether its symbols are stable.")
    @guard_target
    def probe_volatility(inputs: list[str], repeats: int = 3) -> dict[str, Any]:
        """Repeat one concrete word to compare raw observations.

        :param inputs: Input word to concretize and repeat.
        :param repeats: Number of repetitions.
        :return: Variable fields and mapper stability, with evidence run IDs.
        """
        return volatility(project, inputs, repeats)

    @server.tool(description="Input refinement, step 1: run an input under each of its parameter classes (after "
                             "each prefix, followed by each suffix) and group the classes that behave alike. The "
                             "groups are a proposal for split_input. Inputs are abstract or concrete words.")
    @guard_target
    def probe_params(input: str, prefixes: list[list[str]] | None = None,  # noqa: A002
                     suffixes: list[list[str]] | None = None) -> dict[str, Any]:
        """Compare concrete classes in the supplied contexts.

        :param input: Input whose classes to compare.
        :param prefixes: Words before the input.
        :param suffixes: Words following the input.
        :return: Suggested groups and supporting observations.
        """
        return probe_param_classes(project, input, prefixes, suffixes)

    @server.tool(description="Split an input into named class groups, e.g. `add_item[valid]`. Each group is "
                             "`{param: [classes]}` or a list of `{param: class}` combinations. Omit `groups` "
                             "to split by class combination. Re-abstracts stored traces and scenarios.")
    @guard_target
    def split_input(input: str, groups: dict[str, Any] | None = None) -> dict[str, Any]:  # noqa: A002
        """Refine an input into groups of concrete classes.

        :param input: Input to split.
        :param groups: Named groups, or None to split by class combination.
        :return: Updated inputs and observation summary.
        """
        return project.set_partition(project.input_abstraction().split(input, groups), reason=f"split {input}")

    @server.tool(description="Merge abstract inputs of one action into one, e.g. merge_input(['add_item[one]', "
                             "'add_item[many]'], 'positive'); merging all of them (or naming just the action) makes "
                             "it one coarse input again. Use on merge_candidates from job_status.")
    @guard_target
    def merge_input(inputs: list[str], name: str | None = None) -> dict[str, Any]:
        """Merge groups of the same action.

        :param inputs: Input groups to combine.
        :param name: Optional name for the combined group.
        :return: Updated inputs and observation summary.
        """
        return project.set_partition(project.input_abstraction().merge(inputs, name), reason=f"merge {inputs}")

    @server.tool(description="Install a mapper file (abstract(raw) -> str). Every stored trace is re-abstracted "
                             "immediately, without querying the system: returns distinct outputs, symbols per input "
                             "and conflicts under the new mapper.")
    @guard_target
    def set_mapper(path: str) -> dict[str, Any]:
        """Install a mapper and reinterpret eligible stored traces.

        :param path: Python mapper file.
        :return: The new observation summary or mapper error.
        """
        return project.set_mapper(path)

    @server.tool(description="Stored traces as seen through the current mapper: distinct outputs, symbols per "
                             "input, conflicts.")
    @guard
    def observations() -> dict[str, Any]:
        """Summarize evidence under the current abstraction.

        :return: Output, conflict, and terminal-violation counts and examples.
        """
        return project.view().summary(terminal=project.terminal_outputs())

    @server.tool(description="Add risky input sequences for learning as `[{inputs, rationale}, ...]`. "
                             "Combined mode checks them and starts extra walks at their endpoints.")
    @guard
    def propose_scenarios(scenarios: list[dict[str, Any]]) -> dict[str, Any]:
        """Store words for the scenario oracle.

        :param scenarios: Input words with optional explanations.
        :return: Number and current projection of all scenarios.
        """
        current = project.add_scenarios(scenarios)
        return {"scenarios": len(current), "all": current}

    @server.tool(description="Start a background job with feature inputs in `alphabet`. Use `kv` or `lsharp`. "
                             "`oracle=auto` picks `combined` when scenarios exist and `random_w` otherwise. "
                             "`scenarios` replays scenarios only. `combined` also runs `walks_per_scenario` walks "
                             "from each scenario's end and random-W tests. `adapters=[{path, config, same_as}, ...]` "
                             "learns a batch in sequence and ends early on refinement. `workers` parallelizes "
                             "equivalence tests on isolated adapters. `time_limit_s` stops the job and reports "
                             "whether the latest hypothesis is likely final. `bounds=[{up, down, max}, ...]` "
                             "counts taken `up` inputs, reduces depth on optional `down` inputs, and answers "
                             "`(bounded)` at the limit without sending the `up` input. Suspected unbounded "
                             "counters or stacks stop with an `unbounded_state` report. Set "
                             "`stop_on_counter=false` to disable that check. `max_states` stops a model that "
                             "outgrows your estimate (default 200, null for no cap). "
                             "`properties=[{name, kind, target, ...}, ...]` takes check_property's arguments, checks "
                             "them on every hypothesis, and runs each violation on the system at once: it is either "
                             "reported as confirmed or refines the model.")
    @guard
    def start_learning(algorithm: str = "kv", oracle: str = "auto", alphabet: list[str] | None = None,
                       walks_per_state: int = DEFAULT_WALKS_PER_STATE, walk_len: int = DEFAULT_WALK_LEN,
                       max_states: int | None = DEFAULT_MAX_STATES, max_outputs: int = 40,
                       seed: int = 1, workers: int = 1, time_limit_s: float | None = None,
                       adapters: list[dict[str, Any]] | None = None,
                       walks_per_scenario: int = DEFAULT_WALKS_PER_SCENARIO,
                       bounds: list[dict[str, Any]] | None = None, stop_on_counter: bool = True,
                       properties: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Start a background learning job or an adapter batch.

        :param algorithm: AALpy learning algorithm.
        :param oracle: Equivalence-test strategy.
        :param alphabet: Feature inputs to learn.
        :param walks_per_state: Random walks per state.
        :param walk_len: Maximum random-walk length.
        :param max_states: State cap for hypotheses, or None for no cap.
        :param max_outputs: Distinct output cap.
        :param seed: Random seed.
        :param workers: Requested adapter worker count.
        :param time_limit_s: Optional job time limit.
        :param adapters: Optional adapters to learn in sequence.
        :param walks_per_scenario: Additional walks from each scenario in combined mode.
        :param bounds: Inputs not taken past a depth, to learn a counting or nesting system as a finite one.
        :param stop_on_counter: Stop when the system is confirmed to count or nest without bound while learning.
        :param properties: Safety properties to check during learning.
        :return: A brief status with the job or batch ID.
        """
        kw = {"algorithm": algorithm, "oracle": oracle, "alphabet": alphabet, "walks_per_state": walks_per_state,
              "walk_len": walk_len, "max_states": max_states, "max_outputs": max_outputs, "seed": seed,
              "workers": workers, "time_limit_s": time_limit_s, "walks_per_scenario": walks_per_scenario,
              "bounds": bounds, "stop_on_counter": stop_on_counter, "properties": properties}
        if adapters is not None:
            return jobs.start_batch(adapters, **kw).brief()
        job = jobs.start(**kw)
        return job.brief() | {"oracle": job.params["oracle"]}

    @server.tool(description="Read progress, warnings, reports, and merge candidates for a job or batch. Defaults "
                             "to the latest. `wait_s` caps the wait for completion, a new warning, or a newly "
                             "confirmed property violation. Property verdicts are `violated` (seen on the system), "
                             "`holds` (on the final model), or `open`. "
                             "`verbose=true` adds parameters, counters, and states per round.")
    @guard
    async def job_status(job_id: str | None = None, wait_s: float = 0, verbose: bool = False,
                         ctx: Context | None = None) -> dict[str, Any]:
        """Read progress, optionally waiting for completion, a new warning, or a new property violation.

        :param job_id: Job or batch ID. Defaults to the latest.
        :param wait_s: Maximum wait in seconds.
        :param verbose: Include detailed counters and parameters for a job.
        :param ctx: MCP context for progress notifications.
        :return: Current job or batch status.
        """
        selected = job_id or jobs.latest
        batch = jobs.get_batch(selected) if selected and selected.startswith("batch_") else None
        job = None if batch else jobs.get(job_id)
        monitored = batch or job

        def current() -> Job | None:
            """Find the job currently being monitored.

            :return: The active job, if one has started.
            """
            return batch.current() if batch else job

        def started() -> list[Job]:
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
        return job.status_dict() if verbose else job.brief()

    @server.tool(description="Ask a running learning job to stop at its next query.")
    @guard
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

    @server.tool(description="The learned model of a job (or its latest hypothesis while running). format: 'text' "
                             "(compact listing per state), 'json', or 'dot'.")
    @guard
    def get_hypothesis(job_id: str | None = None, format: str = "text") -> Any:  # noqa: A002
        """Render the latest hypothesis for a job.

        :param job_id: Learning job ID.
        :param format: Text, JSON, or DOT.
        :return: The rendered hypothesis.
        """
        model = _model(job_id)
        if format == "json":
            return model
        if format == "dot":
            return analysis.to_dot(model)
        if format == "text":
            return analysis.to_text(model, jobs.get(job_id).labels)
        raise ValueError("format must be text, json or dot")

    @server.tool(description="Find repeated inputs that drive hypothesis growth and test for counting or nesting. "
                             "Override the candidate with `segment` and its starting word with `prefix`. Live "
                             "checks require the job's adapter, mapper, and input partition. Use `confirm=false` "
                             "to inspect the hypothesis alone.")
    @guard
    def diagnose_growth(job_id: str | None = None, segment: list[str] | None = None,
                        prefix: list[str] | None = None, confirm: bool = True,
                        max_queries: int = 300) -> dict[str, Any]:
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
            partition = project.store.get_meta("partition", {})
            if (job.params["adapter_id"] != project.adapter_id or job.params["mapper_id"] != project.mapper_id
                    or job.params.get("input_partition", partition) != partition
                    or set(model["inputs"]) - project.inputs().keys()):
                raise ValueError("live growth diagnosis requires the job's adapter, mapper, and input partition")
            runner = growth.project_runner(project, job.bounds)
            return growth.diagnose(model, runner, segment, prefix, max_queries)

    @server.tool(description="Shortest input word (from the initial state, or `start`) whose last output contains "
                             "`output` (or matches it as a regex with regex=true), according to the learned model.")
    @guard
    def shortest_path(output: str, regex: bool = False, start: str | None = None,
                      job_id: str | None = None) -> dict[str, Any]:
        """Find the shortest word ending in a matching output.

        :param output: Output substring or regular expression.
        :param regex: Treat the output as a regex.
        :param start: Optional starting state.
        :param job_id: Learning job ID.
        :return: A witness with visited states, or a reason no match was found.
        """
        found = analysis.shortest_path(_model(job_id), output, regex=regex, start=start)
        return found if found is not None else {"word": None, "reason": f"no reachable output matches {output!r}"}

    @server.tool(description="Predicted outputs and states of the learned model for an input word (no system "
                             "query). Compare with run_word to check a prediction on the real system.")
    @guard
    def model_query(inputs: list[str], start: str | None = None, job_id: str | None = None) -> dict[str, Any]:
        """Predict a word's outputs and states using the model.

        :param inputs: Input word.
        :param start: Optional starting state.
        :param job_id: Learning job ID.
        :return: Starting state and predicted transitions.
        """
        return analysis.run(_model(job_id), inputs, start)

    @server.tool(description="Check a safety property on the learned model; a violation comes with the shortest "
                             "witness word. Patterns are regexes searched in each transition written 'input / "
                             "output'. kind 'never': target never happens. 'requires': every target is preceded by "
                             "`requires` since the last `reset`. 'absent_after': after `trigger`, target does not "
                             "happen until `release`.")
    @guard
    def check_property(kind: str, target: str, requires: str | None = None, reset: str | None = None,
                       trigger: str | None = None, release: str | None = None,
                       job_id: str | None = None) -> dict[str, Any]:
        """Check a safety property over the learned transitions.

        :param kind: Property kind.
        :param target: Pattern for the outcome under test.
        :param requires: Pattern for a required earlier event.
        :param reset: Pattern that clears the requirement.
        :param trigger: Pattern that enables an absence check.
        :param release: Pattern that ends the check.
        :param job_id: Learning job ID.
        :return: Property result and shortest violation witness, if any.
        """
        job = jobs.get(job_id)
        return properties.check(_model(job.id), kind, target, requires=requires, reset=reset, trigger=trigger,
                                release=release, bounds=job.bounds)

    @server.tool(description="Look for likely bugs in the learned model without a written property. "
                             "`error_changes_state`: an input answers with an error but changes the state. "
                             "`repeat_differs`: an input that succeeds twice leaves a different state than once. "
                             "Each entry has the number of affected states and an example: run `word` + `then` and "
                             "`compare_with` + `then` with run_word to see the difference on the system. Check "
                             "`error_outputs` and pass your own `error` regex if your symbols spell errors "
                             "differently. An entry is a question, not a verdict: compare it with the specification.")
    @guard
    def find_suspicious(job_id: str | None = None, error: str = structure.ERROR, limit: int = 10) -> dict[str, Any]:
        """List inputs that change the state on an error or when repeated.

        :param job_id: Learning job ID.
        :param error: Regular expression that recognizes error outputs.
        :param limit: Maximum number of entries.
        :return: Entries with example words, and the outputs taken as errors.
        """
        return structure.suspicious(_model(job_id), error, limit)

    @server.tool(description="Do two input words lead to the same state of the learned model? Use [] for the start "
                             "itself: compare_histories(['login', 'logout'], []) asks whether logout really ends the "
                             "session. If not, returns a shortest word (`then`) that shows the difference, and both "
                             "full words to `replay` with run_word. Replay omits inputs skipped by learning bounds.")
    @guard
    def compare_histories(history_a: list[str], history_b: list[str], start: str | None = None,
                          job_id: str | None = None) -> dict[str, Any]:
        """Compare the states reached by two words.

        :param history_a: First input word.
        :param history_b: Second input word.
        :param start: Optional starting state.
        :param job_id: Learning job ID.
        :return: The verdict, both states, and a word that tells them apart.
        """
        job = jobs.get(job_id)
        return structure.compare_histories(_model(job.id), history_a, history_b, start, bounds=job.bounds)

    @server.tool(description="Optional, after learning: fuzz parameter values from every state of a finished "
                             "model. Each test reaches a state by its access word, sends one input with a value "
                             "outside the declared classes (`mutations` of a class's value: empty, padded, long, "
                             "unicode, nul, newline, special, path, null for strings; zero, negative, off by one, "
                             "32/64-bit overflow, fraction, string for numbers; or `values` you give per parameter), "
                             "then each suffix (`suffix`: 'w' the model's characterizing set, 'none', or words). "
                             "The value is used for the whole episode, access word included: every step using "
                             "the same class of that parameter gets it, so the system sees one entity (not John, "
                             "later John\\n). Runs no class's prediction matches are deviations: a missing class "
                             "or a bug. Results are grouped by parameter class and effect. Fuzz runs are stored, "
                             "never evidence. Continue with `start`.")
    @guard_target
    def fuzz_values(job_id: str | None = None, inputs: list[str] | None = None, states: list[str] | None = None,
                    mutations: list[str] | None = None, values: dict[str, list[Any]] | None = None,
                    suffix: str | list[list[str]] = "w", start: int = 0, max_runs: int = 100,
                    confirm: bool = True, seed: int = 0, limit: int = 10) -> dict[str, Any]:
        """Fuzz parameter values from the states of a learned model.

        :param job_id: Learning job whose model to use.
        :param inputs: Model inputs or actions to fuzz; default every input with parameters.
        :param states: State IDs to fuzz from; default every state.
        :param mutations: Mutation names; default all; [] for only `values`.
        :param values: Extra concrete values by parameter name.
        :param suffix: Words after the fuzzed step: 'w', 'none', or a list of input words.
        :param start: First test to run: `next_start` of the previous call.
        :param max_runs: Most runs in this call.
        :param confirm: Recheck individual deviations and errors when the same concrete test value is available.
        :param seed: Seed for the classes chosen along access words and suffixes.
        :param limit: Most groups listed per verdict.
        :return: Counts, grouped deviations, errors, values that behave like another class, and `next_start`.
        """
        job = jobs.get(job_id)
        model = _model(job.id)
        partition = project.store.get_meta("partition", {})
        if job.params["mapper_id"] != project.mapper_id or job.params.get("input_partition", partition) != partition:
            raise ValueError("fuzzing compares runs with the model's outputs: set the job's mapper and input "
                             "partition again, or learn under the current ones")
        missing = sorted(set(model["inputs"]) - project.inputs().keys())
        if missing:
            raise ValueError(f"the model's inputs {missing} are not in the current adapter's alphabet")
        report = fuzzing.fuzz(project, model, job_id=job.id, inputs=inputs, states=states, mutations=mutations,
                              values=values, suffix=suffix, start=start, max_runs=max_runs, confirm=confirm,
                              seed=seed, limit=limit)
        warnings = []
        if job.status != "done":
            warnings.append(f"the job is {job.status}: its model may be incomplete, so a deviation can be a "
                            "learning gap rather than a fuzz finding")
        if job.params["adapter_id"] != project.adapter_id:
            warnings.append(f"the current adapter {project.adapter_id} is not the job's {job.params['adapter_id']}")
        if warnings:
            report["warnings"] = warnings
        return report

    @server.tool(description="Give states of a finished job's model short meaningful names. The labels appear in "
                             "get_hypothesis text and in replays.")
    @guard
    def label_states(labels: dict[str, str], job_id: str | None = None) -> dict[str, str]:
        """Persist readable labels for model states.

        :param labels: Map from state IDs to display labels.
        :param job_id: Learning job ID.
        :return: The job's updated labels.
        """
        return jobs.get(job_id).label_states(labels)

    @server.tool(description="All learning jobs of this project, earlier sessions' included: id, status, adapter, "
                             "mapper, alphabet, states. Use the ids with compare_models, get_hypothesis, "
                             "check_property.")
    @guard
    def list_jobs() -> list[dict[str, Any]]:
        """List current and restored learning jobs.

        :return: Job summaries with model sizes and versions.
        """
        out = []
        for j in jobs.jobs.values():
            m = j.latest_model
            row = {"job_id": j.id, "status": j.status, "adapter_id": j.params["adapter_id"],
                   "mapper_id": j.params["mapper_id"], "alphabet": j.params["alphabet"],
                   "states": len(m["states"]) if m else None}
            if j.earlier:
                row["session"] = "earlier"
            out.append(row)
        return out

    @server.tool(description="Compare two models on their shared inputs. Returns shortest witnesses grouped by "
                             "the input and outputs at the first divergence. Replay witnesses on both targets "
                             "with `run_word`.")
    @guard
    def compare_models(job_a: str, job_b: str, limit: int = 10) -> dict[str, Any]:
        """Compare two learned models on their shared inputs.

        :param job_a: First learning job ID.
        :param job_b: Second learning job ID.
        :param limit: Maximum witness groups to return.
        :return: Comparison and grouped witnesses.
        """
        ja, jb = jobs.get(job_a), jobs.get(job_b)
        res = analysis.differences(_model(job_a), _model(job_b), limit=limit)
        res["a"] = {"job_id": ja.id, "adapter_id": ja.params["adapter_id"]}
        res["b"] = {"job_id": jb.id, "adapter_id": jb.params["adapter_id"]}
        return res

    @server.tool(description="Shortest input words that tell two states of one model apart (different outputs), "
                             "e.g. to understand why the learner separated them.")
    @guard
    def distinguishing_sequence(state_a: str, state_b: str, job_id: str | None = None,
                                limit: int = 3) -> dict[str, Any]:
        """Find words whose outputs distinguish two states.

        :param state_a: First state ID.
        :param state_b: Second state ID.
        :param job_id: Learning job ID.
        :param limit: Maximum witness groups to return.
        :return: Equivalence result and distinguishing words.
        """
        return analysis.distinguish(_model(job_id), state_a, state_b, limit)

    def _model(job_id: str | None) -> dict[str, Any]:
        """Look up a job's latest saved hypothesis.

        :param job_id: Learning job ID.
        :return: Serialized hypothesis.
        """
        model = jobs.get(job_id).latest_model
        if model is None:
            raise ValueError("the job has no hypothesis yet")
        return model

    @server.tool(description="Save a confirmed `finding` with replay evidence, a `note`, an open `question`, "
                             "or a `retracted` entry. Pass `id` to update an existing entry.")
    @guard
    def record_finding(title: str, detail: str = "", kind: str = "finding", inputs: list[str] | None = None,
                       job_ids: list[str] | None = None, run_ids: list[int] | None = None,
                       id: str | None = None) -> dict[str, Any]:  # noqa: A002
        """Create or update a finding in the project.

        :param title: Short finding name.
        :param detail: Explanation and evidence.
        :param kind: Finding, note, question, or retracted.
        :param inputs: Relevant input word.
        :param job_ids: Supporting learning jobs.
        :param run_ids: Supporting concrete runs.
        :param id: Existing finding to update.
        :return: The saved finding.
        """
        return project.record_finding(title, detail, kind, finding_id=id, inputs=inputs, jobs=job_ids,
                                      runs=run_ids)

    @server.tool(description="Resume a project from its adapters, mapper, inputs, scenario count, jobs from all "
                             "sessions, findings, and budget usage.")
    @guard
    def project_summary() -> dict[str, Any]:
        """Gather the essential project state for a resumed session.

        :return: Adapters, mapper, jobs, findings, and budget usage.
        """
        labels: dict[str, str] = {}
        latest: dict[str, dict[str, Any]] = {}
        versions = project.adapters()
        origins: dict[str, set[str]] = {}
        for a in versions:
            origins.setdefault(Path(a["origin"]).name if a["origin"] else "?", set()).add(a["origin"])
        for a in versions:
            shared = len(origins[Path(a["origin"]).name if a["origin"] else "?"]) > 1
            label = labels[a["id"]] = _label(a["origin"], a["config"], full=shared)
            entry = latest.setdefault(label, {"versions": 0})
            entry |= {"id": a["id"], "traces": a["traces"], "versions": entry["versions"] + 1}
            entry.pop("current", None)  # the flag belongs to the version shown, the latest one
            if a["current"]:
                entry["current"] = True
        mid = project.mapper_id
        job_lines = []
        for j in jobs.jobs.values():
            m = j.latest_model
            size = f"{len(m['states'])} states" if m else "no model"
            line = (f"{j.id} {j.status}, {size} | {labels.get(j.params['adapter_id'], j.params['adapter_id'])} | "
                    f"{','.join(j.params['alphabet'])}")
            job_lines.append(line + (" | earlier session" if j.earlier else ""))
        out: dict[str, Any] = {
            "adapters": latest, "current_adapter": project.adapter_id,
            "mapper": {"id": mid, "path": project.store.mapper_origin(mid)} if mid else None,
            "inputs": sorted(project.inputs()) if project.adapter_id else [],
            "scenarios": len(project.store.get_meta("scenarios", [])),
            "jobs": job_lines, "findings": project.findings(),
            "budget_used": project.store.counts()}
        running = [b.id for b in jobs.batches.values() if b.status == "running"]
        running += [j.id for j in jobs.jobs.values() if j.status == "running"]
        if running:
            out["running"] = running
        return out

    @server.tool(description="The Otchri playbook: the recommended workflow from interface to findings. Read first.")
    def playbook() -> str:
        """Read the bundled learning playbook.

        :return: The playbook text.
        """
        return resources.files("otchri.server").joinpath("playbook.md").read_text()

    @server.prompt(name="otchri_learn", description="Playbook: learn a target's state machine and find suspicious "
                                                     "behavior.")
    def otchri_learn(target: str = "") -> str:
        """Build a learning prompt for an optional target.

        :param target: Target description.
        :return: The playbook and target description.
        """
        text = resources.files("otchri.server").joinpath("playbook.md").read_text()
        return text + (f"\n\nTarget: {target}\n" if target else "")

    return server


def setup_logging(path: Path) -> None:
    """Configure progress logging to stderr and the project log.

    :param path: Project log file.
    :return: None.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s otchri %(message)s", "%H:%M:%S")
    for handler in (logging.StreamHandler(sys.stderr), logging.FileHandler(path)):
        handler.setFormatter(fmt)
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def main(argv: list[str] | None = None) -> None:
    """Run the MCP server and close the project on exit.

    :param argv: Command-line arguments, or None to read the process arguments.
    :return: None.
    """
    parser = argparse.ArgumentParser(prog="otchri", description="Otchri MCP server")
    parser.add_argument("--project", required=True, type=Path, help="project directory (created if missing)")
    parser.add_argument("--step-timeout", type=float, default=30.0)
    parser.add_argument("--reset-timeout", type=float, default=60.0)
    args = parser.parse_args(argv)
    try:
        project = Project(args.project, step_timeout=args.step_timeout, reset_timeout=args.reset_timeout)
    except ProjectBusy as exc:
        parser.error(str(exc))
    try:
        setup_logging(project.root / "logs" / "otchri.log")
        build_server(project).run()
    finally:
        project.close()


if __name__ == "__main__":
    main()
