"""A server on a real project that tests drive call by call and restart, and the state that its tools show."""

import json
import re
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from otchri.core.project.project import Project

# what a tool error starts with when the server means it; anything else is a crash inside a tool
MEANT_ERRORS = ("NoInputMapper", "NoOutputMapper", "BudgetExceeded", "WorkerError", "WorkerTimeout", "ValueError",
                "FileNotFoundError")
LOGGED = 300  # characters of a call in a failure message: proposed scenarios are long


@dataclass(frozen=True)
class Reply:
    """What one tool call answered."""

    ok: bool
    data: Any
    text: str  # the error, or the whole result as JSON


class LiveSession:
    """One project behind an in-process MCP client, with every call kept for the failure message."""

    def __init__(self, root, *, timeout):
        """:param root: Project directory.
        :param timeout: Seconds a worker may take to answer."""
        self.root, self.timeout = root, timeout
        self.calls: list[str] = []

    async def __aenter__(self):
        from mcp import Client

        from otchri.server.app import build_server

        self.project = Project(self.root, step_timeout=self.timeout, reset_timeout=self.timeout)
        self._open = AsyncExitStack()
        self._open.callback(self.project.close)
        self._client = await self._open.enter_async_context(Client(build_server(self.project)))
        return self

    async def __aexit__(self, kind, exc, trace):
        if exc is not None:
            exc.add_note("Calls:\n" + "\n".join(f"{i}. {call}" for i, call in enumerate(self.calls, 1)))
        await self._open.aclose()

    async def restart(self):
        """Stop the server as a client that disconnects does, and start one on the same project."""
        self.calls.append("restart")
        await self._open.aclose()
        await self.__aenter__()

    async def call(self, tool, /, **arguments):
        """Call a tool; a learning call also waits for its experiment or batch.

        :param tool: Tool name.
        :param arguments: Its arguments.
        :return: The reply. Fails the test when a tool crashed instead of answering with an error it means.
        """
        self.calls.append(f"{tool} {json.dumps(arguments)}"[:LOGGED])
        reply = await self._ask(tool, arguments)
        assert reply.ok or reply.text.startswith(MEANT_ERRORS), f"{tool} crashed: {reply.text}"
        if tool == "start_learning" and reply.ok:
            experiment_id = reply.data.get("batch_id") or reply.data["experiment_id"]
            while (done := await self._ask("experiment_status", {"experiment_id": experiment_id, "wait_s": 0.02})).ok:
                if done.data["status"] != "running":
                    break
            return done
        return reply

    async def get(self, tool, /, **arguments):
        """Call a tool that must succeed.

        :param tool: Tool name.
        :param arguments: Its arguments.
        :return: The result.
        """
        reply = await self.call(tool, **arguments)
        assert reply.ok, f"{tool} failed: {reply.text}"
        return reply.data

    async def judge_all(self, tool, /, **arguments):
        """Repeat a call that lists places to judge, and judge what it lists, until nothing is left.

        :param tool: Tool name.
        :param arguments: Its arguments, without those that decide what it lists.
        :return: The first result, and every group with its places. Fails the test when a call does not count down.
        """
        first = result = await self.get(tool, **arguments)
        groups, left = [], result.get("to_judge", 0)
        while result.get("to_judge"):
            assert result["to_judge"] == left, "the places to judge do not count down"
            ids = [place["suspected_bug"] for group in result["found"] for place in group["places"]]
            groups += result["found"]
            left -= len(ids)
            await self.get("judge_suspected_bug", suspected_bug=ids, category="intended", reason="a random machine")
            result = await self.get(tool, **arguments)
        assert left == 0 and not result.get("found"), "places are listed that are not counted"
        return first, groups

    async def _ask(self, tool, arguments):
        result = await self._client.call_tool(tool, arguments)
        if result.is_error:
            return Reply(False, None, result.content[0].text.removeprefix(f"Error executing tool {tool}: "))
        data = result.structured_content
        if data is None:  # get_hypothesis: JSON, or text in its other formats
            data = result.content[0].text
            with suppress(json.JSONDecodeError):
                data = json.loads(data)
        return Reply(True, data, json.dumps(data))

    async def state(self):
        """What the project has decided and saved, read through the tools. Usage and stored queries are left out: a
        call that fails may have used the target before it did.

        :return: One entry per part of the state, under the names that CHANGES uses.
        """
        parts = {}
        for section in ("input_mappers", "experiments", "budget", "suspected_bugs"):
            parts[section] = (await self._ask("project_summary", {"section": section, "limit": 10_000})).data[section]
        overview = (await self._ask("project_summary", {})).data
        assert len(overview["experiments"]) == len(parts["experiments"])
        assert sum(overview.get("suspected_bugs", {}).values()) == len(parts["suspected_bugs"])
        self.used = parts["budget"]["used"]
        self.files = {a["id"]: Path(a["origin"]).name for a in parts["input_mappers"]}  # file names by input mapper ID
        return {
            "input_mapper": overview["current_input_mapper"],
            "versions": {a["id"]: a["inherits"] for a in parts["input_mappers"]},
            "output_mapper": overview["output_mapper"] and overview["output_mapper"]["id"],
            "groups": (await self._ask("input_partitioning", {})).data["groups"],
            "inputs": overview["inputs"],
            "scenarios": overview["scenarios"],
            "limits": parts["budget"]["limits"],
            "experiments": [{k: v for k, v in experiment.items() if k != "session"}
                            for experiment in parts["experiments"]],
            "suspected_bugs": parts["suspected_bugs"],
        }

    async def evidence(self):
        """The usable traces and what they say under the current output mapper: cached in memory, saved in the
        project."""
        input_mappers = (await self._ask("project_summary", {"section": "input_mappers"})).data["input_mappers"]
        seen = await self._ask("observations", {"top": None})
        # an output mapper that fails names the observation by its place in the batch it was sent, which depends on the
        # cache
        return {a["id"]: a["traces"] for a in input_mappers}, re.sub(r"raw #\d+", "raw", seen.text)


# the parts of the state each tool may change; every other tool, and every call that ends in an error, changes none
CHANGES = {
    "set_input_mapper": {"input_mapper", "versions", "groups", "inputs", "scenarios"},
    "set_output_mapper": {"output_mapper"},
    "input_partitioning": {"groups", "inputs"},
    "propose_scenarios": {"scenarios"},
    "set_budget": {"limits"},
    "query_sul": {"suspected_bugs"},
    "check_model": {"suspected_bugs"},
    "fuzz_values": {"suspected_bugs"},
    "compare_models": {"suspected_bugs"},
    "judge_suspected_bug": {"suspected_bugs"},
    "start_learning": {"experiments", "suspected_bugs", "input_mapper", "versions", "groups", "inputs", "scenarios"},
}


def changed(before, after):
    """The parts of the state that differ.

    :param before: State before a call.
    :param after: State after it.
    :return: Both values of each, by part.
    """
    return {part: (before[part], after[part]) for part in before if before[part] != after[part]}

