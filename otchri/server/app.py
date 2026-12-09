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
from typing import Any

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from otchri.adapter.host import AdapterError, AdapterTimeout
from otchri.analysis import model as analysis
from otchri.analysis import properties
from otchri.core.project import BudgetExceeded, NoAdapter, NoMapper, Project
from otchri.learning.jobs import Job, Jobs
from otchri.learning.refine import probe_params as probe_param_classes
from otchri.learning.refine import volatility

INSTRUCTIONS = """\
Otchri learns a state machine (Mealy machine) of a stateful system by active automata learning (AALpy).
You supply the abstraction: an adapter that turns abstract inputs into concrete requests, and later a mapper that
turns concrete observations into abstract output symbols. Otchri runs the queries, stores every concrete trace,
learns, and tells you where the abstraction breaks.

Assumption: the system, as your abstraction shows it, is finite-state (its behaviour is a regular language).
Behaviour that depends on an unbounded count or nesting (how many items or lines, balanced add/remove, depth,
ever-new ids) is not, and learning keeps adding states. Abstract it to a few bounded classes (mapper), drive it with
fresh or bounded values (adapter), or leave it out of the alphabet.

Learn one feature at a time: cost grows quickly with the input alphabet (and less with the outputs), so pick a
small alphabet per run (about 4-8 inputs) with start_learning(alphabet=[...]) rather than the whole system at once.

Workflow: adapter (adapter_contract, load_adapter, validate_adapter) -> mapper (probe_volatility, mapper_contract,
set_mapper) -> learn (start_learning, job_status; on needs_refinement read the report and refine the outputs with
set_mapper or the inputs with split_input, then restart) -> analyze (get_hypothesis, shortest_path, model_query,
check_property, compare_models, confirm with run_word). Read the `playbook` tool first (also served
as the `otchri_learn` prompt). Every query resets the target first.
"""

