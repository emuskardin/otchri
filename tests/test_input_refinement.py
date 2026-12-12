"""Input refinement: an abstract input that hides parameter classes with different behaviour is detected by a
conflict, probed, split (re-abstracting stored traces), and learned exactly."""

import textwrap
import threading

import pytest
from conftest import MAPPER, load_counter
from conftest import wait_job as _wait

from otchri.learning.jobs import Job, Jobs
from otchri.learning.refine import probe_params

# A vault: open with the right code (two spellings of it behave alike) opens it; a wrong code does not.
# take works only while open; close closes it.
VAULT = textwrap.dedent("""
    from otchri.adapter import Adapter, action

    class Vault(Adapter):
        def reset(self):
            self.open_ = False

        @action(params={"code": {"right": "1234", "right_spaced": " 1234 ", "wrong": "0000"}})
        def open(self, code):
            self.open_ = self.open_ or code.strip() == "1234"
            return {"ok": code.strip() == "1234"}

        @action()
        def take(self):
            return {"ok": self.open_}

        @action()
        def close(self):
            self.open_ = False
            return {"ok": True}
""")

@pytest.fixture
def vault(project, tmp_path):
    (tmp_path / "vault.py").write_text(VAULT)
    (tmp_path / "mapper.py").write_text(MAPPER)
    project.load_adapter(tmp_path / "vault.py")
    project.set_mapper(tmp_path / "mapper.py")
    return project


def test_concrete_classes_are_stored(vault):
    # Execute an explicit parameter class and verify both stored traces and validation preserve concrete choices.
    res = vault.run_word(["open(code=wrong)", "take"])
    assert [s["raw"]["ok"] for s in res["steps"]] == [False, False]
    assert res["steps"][0]["params"] == {"code": "wrong"}
    assert vault.store.run(res["run_id"])["steps"][0]["params"] == {"code": "wrong"}
    report = vault.validate_adapter()
    assert set(report["inputs"]) == {"open(code=right)", "open(code=right_spaced)", "open(code=wrong)", "take",
                                     "close"}


def test_conflict_names_the_input_then_split_learns_exactly(vault):
    # Diagnose a coarse-input conflict, split by observed behaviors, and verify learning reuses the refined traces.
    jobs = Jobs(vault)
    status = _wait(jobs.start(walks_per_state=20, walk_len=6))
    assert status["status"] == "needs_refinement"
    report = status["refinement_report"]
    assert report["cause"] == "input"
    assert report["parameter_classes_differ"][0]["input"] == "open"

    probe = probe_params(vault, "open", prefixes=[[]], suffixes=[["take"]])
    assert probe["behaviour_classes"] == 2
    groups = sorted(sorted(c["code"] for c in g) for g in probe["suggested_groups"].values())
    assert groups == [["right", "right_spaced"], ["wrong"]]

    out = vault.set_partition(vault.input_abstraction().split("open", {
        "right": {"code": ["right", "right_spaced"]}, "wrong": {"code": ["wrong"]}}), reason="test")
    assert set(out["inputs"]) == {"open[right]", "open[wrong]", "take", "close"}
    assert out["view"]["conflicts"] == 0  # the stored traces, re-abstracted, no longer conflict

    status = _wait(jobs.start(walks_per_state=20, walk_len=6))
    assert status["status"] == "done" and status["hypothesis_states"] == 2
    assert status["reused_from_store"] > 0
    assert "merge_candidates" not in status


def test_full_split_reports_merge_candidates(vault):
    # Give each class its own input and verify the two equivalent variants are suggested for merging.
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    status = _wait(Jobs(vault).start(walks_per_state=20, walk_len=6))
    assert status["status"] == "done"
    assert ["open[right]", "open[right_spaced]"] in status["merge_candidates"]["groups"]


def test_tools_over_mcp(vault):
    # Exercise MCP parameter probing, splitting, execution, and merging and verify the returned input symbols.
    from test_server import _call

    probe, split, runs, merged = _call(vault, [
        ("probe_params", {"input": "open", "suffixes": [["take"]]}),
        ("split_input", {"input": "open", "groups": {"right": {"code": ["right", "right_spaced"]},
                                                     "wrong": {"code": ["wrong"]}}}),
        ("run_word", {"inputs": ["open[wrong]", "take"]}),
        ("merge_input", {"inputs": ["open[right]", "open[wrong]"]}),
    ])
    assert probe.structured_content["behaviour_classes"] == 2
    assert set(split.structured_content["inputs"]) == {"open[right]", "open[wrong]", "take", "close"}
    assert runs.structured_content["steps"][0]["input"] == "open[wrong]"
    assert set(merged.structured_content["inputs"]) == {"open", "take", "close"}


def test_partition_carries_over_and_scenarios_follow_splits(vault, tmp_path):
    # Check that scenarios follow a split and the partition survives a compatible adapter revision.
    vault.add_scenarios([{"inputs": ["open", "take"], "rationale": "open then take"},
                         {"inputs": ["open(code=wrong)", "take"]}])
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    words = [s["inputs"] for s in vault.scenarios()]
    assert words == [["open[right]", "take"], ["open[wrong]", "take"]]  # coarse step: its first class
    # a new adapter version with the same classes keeps the split
    (tmp_path / "vault2.py").write_text(VAULT + "\n# v2\n")
    vault.load_adapter(tmp_path / "vault2.py")
    assert "open[right_spaced]" in vault.inputs()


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
    st = _wait(Jobs(project).start(max_states=5, walks_per_state=20, walk_len=12, stop_on_counter=False))
    report = st["refinement_report"]
    assert report["kind"] == "state_budget" and report["cause"] == "unbounded_state"
    assert "inc" in report["deepest_states"]["repeated"]


