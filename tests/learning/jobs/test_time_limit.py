"""A job's time limit: running out during the last equivalence check keeps the hypothesis, as likely final."""

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from aalpy.automata import MealyMachine
from conftest import call_tools, wait_job
from conftest import load_conn as _conn

from otchri.core.project import BudgetExceeded, Run
from otchri.learning.checks.pipeline import Stop
from otchri.learning.jobs.job import LearningJob
from otchri.learning.jobs.registry import JobRegistry
from otchri.learning.system import parallel, sul
from otchri.learning.system.oracles import DEFAULT_WALKS_PER_SCENARIO, RandomW
from otchri.learning.system.sul import ProjectSUL


def _expire_after_equivalence_tests(monkeypatch, passes, *, states=None):
    check_batch = ProjectSUL.check_batch
    completed = 0

    def check(sul, batch, hypothesis):
        nonlocal completed
        if states is not None and len(hypothesis.states) != states:
            return check_batch(sul, batch, hypothesis)
        if completed >= passes:
            sul.deadline = 0.0
        found, skipped = check_batch(sul, batch, hypothesis)
        completed = 0 if found else completed + len(batch) - skipped
        return found, skipped

    monkeypatch.setattr(ProjectSUL, "check_batch", check)


def test_time_running_out_in_the_last_check_keeps_the_model(project, tmp_path, monkeypatch):
    # Expire the final equivalence check and verify the likely-final model survives worker and tree cleanup.
    _conn(project, tmp_path, terminal=False)
    full = wait_job(JobRegistry(project).start(walks_per_state=20, seed=3))
    assert full["status"] == "done"
    _expire_after_equivalence_tests(monkeypatch, 30, states=full["hypothesis_states"])
    job = JobRegistry(project).start(walks_per_state=30, seed=3, time_limit_s=30)
    st = wait_job(job, timeout=60)
    assert st["status"] == "time_limit", st
    report = st["time_limit"]
    assert report["phase"] == "equivalence" and report["likely_final"], report
    assert report["equivalence_tests"]["passed"] == 30
    assert report["equivalence_tests"]["passed"] > report["longest_earlier_search"]
    assert st["hypothesis_states"] == full["hypothesis_states"]
    assert job.latest_model["transitions"] == job.model["transitions"]
    assert job._sul is None
    assert st["model_status"]["inspectable"] and st["model_status"]["eligible_for_verification"]
    assert not st["model_status"]["checks_completed"]
    assert st["phases"][-1]["phase"] == "equivalence"  # the report compares with the stored traces outside a phase


def test_a_check_on_a_cut_short_model_names_it_provisional(project, tmp_path, monkeypatch):
    # Compare a model cut short by the time limit with a finished one, and verify only the cut one is named.
    _conn(project, tmp_path, terminal=False)
    full = JobRegistry(project).start(walks_per_state=20, seed=3)
    done = wait_job(full)
    _expire_after_equivalence_tests(monkeypatch, 30, states=done["hypothesis_states"])
    cut = JobRegistry(project).start(walks_per_state=30, seed=3, time_limit_s=30)
    assert wait_job(cut, timeout=60)["status"] == "time_limit"
    compared, checked = call_tools(project, [
        ("check_model", {"kind": "equivalent", "job_id": full.id, "other_job": cut.id}),
        ("check_model", {"kind": "never", "job_id": full.id, "target": "nothing matches this"})])
    assert compared.structured_content["provisional"] == [{"job_id": cut.id, "status": "time_limit",
                                                           "likely_final": True}]
    assert "provisional" not in checked.structured_content


def test_time_running_out_while_refining_is_not_final(project, tmp_path, monkeypatch):
    # Give learning a negligible time limit and verify the interrupted job has no final model.
    _conn(project, tmp_path, terminal=False)
    job = JobRegistry(project).start(walks_per_state=20, time_limit_s=0.001)
    st = wait_job(job)
    assert st["status"] == "time_limit"
    assert st["time_limit"]["likely_final"] is False and job.model is None


def test_a_hypothesis_with_too_few_tests_is_not_called_final(project, tmp_path, monkeypatch):
    # Expire the check before it reaches the usual confidence threshold.
    _conn(project, tmp_path, terminal=False)
    _expire_after_equivalence_tests(monkeypatch, 1)
    st = wait_job(JobRegistry(project).start(walks_per_state=20, seed=3, time_limit_s=30), timeout=60)
    assert st["status"] == "time_limit"
    assert st["time_limit"]["phase"] == "equivalence" and not st["time_limit"]["likely_final"]
    assert st["time_limit"]["equivalence_tests"]["passed"] == 1
    assert "use it with care" in st["time_limit"]["note"]


