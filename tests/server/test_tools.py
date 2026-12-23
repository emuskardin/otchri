"""The MCP surface, exercised in-process through the official client."""

import json
import threading
from textwrap import dedent

import anyio
import pytest
from conftest import call_tools, load_conn, load_counter, mealy, wait_job
from mcp import Client

from otchri.analysis.model import model_from_dict
from otchri.learning.jobs.job import LearningJob
from otchri.learning.jobs.registry import JobRegistry
from otchri.server.app import build_server
from otchri.server.tools.abstraction import validation
from otchri.server.tools.model import candidate_fields


def test_tools_end_to_end(shop_project):
    # Call the adapter contract, run a shop word, and verify its response statuses and charged query over MCP.
    contract, mapper, runs, budget = call_tools(shop_project, [
        ("guide", {"topic": "adapter"}),
        ("guide", {"topic": "mapper"}),
        ("run_word", {"inputs": ["login", "logout", "orders"]}),
        ("project_summary", {"section": "budget"}),
    ])
    assert "Adapter" in contract.content[0].text and "reset() must restore" in contract.content[0].text
    assert "abstract(raw) -> str" in mapper.content[0].text
    res = runs.structured_content
    assert [s["raw"]["status"] for s in res["steps"]] == [200, 200, 200]
    assert budget.structured_content["budget"]["used"]["queries"] == 1


def test_tool_errors_are_reported(project):
    # Call run_word without an adapter and verify MCP returns an error naming NoAdapter.
    (res,) = call_tools(project, [("run_word", {"inputs": ["login"]})])
    assert res.is_error
    assert "NoAdapter" in res.content[0].text


def test_set_input_adapter_exposes_bare_action(project, tmp_path):
    # A bare decorator registers and dispatches its method alongside actions declared with options.
    adapter = tmp_path / "adapter.py"
    adapter.write_text(dedent("""
        from otchri.adapter import Adapter, action

        class Fixture(Adapter):
            def reset(self):
                pass

            @action
            def read(self):
                "Read the current value."
                return {"value": 1}

            @action("write", params={"value": {"one": 1}})
            def update(self, value):
                return {"value": value}
    """))
    loaded, replayed = call_tools(project, [
        ("set_input_adapter", {"path": str(adapter)}),
        ("run_word", {"inputs": ["read"]}),
    ])
    assert loaded.structured_content["inputs"] == {"read": "Read the current value.", "write": ""}
    assert loaded.structured_content["params"] == {"write": {"value": ["one"]}}
    assert replayed.structured_content["steps"] == [{"input": "read", "raw": {"value": 1}}]


@pytest.mark.parametrize(("groups", "message"), [
    ([["right"], ["wrong"]], "Input should be a valid dictionary"),
    ({"valid": ["right", "right_spaced"]}, "group 'valid': each combination must be an object"),
    ({"valid": {"code": 1}}, "group 'valid': 'code' must be a list of class names"),
    ({"valid": 1}, "group 'valid': give a parameter-to-classes object or a list of combinations"),
])
def test_input_partitioning_explains_malformed_group_shapes(vault, groups, message):
    # Malformed group shapes produce actionable MCP errors and leave the partition and query count intact.
    before = vault.store.counts()["queries"]
    rejected, current = call_tools(vault, [
        ("input_partitioning", {"split": "open", "groups": groups}),
        ("input_partitioning", {}),
    ])
    assert rejected.is_error and message in rejected.content[0].text
    assert current.structured_content["groups"] == {}
    assert vault.store.counts()["queries"] == before


def test_probe_suggestion_can_be_passed_to_input_partitioning(vault):
    # Apply the group proposal from probe unchanged and verify it resolves the stored class conflict without queries.
    (probe,) = call_tools(vault, [("probe", {"kind": "params", "input": "open"})])
    groups = probe.structured_content["suggested_groups"]
    before = vault.store.counts()["queries"]

    (split,) = call_tools(vault, [("input_partitioning", {"split": "open", "groups": groups})])
    assert set(split.structured_content["inputs"]) == {f"open[{name}]" for name in groups} | {"close", "take"}
    assert split.structured_content["view"]["conflicts"] == 0
    assert vault.store.counts()["queries"] == before


