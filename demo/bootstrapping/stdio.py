"""Start an isolated Otchri MCP server and call its tools over stdio."""

from __future__ import annotations

import argparse
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import anyio


class StdioClient:
    """A synchronous MCP session for use inside an adapter worker."""

    def __init__(self, project: Path):
        """Start the server and initialize the MCP session.

        :param project: Project directory for the new server.
        :return: None.
        """
        self.process = subprocess.Popen(
            [sys.executable, "-m", "demo.bootstrapping.stdio", str(project)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        self._buffer = bytearray()
        self._request_id = 0
        try:
            self._request("initialize", {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "otchri-bootstrapping", "version": "1"},
            }, timeout=15)
            self._send({"method": "notifications/initialized"})
        except BaseException:
            self.close()
            raise

    def _send(self, message: dict[str, Any]) -> None:
        """Write one JSON-RPC message to the server.

        :param message: Request or notification fields.
        :return: None.
        """
        wire = json.dumps({"jsonrpc": "2.0", **message}) + "\n"
        self.process.stdin.write(wire.encode())
        self.process.stdin.flush()

    def _request(self, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """Wait for this request's response, skipping notifications.

        :param method: MCP method.
        :param params: Method parameters.
        :param timeout: Maximum wait in seconds.
        :return: The JSON-RPC result.
        """
        self._request_id += 1
        self._send({"id": self._request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        stream = self.process.stdout
        while time.monotonic() < deadline:
            if b"\n" not in self._buffer:
                if not select.select([stream], [], [], max(0, deadline - time.monotonic()))[0]:
                    break
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    raise RuntimeError(f"Otchri MCP server exited during {method}")
                self._buffer.extend(chunk)
                continue
            line, _, self._buffer = self._buffer.partition(b"\n")
            response = json.loads(line)
            if response.get("id") == self._request_id:
                if "error" in response:
                    raise RuntimeError(f"{method}: {response['error']}")
                return response["result"]
        raise TimeoutError(f"Otchri MCP server did not answer {method} in {timeout}s")

    def tool(self, name: str, arguments: dict[str, Any] | None = None, *, timeout: float = 15) -> dict[str, Any]:
        """Call an MCP tool and retain its wire result.

        :param name: Tool name.
        :param arguments: Optional tool arguments.
        :param timeout: Maximum wait in seconds.
        :return: MCP tool result, including expected tool errors.
        """
        return self._request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)

    def close(self) -> None:
        """Close the server's input and reap the process.

        :return: None.
        """
        self.process.stdin.close()
        try:
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            self.process.stdout.close()


def value(result: dict[str, Any]) -> Any:
    """Decode a successful MCP tool result.

    :param result: Raw MCP tool result.
    :return: Structured content, decoded JSON text, or plain text.
    """
    if result.get("isError"):
        raise RuntimeError(result["content"][0]["text"])
    if "structuredContent" in result:
        return result["structuredContent"]
    text = result["content"][0]["text"]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


async def _tick() -> None:
    """Wake the loop while threaded MCP tools run in restricted environments.

    :return: None when cancelled by server shutdown.
    """
    while True:
        await anyio.sleep(0.01)


async def serve(root: Path) -> None:
    """Serve the project's standard MCP tools.

    :param root: Project directory.
    :return: None after the client disconnects.
    """
    from otchri.core.project import Project
    from otchri.server.app import build_server, setup_logging

    project = Project(root, step_timeout=15, reset_timeout=15)
    try:
        setup_logging(root / "logs" / "otchri.log")
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(_tick)
            try:
                await build_server(project).run_stdio_async()
            finally:
                tasks.cancel_scope.cancel()
    finally:
        project.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    anyio.run(serve, parser.parse_args().project)
