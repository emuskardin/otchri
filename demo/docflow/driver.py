"""Drive Otchri over MCP through the docflow levels, the way an agent would: learn, read the refinement report,
make the change it asks for, learn again, verify, fuzz values where the level asks for it, and replay and record
what the properties and the fuzzing found."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from mcp import Client

from demo.docflow.levels import ADAPTER, BUGS, LEVELS, MAPPERS, TARGET, TITLES
from otchri.core.project import Project
from otchri.server.app import build_server

MAX_ATTEMPTS = 4  # learning jobs per level, refinements included
LEARN_ORACLE = {"walks_per_state": 30, "walk_len": 10, "seed": 1}
VERIFY_ORACLE = {"walks_per_state": 100, "walk_len": 12, "seed": 7}
FUZZ_RUNS = 500  # runs per fuzz_values call, its maximum
MAX_STATES = 100  # a few times the largest level's 36 states


class Session:
    """One MCP client session on a project, with the calls the driver makes."""

    def __init__(self, client: Client, log=print):
        """Wrap a connected client.

        :param client: Connected MCP client.
        :param log: Function that prints one progress line.
        :return: None.
        """
        self.client, self.log = client, log

    async def call(self, name: str, **args: Any) -> Any:
        """Call a tool and return its result, raising on a tool error.

        :param name: Tool name.
        :param args: Tool arguments.
        :return: The structured result, or the parsed text of a tool without one.
        """
        res = await self.client.call_tool(name, args)
        if res.is_error:
            raise RuntimeError(f"{name}({args}) failed: {res.content[0].text}")
        if res.structured_content is not None:
            return res.structured_content
        return json.loads(res.content[0].text)

    async def wait(self, job_id: str) -> dict[str, Any]:
        """Poll job_status until the job has ended.

        :param job_id: Job to follow.
        :return: Its final brief status.
        """
        while True:
            status = await self.call("job_status", job_id=job_id, wait_s=30)
            if status["status"] != "running":
                return status


async def alphabet(s: Session, actions: list[str]) -> list[str]:
    """The current input symbols of the level's actions; a split action stands for its groups.

    :param s: Session.
    :param actions: Adapter actions of the level.
    :return: Abstract inputs to learn.
    """
    inputs = (await s.call("project_summary"))["inputs"]
    return [i for i in inputs if i.partition("[")[0] in actions]


async def load(s: Session, path: Path, config: dict[str, Any] | None = None,
               same_as: str | None = None) -> dict[str, Any]:
    """Load an adapter and check that every input ran and, for a later version, that the stored traces carry over.

    :param s: Session.
    :param path: Adapter file.
    :param config: Adapter configuration besides the target's path.
    :param same_as: The earlier version whose traces the new one should answer the same.
    :return: The set_input_adapter result.
    """
    config = {"target": str(TARGET), **(config or {})}
    loaded = await s.call("set_input_adapter", path=str(path), config=config, same_as=same_as)
    if not loaded["validation"]["all_ok"]:
        raise RuntimeError(f"adapter validation failed: {loaded['validation']}")
    if same_as is not None and not loaded["same_as"]["ok"]:
        raise RuntimeError(f"{path.name} does not answer like {same_as}: {loaded['same_as']}")
    return loaded


async def next_mapper(s: Session, mappers: list[str], report: dict[str, Any]) -> str:
    """Install the level's next mapper.

    :param s: Session.
    :param mappers: The level's remaining mappers; the first is taken.
    :param report: The refinement report that asks for it.
    :return: The mapper's file name.
    """
    if not mappers:
        raise RuntimeError(f"the abstraction needs another mapper and the level has none left: {report}")
    mapper = mappers.pop(0)
    await s.call("set_output_mapper", path=str(MAPPERS / mapper))
    return mapper


async def refine(s: Session, report: dict[str, Any], mappers: list[str]) -> str:
    """Make the change a refinement report asks for.

    :param s: Session.
    :param report: The job's refinement report.
    :param mappers: The level's remaining mappers; a modelling problem or too many outputs take the next one.
    :return: A one-line description of the change.
    """
    if report.get("kind") == "output_variety" and report.get("cause") in ("outputs_too_fine", "output_budget"):
        mapper = await next_mapper(s, mappers, report)
        return (f"too many outputs, {report['cause']} ({report['distinct_outputs']} distinct outputs, at most "
                f"{report['max_outputs']}): mapper {mapper}")
    if report.get("kind") != "conflict":
        raise RuntimeError(f"unexpected refinement report: {report}")
    if report["cause"] == "input":
        differ = report["parameter_classes_differ"][0]
        step, word = differ["step"], report["inputs"]
        probe = await s.call("probe", kind="params", input=differ["input"], prefixes=[word[:step]],
                             suffixes=[word[step + 1:report["step"] + 1]])
        if probe["behaviour_classes"] < 2:
            raise RuntimeError(f"probe found no difference between the classes of {differ['input']}: {probe}")
        split = await s.call("input_partitioning", split=differ["input"], groups=probe["suggested_groups"])
        action = differ["input"].partition("[")[0]
        groups = sorted(i for i in split["inputs"] if i.partition("[")[0] == action)
        return f"input conflict on {differ['input']}: probe and split into {', '.join(groups)}"
    if report["cause"] == "nondeterministic" and report.get("lean") == "modelling":
        mapper = await next_mapper(s, mappers, report)
        paths = [p["path"] for p in report["determinism_check"]["first_raw_difference"]["paths"]]
        return f"nondeterministic, lean modelling ({', '.join(paths)} new in every run): mapper {mapper}"
    raise RuntimeError(f"conflict the demo does not expect: {report}")


async def confirm(s: Session, job: dict[str, Any], recorded: set[str]) -> list[str]:
    """Replay every violated property's candidate on the system; record each bug the first time it reproduces.

    :param s: Session.
    :param job: Final status of the learning job.
    :param recorded: Bugs recorded at earlier levels; updated in place.
    :return: The bugs this level confirmed, as B1, B2, ...
    """
    found = []
    for verdict in job.get("properties", []):
        if verdict["verdict"] != "violated":
            continue
        replay = await s.call("run_word", candidate=verdict["candidate"])
        if not all(run["matches"] for run in replay["runs"]):  # a behaviour seen at an earlier level stays recorded
            continue
        bug = BUGS[verdict["name"]]
        found.append(bug)
        if bug not in recorded:
            detail = (f"Violates '{verdict['name']}'. Word {' '.join(verdict['word'])} gives "
                      f"{', '.join(verdict['outputs'])}.")
            await s.call("record_finding", candidate_id=verdict["candidate"], title=f"{bug}: {TITLES[bug]}",
                         detail=detail)
            recorded.add(bug)
    return sorted(found)


async def fuzz(s: Session, job_id: str, spec: dict[str, Any], recorded: set[str]) -> list[str]:
    """Fuzz the values of the level's inputs from every state of its model, the whole test plan; replay each
    deviation on the system and record each bug the first time it reproduces.

    :param s: Session.
    :param job_id: The level's learning job.
    :param spec: The level's ``fuzz`` entry: the inputs, and per bug the pattern of its output at the divergence.
    :param recorded: Bugs recorded at earlier levels; updated in place.
    :return: The bugs the fuzzing confirmed, as B1, B2, ...
    """
    found, start = set(), 0
    while start is not None:
        report = await s.call("fuzz_values", job_id=job_id, inputs=spec["inputs"], start=start, max_runs=FUZZ_RUNS)
        for group in report.get("deviations", []):
            example = group["example"]
            got = example.get("output_at_divergence") or ""
            bug = next((b for b, pattern in spec["bugs"].items() if re.search(pattern, got)), None)
            if bug is None or "candidate" not in group:
                s.log(f"  fuzz: deviation the demo does not expect: {example}")
                continue
            replay = await s.call("run_word", candidate=group["candidate"])
            if replay["status"] != "reproduced":
                continue
            found.add(bug)
            if bug not in recorded:
                detail = (f"fuzz_values sent {example['value']} ({', '.join(group['fuzz'])} of class "
                          f"{group['class']}): {' '.join(example['word'])} gives {got} at "
                          f"{example['input_at_divergence']}, where the class's own value gives "
                          f"{example['class_value_gives']}.")
                await s.call("record_finding", candidate_id=group["candidate"], title=f"{bug}: {TITLES[bug]}",
                             detail=detail)
                recorded.add(bug)
        start = report["next_start"]
    return sorted(found)


async def learn_level(s: Session, level: dict[str, Any], recorded: set[str], adapter: str) -> dict[str, Any]:
    """Learn one level until it is verified, refining on the way, and confirm what its properties and its fuzzing
    found. A level with an adapter of its own first loads it: as a new adapter, or with ``same_as`` as a later version
    of the current one.

    :param s: Session.
    :param level: Entry of ``LEVELS``.
    :param recorded: Bugs recorded as findings so far; updated in place.
    :param adapter: ID of the adapter loaded now.
    :return: Per-level summary, with the ID of the adapter loaded after it.
    """
    started, used = time.monotonic(), (await s.call("project_summary", section="budget"))["budget"]["used"]
    inherited = None
    if "adapter" in level:
        same_as = adapter if level.get("same_as") else None
        loaded = await load(s, level["adapter"], level.get("config"), same_as=same_as)
        adapter = loaded["adapter_id"]
        if same_as is None:
            s.log(f"  [{level['name']}] {level['adapter'].name} {level.get('config', {})}: a new adapter")
        else:
            inherited = loaded["same_as"]["inherited_traces"]
            s.log(f"  [{level['name']}] {level['adapter'].name}, same_as the previous version: {inherited} traces "
                  "inherited")
    mappers = list(level["mappers"])
    await s.call("set_output_mapper", path=str(MAPPERS / mappers.pop(0)))
    refinements, jobs = [], []
    for _ in range(MAX_ATTEMPTS):
        inputs = await alphabet(s, level["actions"])
        start = await s.call("start_learning", alphabet=inputs, oracle=LEARN_ORACLE,
                             limits={"max_states": MAX_STATES}, checks={"properties": level["properties"]})
        job = await s.wait(start["job_id"])
        jobs.append(job["job_id"])
        s.log(f"  [{level['name']}] {job['job_id']}: {job['summary']}")
        if job["status"] == "needs_refinement":
            refinements.append(await refine(s, job["refinement_report"], mappers))
            s.log(f"  [{level['name']}] refine: {refinements[-1]}")
            continue
        if job["status"] != "done":
            raise RuntimeError(f"{level['name']}: job ended {job['status']}: {job}")
        check = await s.wait((await s.call("start_learning", verify=job["job_id"], oracle=VERIFY_ORACLE))["job_id"])
        s.log(f"  [{level['name']}] {check['job_id']}: {check['summary']}")
        if check["status"] == "verified":
            break
        refinements.append(f"verify refuted {job['job_id']}: learning again from the stored counterexample")
    else:
        raise RuntimeError(f"{level['name']}: no verified model after {MAX_ATTEMPTS} jobs")
    model = await s.call("get_hypothesis", job_id=job["job_id"], format="json")
    known = set(recorded)
    bugs = await confirm(s, job, recorded)
    fuzzed = await fuzz(s, job["job_id"], level["fuzz"], recorded) if "fuzz" in level else []
    bugs = sorted({*bugs, *fuzzed})
    after = (await s.call("project_summary", section="budget"))["budget"]["used"]
    verdicts = {BUGS[p["name"]]: p["verdict"] for p in job["properties"]}
    return {"level": level["name"], "adapter_id": adapter, "inherited_traces": inherited,
            "new_adapter": level.get("config") if "adapter" in level and not level.get("same_as") else None,
            "job_id": job["job_id"], "jobs": jobs, "inputs": inputs,
            "outputs": sorted({t["output"] for t in model["transitions"]}), "states": len(model["states"]),
            "learning_queries": job["system_queries"], "level_queries": after["queries"] - used["queries"],
            "refinements": refinements, "properties": verdicts, "fuzzed": fuzzed, "bugs": bugs,
            "new_bugs": [b for b in bugs if b not in known],
            "seconds": round(time.monotonic() - started, 1)}


async def run_levels(project: Project, log=print) -> list[dict[str, Any]]:
    """Load the adapter and learn the levels in order, coarse to fine, on one project. A level with an adapter of
    its own loads it, as a new adapter or as a later version of the one before.

    :param project: A fresh project.
    :param log: Function that prints one progress line.
    :return: One summary per level.
    """
    async with Client(build_server(project)) as client:
        s = Session(client, log)
        adapter = (await load(s, ADAPTER))["adapter_id"]
        out, recorded = [], set()
        for level in LEVELS:
            log(f"{level['name']}:")
            out.append(await learn_level(s, level, recorded, adapter))
            adapter = out[-1]["adapter_id"]
        return out
