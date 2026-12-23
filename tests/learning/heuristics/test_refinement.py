"""Refinement: raw differences and noise between runs, and input refinement (an abstract input that hides
parameter classes with different behaviour is detected by a conflict, probed, split, and learned exactly)."""

import json
import random
import threading

import pytest
from aalpy.automata import MealyMachine
from conftest import VAULT, call_tools, load_counter
from conftest import wait_job as _wait

from otchri.adapter.host import AdapterError
from otchri.analysis.properties import parse
from otchri.core.inputs import InputAbstraction, Scenario
from otchri.core.project import AbstractRun, View
from otchri.core.store import COMPLETE, Trace
from otchri.learning.checks.equivalence import Equivalence, Properties, StoredTraces
from otchri.learning.checks.pipeline import CheckPipeline, Stop
from otchri.learning.heuristics.bounds import BOUNDED, Bounds
from otchri.learning.heuristics.refinement import json_diff, probe_params, symbol_diff, variety_report, volatility
from otchri.learning.jobs.job import LearningJob
from otchri.learning.jobs.registry import JobRegistry
from otchri.learning.system.oracles import ScenarioOracle
from otchri.learning.system.sul import ProjectSUL


def test_concrete_classes_are_stored(vault):
    # Execute an explicit parameter class and verify both stored traces and validation preserve concrete choices.
    res = vault.run_word(["open(code=wrong)", "take"])
    assert [s["raw"]["ok"] for s in res["steps"]] == [False, False]
    assert res["steps"][0]["params"] == {"code": "wrong"}
    assert vault.store.run(res["run_id"])["steps"][0]["params"] == {"code": "wrong"}
    report = vault.validate_adapter()
    assert set(report["inputs"]) == {"open(code=right)", "open(code=right_spaced)", "open(code=wrong)", "take",
                                     "close"}


def test_conflict_names_the_input_then_split_learns_exactly(vault, tmp_path):
    # Diagnose a coarse-input conflict, split by observed behaviors, and verify learning reuses the refined traces.
    jobs = JobRegistry(vault)
    status = _wait(jobs.start(walks_per_state=20, walk_len=6))
    assert status["status"] == "needs_refinement"
    report = status["refinement_report"]
    assert report["cause"] == "input"
    assert report["parameter_classes_differ"][0]["input"] == "open"

    probe = probe_params(vault, "open", prefixes=[[]], suffixes=[["take"]])
    assert probe["behaviour_classes"] == 2
    groups = sorted(sorted(c["code"] for c in g) for g in probe["suggested_groups"].values())
    assert groups == [["right", "right_spaced"], ["wrong"]]
    assert all("prefix_sent" not in row and "suffix_sent" not in row for row in probe["runs"])
    # an abstract prefix input sends one class, drawn once for every class compared, and names it
    drawn = probe_params(vault, "open", prefixes=[["open"]])["runs"]
    assert len({tuple(row["prefix_sent"]) for row in drawn}) == 1
    assert drawn[0]["prefix_sent"][0].startswith("open(code=")

    out = vault.set_partition(vault.input_abstraction().split("open", {
        "right": {"code": ["right", "right_spaced"]}, "wrong": {"code": ["wrong"]}}), reason="test")
    assert set(out["inputs"]) == {"open[right]", "open[wrong]", "take", "close"}
    assert out["view"]["conflicts"] == 0  # the stored traces, re-abstracted, no longer conflict

    status = _wait(jobs.start(walks_per_state=20, walk_len=6))
    assert status["status"] == "done" and status["hypothesis_states"] == 2

    # a version with one more class keeps the groups; the new class gets a group of its own
    source = VAULT.replace('"wrong": "0000"}', '"wrong": "0000", "short": "12"}')
    (tmp_path / "vault2.py").write_text(source)
    loaded = vault.set_input_adapter(tmp_path / "vault2.py", same_as=vault.adapter_id)
    assert loaded["input_partitioning"]["new_groups"] == {"open": ["open[short]"]}
    assert {"open[right]", "open[wrong]", "open[short]"} <= set(loaded["input_partitioning"]["inputs"])
    assert sorted(loaded["inputs"]) == loaded["input_partitioning"]["inputs"]
    # a job on the new version keeps the groups it learned with, the fitted class included
    fitted = jobs.start(alphabet=["open[short]", "take"], walks_per_state=2, walk_len=2)
    _wait(fitted)
    assert set(fitted.params["input_partition"]["open"]) == {"right", "wrong", "short"}
    assert status["reused_from_store"] > 0
    assert "merge_candidates" not in status


