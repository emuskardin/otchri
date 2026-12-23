"""A conflict's runs are replayed with their own concrete inputs: parameter classes that behave differently, a
modelling problem, system nondeterminism, or a run that does not recur."""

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

# The same target with a parameter that `go` ignores: both classes get the answer SCRIPT has for the run.
SCRIPTED_PARAM = SCRIPTED.replace("@action()\n    def go(self):",
                                  '@action(params={{"n": {{"small": 1, "big": 100}}}})\n    def go(self, n):')

MSG = "def abstract(raw):\n    return raw['msg']\n"
EVERYTHING = "import json\ndef abstract(raw):\n    return json.dumps(raw, sort_keys=True)\n"


def _setup(project, tmp_path, script, mapper, source=SCRIPTED):
    (tmp_path / "scripted.py").write_text(source.format(script=script))
    project.set_input_adapter(tmp_path / "scripted.py")
    (tmp_path / "mapper.py").write_text(mapper)
    project.set_output_mapper(tmp_path / "mapper.py")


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
    assert check["replays"] == 6 and len(check["outcomes"]) == 8  # each of the 8 runs is its own outcome
    diff = check["first_raw_difference"]
    assert [p["path"] for p in diff["paths"]] == ["id"] and diff["paths"][0]["new_in_every_run"]


def test_recurring_outcomes_point_at_the_system(project, tmp_path):
    # Identical inputs give A or B, again and again: the system chooses, which may be a bug.
    jobs, report = _conflict(project, ["A", "B", "A"], tmp_path)
    assert report["cause"] == "nondeterministic" and report["lean"] == "system"
    check = report["determinism_check"]
    assert sorted(o["outputs"][-1] for o in check["outcomes"]) == ["A", "B"]
    assert sum(o["runs"] for o in check["outcomes"]) == 8 and all(o["replays"] for o in check["outcomes"])
    msg = next(p for p in check["first_raw_difference"]["paths"] if p["path"] == "msg")
    assert msg["distinct_values"] == 2 and not msg["new_in_every_run"]
    assert "record_finding" in report["next"]
    # kept as a reproduced candidate: the rarer outcome, with every run that showed an outcome
    candidate = project.candidates.get(report["candidate"])
    assert candidate["status"] == "reproduced" and candidate["source"] == "nondeterminism"
    assert len(candidate["run_ids"]) == 8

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


def test_an_older_run_that_does_not_recur_may_mean_a_changed_target(project, tmp_path):
    # The target answered B when the first run was stored and answers A ever since. The report says that the target may
    # have changed, and what to do then.
    _, report = _conflict(project, ["B"] + ["A"] * 50, tmp_path)
    assert report["cause"] == "not_reproduced" and "changed since" in report["explanation"]
    assert "If the target changed" in report["next"] and "without same_as" in report["next"]


def test_a_run_of_the_job_that_does_not_recur_is_not_blamed_on_a_changed_target(project, tmp_path):
    # The job itself made the only run that answered B, moments before the replays: no change of the target explains it.
    _setup(project, tmp_path, ["A", "A", "B"] + ["A"] * 50, MSG)
    report = wait_job(JobRegistry(project).start(walks_per_state=5, walk_len=3))["refinement_report"]
    assert report["cause"] == "not_reproduced"
    assert "changed" not in report["explanation"] + report["next"] and "Restart learning" in report["next"]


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
    project.set_output_mapper(mapper)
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
    inherited = project.set_input_adapter(revision, same_as=parent, sample=1)["same_as"]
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


def _load_param(project, tmp_path):
    """Load a deterministic target whose two parameter classes behave differently."""
    (tmp_path / "param.py").write_text(textwrap.dedent("""
        from otchri.adapter import Adapter, action

        class Param(Adapter):
            def reset(self):
                pass

            @action(params={"n": {"small": 1, "big": 100}})
            def go(self, n):
                return {"msg": "big" if n > 10 else "small"}
    """))
    project.set_input_adapter(tmp_path / "param.py")
    (tmp_path / "mapper.py").write_text(MSG)
    project.set_output_mapper(tmp_path / "mapper.py")


def _learn_after(project, words):
    """Run each word once, then learn ``go``: the registry and the refinement report."""
    for word in words:
        project.run_word([word])
    jobs = JobRegistry(project)
    st = wait_job(jobs.start(alphabet=["go"], walks_per_state=2, walk_len=2))
    assert st["status"] == "needs_refinement", st
    assert st["refinement_report"]["kind"] == "conflict"
    return jobs, st["refinement_report"]


def test_classes_that_behave_differently_are_the_cause_once_both_runs_repeat(project, tmp_path):
    # Each class always gets its own answer: both runs are replayed six times, repeat, and the classes are blamed.
    _load_param(project, tmp_path)
    _, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["cause"] == "input" and report["parameter_classes_differ"][0]["input"] == "go"
    assert report["determinism_check"] == {"replays": 12, "replays_planned": 12}
    assert "candidate" not in report
    assert project.store.counts()["queries"] == 2 + 12


