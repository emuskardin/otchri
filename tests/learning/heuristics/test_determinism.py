"""A conflict whose runs used the same concrete inputs is replayed: modelling problem, system nondeterminism, or a
run that does not recur."""

import textwrap
import threading

import pytest
from conftest import CONN, load_conn, wait_job

from otchri.core.project import Run
from otchri.core.store import COMPLETE, NOT_REPRODUCED
from otchri.learning.jobs.registry import JobRegistry

# What `go` answers is decided by SCRIPT, indexed by how many resets this adapter process has seen, so
# each test controls exactly which runs disagree (the adapter process lives across resets, as a target would).
SCRIPTED = textwrap.dedent("""
    import uuid
    from otchri.adapter import Adapter, action

    SCRIPT = {script!r}

    class Scripted(Adapter):
        resets = -1

        def reset(self):
            Scripted.resets += 1

        @action()
        def prefix(self):
            return {{"msg": "ready", "id": uuid.uuid4().hex}}

        @action()
        def go(self):
            out = SCRIPT[Scripted.resets % len(SCRIPT)]
            if out is None:
                raise RuntimeError("replay failed in adapter")
            return {{"msg": out, "id": uuid.uuid4().hex}}
""")

MSG = "def abstract(raw):\n    return raw['msg']\n"
EVERYTHING = "import json\ndef abstract(raw):\n    return json.dumps(raw, sort_keys=True)\n"


def _setup(project, tmp_path, script, mapper):
    (tmp_path / "scripted.py").write_text(SCRIPTED.format(script=script))
    project.load_adapter(tmp_path / "scripted.py")
    (tmp_path / "mapper.py").write_text(mapper)
    project.set_mapper(tmp_path / "mapper.py")


def _seed_conflict(project, script, tmp_path, mapper=MSG, inputs=("go",)):
    _setup(project, tmp_path, script, mapper)
    return [project.run_word(list(inputs))["run_id"] for _ in range(2)]


def _conflict(project, script, tmp_path, mapper=MSG, inputs=("go",)):
    """Record two disagreeing runs and read the learning job's refinement report."""
    _seed_conflict(project, script, tmp_path, mapper, inputs)
    jobs = JobRegistry(project)
    st = wait_job(jobs.start(walks_per_state=2, walk_len=2))
    assert st["status"] == "needs_refinement", st
    report = st["refinement_report"]
    assert report["kind"] == "conflict"
    return jobs, report


def test_volatile_value_is_modelling(project, tmp_path):
    # The mapper keeps a fresh id: every run differs, and the report points at the id, not at the target.
    _, report = _conflict(project, ["A"], tmp_path, mapper=EVERYTHING)
    assert report["cause"] == "nondeterministic" and report["lean"] == "modelling"
    check = report["determinism_check"]
    assert check["replays"] == 5 and len(check["outcomes"]) == 7  # each of the 7 runs is its own outcome
    diff = check["first_raw_difference"]
    assert [p["path"] for p in diff["paths"]] == ["id"] and diff["paths"][0]["new_in_every_run"]


def test_recurring_outcomes_point_at_the_system(project, tmp_path):
    # Identical inputs give A or B, again and again: the system chooses, which may be a bug.
    jobs, report = _conflict(project, ["A", "B", "A"], tmp_path)
    assert report["cause"] == "nondeterministic" and report["lean"] == "system"
    check = report["determinism_check"]
    assert sorted(o["outputs"][-1] for o in check["outcomes"]) == ["A", "B"]
    assert sum(o["runs"] for o in check["outcomes"]) == 7 and all(o["replays"] for o in check["outcomes"])
    msg = next(p for p in check["first_raw_difference"]["paths"] if p["path"] == "msg")
    assert msg["distinct_values"] == 2 and not msg["new_in_every_run"]
    assert "record_finding" in report["next"]
    # kept as a reproduced candidate: the rarer outcome, with every run that showed an outcome
    candidate = project.candidates.get(report["candidate"])
    assert candidate["status"] == "reproduced" and candidate["source"] == "nondeterminism"
    assert len(candidate["run_ids"]) == 7

    job = jobs.get()
    runs = [r for r in project.store.list_runs() if r.get("job_id") == job.id]
    status = job.status_dict()
    assert len(runs) == status["system_queries"] == check["replays"]
    assert status["system_runs_by_purpose"] == {"determinism": {"queries": len(runs), "steps": len(runs)}}
    assert [p["phase"] for p in status["phases"]] == ["preflight", "diagnose_conflict"]
    preflight, diagnosis = status["phases"]
    assert preflight["system_queries"] == 0 and diagnosis["system_queries"] == len(runs)
    assert preflight["ended_at"] <= diagnosis["started_at"] <= diagnosis["ended_at"]
    assert JobRegistry(project).get(job.id).status_dict()["system_runs_by_purpose"] == status["system_runs_by_purpose"]


def test_run_that_does_not_recur_is_set_aside(project, tmp_path):
    # Only the second run ever answers B. The replays all answer A, so that run is set aside and learning goes on.
    jobs, report = _conflict(project, ["A", "B"] + ["A"] * 50, tmp_path)
    assert report["cause"] == "not_reproduced"
    check = report["determinism_check"]
    (odd,) = check["not_reproduced"]
    assert check["set_aside"] == [odd]
    assert project.store.run(odd)["status"] == NOT_REPRODUCED
    assert not project.view().conflicts
    st = wait_job(jobs.start(walks_per_state=2, walk_len=2))
    assert st["status"] == "done", st


