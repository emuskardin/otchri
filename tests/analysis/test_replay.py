"""Candidates replay with the abstraction that produced each expected observation."""

import textwrap
from unittest.mock import Mock

import pytest
from conftest import wait_job

from otchri.analysis import replay
from otchri.core.candidates import REPLAY_CONTEXT
from otchri.learning.jobs.registry import JobRegistry
from otchri.server.context import Tools
from otchri.server.tools import evidence, model

PAINT = textwrap.dedent("""
    from pathlib import Path
    from otchri.adapter import Adapter, action

    class Paint(Adapter):
        def reset(self):
            pass

        @action(params={"color": {"red": "red", "blue": "blue"}})
        def paint(self, color):
            return {"color": color + Path(self.config["finish"]).read_text()}
""")
WORD = ["paint[selected]"]
TARGET = r"^paint\[selected\] / "
RED = {"paint": {"selected": [{"color": "red"}], "other": [{"color": "blue"}]}}
BLUE = {"paint": {"selected": [{"color": "blue"}], "other": [{"color": "red"}]}}


@pytest.fixture
def paint(project, tmp_path):
    adapter = tmp_path / "paint.py"
    adapter.write_text(PAINT)
    finish = tmp_path / "finish"
    finish.write_text("")
    project.set_input_adapter(adapter, {"finish": str(finish)})
    project.set_partition(RED, reason="select red")
    _mapper(project, tmp_path, "original")
    return adapter, finish


def _mapper(project, tmp_path, prefix):
    path = tmp_path / f"{prefix}.py"
    path.write_text(f"def abstract(raw): return {prefix + ':'!r} + raw['color']\n")
    project.set_output_mapper(path)


def _learn(project, **options):
    job = JobRegistry(project).start(walks_per_state=0, **options)
    assert wait_job(job)["status"] == "done"
    return job


def _witness(project, job):
    result = _tool(project, model, "check_model", kind="never", target=TARGET, job_id=job.id)
    return result["witness"]["candidate"]


def _tool(project, group, name, **args):
    """Exercise the registered tool and its guards without an MCP transport session."""
    registered = {}
    server = Mock()
    server.tool.return_value.side_effect = lambda fn: registered.setdefault(fn.__name__, fn)
    group.register(Tools(server, project, JobRegistry(project)))
    return registered[name](**args)


def _legacy(expect):
    return [{key: value for key, value in e.items() if key not in (*REPLAY_CONTEXT, "steps")} for e in expect]


def test_model_witness_uses_the_original_mapper_and_group(project, tmp_path, paint):
    job = _learn(project)
    _mapper(project, tmp_path, "current")
    project.set_partition(BLUE, reason="select blue")
    active_mapper = project.mapper_id
    cid = _witness(project, job)
    (expect,) = project.candidates.get(cid)["expect"]
    assert expect["mapper_id"] == job.params["mapper_id"] and expect["input_partition"] == RED
    assert "steps" not in expect

    _, finish = paint
    finish.write_text(" changed")
    missed = replay.replay(project, cid)
    assert missed["status"] == "not_reproduced"
    assert missed["runs"][0]["observed"] == ["original:red changed"]
    finish.write_text("")
    matched = _tool(project, evidence, "run_word", candidate=cid)
    assert matched["status"] == "reproduced"
    assert matched["runs"][0]["observed"] == ["original:red"]
    assert project.candidates.get(cid)["expect"][0]["steps"] == [["paint", {"color": "red"}]]
    assert project.mapper_id == active_mapper and project.input_abstraction().partition == BLUE


