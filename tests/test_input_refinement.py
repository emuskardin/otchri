"""Input refinement: an abstract input that hides parameter classes with different behaviour is detected by a
conflict, probed, split (re-abstracting stored traces), and learned exactly."""

import textwrap

import pytest
from conftest import wait_job as _wait

from otchri.core.inputs import InputAbstraction
from otchri.learning.jobs import Jobs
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

MAPPER = "def abstract(raw):\n    return 'ok' if raw['ok'] else 'no'\n"


@pytest.fixture
def vault(project, tmp_path):
    (tmp_path / "vault.py").write_text(VAULT)
    (tmp_path / "mapper.py").write_text(MAPPER)
    project.load_adapter(tmp_path / "vault.py")
    project.set_mapper(tmp_path / "mapper.py")
    return project




def test_abstraction_symbols_and_concrete_words():
    ab = InputAbstraction({"open": "open it", "take": ""}, {"open": {"code": ["right", "wrong"]}})
    assert set(ab.symbols()) == {"open", "take"}
    split = InputAbstraction(ab.docs, ab.params, ab.split("open", None))
    assert set(split.symbols()) == {"open[right]", "open[wrong]", "take"}
    assert split.abstract("open", {"code": "wrong"}) == "open[wrong]"
    import random

    assert split.parse("open(code=right)", random.Random(0)) == ("open", {"code": "right"})
    with pytest.raises(ValueError, match="no class"):
        split.parse("open(code=maybe)", random.Random(0))
    with pytest.raises(ValueError, match="cover exactly"):
        ab.split("open", {"r": {"code": ["right"]}})
    with pytest.raises(ValueError, match="both"):
        ab.split("open", {"r": {"code": ["right"]}, "all": {}})


def test_concrete_classes_are_stored(vault):
    res = vault.run_word(["open(code=wrong)", "take"])
    assert [s["raw"]["ok"] for s in res["steps"]] == [False, False]
    assert res["steps"][0]["params"] == {"code": "wrong"}
    assert vault.store.run(res["run_id"])["steps"][0]["params"] == {"code": "wrong"}
    report = vault.validate_adapter()
    assert set(report["inputs"]) == {"open(code=right)", "open(code=right_spaced)", "open(code=wrong)", "take",
                                     "close"}


def test_conflict_names_the_input_then_split_learns_exactly(vault):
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
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    status = _wait(Jobs(vault).start(walks_per_state=20, walk_len=6))
    assert status["status"] == "done"
    assert ["open[right]", "open[right_spaced]"] in status["merge_candidates"]["groups"]


def test_tools_over_mcp(vault):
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


def test_split_one_group_further_and_merge_part():
    ab = InputAbstraction({"put": ""}, {"put": {"qty": ["one", "many", "zero", "negative"]}})
    coarse_split = ab.split("put", {"ok": {"qty": ["one", "many"]}, "bad": {"qty": ["zero", "negative"]}})
    ab2 = InputAbstraction(ab.docs, ab.params, coarse_split)
    finer = InputAbstraction(ab.docs, ab.params, ab2.split("put[bad]", None))  # only the bad group is split
    assert set(finer.symbols()) == {"put[ok]", "put[zero]", "put[negative]"}
    merged = InputAbstraction(ab.docs, ab.params, finer.merge(["put[zero]", "put[negative]"], "bad"))
    assert set(merged.symbols()) == {"put[ok]", "put[bad]"}
    assert InputAbstraction(ab.docs, ab.params, merged.merge(["put"])).symbols().keys() == {"put"}


def test_partition_carries_over_and_scenarios_follow_splits(vault, tmp_path):
    vault.add_scenarios([{"inputs": ["open", "take"], "rationale": "open then take"},
                         {"inputs": ["open(code=wrong)", "take"]}])
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    words = [s["inputs"] for s in vault.scenarios()]
    assert words == [["open[right]", "take"], ["open[wrong]", "take"]]  # coarse step: its first class
    # a new adapter version with the same classes keeps the split
    (tmp_path / "vault2.py").write_text(VAULT + "\n# v2\n")
    vault.load_adapter(tmp_path / "vault2.py")
    assert "open[right_spaced]" in vault.inputs()


