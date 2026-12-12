"""The MCP surface, exercised in-process through the official client."""

import json
import threading

import anyio
import pytest
from conftest import load_conn, load_counter, mealy, wait_job
from mcp import Client

from otchri.analysis.model import model_from_dict
from otchri.learning.jobs import Job, Jobs
from otchri.server.app import build_server


def _call(project, calls):
    """Run ordered tool calls in a fresh MCP session attached to the project."""
    async def go():
        async with Client(build_server(project)) as client:
            return [await client.call_tool(name, args) for name, args in calls]

    return anyio.run(go)


def test_tools_end_to_end(shop_project):
    # Call the adapter contract, run a shop word, and verify its response statuses and charged query over MCP.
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
    # Call run_word without an adapter and verify MCP returns an error naming NoAdapter.
    (res,) = _call(project, [("run_word", {"inputs": ["login"]})])
    assert res.is_error
    assert "NoAdapter" in res.content[0].text


def test_restored_growth_diagnosis_rejects_a_changed_mapper(project, tmp_path):
    # A restored hypothesis can be inspected with any mapper, but live probes require the original one.
    load_counter(project, tmp_path)
    job = Jobs(project).start(max_states=8, stop_on_counter=False)
    status = wait_job(job)
    assert status["status"] == "needs_refinement", status
    assert status["refinement_report"]["kind"] == "state_budget"
    (confirmed,) = _call(project, [("diagnose_growth", {"job_id": job.id})])
    assert not confirmed.is_error, confirmed.content
    assert confirmed.structured_content["cause"] == "nesting"

    mapper_path = tmp_path / "other_mapper.py"
    mapper_path.write_text("def abstract(raw):\n    return 'same'\n")
    project.set_mapper(mapper_path)
    queries_before = project.store.counts()["queries"]
    rejected, preview = _call(project, [
        ("diagnose_growth", {"job_id": job.id}),
        ("diagnose_growth", {"job_id": job.id, "confirm": False}),
    ])

    assert rejected.is_error
    assert "requires the job's adapter, mapper, and input partition" in rejected.content[0].text
    assert not preview.is_error, preview.content
    assert preview.structured_content["pumps"][0]["segment"] == ["inc"]
    assert project.store.counts()["queries"] == queries_before


@pytest.mark.parametrize("tool", ["list_runs", "budget_status"])
def test_listing_tools_work_without_adapter(project, tool):
    # Verify run listing and budget status succeed before any adapter is loaded.
    (res,) = _call(project, [(tool, {})])
    assert not res.is_error


def test_raw_preview_sizes_are_set_by_the_caller(project, tmp_path):
    # Check preview sizes and full retrieval, and verify an invalid limit is rejected before charging a run.
    load_conn(project, tmp_path)
    validation, run, invalid = _call(project, [
        ("validate_adapter", {"raw_limit": 3}),
        ("run_word", {"inputs": ["hello"], "raw": True, "raw_limit": 0}),
        ("run_word", {"inputs": ["hello"], "raw": True, "raw_limit": -1}),
    ])
    assert len(validation.structured_content["inputs"]["hello"]["raw"]["head"]) == 3
    assert run.structured_content["steps"][0]["raw"]["head"] == ""
    assert invalid.is_error and "raw_limit" in invalid.content[0].text
    run_id = run.structured_content["run_id"]
    assert project.store.counts()["queries"] == 4
    preview, full = _call(project, [
        ("get_run", {"run_id": run_id, "raw_limit": 2}),
        ("get_run", {"run_id": run_id, "raw_limit": None}),
    ])
    assert len(preview.structured_content["steps"][0]["raw"]["head"]) == 2
    assert full.structured_content["steps"][0]["raw"] == {"msg": "HELLO"}


@pytest.mark.parametrize("walks", [0, 2])
def test_combined_job_uses_the_callers_walk_budget(project, tmp_path, walks):
    # Set the scenario-walk budget over MCP and verify the combined oracle runs the configured number of tests.
    load_conn(project, tmp_path)
    _, started, status = _call(project, [
        ("propose_scenarios", {"scenarios": [{"inputs": ["hello"]}]}),
        ("start_learning", {"alphabet": ["hello"], "walks_per_state": 0, "walks_per_scenario": walks}),
        ("job_status", {"wait_s": 30, "verbose": True}),
    ])
    assert started.structured_content["oracle"] == "combined"
    assert status.structured_content["status"] == "done"
    assert status.structured_content["params"]["walks_per_scenario"] == walks
    events = [entry["data"] for entry in project.store.events(kind="learning")]
    hypothesis = next(event for event in events if event["type"] == "hypothesis")
    final = events[-1]
    assert sum(final[key] - hypothesis[key] for key in ("queries", "reused")) == 1 + walks


