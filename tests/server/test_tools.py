"""The MCP surface, exercised in-process through the official client."""

import json
import threading
from textwrap import dedent

import anyio
import pytest
from conftest import call_tools, load_conn, load_counter, mealy, wait_experiment
from mcp import Client

from otchri.analysis.model import model_from_dict
from otchri.learning.experiments.experiment import Experiment
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.server.app import build_server
from otchri.server.tools.abstraction import validation


def test_tools_end_to_end(shop_project):
    # Call the input mapper contract, run a shop word, and verify its response statuses and charged query over MCP.
    contract, output_mapper, queries, budget = call_tools(shop_project, [
        ("guide", {"topic": "input_mapper"}),
        ("guide", {"topic": "output_mapper"}),
        ("query_sul", {"inputs": ["login", "logout", "orders"]}),
        ("project_summary", {"section": "budget"}),
    ])
    assert "Input mapper" in contract.content[0].text and "reset() must restore" in contract.content[0].text
    assert "abstract(raw) -> str" in output_mapper.content[0].text
    res = queries.structured_content
    assert [s["raw"]["status"] for s in res["steps"]] == [200, 200, 200]
    assert budget.structured_content["budget"]["used"]["queries"] == 1


def test_tool_errors_are_reported(project):
    # Call query_sul without an input mapper and verify MCP returns an error naming NoInputMapper.
    (res,) = call_tools(project, [("query_sul", {"inputs": ["login"]})])
    assert res.is_error
    assert "NoInputMapper" in res.content[0].text