@pytest.mark.parametrize(("script", "budget", "error"), [
    (["A", "B"], 3, "BudgetExceeded"),
    (["A", "B", "A", None], None, "AdapterError"),
])
def test_incomplete_replay_check_keeps_both_conflicting_runs(project, tmp_path, script, budget, error):
    original = _seed_conflict(project, script, tmp_path)
    if budget is not None:
        project.set_budget(max_queries=budget)

    st = wait_job(JobRegistry(project).start())
    report = st["refinement_report"]
    check = report["determinism_check"]
    assert st["status"] == "needs_refinement" and report["cause"] == "output_or_reset"
    assert check["replays"] == 1 and check["replays_planned"] > 1
    assert error in check["replays_stopped"]
    assert all(project.store.run(i)["status"] == COMPLETE for i in original)
    assert project.view().conflicts


@pytest.mark.parametrize("status", ["stopped", "time_limit"])
def test_job_limits_interrupt_replays_of_a_stored_conflict(project, tmp_path, monkeypatch, status):
    original = _seed_conflict(project, ["A", "B"], tmp_path)
    replay_finished = threading.Event()
    resume = threading.Event()
    original_finish = Run.finish

    def finish(run, error=None):
        run_id = original_finish(run, error)
        if run.purpose == "determinism":
            replay_finished.set()
            assert resume.wait(5)
        return run_id

    monkeypatch.setattr(Run, "finish", finish)
    job = JobRegistry(project).start(time_limit_s=60)
    try:
        assert replay_finished.wait(5)
        if status == "stopped":
            job.stop_event.set()
        else:
            job.deadline = 0
    finally:
        resume.set()

    st = wait_job(job)
    assert st["status"] == status, st
    report = st["time_limit"] if status == "time_limit" else st["refinement_report"]
    assert report["conflict"]["b"]["run_id"] == original[1]
    if status == "time_limit":
        assert report["likely_final"] is False
    assert project.store.counts()["queries"] == 3
    assert all(project.store.run(i)["status"] == COMPLETE for i in original)


def test_conflict_uses_original_symbols_for_an_impure_mapper(project, tmp_path):
    load_conn(project, tmp_path)
    mapper = tmp_path / "impure.py"
    mapper.write_text("calls = 0\ndef abstract(raw):\n    global calls\n    calls += 1\n"
                      "    return 'B' if calls == 2 else 'A'\n")
    project.set_mapper(mapper)
    a, b = [project.run_word(["hello"])["run_id"] for _ in range(2)]

    report = wait_job(JobRegistry(project).start())["refinement_report"]
    assert report["cause"] == "nondeterministic" and report["lean"] == "modelling"
    outcomes = {o["outputs"][0]: o["run_ids"] for o in report["determinism_check"]["outcomes"]}
    assert a in outcomes["A"] and outcomes["B"] == [b]
    assert report["determinism_check"]["first_raw_difference"] is None
    assert project.store.run(b)["status"] == COMPLETE


def test_earlier_ignored_noise_does_not_explain_recurring_outputs(project, tmp_path):
    _, report = _conflict(project, ["A", "B"], tmp_path, inputs=("prefix", "go"))
    assert report["cause"] == "nondeterministic" and report["lean"] == "system"
    difference = report["determinism_check"]["first_raw_difference"]
    assert difference["step"] == 1 and any(path["path"] == "msg" for path in difference["paths"])


def test_inherited_disagreement_withdraws_only_the_inherited_trace(project, tmp_path):
    load_conn(project, tmp_path)
    parent = project.adapter_id
    stale = project.run_word(["hello", "data"])["run_id"]
    matching = project.run_word(["hello"])["run_id"]
    revision = tmp_path / "revised.py"
    revision.write_text(CONN.format(reopens=False).replace('"DATA" if', '"CHANGED" if'))
    inherited = project.load_adapter(revision, same_as=parent, sample=1)["same_as"]
    assert inherited["ok"] and inherited["inherited_traces"] == 2
    project.run_word(["hello", "data"])

    jobs = JobRegistry(project)
    report = wait_job(jobs.start())["refinement_report"]
    assert report["cause"] == "inherited_evidence_mismatch"
    assert report["determinism_check"]["inherited_run"] == {"run_id": stale, "adapter_id": parent, "excluded": True}
    view = project.view()
    assert not view.conflicts
    eligible = {r.trace.run_id for r in view.runs}
    assert stale not in eligible and matching in eligible
    assert stale in {t.run_id for t in project.store.traces(parent, mapper=project.mapper_id)}
    assert wait_job(jobs.start())["status"] == "done"


def test_different_parameter_classes_are_not_replayed(project, tmp_path):
    # A conflict between parameter classes is the input abstraction's: no replays, no new cause.
    (tmp_path / "param.py").write_text(textwrap.dedent("""
        from otchri.adapter import Adapter, action

        class Param(Adapter):
            def reset(self):
                pass

            @action(params={"n": {"small": 1, "big": 100}})
            def go(self, n):
                return {"msg": "big" if n > 10 else "small"}
    """))
    project.load_adapter(tmp_path / "param.py")
    (tmp_path / "mapper.py").write_text(MSG)
    project.set_mapper(tmp_path / "mapper.py")
    project.run_word(["go(n=small)"])
    project.run_word(["go(n=big)"])
    st = wait_job(JobRegistry(project).start(walks_per_state=2, walk_len=2))
    report = st["refinement_report"]
    assert report["cause"] == "input" and "determinism_check" not in report