def _vault_sul(vault):
    job = LearningJob(vault, {})
    return ProjectSUL(vault, vault.view(), job.stop_event, 10, random.Random(0), job.counts)


ALWAYS_OK = MealyMachine.from_state_setup({"s0": {a: ("ok", "s0") for a in ("open", "take", "close")}})


def _rechecking(sul, check):
    """A pipeline of one check whose counterexamples go through the SUL's recheck, as in a job."""
    return CheckPipeline([check], recheck=lambda cex: sul.recheck(cex.word, cex.run_id))


@pytest.mark.parametrize("source", ["live", "stored", "stored_traces", "property"])
def test_a_counterexample_is_sent_again_with_other_classes(vault, source):
    # A counterexample through an input that stands for several classes is sent once more with the other classes.
    # When they behave differently that is a conflict naming the input, whatever the learner: L# seldom repeats a
    # word, so without this every class drawn is a fact to explain and the model grows. The counterexample may come
    # from a live test, a stored answer to a test, the comparison with the stored traces, or a property witness.
    if source != "live":
        vault.run_word(["open(code=wrong)", "take"])
    sul = _vault_sul(vault)
    alphabet = ["open", "take", "close"]
    check = {
        "live": lambda: Equivalence(ScenarioOracle(alphabet, sul, [
            Scenario(("open", "take"), {0: (("open", {"code": "wrong"}),)})])),
        "stored": lambda: Equivalence(ScenarioOracle(alphabet, sul, [["open", "take"]])),
        "stored_traces": lambda: StoredTraces(sul.refute),
        "property": lambda: Properties(sul.run_exact, None, parse([{"kind": "never", "target": "^open / ok"}]),
                                       lambda *violation: None),
    }[source]()
    with pytest.raises(Stop) as stop:
        _rechecking(sul, check).find_cex(ALWAYS_OK)
    conflict = stop.value.conflict
    assert stop.value.kind == "conflict" and conflict.inputs == ("open",)
    assert {conflict.known, conflict.observed} == {"ok", "no"}
    codes = {vault.store.run(r)["steps"][0]["params"]["code"] for r in (conflict.known_run, conflict.observed_run)}
    assert "wrong" in codes and codes & {"right", "right_spaced"}


def test_a_counterexample_with_a_blocked_step_is_sent_again(vault):
    # A stored answer to a test whose word has a step the bounds block is sent again with other classes too: the
    # blocked step is not sent, the others are matched with the stored run that answered them.
    vault.run_word(["close", "open(code=wrong)"])
    bounds = Bounds([{"up": ["close"], "max": 1}], ["open", "take", "close"])
    job = LearningJob(vault, {})
    sul = ProjectSUL(vault, vault.view(prefix_length=bounds.prefix_length), job.stop_event, 10, random.Random(0),
                     job.counts, bounds=bounds)
    hypothesis = MealyMachine.from_state_setup({
        "s0": {"open": ("ok", "s0"), "take": ("ok", "s0"), "close": ("ok", "s1")},
        "s1": {"open": ("ok", "s1"), "take": ("ok", "s1"), "close": (BOUNDED, "s1")}})
    check = Equivalence(ScenarioOracle(["open", "take", "close"], sul, [["close", "close", "open"]]))
    with pytest.raises(Stop) as stop:
        _rechecking(sul, check).find_cex(hypothesis)
    assert stop.value.kind == "conflict" and stop.value.conflict.inputs == ("close", "open")