def test_comparison_replays_each_adapter_with_its_own_abstraction(project, tmp_path, paint):
    first = _learn(project)
    adapter, _ = paint
    finish = tmp_path / "second-finish"
    finish.write_text(" gloss")
    project.set_input_adapter(adapter, {"finish": str(finish)})
    project.set_partition(BLUE, reason="select blue")
    _mapper(project, tmp_path, "second")
    second = _learn(project)

    _mapper(project, tmp_path, "current")
    project.set_partition({}, reason="remove groups")
    active_mapper = project.mapper_id
    snapshot = project.root / "mappers" / f"{first.params['mapper_id']}.py"
    snapshot.unlink()  # The source saved in the project can recreate this snapshot.
    result = _tool(project, model, "check_model", kind="equivalent", job_id=first.id, other_job=second.id)
    witness = next(d for c in result["contexts"] for d in c["differ"] if c["word"] + [d["input"]] == WORD)
    matched = replay.replay(project, witness["candidate"])
    assert matched["status"] == "reproduced"
    assert [(r["adapter_id"], r["mapper_id"], r["observed"]) for r in matched["runs"]] == [
        (first.params["adapter_id"], first.params["mapper_id"], ["original:red"]),
        (second.params["adapter_id"], second.params["mapper_id"], ["second:blue gloss"]),
    ]
    assert snapshot.is_file()
    assert project.adapter_id == second.params["adapter_id"] and project.mapper_id == active_mapper
    assert project.input_abstraction().partition == {}


def test_comparison_of_different_bounds_keeps_the_context_without_a_candidate(project, paint):
    # Learn two copies of the same adapter with different bounds and check the synthetic difference stays model-only.
    adapter, finish = paint
    project.add_scenarios([{"inputs": WORD * 2}])
    first = _learn(project, oracle="scenarios", bounds=[{"up": WORD, "max": 1}])
    adapter.write_text(PAINT + "\n# Same actions and outputs.\n")
    project.set_input_adapter(adapter, {"finish": str(finish)})
    second = _learn(project, oracle="scenarios")

    result = _tool(project, model, "check_model", kind="equivalent", job_id=first.id, other_job=second.id)
    witness = next(d for c in result["contexts"] for d in c["differ"] if d["output_a"] == "(bounded)")
    assert witness["output_b"] == "original:red"
    assert "candidate" not in witness and project.candidates.all() == []


@pytest.mark.parametrize("operation", ["replay", "record"])
def test_legacy_comparison_with_different_replay_words_cannot_confirm(project, paint, operation):
    # Reject an older candidate with unequal projected words before replaying or recording it.
    job = _learn(project)
    short = replay.expected_run(job.params, WORD, ["original:red"])
    long = replay.expected_run(job.params, WORD * 2, ["original:red"] * 2)
    candidate = project.candidates.add("check_model:equivalent", "old comparison", [short, long],
                                       job_ids=[job.id], status="reproduced")
    count = project.store.counts()["queries"]
    with pytest.raises(ValueError, match="differing outputs on the same replay word"):
        if operation == "replay":
            replay.replay(project, candidate["id"])
        else:
            project.record_finding(None, candidate=candidate)
    assert project.store.counts()["queries"] == count and project.findings() == []


def test_legacy_job_context_preserves_candidate_identity_and_decision(project, tmp_path, paint):
    job = _learn(project)
    cid = _witness(project, job)
    old = project.candidates.get(cid)
    project.candidates.update(cid, expect=_legacy(old["expect"]), status="recorded", finding="f1")
    _mapper(project, tmp_path, "current")
    project.set_partition(BLUE, reason="select blue")

    assert _witness(project, job) == cid
    match = replay.replay(project, cid)
    assert match["status"] == "recorded" and match["runs"][0]["matches"]
    assert project.candidates.get(cid)["finding"] == "f1"


@pytest.mark.parametrize("legacy", [False, True])
def test_renaming_an_unused_input_group_preserves_candidate_identity(project, paint, legacy):
    first = _learn(project)
    cid = _witness(project, first)
    project.set_partition({"paint": {"selected": RED["paint"]["selected"], "renamed": RED["paint"]["other"]}},
                          reason="rename the unused group")
    second = _learn(project)
    fields = {"status": "recorded", "finding": "f1"}
    if legacy:
        fields.update(expect=_legacy(project.candidates.get(cid)["expect"]), job_ids=[first.id, second.id])
    project.candidates.update(cid, **fields)

    assert _witness(project, second) == cid
    result = replay.replay(project, cid)
    assert result["status"] == "recorded" and result["runs"][0]["matches"]
    assert project.candidates.get(cid)["job_ids"] == [first.id, second.id]