def test_learning_tools_over_mcp(shop_project):
    # Learn a shop model through MCP, inspect it with analysis tools, and verify job restoration in a new session.
    from conftest import SHOP_MAPPER, SHOP_SCENARIOS

    calls = [
        ("probe_volatility", {"inputs": ["login"], "repeats": 2}),
        ("set_mapper", {"path": str(SHOP_MAPPER)}),
        ("propose_scenarios", {"scenarios": SHOP_SCENARIOS}),
        ("start_learning", {"walks_per_state": 10, "walk_len": 8}),
        ("job_status", {"wait_s": 120}),
        ("get_hypothesis", {"format": "text"}),
        ("shortest_path", {"output": "confirmed"}),
        ("model_query", {"inputs": ["login", "logout", "orders"]}),
        ("list_jobs", {}),
        ("distinguishing_sequence", {"state_a": "s0", "state_b": "s1"}),
    ]
    probe, mset, scenarios, start, status, hyp, path, query, listed, dist = _call(shop_project, calls)
    assert "body.token" in probe.structured_content["steps"][0]["volatile"]
    assert mset.structured_content["conflicts"] == 0
    assert scenarios.structured_content["scenarios"] == 2
    assert start.structured_content["status"] == "running"
    assert start.structured_content["oracle"] == "combined"
    assert status.structured_content["status"] == "done"
    states = status.structured_content["hypothesis_states"]
    assert "reached by" in hyp.content[0].text
    assert path.structured_content["word"][-1] == "confirm"
    assert query.structured_content["steps"][-1]["output"] == "200 orders"
    (job,) = listed.structured_content["result"]
    assert job["states"] == states and job["adapter_id"]
    assert not dist.structured_content["equivalent"] and dist.structured_content["differences"]
    # a new session restores the job from the event log: its model can be compared without learning again
    (same, listed_again) = _call(shop_project, [("compare_models", {"job_a": job["job_id"], "job_b": job["job_id"]}),
                                                ("list_jobs", {})])
    assert same.structured_content["equivalent"]
    assert listed_again.structured_content["result"][0]["session"] == "earlier"
    tools = {e["data"]["name"] for e in shop_project.store.events() if e["kind"] == "tool"}
    assert {"set_mapper", "start_learning", "job_status"} <= tools


def test_playbook_prompt_uses_the_tool_text(project):
    # The learning prompt adds the requested target to the same guide the tool serves.
    target = "Compare two implementations"

    async def go():
        async with Client(build_server(project)) as client:
            guide = await client.call_tool("playbook", {})
            prompt = await client.get_prompt("otchri_learn", {"target": target})
            return guide, prompt

    guide, prompt = anyio.run(go)
    assert not guide.is_error, guide.content
    text = guide.content[0].text
    assert "probe_volatility" in text
    assert "compare_models" in text
    assert prompt.messages[0].content.text.rstrip("\n") == f"{text}\n\nTarget: {target}"


def test_a_running_job_owns_the_target(project, tmp_path):
    # Verify MCP refuses target-changing calls immediately during learning and accepts a stop request.
    load_conn(project, tmp_path)
    mapper, adapter = str(tmp_path / "mapper.py"), str(tmp_path / "conn.py")
    start, mapped, loaded, ran, stopped, status = _call(project, [
        ("start_learning", {"walks_per_state": 100_000}),
        ("set_mapper", {"path": mapper}),
        ("load_adapter", {"path": adapter}),
        ("run_word", {"inputs": ["hello"]}),
        ("stop_job", {}),
        ("job_status", {}),
    ])
    assert start.structured_content["status"] == "running"
    for res in (mapped, loaded, ran):
        assert res.is_error and "owns the target" in res.content[0].text
    assert stopped.structured_content["status"] == "stopped"
    assert status.structured_content["status"] == "stopped"