def test_a_counterexample_whose_classes_agree_is_returned(vault):
    # The replay agrees when the classes behave alike: the counterexample goes to the learner, one run later. An
    # input with a single class is not sent again.
    vault.set_partition(vault.input_abstraction().split("open", {
        "right": {"code": ["right", "right_spaced"]}, "wrong": {"code": ["wrong"]}}), reason="test")
    closed = MealyMachine.from_state_setup({"s0": {"open[right]": ("ok", "s0"), "open[wrong]": ("no", "s0"),
                                                   "take": ("no", "s0"), "close": ("ok", "s0")}})
    sul = _vault_sul(vault)
    alphabet = ["open[right]", "open[wrong]", "take", "close"]

    def first_cex(word):
        return _rechecking(sul, Equivalence(ScenarioOracle(alphabet, sul, [word]))).find_cex(closed)

    assert first_cex(["open[right]", "take"]).word == ("open[right]", "take")
    runs = vault.store.list_runs(limit=10)
    assert len(runs) == 2 and {tuple(r["inputs"]) for r in runs} == {("open", "take")}
    assert first_cex(["open[wrong]", "open[right]", "take"]) is not None
    assert len(vault.store.list_runs(limit=10)) == 4  # the word has open[right] again: sent once more


def test_full_split_reports_merge_candidates(vault):
    # Give each class its own input and verify the two equivalent variants are suggested for merging.
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    status = _wait(JobRegistry(vault).start(walks_per_state=20, walk_len=6))
    assert status["status"] == "done"
    assert ["open[right]", "open[right_spaced]"] in status["merge_candidates"]["groups"]


def test_tools_over_mcp(vault, tmp_path):
    # Exercise MCP parameter probing, splitting, execution, and merging and verify the returned input symbols.
    load = ("set_input_adapter", {"path": str(tmp_path / "vault.py"), "validate": False})
    read_groups = ("input_partitioning", {})
    probe, _, split, active, grouped, repeated, runs, merged, coarse, reloaded, both = call_tools(vault, [
        ("probe", {"kind": "params", "input": "open", "prefixes": [["close"]], "suffixes": [["take"]]}),
        load,
        ("input_partitioning", {"split": "open", "groups": {"right": {"code": ["right", "right_spaced"]},
                                                      "wrong": {"code": ["wrong"]}}}),
        read_groups,
        load,
        load,
        ("run_word", {"inputs": ["open[wrong]", "take"]}),
        ("input_partitioning", {"merge": ["open[right]", "open[wrong]"]}),
        read_groups,
        load,
        ("input_partitioning", {"split": "open", "merge": ["open"]}),
    ])
    assert probe.structured_content["behaviour_classes"] == 2
    assert all(len(run["outputs"]) == 2 for run in probe.structured_content["runs"])
    inputs = split.structured_content["inputs"]
    assert set(inputs) == {"open[right]", "open[wrong]", "take", "close"}
    assert active.structured_content == {"inputs": inputs, "groups": {
        "open": {"right": [{"code": "right"}, {"code": "right_spaced"}], "wrong": [{"code": "wrong"}]}}}
    assert grouped.structured_content["inputs"] == inputs and "inputs_unchanged" not in grouped.structured_content
    assert repeated.structured_content["inputs"] == sorted(inputs) and repeated.structured_content["inputs_unchanged"]
    assert runs.structured_content["steps"][0]["input"] == "open[wrong]"
    assert set(merged.structured_content["inputs"]) == {"open", "take", "close"}
    assert coarse.structured_content == {"inputs": merged.structured_content["inputs"], "groups": {}}
    assert set(reloaded.structured_content["inputs"]) == {"open", "take", "close"}
    assert "inputs_unchanged" not in reloaded.structured_content
    assert both.is_error and "exactly one of split or merge" in both.content[0].text


def test_partition_carries_over_and_scenarios_follow_splits(vault, tmp_path):
    # Check that scenarios follow a split and the partition survives a compatible adapter revision.
    vault.add_scenarios([{"inputs": ["open", "take"], "rationale": "open then take"},
                         {"inputs": ["open(code=wrong)", "take"]}])
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    words = [s["inputs"] for s in vault.scenarios()]
    assert words == [["open[right]", "take"], ["open[wrong]", "take"]]  # coarse step: its first class
    # a new adapter version with the same classes keeps the split
    (tmp_path / "vault2.py").write_text(VAULT + "\n# v2\n")
    (loaded,) = call_tools(vault, [("set_input_adapter", {"path": str(tmp_path / "vault2.py"), "validate": False})])
    assert "open[right_spaced]" in loaded.structured_content["inputs"] == vault.inputs()


