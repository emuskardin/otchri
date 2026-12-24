"""Drive Otchri over MCP through the docflow levels, the way an agent would: learn, read the refinement report,
make the change it asks for, learn again, verify, fuzz values where the level asks for it, and judge the suspected bugs
that the properties and the fuzzing found."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from fixtures.docflow.levels import ADAPTER, BUGS, LEVELS, MAPPERS, TARGET, TITLES
from mcp import Client

from otchri.core.project.project import Project
from otchri.server.app import build_server

MAX_ATTEMPTS = 4  # learning experiments per level, refinements included
LEARN_ORACLE = {"walks_per_state": 30, "walk_len": 10, "seed": 1}
VERIFY_ORACLE = {"walks_per_state": 100, "walk_len": 12, "seed": 7}
FUZZ_QUERIES = 500  # queries per fuzz_values call, its maximum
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

    async def wait(self, experiment_id: str) -> dict[str, Any]:
        """Poll experiment_status until the experiment has ended.

        :param experiment_id: Experiment to follow.
        :return: Its final brief status.
        """
        while True:
            status = await self.call("experiment_status", experiment_id=experiment_id, wait_s=30)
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
    :param report: The experiment's refinement report.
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
        return f"nondeterministic, lean modelling ({', '.join(paths)} new in every query): mapper {mapper}"
    raise RuntimeError(f"conflict the script does not expect: {report}")


async def judge(s: Session, bug: str, suspected_bugs: list[str], reason: str, judged: dict[str, str]) -> None:
    """Judge suspected bugs that show one planted bug: the first one ever as a bug, and the others as the same one.

    :param s: Session.
    :param bug: The planted bug they show, as B1, B2, ...
    :param suspected_bugs: Their IDs.
    :param reason: The requirement they violate, and how.
    :param judged: The first suspected bug by planted bug; updated in place.
    """
    first = judged.setdefault(bug, suspected_bugs[0])
    if first in suspected_bugs:
        await s.call("judge_suspected_bug", suspected_bug=first, category="bug", reason=reason,
                     title=f"{bug}: {TITLES[bug]}")
    others = [bug_id for bug_id in suspected_bugs if bug_id != first]
    if others:
        await s.call("judge_suspected_bug", suspected_bug=others, same_as=first)


async def judge_properties(s: Session, experiment: dict[str, Any], judged: dict[str, str]) -> list[str]:
    """Judge the suspected bugs of every property that the system violated while learning.

    :param s: Session.
    :param experiment: Final status of the learning experiment.
    :param judged: The first suspected bug by planted bug; updated in place.
    :return: The bugs this level found, as B1, B2, ...
    """
    found = []
    for verdict in experiment.get("properties", []):
        if verdict["verdict"] == "violated":
            bug = BUGS[verdict["name"]]
            found.append(bug)
            await judge(s, bug, verdict["suspected_bugs"], f"Violates '{verdict['name']}'. Word "
                        f"{' '.join(verdict['word'])} gives {', '.join(verdict['outputs'])}.", judged)
    return sorted(found)


async def fuzz(s: Session, experiment_id: str, spec: dict[str, Any], judged: dict[str, str]) -> list[str]:
    """Fuzz the values of the level's inputs from every state of its model, the whole test plan, and judge the
    suspected bugs of each deviation.

    :param s: Session.
    :param experiment_id: The level's learning experiment.
    :param spec: The level's ``fuzz`` entry: the inputs, and per bug the pattern of its output at the divergence.
    :param judged: The first suspected bug by planted bug; updated in place.
    :return: The bugs the fuzzing found, as B1, B2, ...
    """
    found, start = set(), 0
    while start is not None:
        report = await s.call("fuzz_values", experiment_id=experiment_id, inputs=spec["inputs"], start=start,
                              max_queries=FUZZ_QUERIES)
        for group in report.get("deviations", []):
            example = group["example"]
            got = example.get("output_at_divergence") or ""
            bug = next((b for b, pattern in spec["bugs"].items() if re.search(pattern, got)), None)
            if bug is None or "suspected_bugs" not in group:
                s.log(f"  fuzz: deviation the script does not expect: {example}")
                continue
            found.add(bug)
            to_judge = group["suspected_bugs"].get("to_judge", [])
            if not to_judge:
                continue
            await judge(s, bug, to_judge, f"fuzz_values sent {example['value']} "
                        f"({', '.join(group['fuzz'])} of class {group['class']}): {' '.join(example['word'])} gives "
                        f"{got} at {example['input_at_divergence']}, where the class's own value gives "
                        f"{example['class_value_gives']}.", judged)
        start = report["next_start"]
    return sorted(found)


async def learn_level(s: Session, level: dict[str, Any], judged: dict[str, str], adapter: str) -> dict[str, Any]:
    """Learn one level until it is verified, refining on the way, and judge what its properties and its fuzzing
    found. A level with an adapter of its own first loads it: as a new adapter, or with ``same_as`` as a later version
    of the current one.

    :param s: Session.
    :param level: Entry of ``LEVELS``.
    :param judged: The first suspected bug by planted bug, of all levels so far; updated in place.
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
    refinements, experiments = [], []
    for _ in range(MAX_ATTEMPTS):
        inputs = await alphabet(s, level["actions"])
        start = await s.call("start_learning", alphabet=inputs, oracle=LEARN_ORACLE,
                             limits={"max_states": MAX_STATES}, checks={"properties": level["properties"]})
        experiment = await s.wait(start["experiment_id"])
        experiments.append(experiment["experiment_id"])
        s.log(f"  [{level['name']}] {experiment['experiment_id']}: {experiment['summary']}")
        if experiment["status"] == "needs_refinement":
            refinements.append(await refine(s, experiment["refinement_report"], mappers))
            s.log(f"  [{level['name']}] refine: {refinements[-1]}")
            continue
        if experiment["status"] != "done":
            raise RuntimeError(f"{level['name']}: experiment ended {experiment['status']}: {experiment}")
        check = await s.wait((await s.call("start_learning", verify=experiment["experiment_id"],
                                           oracle=VERIFY_ORACLE))["experiment_id"])
        s.log(f"  [{level['name']}] {check['experiment_id']}: {check['summary']}")
        if check["status"] == "verified":
            break
        refinements.append(f"verify refuted {experiment['experiment_id']}: "
                           "learning again from the stored counterexample")
    else:
        raise RuntimeError(f"{level['name']}: no verified model after {MAX_ATTEMPTS} experiments")
    model = await s.call("get_hypothesis", experiment_id=experiment["experiment_id"], format="json")
    known = set(judged)
    bugs = await judge_properties(s, experiment, judged)
    fuzzed = await fuzz(s, experiment["experiment_id"], level["fuzz"], judged) if "fuzz" in level else []
    bugs = sorted({*bugs, *fuzzed})
    after = (await s.call("project_summary", section="budget"))["budget"]["used"]
    verdicts = {BUGS[p["name"]]: p["verdict"] for p in experiment["properties"]}
    return {"level": level["name"], "adapter_id": adapter, "inherited_traces": inherited,
            "new_adapter": level.get("config") if "adapter" in level and not level.get("same_as") else None,
            "experiment_id": experiment["experiment_id"], "experiments": experiments, "inputs": inputs,
            "outputs": sorted({t["output"] for t in model["transitions"]}), "states": len(model["states"]),
            "learning_queries": experiment["system_queries"], "level_queries": after["queries"] - used["queries"],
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
        out, judged = [], {}
        for level in LEVELS:
            log(f"{level['name']}:")
            out.append(await learn_level(s, level, judged, adapter))
            adapter = out[-1]["adapter_id"]
        return out