def test_state_labels_follow_the_finished_snapshot_and_survive_reopening(project, tmp_path, monkeypatch):
    # Reject labels during learning and verify restored views and exports show the labels for the final snapshot.
    load_conn(project, tmp_path)
    ready, refine = threading.Event(), threading.Event()
    original = mealy("s0", [("s0", "bye", "moved", "s1"), ("s0", "hello", "stay", "s0"),
                            ("s1", "bye", "stay", "s1"), ("s1", "hello", "stay", "s1")])
    refined = mealy("s0", [("s0", "bye", "stay", "s0"), ("s0", "hello", "moved", "s1"),
                           ("s1", "bye", "stay", "s1"), ("s1", "hello", "stay", "s1")])

    def learn(job):
        job._emit({"type": "started", "params": job.params})
        job._on_hypothesis(model_from_dict(original), 1)
        ready.set()
        if not refine.wait(10):
            raise RuntimeError("test never released the first hypothesis")
        job._on_hypothesis(model_from_dict(refined), 2)
        job.model = job.latest_model
        job._emit({"type": "final", "states": 2, "model": job.model})

    monkeypatch.setattr(Job, "_learn", learn)

    async def staged_session():
        async with Client(build_server(project)) as client:
            started = await client.call_tool("start_learning", {})
            job_id = started.structured_content["job_id"]
            try:
                assert await anyio.to_thread.run_sync(ready.wait, 5)
                early = await client.call_tool("label_states", {"labels": {"s1": "wrong state"}})
                assert early.is_error and "finish" in early.content[0].text
                assert project.store.events(kind="labels") == []
                # Inject the kind of unversioned record that older servers could write mid-job.
                project.store.log_event("labels", {"job": job_id, "labels": {"s1": "stale label"}})
            finally:
                refine.set()
            status = await client.call_tool("job_status", {"wait_s": 5})
            assert status.structured_content["status"] == "done"
            return job_id

    job_id = anyio.run(staged_session)
    project.store.log_event("labels", {"job": job_id, "labels": {"s0": "initial", "s1": "stale label"}})
    brief, labeled = _call(project, [
        ("get_hypothesis", {"job_id": job_id}),
        ("label_states", {"job_id": job_id, "labels": {"s1": "greeted"}}),
    ])
    assert "s0 [initial]" in brief.content[0].text and "stale label" not in brief.content[0].text
    assert labeled.structured_content == {"s0": "initial", "s1": "greeted"}
    (restored,) = _call(project, [("get_hypothesis", {"job_id": job_id})])
    assert "s1 [greeted]  (reached by: hello)" in restored.content[0].text
    from demo.export_models import finished_jobs

    assert finished_jobs(project.store.path)[job_id]["labels"] == labeled.structured_content


def test_model_and_bookkeeping_tools(project, tmp_path):
    # Exercise model and evidence tools and compare both saved models in a fresh session.
    load_conn(project, tmp_path)
    (tmp_path / "conn2.py").write_text((tmp_path / "conn.py").read_text().replace('"DATA"', '"DATA2"'))
    learn = [("start_learning", {"walks_per_state": 10}), ("job_status", {"wait_s": 60, "verbose": True})]
    results = _call(project, [
        ("set_budget", {"max_queries": 10_000}),
        ("validate_adapter", {}),
        *learn,
        ("get_hypothesis", {"format": "json"}),
        ("get_hypothesis", {"format": "dot"}),
        ("get_hypothesis", {"format": "svg"}),
        ("shortest_path", {"output": "teapot"}),
        ("check_property", {"kind": "never", "target": "^data / DATA"}),
        ("label_states", {"labels": {"s1": "greeted"}}),
        ("label_states", {"labels": {"s99": "nowhere"}}),
        ("get_hypothesis", {}),
        ("distinguishing_sequence", {"state_a": "s0", "state_b": "s99"}),
        ("load_adapter", {"path": str(tmp_path / "conn2.py")}),
        *learn,
        ("list_jobs", {}),
        ("list_adapters", {}),
        ("observations", {}),
        ("get_run", {"run_id": 1}),
        ("get_run", {"run_id": 10**6}),
    ])
    (budget, valid, _, first, as_json, as_dot, bad_format, no_path, prop, labels, bad_labels, text, bad_state,
     loaded, _, second, jobs, adapters, observed, run, no_run) = results
    assert budget.structured_content["limits"] == {"max_queries": 10_000}
    assert valid.structured_content["all_ok"]
    assert first.structured_content["status"] == "done"
    assert {"states", "transitions"} <= set(json.loads(as_json.content[0].text))
    assert as_dot.content[0].text.startswith("digraph")
    assert bad_format.is_error and "format must be" in bad_format.content[0].text
    assert no_path.structured_content["word"] is None
    assert prop.structured_content["witness"]["word"] == ["hello", "data"]
    assert labels.structured_content == {"s1": "greeted"}
    assert bad_labels.is_error and "unknown states ['s99']" in bad_labels.content[0].text
    assert "s1 [greeted]" in text.content[0].text
    assert bad_state.is_error and "no state 's99'" in bad_state.content[0].text
    assert second.structured_content["status"] == "done"
    job_a = first.structured_content["job_id"]
    job_b = second.structured_content["job_id"]
    assert {job["job_id"] for job in jobs.structured_content["result"]} == {job_a, job_b}
    assert sum(v["current"] for v in adapters.structured_content["result"]) == 1
    assert observed.structured_content["conflicts"] == 0
    assert run.structured_content["run_id"] == 1
    assert no_run.is_error and "no run" in no_run.content[0].text
    assert loaded.structured_content["adapter_id"] != first.structured_content["params"]["adapter_id"]

    queries_before = project.store.counts()["queries"]
    (comparison,) = _call(project, [("compare_models", {"job_a": job_a, "job_b": job_b})])
    assert not comparison.is_error, comparison.content
    diff = comparison.structured_content
    assert diff["equivalent"] is False
    assert diff["difference_kinds"] == 1
    witness = diff["differences"][0]
    assert witness["word"] == ["hello", "data"]
    assert (witness["output_a"], witness["output_b"]) == ("DATA", "DATA2")
    assert project.store.counts()["queries"] == queries_before
