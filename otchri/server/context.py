"""What every tool module shares: the project, its experiments, the guards that log calls and own the target, and
display helpers."""

from __future__ import annotations

import functools
import inspect
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from otchri.core.project.budget import BudgetExceeded
from otchri.core.project.current import NoInputMapper, NoOutputMapper
from otchri.core.project.project import Project
from otchri.input_mapper.host import WorkerError, WorkerTimeout
from otchri.learning.experiments.registry import ExperimentRegistry

log = logging.getLogger("otchri")

DEFAULT_RAW_LIMIT = 4000
DEFAULT_VALIDATE_RAW_LIMIT = 1000
RawLimit = Annotated[int, Field(ge=0)] | None

EXPECTED_ERRORS = (
    NoInputMapper,
    NoOutputMapper,
    BudgetExceeded,
    WorkerError,
    WorkerTimeout,
    ValueError,
    FileNotFoundError,
)


def clip(raw: Any, limit: int | None) -> Any:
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
            "whole": "queries(query_id, raw_limit=null)"}


def label(path: str | None, config: dict[str, Any] | None, full: bool = False) -> str:
    """Describe an input mapper version by its filename and configuration.

    :param path: Original input mapper path.
    :param config: Input mapper configuration.
    :param full: Include the full path to disambiguate filenames.
    :return: Compact display label.
    """
    name = (path if full else Path(path).name) if path else "?"
    if not config:
        return name
    text = json.dumps(config, separators=(",", ":"))
    return f"{name} {text if len(text) <= 80 else text[:80] + '…'}"


def summary(value: Any, limit: int = 3000) -> Any:
    """Bound an event log field by its serialized size.

    :param value: Value to display.
    :param limit: Maximum preview length.
    :return: The value or a shortened JSON preview.
    """
    text = json.dumps(value, default=str)
    return value if len(text) <= limit else text[:limit] + "…"


def need(kind: str, **args: Any) -> None:
    """Check that the arguments a tool's `kind` uses were given.

    :param kind: The kind asked for.
    :param args: The arguments that kind needs, by name.
    :return: None. Raises ValueError naming the missing ones.
    """
    missing = [name for name, value in args.items() if value is None]
    if missing:
        raise ValueError(f"kind={kind} needs {' and '.join(missing)}")


@dataclass
class Tools:
    """The server and what its tools share."""

    server: MCPServer
    project: Project
    experiments: ExperimentRegistry
    shown_inputs: dict[str, dict[str, str]] = field(default_factory=dict)  # descriptions set_input_mapper returned

    def tool(self, description: str, *, target: bool = False):
        """Register a tool that logs its calls and turns expected errors into tool errors.

        :param description: Tool description the agent sees.
        :param target: Whether the tool drives or changes the target (it then waits for exclusive access).
        :return: Decorator.
        """
        def register(fn):
            """Wrap and register one tool function."""
            wrapped = self._guard(self._own_target(fn) if target else fn)
            return self.server.tool(description=description)(wrapped)

        return register

    def model(self, experiment_id: str | None) -> dict[str, Any]:
        """Look up an experiment's latest saved hypothesis.

        :param experiment_id: Learning experiment ID, or None for the latest experiment.
        :return: Serialized hypothesis.
        """
        model = self.experiments.get(experiment_id).latest_model
        if model is None:
            raise ValueError("the experiment has no hypothesis yet")
        return model

    def _own_target(self, fn):
        """Run a synchronous tool with exclusive target access.

        :param fn: Tool function requiring target access.
        :return: The wrapped tool.
        """
        @functools.wraps(fn)
        def wrapped(*a, **k):
            """Run the tool while holding the target."""
            with self.project.target.access():
                return fn(*a, **k)

        return wrapped

    def _guard(self, fn):
        """Log tool calls and translate expected errors into MCP tool errors.

        :param fn: Synchronous or asynchronous tool function.
        :return: The wrapped tool.
        """
        project = self.project

        def record(k, started, result=None, exc=None):
            """Log one call and return its result, or raise its error as a tool error.

            :param k: Tool keyword arguments.
            :param started: Start time in epoch seconds.
            :param result: Successful tool response.
            :param exc: Expected tool exception, if any.
            :return: The result on success.
            """
            args = {a: v for a, v in k.items() if not isinstance(v, Context)}
            took = round(time.time() - started, 3)
            if exc is None:
                project.store.log_event("tool", {"name": fn.__name__, "args": summary(args, 1000), "ok": True,
                                                 "result": summary(result), "s": took,
                                                 "chars": len(json.dumps(result, default=str))})
                log.info("tool %s ok (%.1fs)", fn.__name__, took)
                return result
            project.store.log_event("tool", {"name": fn.__name__, "args": summary(args, 1000), "ok": False,
                                             "error": f"{type(exc).__name__}: {exc}", "s": took})
            log.info("tool %s failed: %s: %s", fn.__name__, type(exc).__name__, str(exc)[:200])
            raise ToolError(f"{type(exc).__name__}: {exc}") from exc

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def wrapped_async(*a, **k):
                """Invoke and log an asynchronous tool."""
                started = time.time()
                try:
                    result = await fn(*a, **k)
                except EXPECTED_ERRORS as exc:
                    return record(k, started, exc=exc)
                return record(k, started, result)

            return wrapped_async

        @functools.wraps(fn)
        def wrapped(*a, **k):
            """Invoke and log a synchronous tool."""
            started = time.time()
            try:
                result = fn(*a, **k)
            except EXPECTED_ERRORS as exc:
                return record(k, started, exc=exc)
            return record(k, started, result)

        return wrapped