def test_counter_signature_is_a_back_to_back_repeat():
    # Find adjacent single- and multi-input repeats and verify that separated repetitions are ignored.
    from otchri.learning.refine import _runs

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
    st = _wait(Jobs(project).start(max_states=state_budget, oracle="scenarios", stop_on_counter=False))
    prog = st["progress"]
    assert st["refinement_report"]["kind"] == "state_budget"
    assert prog["phase"] == "needs_refinement" and prog["round"] >= 10
    assert prog["states_per_round"] == sorted(prog["states_per_round"])  # one more state per round
    assert "finite-state" in prog["warning"] and "still growing" in prog["summary"]


def test_progress_while_running(vault):
    # Publishing a hypothesis moves progress from startup to its planned equivalence check.
    job = Job(vault, {"algorithm": "kv", "oracle": "random_w", "scenarios": [], "alphabet": ["take"],
                      "walks_per_state": 5, "walk_len": 4, "max_states": 5, "max_outputs": 5, "seed": 1,
                      "adapter_id": vault.adapter_id, "mapper_id": vault.mapper_id})
    assert job.progress()["summary"].startswith("building the first hypothesis")
    job._emit({"type": "hypothesis", "round": 1, "states": 3, "model": {}})
    p = job.progress()
    assert p["phase"] == "equivalence" and p["equivalence_tests"] == {"done": 0, "planned": 15}
    assert "test 0 of ~15" in p["summary"]


def test_growth_in_breadth_is_told_apart_from_a_count():
    # Raft elections: the model grew from 246 to 1,233 states while its longest pump chain stayed at 8 to 9.
    from otchri.learning.jobs import _breadth

    raft = [(176, 6), (246, 8), (359, 9), (429, 8)] + [(517 + 60 * i, 9 - i % 2) for i in range(12)]
    assert _breadth(raft) == {"longest_chain": 9, "since_states": 359, "states": 1177}
    counter = [(n, n - 1) for n in range(2, 40)]  # a counter: each new state lengthens the chain
    assert _breadth(counter) is None
    assert _breadth([(n, None) for n in range(2, 40)]) is None  # chains not measured


def test_an_old_peak_does_not_hide_recent_pump_growth():
    from otchri.learning.jobs import _breadth

    recent = [(100 + 10 * i, i + 1) for i in range(8)]
    assert _breadth([(20, 12), *recent]) is None
    assert _breadth([(20, 8), *recent]) is None


def test_growth_warning_names_breadth(vault):
    # Short measured chains suggest breadth growth and leave untested sequences open for diagnosis.
    job = Job(vault, {"algorithm": "kv", "oracle": "random_w", "scenarios": [], "alphabet": ["take"],
                      "walks_per_state": 5, "walk_len": 4, "max_states": 5000, "max_outputs": 5, "seed": 1,
                      "adapter_id": vault.adapter_id, "mapper_id": vault.mapper_id})
    for i in range(20):
        job._emit({"type": "hypothesis", "round": i + 1, "states": 100 + 40 * i, "model": {}, "longest_chain": 6})
    p = job.progress()
    assert p["growth"] == {"shape": "breadth", "tentative": True, "longest_chain": 6,
                           "since_states": 100, "states": 860}
    assert "possibly in breadth" in p["summary"] and "segments searched" in p["warning"]
    assert "Untested segments" in p["warning"] and "diagnose_growth(job_id, segment=...)" in p["warning"]


def test_job_status_streams_progress_over_mcp(project, tmp_path, monkeypatch):
    # Observe the growth warning before allowing learning to reach the state budget.
    import anyio
    from mcp import Client

    from otchri.server.app import build_server

    messages = []
    monitoring = threading.Event()
    warning_received = threading.Event()
    on_hypothesis = Job._on_hypothesis

    def wait_for_monitor(job, hypothesis, learner_round):
        on_hypothesis(job, hypothesis, learner_round)
        if job.round == 1:
            assert monitoring.wait(timeout=10), "the status call never started streaming"
        elif "warning" in job.progress():
            assert warning_received.wait(timeout=10), "the status call did not return the growth warning"

    async def on_progress(_progress, _total, message):
        messages.append(message)
        monitoring.set()

    monkeypatch.setattr(Job, "_on_hypothesis", wait_for_monitor)
    load_counter(project, tmp_path)

    async def go():
        async with Client(build_server(project)) as client:
            start = await client.call_tool("start_learning", {"max_states": 14, "walk_len": 30,
                                                             "stop_on_counter": False})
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
    assert messages and all(isinstance(message, str) and "queries" in message for message in messages)


def test_large_alphabet_suggests_learning_per_feature(vault):
    # Compare job status for small and large alphabets and verify only the larger one suggests feature scoping.
    from otchri.learning.jobs import FEATURE_SIZE

    params = {"algorithm": "kv", "oracle": "random_w", "scenarios": [], "walks_per_state": 5, "walk_len": 4,
              "max_states": 5, "max_outputs": 5, "seed": 1, "adapter_id": vault.adapter_id,
              "mapper_id": vault.mapper_id}
    assert "note" not in Job(vault, {**params, "alphabet": ["take"]}).status_dict()
    big = Job(vault, {**params, "alphabet": [f"i{k}" for k in range(FEATURE_SIZE + 1)]})
    assert "one feature at a time" in big.status_dict()["note"]
