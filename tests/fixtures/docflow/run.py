"""Learn DocFlow at five levels of abstraction through Otchri's MCP tools and print what each level found.

    PYTHONPATH=tests .venv/bin/python -m fixtures.docflow.run --project DIR

Takes about 20 seconds.
"""

from __future__ import annotations

import argparse
import logging
import time
from pathlib import Path

import anyio
from fixtures.docflow.driver import run_levels

from otchri.core.project.project import Project


def show(summary: dict) -> None:
    """Print one level's summary.

    :param summary: Entry returned by ``run_levels``.
    :return: None.
    """
    print(f"\n== {summary['level']}: {summary['states']} states, {summary['learning_queries']} learning queries "
          f"({summary['level_queries']} for the level), {summary['seconds']} s")
    if summary["inherited_traces"] is not None:
        print(
            f"   input mapper: {summary['input_mapper_id']}, a later version: {summary['inherited_traces']} "
            "traces inherited"
        )
    elif summary["new_input_mapper"] is not None:
        print(
            f"   input mapper: {summary['input_mapper_id']}, a new input mapper with "
            f"{summary['new_input_mapper']}, no stored traces"
        )
    print(f"   inputs:  {', '.join(summary['inputs'])}")
    print(f"   outputs: {', '.join(summary['outputs'])}")
    for change in summary["refinements"]:
        print(f"   refined: {change}")
    print("   properties: " + ", ".join(f"{bug} {verdict}" for bug, verdict in summary["properties"].items()))
    if summary["fuzzed"]:
        print(f"   fuzzing: {', '.join(summary['fuzzed'])} reproduced")
    new = f" (new: {', '.join(summary['new_bugs'])})" if summary["new_bugs"] else ""
    print(f"   bugs confirmed on the system: {', '.join(summary['bugs']) or 'none'}{new}")


def main() -> None:
    """Parse arguments, learn the levels, print the summaries.

    :return: None.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", type=Path, required=True, help="project directory")
    args = parser.parse_args()
    logging.getLogger("otchri").setLevel(logging.WARNING)  # quiet the per-tool-call log lines
    started = time.monotonic()
    project = Project(args.project)
    try:
        summaries = anyio.run(run_levels, project)
    finally:
        project.close()
    for summary in summaries:
        show(summary)
    print(f"\nproject: {args.project}\ntotal: {time.monotonic() - started:.1f} s")


if __name__ == "__main__":
    main()