def test_timeout_counts_only_the_compared_prefix_of_a_parallel_batch(project, tmp_path, monkeypatch):
    _conn(project, tmp_path, terminal=False)
    jobs = JobRegistry(project)
    source = jobs.start(alphabet=["hello", "data"], walks_per_state=10)
    assert wait_job(source)["status"] == "done"
    cached = ("hello", "data")
    interrupted, later = ("hello",) * 20, ("data",) * 20
    project.run_word(list(cached))
    assert all(project.view().tree.lookup(word) is None for word in (interrupted, later))
    project.add_scenarios([{"inputs": list(word)} for word in (cached, interrupted, later)])
    monkeypatch.setattr(parallel, "check", lambda *args, **kwargs: {"ok": True, "workers": 3})
    execute = ProjectSUL.execute

    def run_until_timeout(sul, word, host=None, *args, **kwargs):
        if word == interrupted:
            with Run(sul.project, sul.purpose, host, job_id=sul.job_id, worker=host.worker) as run:
                run.reset(required_steps=1)
                run.step("hello", {})
                raise Stop("time_limit")
        return execute(sul, word, host, *args, **kwargs)

    monkeypatch.setattr(ProjectSUL, "execute", run_until_timeout)
    job = jobs.start(verify=source.id, workers=3, oracle="scenarios", time_limit_s=30, likely_final_min_tests=2)
    status = wait_job(job)

    assert status["status"] == "time_limit", status
    assert status["system_runs_by_purpose"] == {"equivalence": {"queries": 2, "steps": len(later) + 1}}
    assert status["system_queries"] == 2 and status["reused_from_store"] == 1
    tests = {"completed": 1, "passed": 1, "planned": 3}
    assert status["time_limit"]["phase"] == "equivalence"
    assert status["time_limit"]["equivalence_tests"] == tests
    assert status["time_limit"]["likely_final"] is False
    assert status["model_status"] == {"inspectable": True, "eligible_for_verification": False,
                                      "checks_completed": False, "oracle_comparisons": tests}
    assert status["phases"][-1]["oracle_passes"] == 1
    assert status["checks_per_round"][1]["equivalence_tests"] == "stop: time_limit, 2 queries"
    assert JobRegistry(project).get(job.id).status_dict()["model_status"] == status["model_status"]


def test_time_limit_must_be_positive(project, tmp_path):
    # Pass a zero time limit and verify job startup rejects it.
    _conn(project, tmp_path, terminal=False)
    with pytest.raises(ValueError, match="time_limit_s"):
        JobRegistry(project).start(time_limit_s=0)


@pytest.mark.parametrize(("oracle", "planned"), [
    ("scenarios", 2),
    ("random_w", 15),
    ("combined", 15 + 2 * (1 + DEFAULT_WALKS_PER_SCENARIO)),
])
def test_planned_tests_reflect_the_selected_oracle(project, oracle, planned):
    # Check the planned test totals for scenario-only, Random-W, and combined jobs.
    job = LearningJob(project, {"oracle": oracle, "walks_per_state": 5, "scenarios": [["a"], ["b"]]})
    assert job._planned_tests(states=3) == planned


def test_planned_tests_leave_out_walks_earlier_rounds_ran(project, tmp_path):
    # Random-W refutes two hypotheses; walks already run from an access word are not repeated, nor planned.
    _conn(project, tmp_path)
    status = wait_job(JobRegistry(project).start(walks_per_state=20, seed=4))  # a seed with two refutations
    assert status["counterexamples_by_oracle"] == {"random_w": 2} and status["hypothesis_states"] == 3
    tests = status["model_status"]["oracle_comparisons"]
    assert tests["completed"] == tests["passed"] == tests["planned"] < 20 * 3


@pytest.mark.parametrize("cached", [False, True])
def test_random_w_stops_at_the_first_differing_output(project, tmp_path, cached):
    # Verify Random-W returns the same shortest mismatch from live and cached observations.
    _conn(project, tmp_path, terminal=False)
    word = ("bye", "bye", "bye")
    if cached:
        project.run_word(list(word))
    job = LearningJob(project, {})
    sul = ProjectSUL(project, project.view(["bye"]), job.stop_event, 10, random.Random(0), job.counts)
    hypothesis = MealyMachine.from_state_setup({"s0": {"bye": ("BYE", "s0")}})
    hypothesis.characterization_set = [word[1:]]
    oracle = RandomW(["bye"], sul, walks_per_state=1, walk_len=1, rng=random.Random(3))

    assert oracle.find_cex(hypothesis) == word[:2]
    assert [trace.actions for trace in project.store.traces(project.adapter_id)] == [word if cached else word[:2]]
    assert job.counts["reused"] == int(cached)
    assert job.counts["steps"] == (0 if cached else 2)