def test_an_argument_the_tool_does_not_have_is_refused(project):
    # A misspelled argument is an error naming the tool's arguments, not a silent default.
    summary, check = call_tools(project, [("project_summary", {"sectionx": "jobs"}),
                                          ("check_model", {"kind": "never", "target": "/ 500", "job": "job_1"})])
    assert summary.is_error and "project_summary has no argument ['sectionx']" in summary.content[0].text
    assert check.is_error and "no argument ['job']" in check.content[0].text and "'job_id'" in check.content[0].text

    async def schemas():
        async with Client(build_server(project)) as client:
            return [tool.input_schema for tool in (await client.list_tools()).tools]

    assert all(schema["additionalProperties"] is False for schema in anyio.run(schemas))


def test_restored_growth_diagnosis_rejects_a_changed_mapper(project, tmp_path):
    # A restored hypothesis can be inspected with any mapper, but live probes require the original one.
    load_counter(project, tmp_path)
    job = JobRegistry(project).start(max_states=8, stop_on_counter=False)
    status = wait_job(job)
    assert status["status"] == "needs_refinement", status
    assert status["refinement_report"]["kind"] == "state_budget"
    (confirmed,) = call_tools(project, [("diagnose_growth", {"job_id": job.id})])
    assert not confirmed.is_error, confirmed.content
    assert confirmed.structured_content["cause"] == "nesting"

    mapper_path = tmp_path / "other_mapper.py"
    mapper_path.write_text("def abstract(raw):\n    return 'same'\n")
    project.set_output_mapper(mapper_path)
    queries_before = project.store.counts()["queries"]
    rejected, preview = call_tools(project, [
        ("diagnose_growth", {"job_id": job.id}),
        ("diagnose_growth", {"job_id": job.id, "confirm": False}),
    ])

    assert rejected.is_error
    # the error names what differs and how to restore it
    assert f"mapper: {job.id} used" in rejected.content[0].text
    assert "set_output_mapper(path=" in rejected.content[0].text
    assert not preview.is_error, preview.content
    assert preview.structured_content["pumps"][0]["segment"] == ["inc"]
    assert project.store.counts()["queries"] == queries_before


@pytest.mark.parametrize("tool, args", [("runs", {}), ("input_partitioning", {}),
                                        ("project_summary", {"section": "budget"}), ("project_summary", {})])
def test_listing_tools_work_without_adapter(project, tool, args):
    # Verify run listing, budget status and the summary succeed before any adapter is loaded.
    (res,) = call_tools(project, [(tool, args)])
    assert not res.is_error, res.content


def test_validation_shows_each_observation_once():
    # Inputs that answered alike from reset share one raw; a failure is listed apart; raw_limit 0 drops the raws.
    report = {"all_ok": False, "inputs": {
        "begin": {"ok": True, "raw": {"ok": True, "rows": ""}, "run_id": 1},
        "commit": {"ok": True, "raw": {"rows": "", "ok": True}, "run_id": 2},
        "insert": {"ok": True, "raw": {"ok": True, "rows": "a"}, "run_id": 3},
        "boom": {"ok": False, "error": "ValueError: no", "run_id": 4}}}
    assert validation(report, None) == {"all_ok": False, "observed": [
        {"raw": {"ok": True, "rows": ""}, "runs": {"begin": 1, "commit": 2}},
        {"raw": {"ok": True, "rows": "a"}, "runs": {"insert": 3}}],
        "failed": {"boom": {"error": "ValueError: no", "run_id": 4}}}
    assert validation(report, 0)["observed"] == [{"runs": {"begin": 1, "commit": 2}}, {"runs": {"insert": 3}}]


def test_raw_preview_sizes_are_set_by_the_caller(project, tmp_path):
    # Check preview sizes and full retrieval, and verify an invalid limit is rejected before charging a run.
    load_conn(project, tmp_path)
    loaded, run, invalid = call_tools(project, [
        ("set_input_adapter", {"path": str(tmp_path / "conn.py"), "raw_limit": 3}),  # unchanged: validates again
        ("run_word", {"inputs": ["hello"], "raw": True, "raw_limit": 0}),
        ("run_word", {"inputs": ["hello"], "raw": True, "raw_limit": -1}),
    ])
    (hello,) = [g for g in loaded.structured_content["validation"]["observed"] if "hello" in g["runs"]]
    assert len(hello["raw"]["head"]) == 3
    assert run.structured_content["steps"][0]["raw"]["head"] == ""
    assert invalid.is_error and "raw_limit" in invalid.content[0].text
    run_id = run.structured_content["run_id"]
    assert project.store.counts()["queries"] == 4
    preview, full = call_tools(project, [
        ("runs", {"run_id": run_id, "raw_limit": 2}),
        ("runs", {"run_id": run_id, "raw_limit": None}),
    ])
    assert len(preview.structured_content["steps"][0]["raw"]["head"]) == 2
    assert full.structured_content["steps"][0]["raw"] == {"msg": "HELLO"}


