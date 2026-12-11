"""Drive one Otchri instance through its MCP project and learning tools."""

from __future__ import annotations

import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from demo.bootstrapping.stdio import StdioClient, value
from otchri.adapter import Adapter, action


class LearnOtchri(Adapter):
    """Run each word against a new Otchri process and project."""

    def setup(self) -> None:
        """Prepare per-worker paths.

        :return: None.
        """
        self.targets = Path(self.config["targets"])
        self.fixture = self.config["fixture"]
        self.client = None
        self.scratch = None

    def reset(self) -> None:
        """Start an Otchri server with an empty project.

        :return: None.
        """
        self.teardown()
        self.scratch = TemporaryDirectory(prefix=f"target-{self.worker}-", dir=self.targets)
        try:
            self.client = StdioClient(Path(self.scratch.name))
        except BaseException:
            self.teardown()
            raise

    def teardown(self) -> None:
        """Close the server and remove the current target's project.

        :return: None.
        """
        try:
            if self.client is not None:
                self.client.close()
                self.client = None
        finally:
            if self.scratch is not None:
                self.scratch.cleanup()
                self.scratch = None

    def _call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Attach the tool name to its raw MCP response.

        :param tool: MCP tool name.
        :param arguments: Optional tool arguments.
        :return: Tool name and raw response.
        """
        return {"tool": tool, "result": self.client.tool(tool, arguments, timeout=10)}

    @action()
    def load(self) -> dict[str, Any]:
        """Install the fixture adapter.

        :return: Raw load_adapter response.
        """
        return self._call("load_adapter", {"path": self.fixture})

    @action()
    def mapper(self) -> dict[str, Any]:
        """Install the fixture mapper.

        :return: Raw set_mapper response.
        """
        return self._call("set_mapper", {"path": self.fixture})

    @action()
    def explore(self) -> dict[str, Any]:
        """Run one ping on the fixture through Otchri.

        :return: Raw run_word response.
        """
        return self._call("run_word", {"inputs": ["ping"]})

    @action()
    def observe(self) -> dict[str, Any]:
        """Inspect the target's trace evidence.

        :return: Raw observations response.
        """
        return self._call("observations")

    @action()
    def learn(self) -> dict[str, Any]:
        """Start a small nested learning job and wait for its result.

        :return: The start error or the final raw job status and its original start response.
        """
        started = self._call("start_learning", {"walks_per_state": 3, "walk_len": 2})
        if started["result"].get("isError"):
            return started
        job_id = value(started["result"])["job_id"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = self._call("job_status", {"job_id": job_id, "wait_s": 0.25})
            if value(status["result"])["status"] != "running":
                return {"tool": "learn", "result": status["result"], "started": started["result"]}
        raise TimeoutError("nested learner did not complete")

    @action()
    def model(self) -> dict[str, Any]:
        """Read the latest hypothesis.

        :return: Raw get_hypothesis response.
        """
        return self._call("get_hypothesis", {"format": "json"})
