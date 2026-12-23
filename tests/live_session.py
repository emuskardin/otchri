"""A server on a real project that tests drive call by call and restart, and the state that its tools show."""

import json
import re
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from otchri.core.project import Project

# what a tool error starts with when the server means it; anything else is a crash inside a tool
MEANT_ERRORS = ("NoAdapter", "NoMapper", "BudgetExceeded", "AdapterError", "AdapterTimeout", "ValueError",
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
        """Call a tool; a learning call also waits for its job or batch.

        :param tool: Tool name.
        :param arguments: Its arguments.
        :return: The reply. Fails the test when a tool crashed instead of answering with an error it means.
        """
        self.calls.append(f"{tool} {json.dumps(arguments)}"[:LOGGED])
        reply = await self._ask(tool, arguments)
        assert reply.ok or reply.text.startswith(MEANT_ERRORS), f"{tool} crashed: {reply.text}"
        if tool == "start_learning" and reply.ok:
            job_id = reply.data.get("batch_id") or reply.data["job_id"]
            while (done := await self._ask("job_status", {"job_id": job_id, "wait_s": 0.02})).ok:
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
        """What the project has decided and saved, read through the tools. Usage and stored runs are left out: a
        call that fails may have used the target before it did.

        :return: One entry per part of the state, under the names that CHANGES uses.
        """
        parts = {}
        for section in ("adapters", "jobs", "budget", "findings", "candidates"):
            parts[section] = (await self._ask("project_summary", {"section": section})).data[section]
        overview = (await self._ask("project_summary", {})).data
        kept = [f for f in parts["findings"] if f["kind"] != "retracted"]
        assert overview["findings"] == kept and len(overview["jobs"]) == len(parts["jobs"])
        assert sum(overview.get("candidates", {}).values()) == len(parts["candidates"])
        self.used = parts["budget"]["used"]
        self.files = {a["id"]: Path(a["origin"]).name for a in parts["adapters"]}  # file names by adapter ID
        return {
            "adapter": overview["current_adapter"],
            "versions": {a["id"]: a["inherits"] for a in parts["adapters"]},
            "mapper": overview["mapper"] and overview["mapper"]["id"],
            "groups": (await self._ask("input_partitioning", {})).data["groups"],
            "inputs": overview["inputs"],
            "scenarios": overview["scenarios"],
            "limits": parts["budget"]["limits"],
            "jobs": [{k: v for k, v in job.items() if k != "session"} for job in parts["jobs"]],
            "findings": parts["findings"],
            "candidates": parts["candidates"],
        }

    async def evidence(self):
        """The usable traces and what they say under the current mapper: cached in memory, saved in the project."""
        adapters = (await self._ask("project_summary", {"section": "adapters"})).data["adapters"]
        seen = await self._ask("observations", {"top": None})
        # a mapper that fails names the observation by its place in the batch it was sent, which depends on the cache
        return {a["id"]: a["traces"] for a in adapters}, re.sub(r"raw #\d+", "raw", seen.text)


# the parts of the state each tool may change; every other tool, and every call that ends in an error, changes none
CHANGES = {
    "set_input_adapter": {"adapter", "versions", "groups", "inputs", "scenarios"},
    "set_output_mapper": {"mapper"},
    "input_partitioning": {"groups", "inputs"},
    "propose_scenarios": {"scenarios"},
    "set_budget": {"limits"},
    "run_word": {"candidates"},
    "check_model": {"candidates"},
    "fuzz_values": {"candidates"},
    "record_finding": {"findings", "candidates"},
    "start_learning": {"jobs", "candidates", "adapter", "versions", "groups", "inputs", "scenarios"},
}


def changed(before, after):
    """The parts of the state that differ.

    :param before: State before a call.
    :param after: State after it.
    :return: Both values of each, by part.
    """
    return {part: (before[part], after[part]) for part in before if before[part] != after[part]}