@pytest.mark.parametrize("walks", [0, 2])
def test_combined_job_uses_the_callers_walk_budget(project, tmp_path, walks):
    # Set the scenario-walk budget over MCP and verify the combined oracle runs the configured number of tests.
    load_conn(project, tmp_path)
    _, started, status = call_tools(project, [
        ("propose_scenarios", {"scenarios": [{"inputs": ["hello"]}]}),
        ("start_learning", {"alphabet": ["hello"], "oracle": {"walks_per_state": 0, "walks_per_scenario": walks}}),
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
        ("probe", {"kind": "volatility", "inputs": ["login"], "repeats": 2}),
        ("set_output_mapper", {"path": str(SHOP_MAPPER)}),
        ("propose_scenarios", {"scenarios": SHOP_SCENARIOS}),
        ("start_learning", {"oracle": {"walks_per_state": 10, "walk_len": 8}}),
        ("job_status", {"wait_s": 120}),
        ("get_hypothesis", {"format": "text"}),
        ("query_model", {"kind": "path", "output": "confirmed"}),
        ("query_model", {"kind": "predict", "inputs": ["login", "logout", "orders"]}),
        ("project_summary", {"section": "jobs"}),
        ("query_model", {"kind": "distinguish", "state_a": "s0", "state_b": "s1"}),
    ]
    probe, mset, scenarios, start, status, hyp, path, query, listed, dist = call_tools(shop_project, calls)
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
    (job,) = listed.structured_content["jobs"]
    assert job["states"] == states and job["adapter_id"]
    assert not dist.structured_content["equivalent"] and dist.structured_content["differences"]
    # a new session restores the job from the event log: its model can be compared without learning again
    (same, listed_again) = call_tools(shop_project, [
        ("check_model", {"kind": "equivalent", "job_id": job["job_id"], "other_job": job["job_id"]}),
        ("project_summary", {"section": "jobs"})])
    assert same.structured_content["equivalent"]
    assert listed_again.structured_content["jobs"][0]["session"] == "earlier"
    tools = {e["data"]["name"] for e in shop_project.store.events() if e["kind"] == "tool"}
    assert {"set_output_mapper", "start_learning", "job_status"} <= tools


def test_playbook_prompt_uses_the_tool_text(project):
    # The learning prompt adds the requested target to the same guide the tool serves.
    target = "Compare two implementations"

    async def go():
        async with Client(build_server(project)) as client:
            guide = await client.call_tool("guide", {})
            prompt = await client.get_prompt("otchri_learn", {"target": target})
            return guide, prompt

    guide, prompt = anyio.run(go)
    assert not guide.is_error, guide.content
    text = guide.content[0].text
    assert prompt.messages[0].content.text.rstrip("\n") == f"{text}\n\nTarget: {target}"


REMOVED_TOOLS = {"adapter_contract", "mapper_contract", "validate_adapter", "split_input", "merge_input",
                 "probe_volatility", "probe_params", "list_runs", "get_run", "list_adapters", "list_jobs",
                 "budget_status", "label_states", "model_query", "shortest_path", "distinguishing_sequence",
                 "check_property", "find_suspicious", "compare_histories", "compare_models", "load_adapter",
                 "set_mapper"}


def test_the_guide_and_descriptions_name_only_current_tools(project):
    # The workflow names every tool, and no text the agent reads names a tool that no longer exists.
    import re

    from otchri.server.tools.guide import topic_text

    async def go():
        async with Client(build_server(project)) as client:
            return (await client.list_tools()).tools

    tools = anyio.run(go)
    names = {tool.name for tool in tools}
    assert len(names) == 20
    workflow = topic_text("workflow")
    assert {name for name in names if f"`{name}" not in workflow} == set()
    texts = [topic_text(topic) for topic in ("workflow", "adapter", "mapper")] + [t.description for t in tools]
    pattern = re.compile(r"\b(" + "|".join(sorted(REMOVED_TOOLS)) + r")\b")
    stale = {m for text in texts for m in pattern.findall(text)}
    assert stale == set()


def test_a_running_job_owns_the_target(project, tmp_path):
    # Verify MCP refuses target-changing calls immediately during learning and accepts a stop request.
    load_conn(project, tmp_path)
    mapper, adapter = str(tmp_path / "mapper.py"), str(tmp_path / "conn.py")
    start, mapped, loaded, split, ran, stopped, status = call_tools(project, [
        ("start_learning", {"oracle": {"walks_per_state": 100_000}}),
        ("set_output_mapper", {"path": mapper}),
        ("set_input_adapter", {"path": adapter}),
        ("input_partitioning", {"split": "hello"}),
        ("run_word", {"inputs": ["hello"]}),
        ("stop_job", {}),
        ("job_status", {}),
    ])
    assert start.structured_content["status"] == "running"
    for res in (mapped, loaded, split, ran):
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
        return "done"

    monkeypatch.setattr(LearningJob, "_learn", learn)

    async def staged_session():
        async with Client(build_server(project)) as client:
            started = await client.call_tool("start_learning", {})
            job_id = started.structured_content["job_id"]
            try:
                assert await anyio.to_thread.run_sync(ready.wait, 5)
                early = await client.call_tool("get_hypothesis", {"labels": {"s1": "wrong state"}})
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
    brief, labeled = call_tools(project, [
        ("get_hypothesis", {"job_id": job_id}),
        ("get_hypothesis", {"job_id": job_id, "labels": {"s1": "greeted"}, "format": "json"}),
    ])
    assert "s0 [initial]" in brief.content[0].text and "stale label" not in brief.content[0].text
    assert json.loads(labeled.content[0].text)["labels"] == {"s0": "initial", "s1": "greeted"}
    (restored,) = call_tools(project, [("get_hypothesis", {"job_id": job_id})])
    assert "s1 [greeted]  (reached by: hello)" in restored.content[0].text
    from demo.export_models import finished_jobs

    assert finished_jobs(project.store.path)[job_id]["labels"] == {"s0": "initial", "s1": "greeted"}


def test_model_and_bookkeeping_tools(project, tmp_path):
    # Exercise model and evidence tools and compare both saved models in a fresh session.
    load_conn(project, tmp_path)
    (tmp_path / "conn2.py").write_text((tmp_path / "conn.py").read_text().replace('"DATA"', '"DATA2"'))
    learn = [("start_learning", {"oracle": {"walks_per_state": 10}}), ("job_status", {"wait_s": 60, "verbose": True})]
    results = call_tools(project, [
        ("set_budget", {"max_queries": 10_000}),
        ("set_input_adapter", {"path": str(tmp_path / "conn.py")}),
        *learn,
        ("get_hypothesis", {"format": "json"}),
        ("get_hypothesis", {"format": "dot"}),
        ("get_hypothesis", {"format": "svg"}),
        ("query_model", {"kind": "path", "output": "teapot"}),
        ("query_model", {"kind": "path"}),
        ("check_model", {"kind": "never", "target": "^data / DATA"}),
        ("get_hypothesis", {"labels": {"s1": "greeted"}}),
        ("get_hypothesis", {"labels": {"s99": "nowhere"}}),
        ("query_model", {"kind": "distinguish", "state_a": "s0", "state_b": "s99"}),
        ("set_input_adapter", {"path": str(tmp_path / "conn2.py")}),
        *learn,
        ("project_summary", {"section": "jobs"}),
        ("project_summary", {"section": "adapters"}),
        ("observations", {}),
        ("runs", {"run_id": 1}),
        ("runs", {"run_id": 10**6}),
    ])
    (budget, valid, _, first, as_json, as_dot, bad_format, no_path, no_output, prop, text, bad_labels, bad_state,
     loaded, _, second, jobs, adapters, observed, run, no_run) = results
    assert budget.structured_content["limits"] == {"max_queries": 10_000}
    assert valid.structured_content["validation"]["all_ok"]
    assert first.structured_content["status"] == "done"
    assert {"states", "transitions"} <= set(json.loads(as_json.content[0].text))
    assert as_dot.content[0].text.startswith("digraph")
    assert bad_format.is_error and "format must be" in bad_format.content[0].text
    assert no_path.structured_content["word"] is None
    assert no_output.is_error and "kind=path needs output" in no_output.content[0].text
    assert prop.structured_content["witness"]["word"] == ["hello", "data"]
    assert bad_labels.is_error and "unknown states ['s99']" in bad_labels.content[0].text
    assert "s1 [greeted]" in text.content[0].text
    assert bad_state.is_error and "no state 's99'" in bad_state.content[0].text
    assert second.structured_content["status"] == "done"
    job_a = first.structured_content["job_id"]
    job_b = second.structured_content["job_id"]
    assert {job["job_id"] for job in jobs.structured_content["jobs"]} == {job_a, job_b}
    assert sum(v["current"] for v in adapters.structured_content["adapters"]) == 1
    assert observed.structured_content["conflicts"] == 0
    assert run.structured_content["run_id"] == 1
    assert no_run.is_error and "no run" in no_run.content[0].text
    assert loaded.structured_content["adapter_id"] != first.structured_content["params"]["adapter_id"]

    queries_before = project.store.counts()["queries"]
    compare = ("check_model", {"kind": "equivalent", "job_id": job_a, "other_job": job_b})
    (comparison,) = call_tools(project, [compare])
    assert not comparison.is_error, comparison.content
    diff = comparison.structured_content
    assert diff["equivalent"] is False
    assert (diff["contexts_total"], diff["differences_total"]) == (1, 1)
    (context,) = diff["contexts"]
    (witness,) = context["differ"]
    assert context["word"] + [witness["input"]] == ["hello", "data"]
    assert "decision" not in witness
    assert (witness["output_a"], witness["output_b"]) == ("DATA", "DATA2")
    assert project.store.counts()["queries"] == queries_before
    # each witness is a candidate; the difference between adapter versions replays on both
    never = prop.structured_content["witness"]["candidate"]
    unconfirmed, replayed, recorded, listed = call_tools(project, [
        ("record_finding", {"candidate_id": never}),
        ("run_word", {"candidate": witness["candidate"]}),
        ("record_finding", {"candidate_id": witness["candidate"], "detail": "Original explanation."}),
        ("project_summary", {"section": "candidates"}),
    ])
    assert unconfirmed.is_error and f"no run has shown candidate {never} (status open)" in unconfirmed.content[0].text
    runs = replayed.structured_content["runs"]
    assert replayed.structured_content["status"] == "reproduced"
    assert [(r["adapter_id"], r["observed"]) for r in runs] == [
        (diff["a"]["adapter_id"], ["HELLO", "DATA"]), (diff["b"]["adapter_id"], ["HELLO", "DATA2"])]
    assert [project.store.run(r["run_id"])["adapter_id"] for r in runs] == [r["adapter_id"] for r in runs]
    finding = recorded.structured_content
    assert finding["inputs"] == ["hello", "data"] and finding["jobs"] == [job_a, job_b]
    assert finding["runs"] == [r["run_id"] for r in runs]
    status = {c["id"]: c["status"] for c in listed.structured_content["candidates"]}
    assert status == {never: "open", witness["candidate"]: "recorded"}
    # the same behaviour flagged again, by another check and job, is the same candidate
    seen = project.candidates.get(never)
    again = project.candidates.add("property", "again", seen["expect"], job_ids=[job_b], status="reproduced",
                                   run_ids=[1])
    assert again["id"] == never and again["job_ids"] == [job_a, job_b] and again["status"] == "reproduced"
    # the same word with other outputs, as at another abstraction level, is a new candidate that names the earlier
    # one, and can join the earlier one's finding
    finer = [dict(e, outputs=[f"{o} fine" for o in e["outputs"]]) for e in seen["expect"]]
    other = project.candidates.add("property", "finer", finer, job_ids=["job_c"], status="reproduced", run_ids=[2])
    assert other["id"] != never and other["same_word_as"] == [never]
    assert candidate_fields(project.candidates, other)["same_word_as"] == {never: "reproduced"}
    assert seen["title"].startswith("never '^data / DATA' broken by")  # the pattern as written, not its repr
    attach = {"candidate_id": other["id"], "id": finding["id"]}
    raw, joined, joined_again, repeated, status_a, dismissed, checked, summary = call_tools(project, [
        ("run_word", {"candidate": never, "raw": True, "raw_limit": 3}),
        ("record_finding", attach | {"detail": "Evidence from the finer model."}),
        ("record_finding", attach),
        compare,
        ("job_status", {"job_id": job_a}),
        ("record_finding", {"kind": "retracted", "candidate_id": [never, witness["candidate"], other["id"]],
                            "detail": "allowed"}),
        ("check_model", {"kind": "never", "job_id": job_a, "target": "^data / DATA"}),
        ("project_summary", {}),
    ])
    replay_raw = raw.structured_content["runs"][0]["raw"]
    assert len(replay_raw) == len(seen["expect"][0]["word"]) and all(r["__truncated__"] for r in replay_raw)
    assert joined.structured_content["title"] == finding["title"]
    assert joined.structured_content["jobs"] == [job_a, job_b, "job_c"]
    assert joined.structured_content["runs"] == [*finding["runs"], 2]
    assert joined.structured_content["detail"] == "Original explanation.\n\nEvidence from the finer model."
    assert joined_again.structured_content == joined.structured_content
    decision = f"recorded as {finding['id']}"
    assert repeated.structured_content["contexts"][0]["differ"][0] == witness | {"decision": decision}
    assert status_a.structured_content["seen_before"] == {witness["candidate"]: decision}
    # dismissing retracts what was recorded from a candidate, and adds no entry of its own
    assert dismissed.structured_content == {"dismissed": [never, witness["candidate"], other["id"]],
                                            "retracted_findings": [finding["id"]]}
    assert checked.structured_content["witness"] == prop.structured_content["witness"] | {"decision": "dismissed"}
    assert summary.structured_content["findings"] == [] and summary.structured_content["retracted_findings"] == 1
    assert project.candidates.counts() == {"dismissed": 3}


def test_start_learning_names_conflicts_already_in_the_stored_traces(vault):
    # Two stored runs of `open` with classes that answer differently conflict under the unsplit input: start_learning
    # says so at once, and the job stops before its first query.
    vault.run_word(["open(code=right)"])
    vault.run_word(["open(code=wrong)"])
    started, status = call_tools(vault, [("start_learning", {"alphabet": ["open", "take"]}),
                                         ("job_status", {"wait_s": 30})])
    assert started.structured_content["stored_conflicts"]["count"] == 1
    assert "observations()" in started.structured_content["stored_conflicts"]["next"]
    status = status.structured_content
    assert status["status"] == "needs_refinement" and "before_first_query" in status["refinement_report"]


def test_start_learning_says_nothing_of_conflicts_when_there_are_none(vault):
    # Without stored conflicts the start result has no stored_conflicts field.
    started, status = call_tools(vault, [("start_learning", {"alphabet": ["open", "take"],
                                                             "oracle": {"walks_per_state": 0}}),
                                         ("job_status", {"wait_s": 30})])
    assert "stored_conflicts" not in started.structured_content
    assert status.structured_content["status"] == "done"


def test_start_learning_takes_the_check_thresholds_and_keeps_them_in_the_job(project, tmp_path):
    # The counter check and terminal audit thresholds pass through `checks` into the job's saved parameters; a
    # value out of range is refused with the option's name.
    load_conn(project, tmp_path)
    checks = {"counter_rounds": 2, "counter_queries": 50, "terminal_audit_every": 1}
    limits = {"likely_final_factor": 3, "likely_final_min_tests": 5}
    started, status, bad = call_tools(project, [
        ("start_learning", {"checks": checks, "limits": limits, "oracle": {"walks_per_state": 0}}),
        ("job_status", {"wait_s": 30, "verbose": True}),
        ("start_learning", {"checks": {"counter_rounds": 1}})])
    assert status.structured_content["status"] == "done"
    assert checks.items() | limits.items() <= status.structured_content["params"].items()
    assert bad.is_error and "counter_rounds must be at least 2" in bad.content[0].text


def test_an_unknown_argument_names_the_argument_it_resembles(project):
    # runs(raw=true) is refused, and the error points to raw_limit, the argument that controls raw output.
    (refused,) = call_tools(project, [("runs", {"run_id": 1, "raw": True})])
    assert refused.is_error
    assert "runs has no argument ['raw']" in refused.content[0].text
    assert "for 'raw', did you mean 'raw_limit'?" in refused.content[0].text
