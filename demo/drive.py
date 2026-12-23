"""Run MCP tool calls against an Otchri project, in one in-process session.

    .venv/bin/python demo/drive.py demo/redis/project demo/redis/calls/r2.json

CALLS.json is a list of [tool, args]. In the arguments, `$JOB` is the job, or the batch, started by the last
`start_learning` call, and `$DEMO` is the demo directory (the parent of the calls folder), so a call file can name the
demo's adapter and mapper without an absolute path. The special tool `_wait` takes {"job_id": ..., "timeout": seconds}
and polls `job_status` until the job or batch is no longer running. A job lives only as long as the session, so start
it and wait for it in the same file.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import anyio
from mcp import Client

from otchri.core.project import Project
from otchri.server.app import build_server


def show(result) -> str:
    """Render a tool result the way an agent reads it.

    :param result: The result of one tool call.
    :return: Its structured content as indented JSON, or else its text.
    """
    if result.structured_content is not None:
        return json.dumps(result.structured_content, indent=1)
    return "\n".join(getattr(c, "text", str(c)) for c in result.content)


def substitute(args: dict, last_job: str | None, demo_dir: Path) -> dict:
    """Fill `$JOB` and `$DEMO` into the arguments of one call.

    :param args: The arguments as written in the call file.
    :param last_job: The job or batch started by the last `start_learning` call, or None.
    :param demo_dir: The demo directory.
    :return: The arguments with both placeholders replaced.
    """
    text = json.dumps(args).replace("$JOB", last_job or "none")
    return json.loads(text.replace("$DEMO", json.dumps(str(demo_dir))[1:-1]))


async def main(project_dir: str, calls_file: Path) -> None:
    """Run the calls of one file, printing each call and its result.

    :param project_dir: The Otchri project directory; it is created when it does not exist.
    :param calls_file: The JSON file with the list of calls.
    """
    calls = json.loads(calls_file.read_text())
    demo_dir = calls_file.resolve().parent.parent
    project = Project(Path(project_dir), step_timeout=10.0, reset_timeout=20.0)
    try:
        async with Client(build_server(project)) as client:
            last = None
            for tool, args in calls:
                args = substitute(args, last, demo_dir)
                print(f"=== {tool} {json.dumps(args)[:300]}")
                if tool == "_wait":
                    if args.get("job_id", last) is None:
                        print("ERROR: _wait has no job: the start call before it failed")
                        continue
                    deadline = time.time() + args.get("timeout", 300)
                    while True:
                        res = await client.call_tool("job_status", {"job_id": args.get("job_id", last), "wait_s": 2})
                        data = res.structured_content or {}
                        if data.get("status") != "running" or time.time() > deadline:
                            break
                    print(("ERROR: " if res.is_error else "") + show(res))
                    continue
                res = await client.call_tool(tool, args)
                if tool == "start_learning":
                    started = {} if res.is_error else (res.structured_content or {})
                    last = started.get("job_id") or started.get("batch_id")
                print(("ERROR: " if res.is_error else "") + show(res))
    finally:
        project.close()


if __name__ == "__main__":
    anyio.run(main, sys.argv[1], Path(sys.argv[2]))
