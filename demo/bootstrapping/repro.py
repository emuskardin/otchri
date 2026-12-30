"""Show what Otchri answers now in the situation of each finding of v0.2.0/FINDINGS.md, in a few seconds.

    uv run python demo/bootstrapping/repro.py
"""

import json
import tempfile
import time
from pathlib import Path

import anyio
from mcp import Client

from otchri.core.project.project import Project
from otchri.server.app import build_server

INNER = Path(__file__).resolve().parent / "inner"
BOX = ["fill", "take"]
RULE = {"kind": "requires", "target": "take / taken", "requires": "fill / ok", "reset": "take / taken"}


class Session:
    """An Otchri server on a fresh project, and the box it learns. Files in ``world`` switch how the box behaves."""

    async def __aenter__(self):
        self.folder = tempfile.TemporaryDirectory()
        self.world = Path(self.folder.name) / "world"
        self.world.mkdir()
        await self.start()
        return self

    async def __aexit__(self, *_):
        await self.stop()
        self.folder.cleanup()

    async def start(self):
        self.project = Project(Path(self.folder.name) / "project")
        self.client = Client(build_server(self.project))
        await self.client.__aenter__()

    async def stop(self):
        await self.client.__aexit__(None, None, None)
        self.project.close()

    async def call(self, tool, **arguments):
        """:return: The tool's result, or its error message."""
        result = await self.client.call_tool(tool, arguments)
        return result.content[0].text if result.is_error else result.structured_content

    async def load(self, box="box", output_mapper="fine"):
        await self.call("set_input_mapper", path=str(INNER / f"{box}.py"), config={"dir": str(self.world)})
        await self.call("set_output_mapper", path=str(INNER / f"{output_mapper}.py"))

    async def learn(self, **arguments):
        """:return: The status that the experiment ends with."""
        started = await self.call("start_learning", **arguments)
        while (status := await self.call("experiment_status", experiment_id=started["experiment_id"]))[
                "status"] == "running":
            await anyio.sleep(0.05)
        return status


def show(title, **seen):
    """Print one finding."""
    print(f"\n{title}")
    for name, value in seen.items():
        print(f"  {name}: {json.dumps(value)}")


async def failed_probe():
    async with Session() as s:
        await s.load()
        (s.world / "raise").touch()
        result = await s.call("probe", kind="params", input="put")
        show("1. probe(kind='params') while the target is down: every query fails",
             answers=[query.get("outputs", query.get("error")) for query in result["queries"]],
             behaviour_classes=result["behaviour_classes"], suggested_groups=result.get("suggested_groups"),
             not_compared=result.get("not_compared"))


async def failed_replay():
    async with Session() as s:
        (s.world / "buggy").touch()
        await s.load()
        await s.learn(alphabet=BOX)
        await s.call("check_model", **RULE)
        (s.world / "raise").touch()
        result = await s.call("query_sul", suspected_bug="b1")
        show("2. query_sul(suspected_bug='b1') while the target is down", error=result["queries"][0]["error"],
             matches=result["matches"], seen=result["seen"], next=result["next"][:125])


async def two_output_mappers():
    async with Session() as s:
        await s.load()
        first = await s.learn(alphabet=BOX)
        await s.load("box2", "coarse")
        second = await s.learn(alphabet=BOX)
        result = await s.call("compare_models", experiment_ids=[first["experiment_id"], second["experiment_id"]])
        show(
            "3. compare_models on two equal boxes, learned with different output mappers",
            equivalent=result["equivalent"],
            different_output_mappers=list(result.get("different_output_mappers", {}).values()),
            places=[
                place.get("suspected_bug") or place["not_confirmed"]
                for group in result["found"]
                for place in group["places"]
            ],
        )


async def lost_after_restart():
    async with Session() as s:
        await s.load()
        await s.call("input_partitioning", split="put")
        before = await s.learn()
        await s.stop()
        await s.start()
        after = await s.call("experiment_status")
        show("4. experiment_status before and after a server restart",
             before=before.get("merge_candidates", {}).get("groups"), after=after.get("merge_candidates"),
             next_tools_lost=[tool for tool in before["next_tools"] if tool not in after["next_tools"]])


async def outdated_check():
    for known in (True, False):
        async with Session() as s:
            (s.world / "buggy").touch()
            await s.load()
            await s.learn(alphabet=BOX)
            if known:
                await s.call("check_model", **RULE)
            (s.world / "buggy").unlink()
            if known:
                await s.call("query_sul", suspected_bug="b1")  # answers matches: false
            result = await s.call("check_model", **RULE)
            place = result["found"][0]["places"][0]
            show(f"5. check_model after the target was fixed, {'saved' if known else 'not saved'} before",
                 holds=result["holds"], place=[key for key in place if key in ("suspected_bug", "model_error")],
                 next=result["next"][:80])


async def outdated_learning():
    async with Session() as s:
        (s.world / "buggy").touch()
        await s.load()
        await s.learn(alphabet=BOX)
        (s.world / "buggy").unlink()
        result = await s.learn(alphabet=BOX, checks={"properties": [{"name": "p", **RULE}]})
        show("6. start_learning after the target was fixed", status=result["status"], summary=result["summary"])


async def forgotten_limit():
    async with Session() as s:
        await s.load()
        learned = await s.learn(alphabet=BOX, limits={"max_outputs": 50})
        source = learned["experiment_id"]
        kept = await s.learn(verify=source)
        detail = await s.call("experiment_status", experiment_id=kept["experiment_id"], verbose=True)
        show("7. start_learning(verify=...) of a model learned with max_outputs 50",
             max_outputs=detail["params"]["max_outputs"])


async def lost_answers():
    async with Session() as s:
        await s.load()
        used = (await s.call("set_budget"))["used"]["queries"]
        await s.call("set_budget", max_queries=used + 2)
        reply = await s.call("probe", kind="params", input="put")
        if isinstance(reply, dict):
            reply = {name: reply[name] for name in ("not_compared", "stopped")} | {"answers": len(reply["queries"])}
        after = (await s.call("set_budget"))["used"]["queries"]
        show("8. probe when the budget ends after two of its three queries", reply=reply, queries_sent=after - used)


async def main():
    started = time.monotonic()
    for finding in (
        failed_probe,
        failed_replay,
        two_output_mappers,
        lost_after_restart,
        outdated_check,
        outdated_learning,
        forgotten_limit,
        lost_answers,
    ):
        await finding()
    print(f"\n{time.monotonic() - started:.0f} s")


if __name__ == "__main__":
    anyio.run(main)