def test_replays_cut_short_leave_the_cause_of_different_classes_open(project, tmp_path):
    # The budget ends during the second run's replays: the report still names the classes, and says what is unproven.
    _load_param(project, tmp_path)
    project.set_budget(max_queries=2 + 6 + 1)
    _, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["cause"] == "input" and "not ruled out" in report["explanation"]
    check = report["determinism_check"]
    assert check["replays"] == 7 and check["replays_planned"] == 12 and "BudgetExceeded" in check["replays_stopped"]
    assert project.view().conflicts


def test_a_class_conflict_without_budget_for_replays_still_says_how_to_split(project, tmp_path):
    # No query is left: the split needs none, so the report keeps that advice next to how to finish the check.
    _load_param(project, tmp_path)
    project.set_budget(max_queries=2)
    _, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["determinism_check"]["replays"] == 0 and report["cause"] == "input"
    assert "input_partitioning(split=...)" in report["next"] and "project budget" in report["next"]


def test_replays_that_already_disagree_clear_the_classes_when_cut_short(project, tmp_path):
    # The target ignores the parameter and answers A, B, A, ... The budget ends after three replays of the first run,
    # which already disagree: the report shows them and does not blame the classes or advise a split.
    _setup(project, tmp_path, ["A", "B"], MSG, source=SCRIPTED_PARAM)
    project.set_budget(max_queries=2 + 3)
    _, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["cause"] == "output_or_reset" and "parameter_classes_differ" not in report
    assert "do not split" in report["explanation"] and "input_partitioning" not in report["next"]
    check = report["determinism_check"]
    assert check["replays"] == 3 and check["replays_planned"] == 12 and check["inputs"] == ["go(n=small)"]
    assert {o["outputs"][-1]: o["replays"] for o in check["outcomes"]} == {"A": 2, "B": 1}


@pytest.mark.parametrize(("status", "reason"), [("stopped", "was stopped"), ("time_limit", "time limit")])
def test_a_job_that_ends_during_the_replays_leaves_the_cause_open(project, tmp_path, monkeypatch, status, reason):
    # End the job after the first replay of a class conflict: its report says what stopped the replays and that the
    # cause is not proven, as when the budget ends.
    _load_param(project, tmp_path)
    for word in ("go(n=small)", "go(n=big)"):
        project.run_word([word])
    started, finish = threading.Event(), Run.finish

    def finish_then_end(run, error=None):
        run_id = finish(run, error)
        if run.purpose == "determinism":
            assert started.wait(5)
            if status == "stopped":
                job.stop_event.set()
            else:
                job.deadline = 0
        return run_id

    monkeypatch.setattr(Run, "finish", finish_then_end)
    job = JobRegistry(project).start(alphabet=["go"], time_limit_s=60)
    started.set()
    st = wait_job(job)
    assert st["status"] == status, st
    conflict = (st["time_limit"] if status == "time_limit" else st["refinement_report"])["conflict"]
    assert reason in conflict["determinism_check"]["replays_stopped"]
    assert conflict["determinism_check"]["replays"] == 1 and "not ruled out" in conflict["explanation"]


@pytest.mark.parametrize("second", ["small", "big"])
def test_nondeterminism_is_found_whatever_classes_the_runs_drew(project, tmp_path, second):
    # The target answers A, B, A, B, ... and ignores the parameter, so the class sent cannot explain the conflict.
    # The report names the system's nondeterminism whether both runs sent the same class or not, with a candidate.
    _setup(project, tmp_path, ["A", "B"], MSG, source=SCRIPTED_PARAM)
    _, report = _learn_after(project, ["go(n=small)", f"go(n={second})"])
    assert {report["a"]["symbol"], report["b"]["symbol"]} == {"A", "B"}
    assert report["cause"] == "nondeterministic" and report["lean"] == "system"
    assert "parameter_classes_differ" not in report
    check = report["determinism_check"]
    assert sorted(o["outputs"][-1] for o in check["outcomes"]) == ["A", "B"]
    assert check["replays"] == 6 and all(o["replays"] for o in check["outcomes"])
    assert project.candidates.get(report["candidate"])["status"] == "reproduced"


def test_a_volatile_value_is_not_blamed_on_different_classes(project, tmp_path):
    # The mapper keeps a fresh id, so the first run already fails to repeat: modelling, after its six replays only.
    _setup(project, tmp_path, ["A"], EVERYTHING, source=SCRIPTED_PARAM)
    _, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["cause"] == "nondeterministic" and report["lean"] == "modelling"
    check = report["determinism_check"]
    assert check["replays"] == 6 and check["inputs"] == ["go(n=small)"]
    assert [p["path"] for p in check["first_raw_difference"]["paths"]] == ["id"]


def test_a_run_of_another_class_that_does_not_recur_is_set_aside(project, tmp_path):
    # Only the second run, the only one with its class, ever answers B. Its replays all answer A, so that run is set
    # aside and learning goes on with one input for both classes.
    _setup(project, tmp_path, ["A", "B"] + ["A"] * 50, MSG, source=SCRIPTED_PARAM)
    jobs, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["cause"] == "not_reproduced"
    check = report["determinism_check"]
    (odd,) = check["not_reproduced"]
    assert check["inputs"] == ["go(n=big)"] and project.store.run(odd)["status"] == NOT_REPRODUCED
    assert not project.view().conflicts
    st = wait_job(jobs.start(alphabet=["go"], walks_per_state=2, walk_len=2))
    assert st["status"] == "done", st
