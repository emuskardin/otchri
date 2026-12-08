"""The MCP surface, exercised in-process through the official client."""

import anyio
import pytest
from mcp import Client

from otchri.server.app import build_server


def _call(project, calls):
    async def go():
        async with Client(build_server(project)) as client:
            return [await client.call_tool(name, args) for name, args in calls]

    return anyio.run(go)


def test_tools_end_to_end(shop_project):
    contract, runs, budget = _call(shop_project, [
        ("adapter_contract", {}),
        ("run_word", {"inputs": ["login", "logout", "orders"]}),
        ("budget_status", {}),
    ])
    assert "Adapter" in contract.content[0].text
    res = runs.structured_content
    assert [s["raw"]["status"] for s in res["steps"]] == [200, 200, 200]
    assert budget.structured_content["used"]["queries"] == 1


def test_tool_errors_are_reported(project):
    (res,) = _call(project, [("run_word", {"inputs": ["login"]})])
    assert res.is_error
    assert "NoAdapter" in res.content[0].text


@pytest.mark.parametrize("tool", ["list_runs", "budget_status"])
def test_listing_tools_work_without_adapter(project, tool):
    (res,) = _call(project, [(tool, {})])
    assert not res.is_error


def test_learning_tools_over_mcp(shop_project):
    from conftest import ROOT

    mapper = str(ROOT / "demo" / "shop" / "mapper.py")
    calls = [
        ("probe_volatility", {"inputs": ["login"], "repeats": 2}),
        ("set_mapper", {"path": mapper}),
        ("start_learning", {"walks_per_state": 150, "walk_len": 20}),
        ("job_status", {"wait_s": 120}),
        ("get_hypothesis", {"format": "text"}),
        ("shortest_path", {"output": "confirmed"}),
        ("model_query", {"inputs": ["login", "logout", "orders"]}),
        ("list_jobs", {}),
        ("distinguishing_sequence", {"state_a": "s0", "state_b": "s1"}),
    ]
    probe, mset, start, status, hyp, path, query, listed, dist = _call(shop_project, calls)
    assert "body.token" in probe.structured_content["steps"][0]["volatile"]
    assert mset.structured_content["conflicts"] == 0
    assert start.structured_content["status"] == "running"
    assert status.structured_content["status"] == "done"
    assert status.structured_content["hypothesis_states"] == 11
    assert "reached by" in hyp.content[0].text
    assert path.structured_content["word"][-1] == "confirm"
    assert query.structured_content["steps"][-1]["output"] == "200 orders"
    (job,) = listed.structured_content["result"]
    assert job["states"] == 11 and job["adapter_id"]
    assert not dist.structured_content["equivalent"] and dist.structured_content["differences"]
    (same,) = _call(shop_project, [("compare_models", {"job_a": job["job_id"], "job_b": job["job_id"]})])
    assert same.is_error  # a fresh server has no jobs: job ids are per session
    tools = {e["data"]["name"] for e in shop_project.store.events() if e["kind"] == "tool"}
    assert {"set_mapper", "start_learning", "job_status"} <= tools


def test_playbook_prompt(project):
    async def go():
        async with Client(build_server(project)) as client:
            return await client.get_prompt("otchri_learn", {"target": "http://x"})

    res = anyio.run(go)
    assert "probe_volatility" in res.messages[0].content.text