COUNTER = textwrap.dedent("""
    from otchri.adapter import Adapter, action

    class Counter(Adapter):
        def reset(self):
            self.n = 0

        @action()
        def inc(self):
            self.n += 1
            return {"ok": True}

        @action()
        def dec(self):
            ok = self.n > 0
            self.n -= ok
            return {"ok": ok}
""")


def test_unbounded_counter_is_diagnosed(project, tmp_path):
    (tmp_path / "counter.py").write_text(COUNTER)
    (tmp_path / "mapper.py").write_text(MAPPER)
    project.load_adapter(tmp_path / "counter.py")
    project.set_mapper(tmp_path / "mapper.py")
    st = _wait(Jobs(project).start(max_states=5, walks_per_state=20, walk_len=12))
    report = st["refinement_report"]
    assert report["kind"] == "state_budget" and report["cause"] == "unbounded_state"
    assert "inc" in report["deepest_states"]["repeated"]


def test_counter_signature_is_a_back_to_back_repeat():
    from otchri.learning.refine import _runs

    assert ("inc", 4) in _runs(["inc", "inc", "inc", "inc"])
    assert ("change checkout", 3) in _runs(["change", "checkout"] * 3)
    assert _runs(["add", "change", "add", "commit", "add"]) == []  # repeated, but not back to back


def test_progress_reports_phase_and_warns_on_steady_growth(project, tmp_path):
    (tmp_path / "counter.py").write_text(COUNTER)
    (tmp_path / "mapper.py").write_text(MAPPER)
    project.load_adapter(tmp_path / "counter.py")
    project.set_mapper(tmp_path / "mapper.py")
    st = _wait(Jobs(project).start(max_states=14, walks_per_state=20, walk_len=12))
    prog = st["progress"]
    assert prog["phase"] == "needs_refinement" and prog["round"] >= 10
    assert prog["states_per_round"] == sorted(prog["states_per_round"])  # one more state per round
    assert "finite-state" in prog["warning"] and "still growing" in prog["summary"]


def test_progress_while_running(vault):
    from otchri.learning.jobs import Job

    job = Job(vault, {"algorithm": "kv", "oracle": "random_w", "scenarios": [], "alphabet": ["take"],
                      "walks_per_state": 5, "walk_len": 4, "max_states": 5, "max_outputs": 5, "seed": 1,
                      "adapter_id": vault.adapter_id, "mapper_id": vault.mapper_id})
    assert job.progress()["summary"].startswith("building the first hypothesis")
    job._emit({"type": "hypothesis", "round": 1, "states": 3, "model": {}})
    p = job.progress()
    assert p["phase"] == "equivalence" and p["equivalence_tests"] == {"done": 0, "planned": 15}
    assert "test 0 of ~15" in p["summary"]


def test_job_status_streams_progress_over_mcp(project, tmp_path):
    import anyio
    from mcp import Client

    from otchri.server.app import build_server

    seen = []

    async def on_progress(progress, total, message):
        seen.append(message)

    (tmp_path / "counter.py").write_text(COUNTER)
    (tmp_path / "mapper.py").write_text(MAPPER)
    project.load_adapter(tmp_path / "counter.py")
    project.set_mapper(tmp_path / "mapper.py")

    async def go():
        async with Client(build_server(project)) as client:
            await client.call_tool("start_learning", {"max_states": 25, "walks_per_state": 40, "walk_len": 30})
            res = await client.call_tool("job_status", {"wait_s": 60}, progress_callback=on_progress)
            return res.structured_content

    status = anyio.run(go)
    assert status["status"] == "needs_refinement" and "summary" in status["progress"]
    assert seen and all(isinstance(m, str) and "queries" in m for m in seen)


def test_large_alphabet_suggests_learning_per_feature(vault):
    from otchri.learning.jobs import FEATURE_SIZE, Job

    params = {"algorithm": "kv", "oracle": "random_w", "scenarios": [], "walks_per_state": 5, "walk_len": 4,
              "max_states": 5, "max_outputs": 5, "seed": 1, "adapter_id": vault.adapter_id,
              "mapper_id": vault.mapper_id}
    assert "note" not in Job(vault, {**params, "alphabet": ["take"]}).status_dict()
    big = Job(vault, {**params, "alphabet": [f"i{k}" for k in range(FEATURE_SIZE + 1)]})
    assert "one feature at a time" in big.status_dict()["note"]