MAPPER_CONTRACT = """\
A mapper is one Python file defining `abstract(raw) -> str`, where `raw` is exactly what an adapter action returned.
The string is the abstract output symbol the learner sees.

Rules:
- Start coarse and refine only on evidence: Otchri reports a conflict, with the concrete traces, when two
  behaviors you merged need to be told apart. A coarse first mapper gives a small, readable model.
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

RAW_LIMIT = 4000  # characters of one raw observation shown in a tool result
VALIDATE_RAW_LIMIT = 1000  # ...in validate_adapter, which shows one per input (get_run has them whole)
WAIT_MAX_S = 1800  # job_status(wait_s) blocks at most this long; it returns early on anything to act on


def _clip(raw: Any, limit: int = RAW_LIMIT) -> Any:
    text = json.dumps(raw)
    if len(text) <= limit:
        return raw
    return {"__truncated__": True, "chars": len(text), "head": text[:limit], "whole": "get_run(run_id)"}


def _label(path: str | None, config: dict[str, Any] | None, full: bool = False) -> str:
    """An adapter as a person names it: its file and config, e.g. 'asyncssh.py {"port":2201}' (the whole path with
    ``full``, when two adapter files share a name)."""
    name = (path if full else Path(path).name) if path else "?"
    if not config:
        return name
    text = json.dumps(config, separators=(",", ":"))
    return f"{name} {text if len(text) <= 80 else text[:80] + '…'}"


def _summary(value: Any, limit: int = 3000) -> Any:
    text = json.dumps(value, default=str)
    return value if len(text) <= limit else text[:limit] + "…"


def build_server(project: Project) -> MCPServer:
    server = MCPServer(name="otchri", instructions=INSTRUCTIONS)
    jobs = Jobs(project)

    def guard(fn):
        """Turn expected failures into tool errors, and log every call to the project's event log and the
        server log. Works for plain and async tools."""
        expected = (NoAdapter, NoMapper, BudgetExceeded, AdapterError, ValueError, FileNotFoundError)

        def record(k, started, result=None, exc=None):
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
                started = time.time()
                try:
                    result = await fn(*a, **k)
                except expected as exc:
                    return record(k, started, exc=exc)
                return record(k, started, result)

            return wrapped_async

        @functools.wraps(fn)
        def wrapped(*a, **k):
            started = time.time()
            try:
                result = fn(*a, **k)
            except expected as exc:
                return record(k, started, exc=exc)
            return record(k, started, result)

        return wrapped

    idle = jobs.ensure_idle
    shown_inputs: set[str] = set()  # adapter versions whose input descriptions load_adapter returned this session

    @server.tool(description="How to write an adapter: the contract, rules, and an example.")
    def adapter_contract() -> str:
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
        )
        return (contract.__doc__ or "") + rules

    @server.tool(description="Load (or replace) the adapter from a Python file. Its source is snapshotted into the "
                             "project and versioned by content hash with `config`; it runs in a separate worker "
                             "process. Returns the adapter id and the input alphabet. A new version starts with no "
                             "stored traces. If your change should not change behaviour (a refactor, a fix that "
                             "does not touch what the system answers, new inputs or parameter classes next to the "
                             "old ones), pass `same_as` with the earlier version's id: otchri replays a sample of "
                             "its traces (`sample`, default 20) on the new version with the same concrete inputs, "
                             "and if every step answers the same (the same outputs under the current mapper), the "
                             "new version inherits all of the old one's traces. Otherwise it reports the first "
                             "difference and inherits nothing.")
    @guard
    def load_adapter(path: str, config: dict[str, Any] | None = None, same_as: str | None = None,
                     sample: int = 20) -> dict[str, Any]:
        idle()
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
        return project.adapters()

    @server.tool(description="Run every input once from the initial state and report what each returns or why it "
                             "failed. Use after load_adapter, before learning.")
    @guard
    def validate_adapter() -> dict[str, Any]:
        idle()
        report = project.validate_adapter()
        for entry in report["inputs"].values():
            if "raw" in entry:
                entry["raw"] = _clip(entry["raw"], VALIDATE_RAW_LIMIT)
        return report

    @server.tool(description="Reset the target, apply the abstract inputs in order, and return each step's output "
                             "symbol under the current mapper (raw=true, or no mapper yet: the raw observations; "
                             "get_run(run_id) has them later too). The concrete trace is stored for later "
                             "(re-)abstraction.")
    @guard
    def run_word(inputs: list[str], raw: bool = False) -> dict[str, Any]:
        idle()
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
            step["raw"] = _clip(step["raw"])
        return res

    @server.tool(description="Recent stored runs (newest first), optionally only for the current adapter.")
    @guard
    def list_runs(limit: int = 20, current_adapter_only: bool = True) -> list[dict[str, Any]]:
        return project.store.list_runs(project.adapter_id if current_adapter_only else None, limit)

    @server.tool(description="One stored run with its raw observations.")
    @guard
    def get_run(run_id: int) -> dict[str, Any]:
        run = project.store.run(run_id)
        if run is None:
            raise ValueError(f"no run {run_id}")
        for step in run["steps"]:
            step["raw"] = _clip(step["raw"])
        return run

    @server.tool(description="Set budget limits (max_queries, max_steps, max_wall_s); null removes a limit.")
    @guard
    def set_budget(max_queries: int | None = None, max_steps: int | None = None,
                   max_wall_s: float | None = None) -> dict[str, Any]:
        return project.set_budget(max_queries=max_queries, max_steps=max_steps, max_wall_s=max_wall_s)

    @server.tool(description="Queries, steps and wall time used so far, with limits and what remains.")
    def budget_status() -> dict[str, Any]:
        return project.budget_status()

    @server.tool(description="How to write a mapper (concrete observation -> abstract output symbol).")
    def mapper_contract() -> str:
        return MAPPER_CONTRACT

    @server.tool(description="Run the same input word several times and report, per step, which raw fields change "
                             "between identical runs (ids, tokens, timestamps, reworded messages). Those must not "
                             "reach the output symbols. With a mapper set, also says whether its symbols are stable.")
    @guard
    def probe_volatility(inputs: list[str], repeats: int = 3) -> dict[str, Any]:
        idle()
        return volatility(project, inputs, repeats)

    @server.tool(description="Input refinement, step 1: run an input under each of its parameter classes (after "
                             "each prefix, followed by each suffix) and group the classes that behave alike. The "
                             "groups are a proposal for split_input. Inputs are abstract or concrete words.")
    @guard
    def probe_params(input: str, prefixes: list[list[str]] | None = None,  # noqa: A002
                     suffixes: list[list[str]] | None = None) -> dict[str, Any]:
        idle()
        return probe_param_classes(project, input, prefixes, suffixes)

    @server.tool(description="Input refinement, step 2: split an abstract input into one input per group of "
                             "parameter classes, e.g. split_input('add_item', {'valid': {'qty': ['one', 'many']}, "
                             "'invalid': {'qty': ['zero', 'negative']}}) gives add_item[valid] and "
                             "add_item[invalid]; split_input('add_item[invalid]', ...) refines one group further. A "
                             "group is {param: [classes]} or a list of {param: class}. Without groups: one input per "
                             "class. Stored traces and scenarios are re-abstracted without new queries; returns the "
                             "new inputs and the view (conflicts left).")
    @guard
    def split_input(input: str, groups: dict[str, Any] | None = None) -> dict[str, Any]:  # noqa: A002
        idle()
        return project.set_partition(project.input_abstraction().split(input, groups), reason=f"split {input}")

    @server.tool(description="Merge abstract inputs of one action into one, e.g. merge_input(['add_item[one]', "
                             "'add_item[many]'], 'positive'); merging all of them (or naming just the action) makes "
                             "it one coarse input again. Use on merge_candidates from job_status.")
    @guard
    def merge_input(inputs: list[str], name: str | None = None) -> dict[str, Any]:
        idle()
        return project.set_partition(project.input_abstraction().merge(inputs, name), reason=f"merge {inputs}")

    @server.tool(description="Install a mapper file (abstract(raw) -> str). Every stored trace is re-abstracted "
                             "immediately, without querying the system: returns distinct outputs, symbols per input "
                             "and conflicts under the new mapper.")
    @guard
    def set_mapper(path: str) -> dict[str, Any]:
        idle()
        return project.set_mapper(path)

    @server.tool(description="Stored traces as seen through the current mapper: distinct outputs, symbols per "
                             "input, conflicts.")
    @guard
    def observations() -> dict[str, Any]:
        return project.view().summary(terminal=project.terminal_outputs())

    @server.tool(description="Propose test scenarios for the equivalence oracle: input words that look risky to you "
                             "(e.g. 'pay, cancel, checkout again', 'logout then reuse the session'), each with a "
                             "rationale. Learning jobs check them against every hypothesis and run random-W walks "
                             "that start where each scenario ends.")
    @guard
    def propose_scenarios(scenarios: list[dict[str, Any]]) -> dict[str, Any]:
        """Each scenario: {"inputs": [...], "rationale": "..."}."""
        current = project.add_scenarios(scenarios)
        return {"scenarios": len(current), "all": current}

    @server.tool(description="Start a background learning job: algorithm 'kv' (default) or 'lsharp'; oracle "
                             "'random_w' (AALpy's random-W method), 'scenarios' (your proposed scenarios only) or "
                             "'combined' (scenarios, walks seeded by them, then random_w); 'auto' = combined when "
                             "you proposed scenarios, else random_w. `alphabet` selects the inputs of one feature: "
                             "learn features one at a time (about 4-8 inputs each), since cost grows quickly with the "
                             "input alphabet. Stops early with a refinement report when the abstraction breaks: a "
                             "conflict, more than max_outputs symbols, or a hypothesis over max_states. `workers` > 1 "
                             "runs equivalence tests on that many copies of the adapter at once (self.worker tells "
                             "each copy its index; give each its own directory, account or server). Otchri first "
                             "checks that the copies answer the same together as alone, and learns on one worker "
                             "if they do not. `time_limit_s` ends the job after that many seconds with status "
                             "'time_limit' and keeps the latest hypothesis; since the last equivalence check (the "
                             "one that finds nothing) is usually the longest, the `time_limit` report says whether "
                             "that hypothesis is likely final. `adapters` ([{path, config, same_as}, ...]) learns the "
                             "same feature on each adapter in turn (implementations, configurations) as one batch: "
                             "each is loaded, then learned with these parameters; the batch ends early if a job "
                             "needs refinement. job_status then waits for the whole batch.")
    @guard
    def start_learning(algorithm: str = "kv", oracle: str = "auto", alphabet: list[str] | None = None,
                       walks_per_state: int = 60, walk_len: int = 16, max_states: int = 40, max_outputs: int = 40,
                       seed: int = 1, workers: int = 1, time_limit_s: float | None = None,
                       adapters: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        kw = {"algorithm": algorithm, "oracle": oracle, "alphabet": alphabet, "walks_per_state": walks_per_state,
              "walk_len": walk_len, "max_states": max_states, "max_outputs": max_outputs, "seed": seed,
              "workers": workers, "time_limit_s": time_limit_s}
        if adapters is not None:
            return jobs.start_batch(adapters, **kw).brief()
        job = jobs.start(**kw)
        return job.brief() | {"oracle": job.params["oracle"]}

    @server.tool(description="Status of a learning job or batch (default: the one started last): a one-line "
                             "summary (phase, round, equivalence tests done of planned, rate, time left), the "
                             "hypothesis size, and anything to act on: a refinement or time-limit report, a warning "
                             "when the model keeps growing, merge candidates. verbose=true adds the parameters, "
                             "counters and states per round. wait_s (up to 1800) blocks until the job or batch "
                             "ends or a warning appears, sending the summary as progress notifications: wait long "
                             "rather than polling often.")
    @guard
    async def job_status(job_id: str | None = None, wait_s: float = 0, verbose: bool = False,
                         ctx: Context | None = None) -> dict[str, Any]:
        batch = None
        if (job_id or jobs.latest or "").startswith("batch_"):
            batch = jobs.get_batch(job_id or jobs.latest)
        job = None if batch else jobs.get(job_id)

        def current() -> Job | None:
            return batch.current() if batch else job

        def warned() -> bool:
            j = current()
            return j is not None and j.status == "running" and "warning" in j.progress()

        deadline = time.time() + min(max(wait_s, 0), WAIT_MAX_S)
        # a warning already there when the wait began does not end it; one that appears does (per job in a batch)
        warned_job = current() if warned() else None
        last = None
        while (batch or job).status == "running" and time.time() < deadline and (
                current() is warned_job or not warned()):
            j = current()
            summary = (f"{j.id}: " if batch and j else "") + (j.progress()["summary"] if j else "loading adapter")
            if ctx is not None and summary != last:
                await ctx.report_progress(j.round if j else 0, None, summary)
                last = summary
            await anyio.sleep(0.5)
        if batch:
            return batch.brief()
        return job.status_dict() if verbose else job.brief()

    @server.tool(description="Ask a running learning job to stop at its next query.")
    @guard
    def stop_job(job_id: str | None = None) -> dict[str, Any]:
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
        model = _model(job_id)
        if format == "json":
            return model
        if format == "dot":
            return analysis.to_dot(model)
        if format == "text":
            return analysis.to_text(model, jobs.get(job_id).labels)
        raise ValueError("format must be text, json or dot")

    @server.tool(description="Shortest input word (from the initial state, or `start`) whose last output contains "
                             "`output` (or matches it as a regex with regex=true), according to the learned model.")
    @guard
    def shortest_path(output: str, regex: bool = False, start: str | None = None,
                      job_id: str | None = None) -> dict[str, Any]:
        found = analysis.shortest_path(_model(job_id), output, regex=regex, start=start)
        return found if found is not None else {"word": None, "reason": f"no reachable output matches {output!r}"}

    @server.tool(description="Predicted outputs and states of the learned model for an input word (no system "
                             "query). Compare with run_word to check a prediction on the real system.")
    @guard
    def model_query(inputs: list[str], start: str | None = None, job_id: str | None = None) -> dict[str, Any]:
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
        return properties.check(_model(job_id), kind, target, requires=requires, reset=reset, trigger=trigger,
                                release=release)

    @server.tool(description="Give states of the learned model short meaningful names (e.g. {'s3': 'paid, cart "
                             "empty'}); they appear in get_hypothesis text and in replays.")
    @guard
    def label_states(labels: dict[str, str], job_id: str | None = None) -> dict[str, str]:
        job = jobs.get(job_id)
        known = {s["id"] for s in (job.latest_model or {}).get("states", [])}
        unknown = sorted(set(labels) - known)
        if unknown:
            raise ValueError(f"unknown states {unknown}")
        job.labels.update(labels)
        project.store.log_event("labels", {"job": job.id, "labels": job.labels})
        return job.labels

    @server.tool(description="All learning jobs of this project, earlier sessions' included: id, status, adapter, "
                             "mapper, alphabet, states. Use the ids with compare_models, get_hypothesis, "
                             "check_property.")
    @guard
    def list_jobs() -> list[dict[str, Any]]:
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

    @server.tool(description="Differential learning: compare the models of two jobs, e.g. two implementations or "
                             "two interfaces of the same system learned with the same alphabet and mapper "
                             "(load_adapter the second one, then start_learning again). Returns the shortest input "
                             "word for each kind of difference (last input, output in a, output in b). Replay a "
                             "word on both implementations with run_word before reporting it.")
    @guard
    def compare_models(job_a: str, job_b: str, limit: int = 10) -> dict[str, Any]:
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
        model = _model(job_id)
        res = analysis.differences(model, model, start_a=state_a, start_b=state_b, limit=limit)
        return {"equivalent": res["equivalent"], "differences": res["differences"]}

    def _model(job_id: str | None) -> dict[str, Any]:
        model = jobs.get(job_id).latest_model
        if model is None:
            raise ValueError("the job has no hypothesis yet")
        return model

    @server.tool(description="Record a result as soon as you have confirmed it, so it survives this session: kind "
                             "'finding' (confirmed behaviour, with the input word, outputs, jobs and run ids that "
                             "show it), 'note' (a decision or fact a later session needs: why an input was left "
                             "out, which adapter version is the good one), 'question' (open, still to check) or "
                             "'retracted'. Pass `id` to replace an earlier entry. project_summary lists them all.")
    @guard
    def record_finding(title: str, detail: str = "", kind: str = "finding", inputs: list[str] | None = None,
                       job_ids: list[str] | None = None, run_ids: list[int] | None = None,
                       id: str | None = None) -> dict[str, Any]:  # noqa: A002
        return project.record_finding(title, detail, kind, finding_id=id, inputs=inputs, jobs=job_ids,
                                      runs=run_ids)

    @server.tool(description="Where this project stands, in a few lines: adapters (latest version per file and "
                             "config), the mapper, inputs, scenarios, every learning job (earlier sessions' "
                             "included: their models can be read, compared and checked without learning again), "
                             "recorded findings, notes and open questions, and the budget used. Call it first when "
                             "you continue work on an existing project.")
    @guard
    def project_summary() -> dict[str, Any]:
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
        return resources.files("otchri.server").joinpath("playbook.md").read_text()

    @server.prompt(name="otchri_learn", description="Playbook: learn a target's state machine and find suspicious "
                                                     "behavior.")
    def otchri_learn(target: str = "") -> str:
        text = resources.files("otchri.server").joinpath("playbook.md").read_text()
        return text + (f"\n\nTarget: {target}\n" if target else "")

    return server


def setup_logging(path: Path) -> None:
    """Progress lines (tool calls, learning rounds) on stderr, which MCP clients show as server logs, and in the
    project's log file. stdout carries the MCP protocol and is never written to."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s otchri %(message)s", "%H:%M:%S")
    for handler in (logging.StreamHandler(sys.stderr), logging.FileHandler(path)):
        handler.setFormatter(fmt)
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="otchri", description="Otchri MCP server")
    parser.add_argument("--project", required=True, type=Path, help="project directory (created if missing)")
    parser.add_argument("--step-timeout", type=float, default=30.0)
    parser.add_argument("--reset-timeout", type=float, default=60.0)
    args = parser.parse_args(argv)
    project = Project(args.project, step_timeout=args.step_timeout, reset_timeout=args.reset_timeout)
    setup_logging(project.root / "logs" / "otchri.log")
    try:
        build_server(project).run()
    finally:
        project.close()


if __name__ == "__main__":
    main()
