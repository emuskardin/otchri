"""Break the target, the output mapper or the budget at every point inside each tool call that takes several steps."""

import random
import shutil
import tempfile
from functools import partial
from itertools import count
from pathlib import Path

import anyio
import pytest
from live_session import LiveSession, changed
from random_target import Target
from seeds import run_seeds

TIMEOUT = 2  # seconds a worker may take to answer, which each fault that hangs costs
SEED = 3  # of the target: its two machines differ and answer `low` somewhere

# The calls that take several steps on the project saved by `prepare`. The IDs identify input mappers, suspected bugs
# and experiments.
CALLS = {
    "load": lambda path, ids: ("set_input_mapper", {"path": path("wider.py")}),
    "load again": lambda path, ids: ("set_input_mapper", {"path": path("other.py")}),
    "same_as": lambda path, ids: ("set_input_mapper", {"path": path("same.py"), "same_as": ids["base.py"], "sample": 3,
                                                   "validate": False}),
    "set_output_mapper": lambda path, ids: ("set_output_mapper", {"path": path("upper.py")}),
    "split": lambda path, ids: ("input_partitioning", {"split": "send[two]"}),
    "merge": lambda path, ids: ("input_partitioning", {"merge": ["send[one]", "send[two]"]}),
    "send again": lambda path, ids: ("query_sul", {"suspected_bug": ids["violation"]}),
    "send again on two": lambda path, ids: ("query_sul", {"suspected_bug": ids["comparison"]}),
    "check": lambda path, ids: ("check_model", {"kind": "never", "target": " / high$",
                                                "experiment_id": ids["experiment"]}),
    "check two words": lambda path, ids: ("check_model", {"kind": "suspicious", "error": "high", "limit": 3,
                                                          "experiment_id": ids["experiment"]}),
    "compare": lambda path, ids: ("compare_models", {"experiment_ids": ids["experiments"], "limit": 3}),
    "volatility": lambda path, ids: ("probe", {"kind": "volatility", "inputs": ["left", "right"]}),
    "params": lambda path, ids: ("probe", {"kind": "params", "input": "send[two]", "suffixes": [["left"]]}),
    "learn": lambda path, ids: ("start_learning", {"alphabet": ["left", "send[one]"],
                                                   "oracle": {"walks_per_state": 5, "seed": 5}}),
    "verify": lambda path,
         ids: ("start_learning", {"verify": ids["experiment"], "oracle": {"walks_per_state": 3, "seed": 7}}),
    "verify on another": lambda path, ids: ("start_learning", {"verify": ids["experiments"][0],
                                                               "oracle": {"walks_per_state": 3, "seed": 7}}),
    "verify both": lambda path, ids: ("start_learning", {"verify": ids["experiments"],
                                                         "oracle": {"walks_per_state": 3, "seed": 7}}),
    "batch": lambda path, ids: ("start_learning", {
        "alphabet": ["left"], "oracle": {"walks_per_state": 0},
        "input_mappers": [{"path": path("wider.py")}, {"path": path("base.py")}]}),
    "fuzz": lambda path,
         ids: ("fuzz_values", {"experiment_id": ids["experiment"], "values": {"kind": ["z"]}, "mutations": [],
                                               "max_queries": 4}),
}
STORED_ONLY = {"set_output_mapper", "split", "merge"}  # these read the stored queries and leave the target alone
# each fault, and how a reply names it
FAULTS = {
    "input_mapper raises": "tripped", "input_mapper exits": "exited", "input_mapper hangs": "did not answer",
    "output_mapper raises": "tripped", "output_mapper exits": "exited", "output_mapper hangs": "did not answer",
    "budget queries": "budget exhausted", "budget steps": "budget exhausted",
}


