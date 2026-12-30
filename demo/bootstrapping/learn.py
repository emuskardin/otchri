"""Learn one feature of Otchri with Otchri, then test the model with new walks.

    uv run python demo/bootstrapping/learn.py groups

The outer project goes to demo/bootstrapping/project/<feature>, which git ignores.
"""

import logging
import sys
from pathlib import Path

import anyio
from features import FEATURES
from mcp import Client

from otchri.core.project.project import Project
from otchri.server.app import build_server

HERE = Path(__file__).resolve().parent
LIMITS = {"max_states": 400, "max_outputs": 600, "time_limit_s": 900}


async def learn(name):
    """:param name: A feature of features.py."""
    feature = FEATURES[name]
    root = HERE / "project" / name
    root.mkdir(parents=True, exist_ok=True)
    output_mapper = root / "output_mapper.py"
    source = (HERE / "outer_output_mapper.py").read_text()
    shown = next(line for line in source.splitlines() if line.startswith("SHOW = "))
    output_mapper.write_text(source.replace(shown, f"SHOW = {tuple(feature['show'])!r}"))
    project = Project(root / "otchri", step_timeout=60, reset_timeout=60)
    try:
        async with Client(build_server(project)) as client:
            async def call(tool, **arguments):
                result = await client.call_tool(tool, arguments)
                if result.is_error:
                    raise SystemExit(result.content[0].text)
                return result.structured_content

            async def run(**arguments):
                await call("start_learning", limits=LIMITS, **arguments)
                while (status := await call("experiment_status", wait_s=20))["status"] == "running":
                    print(status["summary"], flush=True)
                print(status["experiment_id"], status["summary"])
                return status

            await call("set_input_mapper", path=str(HERE / "outer_input_mapper.py"), config=feature["config"],
                       validate=False)
            await call("set_output_mapper", path=str(output_mapper))
            learned = await run(alphabet=feature["inputs"], oracle={"walks_per_state": 15, "workers": 3},
                                checks={"stop_on_counter": False})
            if learned["status"] == "done":
                await run(verify=learned["experiment_id"], oracle={"walks_per_state": 12, "workers": 3})
    finally:
        project.close()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    anyio.run(learn, sys.argv[1])