def test_set_input_mapper_exposes_bare_action(project, tmp_path):
    # A bare decorator registers and dispatches its method alongside actions declared with options.
    input_mapper = tmp_path / "input_mapper.py"
    input_mapper.write_text(dedent("""
        from otchri.input_mapper import InputMapper, action

        class Fixture(InputMapper):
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
        ("set_input_mapper", {"path": str(input_mapper)}),
        ("query_sul", {"inputs": ["read"]}),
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
    summary, check = call_tools(project, [("project_summary", {"sectionx": "experiments"}),
                                          ("check_model",
                                           {"kind": "never", "target": "/ 500", "experiment": "experiment_1"})])
    assert summary.is_error and "project_summary has no argument ['sectionx']" in summary.content[0].text
    assert check.is_error and "no argument ['experiment']" in check.content[0].text
    assert "'experiment_id'" in check.content[0].text

    async def schemas():
        async with Client(build_server(project)) as client:
            return [tool.input_schema for tool in (await client.list_tools()).tools]

    assert all(schema["additionalProperties"] is False for schema in anyio.run(schemas))


def test_restored_growth_diagnosis_rejects_a_changed_output_mapper(project, tmp_path):
    # A restored hypothesis can be inspected with any output mapper, but live probes require the original one.
    load_counter(project, tmp_path)
    experiment = ExperimentRegistry(project).start(max_states=8, stop_on_counter=False)
    status = wait_experiment(experiment)
    assert status["status"] == "needs_refinement", status
    assert status["refinement_report"]["kind"] == "state_budget"
    (confirmed,) = call_tools(project, [("diagnose_growth", {"experiment_id": experiment.id})])
    assert not confirmed.is_error, confirmed.content
    assert confirmed.structured_content["cause"] == "nesting"

    output_mapper_path = tmp_path / "other_output_mapper.py"
    output_mapper_path.write_text("def abstract(raw):\n    return 'same'\n")
    project.set_output_mapper(output_mapper_path)
    queries_before = project.store.counts()["queries"]
    rejected, preview = call_tools(project, [
        ("diagnose_growth", {"experiment_id": experiment.id}),
        ("diagnose_growth", {"experiment_id": experiment.id, "confirm": False}),
    ])

    assert rejected.is_error
    # the error names what differs and how to restore it
    assert f"output mapper: {experiment.id} used" in rejected.content[0].text
    assert "set_output_mapper(path=" in rejected.content[0].text
    assert not preview.is_error, preview.content
    assert preview.structured_content["pumps"][0]["segment"] == ["inc"]
    assert project.store.counts()["queries"] == queries_before


@pytest.mark.parametrize("tool, args", [("queries", {}), ("input_partitioning", {}),
                                        ("project_summary", {"section": "budget"}), ("project_summary", {})])
def test_listing_tools_work_without_input_mapper(project, tool, args):
    # Verify run listing, budget status and the summary succeed before any input mapper is loaded.
    (res,) = call_tools(project, [(tool, args)])
    assert not res.is_error, res.content


def test_validation_shows_each_observation_once():
    # Inputs that answered alike from reset share one raw; a failure is listed apart; raw_limit 0 drops the raws.
    report = {"all_ok": False, "inputs": {
        "begin": {"ok": True, "raw": {"ok": True, "rows": ""}, "query_id": 1},
        "commit": {"ok": True, "raw": {"rows": "", "ok": True}, "query_id": 2},
        "insert": {"ok": True, "raw": {"ok": True, "rows": "a"}, "query_id": 3},
        "boom": {"ok": False, "error": "ValueError: no", "query_id": 4}}}
    assert validation(report, None) == {"all_ok": False, "observed": [
        {"raw": {"ok": True, "rows": ""}, "queries": {"begin": 1, "commit": 2}},
        {"raw": {"ok": True, "rows": "a"}, "queries": {"insert": 3}}],
        "failed": {"boom": {"error": "ValueError: no", "query_id": 4}}}
    assert validation(report, 0)["observed"] == [{"queries": {"begin": 1, "commit": 2}}, {"queries": {"insert": 3}}]


def test_raw_preview_sizes_are_set_by_the_caller(project, tmp_path):
    # Check preview sizes and full retrieval, and verify an invalid limit is rejected before charging a query.
    load_conn(project, tmp_path)
    loaded, query, invalid = call_tools(project, [
        ("set_input_mapper", {"path": str(tmp_path / "conn.py"), "raw_limit": 3}),  # unchanged: validates again
        ("query_sul", {"inputs": ["hello"], "raw": True, "raw_limit": 0}),
        ("query_sul", {"inputs": ["hello"], "raw": True, "raw_limit": -1}),
    ])
    (hello,) = [g for g in loaded.structured_content["validation"]["observed"] if "hello" in g["queries"]]
    assert len(hello["raw"]["head"]) == 3
    assert query.structured_content["steps"][0]["raw"]["head"] == ""
    assert invalid.is_error and "raw_limit" in invalid.content[0].text
    query_id = query.structured_content["query_id"]
    assert project.store.counts()["queries"] == 4
    preview, full = call_tools(project, [
        ("queries", {"query_id": query_id, "raw_limit": 2}),
        ("queries", {"query_id": query_id, "raw_limit": None}),
    ])
    assert len(preview.structured_content["steps"][0]["raw"]["head"]) == 2
    assert full.structured_content["steps"][0]["raw"] == {"msg": "HELLO"}


def test_combined_experiment_runs_the_scenarios_after_learning(project, tmp_path):
    # Leave random-W no walks and verify the one comparison comes from the scenario, on the model AALpy returned.
    load_conn(project, tmp_path)
    _, started, status = call_tools(project, [
        ("propose_scenarios", {"scenarios": [{"inputs": ["hello"]}]}),
        ("start_learning", {"alphabet": ["hello"], "oracle": {"walks_per_state": 0}}),
        ("experiment_status", {"wait_s": 30, "verbose": True}),
    ])
    assert started.structured_content["oracle"] == "combined"
    assert status.structured_content["status"] == "done"
    assert status.structured_content["model_status"]["oracle_comparisons"] == {"completed": 1, "passed": 1,
                                                                               "planned": 1}


def test_learning_tools_over_mcp(shop_project):
    # Learn a shop model through MCP, inspect it with analysis tools, and verify experiment restoration in a new
    # session.
    from conftest import SHOP_OUTPUT_MAPPER, SHOP_SCENARIOS

    calls = [
        ("probe", {"kind": "volatility", "inputs": ["login"], "repeats": 2}),
        ("set_output_mapper", {"path": str(SHOP_OUTPUT_MAPPER)}),
        ("propose_scenarios", {"scenarios": SHOP_SCENARIOS}),
        ("start_learning", {"oracle": {"walks_per_state": 10, "walk_len": 8}}),
        ("experiment_status", {"wait_s": 120}),
        ("get_hypothesis", {"format": "text"}),
        ("query_model", {"kind": "path", "output": "confirmed"}),
        ("query_model", {"kind": "predict", "inputs": ["login", "logout", "orders"]}),
        ("project_summary", {"section": "experiments"}),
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
    (experiment,) = listed.structured_content["experiments"]
    assert experiment["states"] == states and experiment["input_mapper_id"]
    assert not dist.structured_content["equivalent"] and dist.structured_content["differences"]
    # a new session restores the experiment from the event log: its model can be compared without learning again
    (path_again, twice, listed_again) = call_tools(shop_project, [
        ("query_model", {"kind": "path", "experiment_id": experiment["experiment_id"], "output": "confirmed"}),
        ("compare_models", {"experiment_ids": [experiment["experiment_id"]] * 2}),
        ("project_summary", {"section": "experiments"})])
    assert path_again.structured_content == path.structured_content
    assert twice.is_error and "at least two implementations" in twice.content[0].text
    assert listed_again.structured_content["experiments"][0]["session"] == "earlier"
    tools = {e["data"]["name"] for e in shop_project.store.events() if e["kind"] == "tool"}
    assert {"set_output_mapper", "start_learning", "experiment_status"} <= tools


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


REMOVED_TOOLS = {
    "adapter_contract",
    "mapper_contract",
    "validate_adapter",
    "split_input",
    "merge_input",
    "probe_volatility",
    "probe_params",
    "list_queries",
    "get_query",
    "list_adapters",
    "list_experiments",
    "budget_status",
    "label_states",
    "model_query",
    "shortest_path",
    "distinguishing_sequence",
    "check_property",
    "find_suspicious",
    "compare_histories",
    "record_finding",
    "load_adapter",
    "set_input_adapter",
    "set_mapper",
}


def test_the_guide_and_descriptions_name_only_current_tools(project):
    # The workflow names every tool, and no text the agent reads names a tool that no longer exists.
    import re

    from otchri.server.tools.guide import topic_text

    async def go():
        async with Client(build_server(project)) as client:
            return (await client.list_tools()).tools

    tools = anyio.run(go)
    names = {tool.name for tool in tools}
    assert len(names) == 21
    workflow = topic_text("workflow")
    assert {name for name in names if f"`{name}" not in workflow} == set()
    texts = [topic_text(topic) for topic in ("workflow", "input_mapper", "output_mapper")] + [
        t.description for t in tools
    ]
    pattern = re.compile(r"\b(" + "|".join(sorted(REMOVED_TOOLS)) + r")\b")
    stale = {m for text in texts for m in pattern.findall(text)}
    assert stale == set()


def test_a_running_experiment_owns_the_target(project, tmp_path):
    # Verify MCP refuses target-changing calls immediately during learning and accepts a stop request.
    load_conn(project, tmp_path)
    output_mapper, input_mapper = str(tmp_path / "output_mapper.py"), str(tmp_path / "conn.py")
    start, mapped, loaded, split, ran, stopped, status = call_tools(project, [
        ("start_learning", {"oracle": {"walks_per_state": 100_000}}),
        ("set_output_mapper", {"path": output_mapper}),
        ("set_input_mapper", {"path": input_mapper}),
        ("input_partitioning", {"split": "hello"}),
        ("query_sul", {"inputs": ["hello"]}),
        ("stop_experiment", {}),
        ("experiment_status", {}),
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

    def learn(experiment):
        experiment._emit({"type": "started", "params": experiment.params})
        experiment._on_hypothesis(model_from_dict(original), 1)
        ready.set()
        if not refine.wait(10):
            raise RuntimeError("test never released the first hypothesis")
        experiment._on_hypothesis(model_from_dict(refined), 2)
        experiment.model = experiment.latest_model
        experiment._emit({"type": "final", "states": 2, "model": experiment.model})
        return "done"

    monkeypatch.setattr(Experiment, "_learn", learn)

    async def staged_session():
        async with Client(build_server(project)) as client:
            started = await client.call_tool("start_learning", {})
            experiment_id = started.structured_content["experiment_id"]
            try:
                assert await anyio.to_thread.run_sync(ready.wait, 5)
                early = await client.call_tool("get_hypothesis", {"labels": {"s1": "wrong state"}})
                assert early.is_error and "finish" in early.content[0].text
                assert project.store.events(kind="labels") == []
                # Inject the kind of unversioned record that older servers could write mid-experiment.
                project.store.log_event("labels", {"experiment": experiment_id, "labels": {"s1": "stale label"}})
            finally:
                refine.set()
            status = await client.call_tool("experiment_status", {"wait_s": 5})
            assert status.structured_content["status"] == "done"
            return experiment_id

    experiment_id = anyio.run(staged_session)
    project.store.log_event("labels", {"experiment": experiment_id, "labels": {"s0": "initial", "s1": "stale label"}})
    brief, labeled = call_tools(project, [
        ("get_hypothesis", {"experiment_id": experiment_id}),
        ("get_hypothesis", {"experiment_id": experiment_id, "labels": {"s1": "greeted"}, "format": "json"}),
    ])
    assert "s0 [initial]" in brief.content[0].text and "stale label" not in brief.content[0].text
    assert json.loads(labeled.content[0].text)["labels"] == {"s0": "initial", "s1": "greeted"}
    (restored,) = call_tools(project, [("get_hypothesis", {"experiment_id": experiment_id})])
    assert "s1 [greeted]  (reached by: hello)" in restored.content[0].text


def test_model_and_bookkeeping_tools(project, tmp_path):
    # Exercise model and evidence tools and compare both saved models in a fresh session.
    load_conn(project, tmp_path)
    (tmp_path / "conn2.py").write_text((tmp_path / "conn.py").read_text().replace('"DATA"', '"DATA2"'))
    learn = [("start_learning", {"oracle": {"walks_per_state": 10}}),
             ("experiment_status", {"wait_s": 60, "verbose": True})]
    results = call_tools(project, [
        ("set_budget", {"max_queries": 10_000}),
        ("set_input_mapper", {"path": str(tmp_path / "conn.py")}),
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
        ("set_input_mapper", {"path": str(tmp_path / "conn2.py")}),
        *learn,
        ("project_summary", {"section": "experiments"}),
        ("project_summary", {"section": "input_mappers"}),
        ("observations", {}),
        ("queries", {"query_id": 1}),
        ("queries", {"query_id": 10**6}),
    ])
    (budget, valid, _, first, as_json, as_dot, bad_format, no_path, no_output, prop, text, bad_labels, bad_state,
     loaded, _, second, experiments, input_mappers, observed, query, no_query) = results
    assert budget.structured_content["limits"] == {"max_queries": 10_000}
    assert valid.structured_content["validation"]["all_ok"]
    assert first.structured_content["status"] == "done"
    assert {"states", "transitions"} <= set(json.loads(as_json.content[0].text))
    assert as_dot.content[0].text.startswith("digraph")
    assert bad_format.is_error and "format must be" in bad_format.content[0].text
    assert no_path.structured_content["word"] is None
    assert no_output.is_error and "kind=path needs output" in no_output.content[0].text
    (violation,) = [place for group in prop.structured_content["found"] for place in group["places"]]
    assert violation["word"] == ["hello", "data"] and violation["outputs"] == ["HELLO", "DATA"]
    assert bad_labels.is_error and "unknown states ['s99']" in bad_labels.content[0].text
    assert "s1 [greeted]" in text.content[0].text
    assert bad_state.is_error and "no state 's99'" in bad_state.content[0].text
    assert second.structured_content["status"] == "done"
    experiment_a = first.structured_content["experiment_id"]
    experiment_b = second.structured_content["experiment_id"]
    assert {experiment["experiment_id"]
            for experiment in experiments.structured_content["experiments"]} == {experiment_a, experiment_b}
    assert sum(v["current"] for v in input_mappers.structured_content["input_mappers"]) == 1
    assert observed.structured_content["conflicts"] == 0
    assert query.structured_content["query_id"] == 1
    assert no_query.is_error and "no query" in no_query.content[0].text
    assert loaded.structured_content["input_mapper_id"] != first.structured_content["params"]["input_mapper_id"]

    # the violation was confirmed when it was found; the difference is confirmed on both implementations
    never = violation["suspected_bug"]
    compared, listed, status_a = call_tools(project, [
        ("compare_models", {"experiment_ids": [experiment_a, experiment_b]}),
        ("project_summary", {"section": "suspected_bugs"}),
        ("experiment_status", {"experiment_id": experiment_a})])
    comparison = compared.structured_content
    assert comparison["equivalent"] is False and comparison["to_judge"] == 1
    assert list(comparison["implementations"].values()) == ["conn.py", "conn2.py"]
    (group,) = comparison["found"]
    assert group["answers"] == {"DATA": [experiment_a], "DATA2": [experiment_b]}
    (difference,) = group["places"]
    assert difference["word"] == ["hello", "data"]
    # the same word on two input mapper versions instead of one is another suspected bug, which names the first
    assert difference["suspected_bug"] != never
    violated, differs = listed.structured_content["suspected_bugs"]
    assert violated["id"] == never and violated["title"] == "never '^data / DATA': data / DATA"
    assert [query["outputs"] for query in differs["queries"]] == [["HELLO", "DATA"], ["HELLO", "DATA2"]]
    assert "steps" not in differs["queries"][0]
    assert status_a.structured_content["suspected_bugs"] == {"to_judge": 2}


def test_start_learning_names_conflicts_already_in_the_stored_traces(vault):
    # Two stored queries of `open` with classes that answer differently conflict under the unsplit input: start_learning
    # says so at once, and the experiment stops before its first query.
    vault.query_sul(["open(code=right)"])
    vault.query_sul(["open(code=wrong)"])
    started, status = call_tools(vault, [("start_learning", {"alphabet": ["open", "take"]}),
                                         ("experiment_status", {"wait_s": 30})])
    assert started.structured_content["stored_conflicts"]["count"] == 1
    assert "observations()" in started.structured_content["stored_conflicts"]["next"]
    status = status.structured_content
    assert status["status"] == "needs_refinement" and "before_first_query" in status["refinement_report"]


def test_start_learning_says_nothing_of_conflicts_when_there_are_none(vault):
    # Without stored conflicts the start result has no stored_conflicts field.
    started, status = call_tools(vault, [("start_learning", {"alphabet": ["open", "take"],
                                                             "oracle": {"walks_per_state": 0}}),
                                         ("experiment_status", {"wait_s": 30})])
    assert "stored_conflicts" not in started.structured_content
    assert status.structured_content["status"] == "done"


def test_start_learning_takes_the_check_thresholds_and_keeps_them_in_the_experiment(project, tmp_path):
    # The counter check and terminal audit thresholds pass through `checks` into the experiment's saved parameters; a
    # value out of range is refused with the option's name.
    load_conn(project, tmp_path)
    checks = {"counter_rounds": 2, "counter_queries": 50, "terminal_audit_every": 1}
    limits = {"likely_final_factor": 3, "likely_final_min_tests": 5}
    started, status, bad = call_tools(project, [
        ("start_learning", {"checks": checks, "limits": limits, "oracle": {"walks_per_state": 0}}),
        ("experiment_status", {"wait_s": 30, "verbose": True}),
        ("start_learning", {"checks": {"counter_rounds": 1}})])
    assert status.structured_content["status"] == "done"
    assert checks.items() | limits.items() <= status.structured_content["params"].items()
    assert bad.is_error and "counter_rounds must be at least 2" in bad.content[0].text


def test_an_unknown_argument_names_the_argument_it_resembles(project):
    # queries(raw=true) is refused, and the error points to raw_limit, the argument that controls raw output.
    (refused,) = call_tools(project, [("queries", {"query_id": 1, "raw": True})])
    assert refused.is_error
    assert "queries has no argument ['raw']" in refused.content[0].text
    assert "for 'raw', did you mean 'raw_limit'?" in refused.content[0].text