def test_legacy_property_recovers_context_and_concrete_steps_from_its_run(project, tmp_path, paint):
    job = _learn(project, properties=[{"kind": "never", "name": "paint", "target": TARGET}])
    violation = job.violations["paint"]
    cid = violation["candidate"]
    old = project.candidates.get(cid)
    assert old["expect"][0]["steps"] == [["paint", {"color": "red"}]]
    project.candidates.update(cid, job_ids=[], expect=_legacy(old["expect"]))
    _mapper(project, tmp_path, "current")
    project.set_partition(BLUE, reason="select blue")

    match = replay.replay(project, cid)
    assert match["status"] == "reproduced" and match["runs"][0]["matches"]
    saved = project.candidates.get(cid)["expect"][0]
    assert saved["mapper_id"] == job.params["mapper_id"] and saved["steps"] == old["expect"][0]["steps"]


@pytest.mark.parametrize("change", ["mapper", "groups"])
def test_ambiguous_legacy_context_leaves_the_verdict_untouched(project, tmp_path, paint, change):
    first = _learn(project)
    if change == "mapper":
        _mapper(project, tmp_path, "second")
        reason = "ambiguous mapper context"
    else:
        project.set_partition(BLUE, reason="select blue")
        reason = "ambiguous input groups"
    second = _learn(project)
    kept = replay.expected_run(first.params, WORD, ["original:red"])
    legacy = project.candidates.add("check_model:never", "old witness", _legacy([kept]),
                                    job_ids=[first.id, second.id])
    count = project.store.counts()["queries"]

    with pytest.raises(ValueError, match=reason):
        replay.replay(project, legacy["id"])

    assert project.candidates.get(legacy["id"]) == legacy
    assert project.store.counts()["queries"] == count
    new = project.candidates.add("check_model:never", "saved witness", [kept], job_ids=[first.id])
    changed = replay.expected_run(second.params, WORD, ["original:red"])
    another = project.candidates.add("check_model:never", "another witness", [changed], job_ids=[second.id])
    assert len({legacy["id"], new["id"], another["id"]}) == 3


def test_legacy_replay_rejects_a_concrete_choice_from_the_wrong_group(project, paint):
    job = _learn(project)
    expect = replay.expected_run(job.params, WORD, ["original:red"])
    old = _legacy([expect])
    old[0]["steps"] = [["paint", {"color": "blue"}]]
    candidate = project.candidates.add("check_model:never", "old witness", old, job_ids=[job.id])
    count = project.store.counts()["queries"]

    with pytest.raises(ValueError, match="do not match the saved input groups"):
        replay.replay(project, candidate["id"])

    assert project.candidates.get(candidate["id"]) == candidate
    assert project.store.counts()["queries"] == count


def test_fuzz_candidate_reuses_recorded_value_and_mapper(project, tmp_path, paint):
    job = _learn(project)
    observed = project.execute([("paint", {"color": "red"})], purpose="fuzz", values=[{"color": "purple"}])
    group = {"param": "color", "class": "red", "example": {"word": WORD, "value": "purple",
                                                             "run_ids": [observed["run_id"]]}}
    cid = replay.from_fuzz_group(project, job.id, "deviation", group)
    _mapper(project, tmp_path, "current")
    project.set_partition(BLUE, reason="select blue")

    result = replay.replay(project, cid)
    assert result["status"] == "reproduced" and result["runs"][0]["observed"] == ["original:purple"]
    record = project.store.run(result["runs"][0]["run_id"])
    assert record["status"] == "fuzz"
    assert record["steps"][0]["values"] == {"color": "purple"}
