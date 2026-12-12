"""A job's time limit: running out during the last equivalence check keeps the hypothesis, as likely final."""

import random
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from aalpy.automata import MealyMachine
from conftest import load_conn as _conn
from conftest import wait_job

from otchri.core.project import BudgetExceeded
from otchri.learning import jobs as jobs_module
from otchri.learning.jobs import Job, Jobs, ProjectSUL, Stop
from otchri.learning.oracles import DEFAULT_WALKS_PER_SCENARIO, RandomW


def test_time_running_out_in_the_last_check_keeps_the_model(project, tmp_path):
    # Expire the final equivalence check and verify the likely-final model survives worker and tree cleanup.
    _conn(project, tmp_path, terminal=False)
    full = wait_job(Jobs(project).start(walks_per_state=20, seed=3))
    assert full["status"] == "done"
    # the same job with a far bigger last check, cut short; traces of the first job are reused
    job = Jobs(project).start(walks_per_state=100_000, seed=3, time_limit_s=3)
    st = wait_job(job, timeout=60)
    assert st["status"] == "time_limit", st
    report = st["time_limit"]
    assert report["phase"] == "equivalence" and report["likely_final"], report
    assert report["equivalence_tests"]["passed"] > report["longest_earlier_search"]
    assert st["hypothesis_states"] == full["hypothesis_states"]
    assert job.latest_model["transitions"] == job.model["transitions"]
    assert job._sul is None


def test_time_running_out_while_refining_is_not_final(project, tmp_path, monkeypatch):
    # Give learning a negligible time limit and verify the interrupted job has no final model.
    _conn(project, tmp_path, terminal=False)
    job = Jobs(project).start(walks_per_state=20, time_limit_s=0.001)
    st = wait_job(job)
    assert st["status"] == "time_limit"
    assert st["time_limit"]["likely_final"] is False and job.model is None


def test_a_hypothesis_with_too_few_tests_is_not_called_final(project, tmp_path, monkeypatch):
    # Raise the confidence threshold and verify a timed-out equivalence check reports insufficient coverage.
    monkeypatch.setattr(jobs_module, "LIKELY_FINAL_MIN_TESTS", 10**9)
    _conn(project, tmp_path, terminal=False)
    st = wait_job(Jobs(project).start(walks_per_state=100_000, seed=3, time_limit_s=1.5), timeout=60)
    assert st["status"] == "time_limit"
    assert st["time_limit"]["phase"] == "equivalence" and not st["time_limit"]["likely_final"]
    assert "use it with care" in st["time_limit"]["note"]


def test_time_limit_must_be_positive(project, tmp_path):
    # Pass a zero time limit and verify job startup rejects it.
    _conn(project, tmp_path, terminal=False)
    with pytest.raises(ValueError, match="time_limit_s"):
        Jobs(project).start(time_limit_s=0)


@pytest.mark.parametrize(("oracle", "planned"), [
    ("scenarios", 2),
    ("random_w", 15),
    ("combined", 15 + 2 * (1 + DEFAULT_WALKS_PER_SCENARIO)),
])
def test_planned_tests_reflect_the_selected_oracle(project, oracle, planned):
    # Check the planned test totals for scenario-only, Random-W, and combined jobs.
    job = Job(project, {"oracle": oracle, "walks_per_state": 5, "scenarios": [["a"], ["b"]]})
    assert job._planned_tests(states=3) == planned


@pytest.mark.parametrize("cached", [False, True])
def test_random_w_stops_at_the_first_differing_output(project, tmp_path, cached):
    # Verify Random-W returns the same shortest mismatch from live and cached observations.
    _conn(project, tmp_path, terminal=False)
    word = ("bye", "bye", "bye")
    if cached:
        project.run_word(list(word))
    job = Job(project, {})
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
    job = Job(project, {})
    alphabet = ["hello", "bye"]
    sul = ProjectSUL(project, project.view(alphabet), job.stop_event, 10, random.Random(0), job.counts)
    sul.hosts = [None] * 3
    dispatched = []

    def execute(word, _host, expected, _steps, **_kw):
        dispatched.append(word)
        return expected

    monkeypatch.setattr(sul, "execute", execute)
    oracle = RandomW(alphabet, sul, walks_per_state=1, walk_len=1, rng=random.Random(0))

    def hypothesis(closed_hello):
        model = MealyMachine.from_state_setup({
            "initial": {"hello": ("HELLO", "greeted"), "bye": ("BYE", "closed")},
            "greeted": {"hello": ("HELLO", "greeted"), "bye": ("BYE", "closed")},
            "closed": {"hello": (closed_hello, "closed"), "bye": ("NO_CONN", "closed")},
        })
        model.characterization_set = [("hello",)]
        return model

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