def test_scenario_preserves_an_entire_parameter_group_after_merging(vault):
    # Merge input groups and verify the scenario still permits exactly the original group's concrete classes.
    groups = {"valid": {"code": ["right", "right_spaced"]}, "invalid": {"code": ["wrong"]}}
    vault.set_partition(vault.input_abstraction().split("open", groups), reason="split")
    vault.add_scenarios([{"inputs": ["open[valid]", "take"]}])
    vault.set_partition(vault.input_abstraction().merge(["open[valid]", "open[invalid]"]), reason="merge")
    scenario = vault.scenarios(for_learning=True)[0]["test"]
    assert scenario.inputs == ("open", "take")
    assert {combo["code"] for _, combo in scenario.choices[0]} == {"right", "right_spaced"}
    assert 1 not in scenario.choices


def test_unbounded_counter_is_diagnosed(project, tmp_path):
    # The state-budget report names the repeated increment when automatic diagnosis is disabled.
    load_counter(project, tmp_path)
    st = _wait(JobRegistry(project).start(max_states=5, walks_per_state=20, walk_len=12, stop_on_counter=False))
    report = st["refinement_report"]
    assert report["kind"] == "state_budget" and report["cause"] == "unbounded_state"
    assert "inc" in report["deepest_states"]["repeated"]


def test_counter_signature_is_a_back_to_back_repeat():
    # Find adjacent single- and multi-input repeats and verify that separated repetitions are ignored.
    from otchri.learning.heuristics.refinement import _runs

    assert ("inc", 4) in _runs(["inc", "inc", "inc", "inc"])
    assert ("change checkout", 3) in _runs(["change", "checkout"] * 3)
    assert _runs(["add", "change", "add", "commit", "add"]) == []  # repeated, but not back to back


def test_progress_reports_phase_and_warns_on_steady_growth(project, tmp_path):
    # Allow enough rounds for the growth warning while the state budget still ends the job.
    load_counter(project, tmp_path)
    state_budget = 14
    # Each successively deeper scenario exposes another count the hypothesis must distinguish.
    project.add_scenarios([{"inputs": ["inc"] * depth + ["dec"] * (depth + 1)}
                           for depth in range(1, state_budget + 2)])
    st = _wait(JobRegistry(project).start(max_states=state_budget, oracle="scenarios", stop_on_counter=False))
    prog = st["progress"]
    assert st["refinement_report"]["kind"] == "state_budget"
    assert prog["phase"] == "needs_refinement" and prog["round"] >= 10
    assert prog["states_per_round"] == sorted(prog["states_per_round"])  # one more state per round
    assert prog["growth"]["segment"] == ["inc"]
    assert "finite-state" in prog["warning"] and "counting inc" in prog["summary"]


def test_progress_while_running(vault):
    # Publishing a hypothesis records its plan before progress enters the oracle stage.
    job = LearningJob(vault, {"algorithm": "kv", "oracle": "random_w", "scenarios": [], "alphabet": ["take"],
                      "walks_per_state": 5, "walk_len": 4, "max_states": 5, "max_outputs": 5, "seed": 1,
                      "adapter_id": vault.adapter_id, "mapper_id": vault.mapper_id})
    assert job.progress()["summary"].startswith("building the first hypothesis")
    job._set_phase("hypothesis")
    job._emit({"type": "hypothesis", "round": 1, "states": 3, "model": {}})
    assert job.progress()["phase"] == "hypothesis"
    job._set_phase("equivalence")
    p = job.progress()
    assert p["phase"] == "equivalence" and p["equivalence_tests"] == {"done": 0, "planned": 15}
    assert "test 0 of ~15" in p["summary"]