def test_random_w_keeps_skipped_walks_available_for_the_next_hypothesis(project, tmp_path, monkeypatch):
    # Refute the first hypothesis from cache and verify the next one still checks both skipped access words.
    _conn(project, tmp_path, terminal=False)
    project.run_word(["bye", "hello"])
    job = LearningJob(project, {})
    alphabet = ["hello", "bye"]
    sul = ProjectSUL(project, project.view(alphabet), job.stop_event, 10, random.Random(0), job.counts)
    sul.hosts = [None] * 3
    dispatched = []

    def execute(word, _host, expected, _steps, **_kw):
        dispatched.append(word)
        return expected

    monkeypatch.setattr(sul, "execute", execute)
    oracle = RandomW(alphabet, sul, walks_per_state=1, walk_len=1, rng=random.Random(9))  # bye, hello in batch 1

    def hypothesis(closed_hello):
        return MealyMachine.from_state_setup({
            "initial": {"hello": ("HELLO", "greeted"), "bye": ("BYE", "closed")},
            "greeted": {"hello": ("HELLO", "greeted"), "bye": ("BYE", "closed")},
            "closed": {"hello": (closed_hello, "closed"), "bye": ("NO_CONN", "closed")},
        })

    with ThreadPoolExecutor(max_workers=3) as sul.pool:
        assert oracle.find_cex(hypothesis("wrong")) == ("bye", "hello")
        assert dispatched == []
        assert oracle.native.freq_dict == {(): 1, ("hello",): 0, ("bye",): 0}
        assert oracle.find_cex(hypothesis("NO_CONN")) is None

    assert sorted(word[:1] for word in dispatched) == [("bye",), ("hello",)]
    assert oracle.native.freq_dict == {(): 1, ("hello",): 1, ("bye",): 1}


@pytest.mark.parametrize(("error", "last_error", "refinement"), [
    (BudgetExceeded("later query exceeded its budget"), None, None),
    (Stop("time_limit"), None, None),
    (Stop("conflict"), None, "conflict"),
    (Stop("terminal_violation"), None, "terminal_violation"),
    (Stop("terminal_violation"), Stop("conflict"), "conflict"),
])
def test_equivalence_batch_preserves_earlier_counterexamples_and_live_refinement(
    project, tmp_path, monkeypatch, error, last_error, refinement,
):
    # Inject later worker errors and verify ordered counterexamples and priority for refinement conflicts.
    _conn(project, tmp_path, terminal=False)
    sul = ProjectSUL(project, project.view(), threading.Event(), 10, random.Random(0), {"reused": 0})
    sul.hosts = [None] * 3
    hypothesis = MealyMachine.from_state_setup({
        "s0": {"hello": ("wrong", "s0"), "data": ("ERR", "s0"), "bye": ("BYE", "s0")},
    })

    def execute(word, _host, expected, _steps, **_kw):
        if word == ("hello",):
            return ["HELLO"]
        if word == ("data",):
            raise error
        if word == ("bye",) and last_error is not None:
            raise last_error
        return expected

    monkeypatch.setattr(sul, "execute", execute)
    with ThreadPoolExecutor(max_workers=3) as sul.pool:
        tests = [("hello",), ("data",), ("bye",)]
        if refinement:
            with pytest.raises(Stop) as exc_info:
                sul.first_cex(tests, hypothesis)
            assert exc_info.value.kind == refinement
        else:
            assert sul.first_cex(tests, hypothesis) == (("hello",), ("hello",))


@pytest.mark.parametrize("earlier_output", [None, "ERR", "wrong"])
def test_equivalence_batch_dispatches_only_tests_before_a_cached_mismatch(
    project, tmp_path, monkeypatch, earlier_output,
):
    # Seed a cached mismatch and verify dispatch stops there while any earlier live mismatch still wins.
    _conn(project, tmp_path, terminal=False)
    project.run_word(["hello"])
    sul = ProjectSUL(project, project.view(), threading.Event(), 10, random.Random(0), {"reused": 0})
    hypothesis = MealyMachine.from_state_setup({
        "s0": {"hello": ("wrong", "s0"), "data": ("ERR", "s0"), "bye": ("BYE", "s0")},
    })
    earlier = [] if earlier_output is None else [("data",), ("bye", "data")]
    tests = [*earlier, ("hello",), ("bye",), ("data", "hello")]
    sul.hosts = [None] * len(tests)
    dispatched = []

    def execute(word, host=None, expected=None, steps=None, **_kw):
        dispatched.append(word)
        return [earlier_output] if word == ("data",) else expected

    monkeypatch.setattr(sul, "execute", execute)
    with ThreadPoolExecutor(max_workers=len(tests)) as sul.pool:
        mismatch = ("data",) if earlier_output == "wrong" else ("hello",)
        assert sul.first_cex(tests, hypothesis) == (mismatch, mismatch)
    assert sorted(dispatched) == sorted(earlier)


def test_a_clock_that_jumps_does_not_use_up_the_time_limit(project, tmp_path, monkeypatch):
    # The wall clock is an hour ahead at every deadline check, as after a laptop slept: the job still finishes.
    _conn(project, tmp_path)
    monkeypatch.setattr(sul, "time", SimpleNamespace(time=lambda: time.time() + 3600, monotonic=time.monotonic))
    job = JobRegistry(project).start(walks_per_state=5, time_limit_s=60)
    assert wait_job(job)["status"] == "done"
