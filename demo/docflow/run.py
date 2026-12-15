"""Learn DocFlow at three levels of abstraction through Otchri's MCP tools and print what each level found.

    .venv/bin/python -m demo.docflow.run [--project DIR]

Without --project, a fresh project is made under demo/docflow/project/. Takes a few seconds.
"""

from __future__ import annotations

import argparse
import logging
import time
from pathlib import Path

import anyio

from demo.docflow.driver import run_levels
from demo.docflow.levels import HERE
from otchri.core.project import Project


def show(summary: dict) -> None:
    """Print one level's summary.

    :param summary: Entry returned by ``run_levels``.
    :return: None.
    """
    print(f"\n== {summary['level']}: {summary['states']} states, {summary['learning_queries']} learning queries "
          f"({summary['level_queries']} for the level), {summary['seconds']} s")
    print(f"   inputs:  {', '.join(summary['inputs'])}")
    print(f"   outputs: {', '.join(summary['outputs'])}")
    for change in summary["refinements"]:
        print(f"   refined: {change}")
    print("   properties: " + ", ".join(f"{bug} {verdict}" for bug, verdict in summary["properties"].items()))
    new = f" (new: {', '.join(summary['new_bugs'])})" if summary["new_bugs"] else ""
    print(f"   bugs confirmed on the system: {', '.join(summary['bugs']) or 'none'}{new}")


def main() -> None:
    """Parse arguments, learn the three levels, print the summaries.

    :return: None.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", type=Path, help="project directory (default: a new one under project/)")
    args = parser.parse_args()
    path = args.project or HERE / "project" / time.strftime("run-%Y%m%d-%H%M%S")
    logging.getLogger("otchri").setLevel(logging.WARNING)  # quiet the per-tool-call log lines
    started = time.monotonic()
    project = Project(path)
    try:
        summaries = anyio.run(run_levels, project)
    finally:
        project.close()
    for summary in summaries:
        show(summary)
    print(f"\nproject: {path}\ntotal: {time.monotonic() - started:.1f} s")


if __name__ == "__main__":
    main()