def test_growth_warning_follows_the_pump_chains_not_the_state_count(vault):
    # Raft elections grew from 176 to 1,177 states while the longest pump chain stayed at 8 to 9: no warning.
    # A chain that gets longer every round is a count, also when the model grows by only a state a round.
    job = LearningJob(vault, {"algorithm": "kv", "oracle": "random_w", "scenarios": [], "alphabet": ["take"],
                      "walks_per_state": 5, "walk_len": 4, "max_states": 5000, "max_outputs": 5, "seed": 1,
                      "adapter_id": vault.adapter_id, "mapper_id": vault.mapper_id, "stop_on_counter": False})
    raft = [(176, 6), (246, 8), (359, 9), (429, 8)] + [(517 + 60 * i, 9 - i % 2) for i in range(12)]
    for i, (states, tail) in enumerate(raft):
        job._emit({"type": "hypothesis", "round": i + 1, "states": states, "model": {},
                   "pumps": [{"segment": ["take"], "tail": tail}]})
    assert "warning" not in job.progress()

    for i, tail in enumerate(range(10, 13)):
        job._emit({"type": "hypothesis", "round": 20 + i, "states": 1200 + i, "model": {},
                   "pumps": [{"segment": ["take"], "tail": tail}]})
    p = job.progress()
    assert p["growth"] == {"segment": ["take"], "chain_tails": [10, 11, 12]}
    assert "counting take" in p["summary"] and "diagnose_growth(job_id, segment=['take'])" in p["warning"]


def test_job_status_streams_progress_over_mcp(project, tmp_path, monkeypatch):
    # Observe the growth warning before allowing learning to reach the state budget.
    import anyio
    from mcp import Client

    from otchri.server.app import build_server

    messages = []
    monitoring = threading.Event()
    warning_received = threading.Event()
    on_hypothesis = LearningJob._on_hypothesis

    def wait_for_monitor(job, hypothesis, learner_round):
        on_hypothesis(job, hypothesis, learner_round)
        if job.round == 1:
            assert monitoring.wait(timeout=10), "the status call never started streaming"
        elif "warning" in job.progress():
            assert warning_received.wait(timeout=10), "the status call did not return the growth warning"

    async def on_progress(_progress, _total, message):
        messages.append(message)
        monitoring.set()

    monkeypatch.setattr(LearningJob, "_on_hypothesis", wait_for_monitor)
    load_counter(project, tmp_path)

    async def go():
        async with Client(build_server(project)) as client:
            start = await client.call_tool("start_learning", {"limits": {"max_states": 14},
                                                             "oracle": {"walk_len": 30},
                                                             "checks": {"stop_on_counter": False}})
            assert not start.is_error, start.content
            args = {"job_id": start.structured_content["job_id"], "wait_s": 15}
            try:
                warned = await client.call_tool("job_status", args, progress_callback=on_progress)
            finally:
                warning_received.set()
            finished = await client.call_tool("job_status", args, progress_callback=on_progress)
            return warned.structured_content, finished.structured_content

    warned, status = anyio.run(go)
    assert warned["status"] == "running" and "warning" in warned
    assert status["status"] == "needs_refinement"
    assert status["refinement_report"]["kind"] == "state_budget"
    assert messages and all(
        isinstance(message, str) and (" live query " in message or " live queries " in message)
        for message in messages
    )


def test_large_alphabet_suggests_learning_per_feature(vault):
    # Compare job status for small and large alphabets and verify only the larger one suggests feature scoping.
    from otchri.learning.jobs.progress import FEATURE_SIZE

    params = {"algorithm": "kv", "oracle": "random_w", "scenarios": [], "walks_per_state": 5, "walk_len": 4,
              "max_states": 5, "max_outputs": 5, "seed": 1, "adapter_id": vault.adapter_id,
              "mapper_id": vault.mapper_id}
    assert "note" not in LearningJob(vault, {**params, "alphabet": ["take"]}).status_dict()
    big = LearningJob(vault, {**params, "alphabet": [f"i{k}" for k in range(FEATURE_SIZE + 1)]})
    assert "one feature at a time" in big.status_dict()["note"]


def test_json_diff():
    # Compare nested JSON objects and verify that only changed or added paths are reported.
    a = {"status": 200, "body": {"id": "x1", "items": [1, 2], "same": True}}
    b = {"status": 200, "body": {"id": "x2", "items": [1, 3], "extra": 1, "same": True}}
    assert {d["path"] for d in json_diff(a, b)} == {"body.id", "body.items[1]", "body.extra"}


def _state_mapper(raws):
    return [r["body"]["state"] for r in raws]


