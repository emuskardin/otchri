"""Otchri MCP server: the tools, in groups (see ``otchri.server.tools``), on one project."""

from __future__ import annotations

import argparse
import difflib
import logging
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from otchri.core.project.project import Project
from otchri.core.project.target import ProjectBusy
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.server.context import Tools
from otchri.server.tools import abstraction, evidence, guide, learning, model

INSTRUCTIONS = """\
Otchri uses AALpy to learn finite-state Mealy models under a supplied input mapper and output mapper.
Queries start from reset.
Read `guide` (or the `otchri_learn` prompt) for the workflow. Call `project_summary` when resuming.
Replay model findings on the target before reporting them.
"""

log = logging.getLogger("otchri")

GROUPS = (guide, abstraction, evidence, learning, model)


class StrictServer(MCPServer):
    """An MCP server that refuses argument names a tool does not have, instead of dropping them."""

    async def list_tools(self):
        """List the tools, each schema closed to other argument names."""
        tools = await super().list_tools()
        for tool in tools:
            tool.input_schema.setdefault("additionalProperties", False)
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Context | None = None):
        """Call a tool after checking its argument names.

        :param name: Tool name.
        :param arguments: Arguments by name.
        :param context: Request context.
        :return: The tool's result. Raises ToolError for an argument the tool does not have.
        """
        schema = next((t.input_schema for t in await super().list_tools() if t.name == name), None)
        if schema is not None:
            known = schema.get("properties", {})
            unknown = sorted(set(arguments) - set(known))
            if unknown:  # dropped silently, a misspelled experiment_id would check another experiment's model
                near = {u: m for u in unknown if (m := [k for k in sorted(known) if k.startswith(u) or u.startswith(k)]
                                                  or difflib.get_close_matches(u, known, n=1))}
                hint = "".join(f"; for {u!r}, did you mean {' or '.join(map(repr, m))}?" for u, m in near.items())
                raise ToolError(f"{name} has no argument {unknown}; its arguments: {sorted(known)}{hint}")
        return await super().call_tool(name, arguments, context)


def build_server(project: Project) -> MCPServer:
    """Register Otchri's tools and prompt on an MCP server.

    :param project: Project shared by the tools.
    :return: The configured MCP server.
    """
    tools = Tools(StrictServer(name="otchri", instructions=INSTRUCTIONS), project, ExperimentRegistry(project))
    for group in GROUPS:
        group.register(tools)
    return tools.server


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