async def prepare(folder):
    """Save a project with evidence, two models and their suspected bugs, all made without a fault.

    :param folder: Existing directory for the target's files and the project.
    :return: The IDs the calls need.
    """
    target = Target(random.Random(SEED), folder, max_states=4)

    def path(file):
        return str(target.folder / file)

    ids = {}
    async with LiveSession(folder / "project", timeout=TIMEOUT) as live:
        await live.get("set_output_mapper", path=path("plain.py"))
        for file in ("other.py", "base.py"):
            ids[file] = (await live.get("set_input_mapper", path=path(file)))["input_mapper_id"]
            await live.get("input_partitioning", split="send",
                           groups={"one": {"kind": ["a"]}, "two": {"kind": ["b", "c"]}})
            experiment = await live.get("start_learning", alphabet=["left", "right", "send[one]"],
                                        oracle={"walks_per_state": 10})
            assert experiment["status"] == "done"
            ids["experiment"] = experiment["experiment_id"]
            ids.setdefault("experiments", []).append(ids["experiment"])
        broken = await live.get("check_model", kind="never", target=" / low$", experiment_id=ids["experiment"])
        ids["violation"] = broken["found"][0]["places"][0]["suspected_bug"]
        compared = await live.get("compare_models", experiment_ids=ids["experiments"], limit=1)
        ids["comparison"] = compared["found"][0]["places"][0]["suspected_bug"]
    return ids


async def scenario(prepared, ids, every_step, case, folder):
    """Make one call again and again, each time with the fault one step later, until it no longer strikes.

    After each: an error left the project as it was, and any other reply names the fault. Without the fault the same
    call then ends as if nothing had happened, and a restart finds the same project.

    :param prepared: Folder with the target's files and the saved project.
    :param ids: Its IDs, from `prepare`.
    :param every_step: Try every step instead of a few.
    :param case: The call and the fault.
    :param folder: Existing directory.
    """
    call, fault = case.split(": ")
    target = Target.__new__(Target)  # the prepared files, with switches of its own
    target.folder = prepared
    target.use_switches(folder / "switches")
    tool, arguments = CALLS[call](lambda file: str(prepared / file), ids)
    where, kind = fault.split()

    async def copy(name):
        shutil.copytree(prepared / "project", folder / name)
        return LiveSession(folder / name, timeout=TIMEOUT)

    async with await copy("clean") as live:
        before, start = await live.state(), live.used
        reply = await live.call(tool, **arguments)
        assert reply.ok, reply.text
        clean, outcome = await live.state(), reply.data.get("status")
        needed = {unit: live.used[unit] - start[unit] for unit in ("queries", "steps")}
        assert (needed["queries"] == 0) == (call in STORED_ONLY), f"{call} used {needed}"
    for step in count() if every_step else (0,) if kind == "hangs" else (0, 1, 8):
        async with await copy(f"fault_{step}") as live:
            limits = {}
            if where == "budget":
                limits = {f"max_{kind}": start[kind] + step}
                await live.get("set_budget", **limits)
                strikes = step < needed[kind]
            else:
                target.switch(where, f"{kind} {step}")
            live.calls.append(f"{fault} from step {step} on")
            reply = await live.call(tool, **arguments)
            if where != "budget":
                strikes = target.switch(where)
            moved = changed(before | {"limits": limits}, await live.state())
            assert reply.ok or not moved, (reply.text, moved)
            assert not strikes or FAULTS[fault] in reply.text, f"the reply does not name the fault: {reply.text}"
            if limits:
                await live.get("set_budget", **dict.fromkeys(limits))
            if not (reply.ok and tool == "input_partitioning"):  # a split or merge that took effect cannot be repeated
                again = await live.call(tool, **arguments)
                assert again.ok, again.text
                # once every test of a verify is stored, the same verify sends nothing, and must say so
                nothing_sent = call in ("verify", "verify on another") and again.data["system_queries"] == 0
                assert again.data.get("status") == ("not_tested" if nothing_sent else outcome), again.text
            now = await live.state()
            # experiments and fuzz errors that the fault ended stay on record
            differs = changed({**clean, "experiments": None, "suspected_bugs": None},
                              {**now, "experiments": None, "suspected_bugs": None})
            assert not differs, differs
            evidence = await live.evidence()
            await live.restart()
            assert not changed(now, await live.state())
            assert await live.evidence() == evidence
        if not strikes:
            break


@pytest.fixture(scope="module")
def prepared():
    """:return: A prepared folder and its IDs."""
    with tempfile.TemporaryDirectory() as folder:
        yield Path(folder), anyio.run(prepare, Path(folder))


def test_a_failure_inside_a_call_leaves_the_project_usable(prepared, exhaustive):
    # Fail at steps 0, 1 and 8 of every call (at every step with --exhaustive), in every way.
    run_seeds(partial(scenario, *prepared, exhaustive), [f"{call}: {fault}" for call in CALLS for fault in FAULTS])