def test_a_raw_diff_shows_the_fields_that_decide_the_symbol():
    # Two observations differ in an id, a debug dump and the state the mapper reads: only the state is shown.
    a = {"status": 200, "body": {"id": 1, "state": "open"}, "dbg": {"peers": [1, 2], "t": 5}}
    b = {"status": 200, "body": {"id": 2, "state": "closed"}, "dbg": {"peers": [2, 2], "t": 9}}
    assert symbol_diff(_state_mapper, a, b) == {"raw_diff": [{"path": "body.state", "a": "open", "b": "closed"}],
                                                "changes_mapper_ignores": 3}


def test_a_field_that_decides_only_in_the_second_observation_is_shown():
    # The mapper reads the detail only when the status is ok: changing it in the error observation changes nothing,
    # changing it in the ok one does, so both fields are shown and none is counted as ignored.
    def by_status(raws):
        return [f"ok {r['detail']}" if r["status"] == 200 else "error" for r in raws]

    a, b = {"status": 500, "detail": "x"}, {"status": 200, "detail": "y"}
    assert symbol_diff(by_status, a, b) == {"raw_diff": [{"path": "detail", "a": "x", "b": "y"},
                                                         {"path": "status", "a": 500, "b": 200}],
                                            "changes_mapper_ignores": 0}


def test_deciding_changes_are_cut_at_the_limit():
    # A mapper that reads every field: each change decides, and limit still bounds what is shown.
    a, b = {f"f{i}": 0 for i in range(5)}, {f"f{i}": 1 for i in range(5)}
    res = symbol_diff(lambda raws: [json.dumps(r, sort_keys=True) for r in raws], a, b, limit=2)
    assert [d["path"] for d in res["raw_diff"]] == ["f0", "f1"] and res["changes_mapper_ignores"] == 0


def test_a_raw_diff_shows_every_change_when_no_field_decides_alone():
    # A symbol that needs both flags cleared, and a mapper that fails, both fall back to every change.
    def any_flag(raws):
        return ["one" if r["x"] or r["y"] else "none" for r in raws]

    def failing(raws):
        raise AdapterError("abstract() failed on raw #1: KeyError: 'state'")

    a, b = {"x": 1, "y": 1}, {"x": 0, "y": 0}
    assert [d["path"] for d in symbol_diff(any_flag, a, b)["raw_diff"]] == ["x", "y"]
    assert symbol_diff(failing, a, b, limit=1) == {"raw_diff": [{"path": "x", "a": 1, "b": 0}]}


def _view(outputs):
    """A view of one run that repeats `get`, each output with a raw observation that holds it."""
    n = len(outputs)
    trace = Trace(1, ("get",) * n, tuple({"body": {"state": o}} for o in outputs), COMPLETE, ({},) * n)
    return View("mp_test", [AbstractRun(trace, ("get",) * n, tuple(outputs))], InputAbstraction({"get": ""}, {}))


def test_outputs_that_repeat_ask_for_a_larger_output_budget():
    # Five outputs over a budget of four, each seen three times: the budget is the cause, not a leaked value.
    report = variety_report(_view([f"s{i}" for i in range(5)] * 3), "output_variety", {"max_outputs": 4},
                            _state_mapper)
    assert report["cause"] == "output_budget" and "above 5" in report["next"]
    assert report["examples"][0]["raw_diff"] == [{"path": "body.state", "a": "s0", "b": "s1"}]


def test_outputs_seen_once_point_at_a_leaked_value():
    # Five outputs each seen once, as a leaked id gives: the outputs are too fine.
    report = variety_report(_view([f"s{i}" for i in range(5)]), "output_variety", {"max_outputs": 4},
                            _state_mapper)
    assert report["cause"] == "outputs_too_fine"


def test_volatility_finds_noise(shop_project):
    # Repeat the same shop actions and verify that changing metadata is flagged while the cart count stays stable.
    report = volatility(shop_project, ["login", "add_item"], repeats=3)
    login, add = (s["volatile"] for s in report["steps"])
    assert {"body.token", "body.request_id", "body.server_time"} <= set(login)
    assert "body.cart.count" not in add  # deterministic, not volatile
