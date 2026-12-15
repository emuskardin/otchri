"""A finished model agrees with every stored trace, also those the learner and the random tests never ask for."""

import pytest
from conftest import load_counter, mealy, wait_job

from otchri.analysis.model import model_from_dict, run
from otchri.core.obstree import ObservationTree
from otchri.learning.checks.pipeline import Stop
from otchri.learning.jobs import progress as status
from otchri.learning.jobs.registry import JobRegistry
from otchri.learning.system.sul import ProjectSUL

SMALL = {"walks_per_state": 1, "walk_len": 2, "stop_on_counter": False}  # too few tests to find the counter's cap


def _predicted(job, word):
    return [step["output"] for step in run(job.model, word)["steps"]]


@pytest.mark.parametrize("algorithm", ["kv", "lsharp"])
def test_stored_trace_refutes_a_hypothesis_the_tests_accept(project, tmp_path, algorithm):
    # Store a run that shows a counter's cap, learn with few tests, and verify that the model reproduces the run.
    load_counter(project, tmp_path, limit=8)
    word = ["inc"] * 10 + ["dec"] * 9  # only the last dec fails, and only if the cap is in the model
    run_id = project.run_word(word)["run_id"]
    observed = list(project.view().runs[0].outputs)
    assert observed[-2:] == ["ok", "no"]

    job = JobRegistry(project).start(algorithm=algorithm, **SMALL)
    status = wait_job(job)
    assert status["status"] == "done", status
    assert _predicted(job, word) == observed
    assert status["counterexamples_by_oracle"]["stored trace"] >= 1
    assert run_id in {event.get("run_id") for event in job.events if event["type"] == "counterexample"}


def test_new_evidence_keeps_a_repeated_job_cheap(project, tmp_path):
    # Repeat a job after storing a contradicting run: earlier tests come from the store, only new states are tested.
    load_counter(project, tmp_path, limit=8)
    budget = {"walks_per_state": 10, "walk_len": 2, "stop_on_counter": False}
    first = JobRegistry(project).start(**budget)
    first_queries = wait_job(first)["system_queries"]
    word = ["inc"] * 10 + ["dec"] * 9
    observed = project.map_raws([step["raw"] for step in project.run_word(word)["steps"]])
    assert _predicted(first, word) != observed
    again = JobRegistry(project).start(**budget)
    sources = wait_job(again)["counterexamples_by_oracle"]
    assert _predicted(again, word) == observed and sources["stored trace"] >= 1
    repeated = [e["cex"] for e in again.events if e["type"] == "counterexample"][:sources["random_w"]]
    assert repeated[0] == next(e["cex"] for e in first.events if e["type"] == "counterexample")
    third = wait_job(JobRegistry(project).start(**budget))
    assert third["system_queries"] < first_queries / 4


def test_time_limit_does_not_call_a_contradicted_model_final(project, tmp_path, monkeypatch):
    # Run out of time after enough passing tests while a stored run contradicts the hypothesis.
    load_counter(project, tmp_path, limit=8)
    run_id = project.run_word(["inc"] * 10 + ["dec"] * 9)["run_id"]
    monkeypatch.setattr(status, "LIKELY_FINAL_MIN_TESTS", 0)
    monkeypatch.setattr(status, "LIKELY_FINAL_FACTOR", 0)
    refute = ProjectSUL.refute

    def out_of_time(self, hypothesis):
        monkeypatch.setattr(ProjectSUL, "refute", refute)
        raise Stop("time_limit")

    monkeypatch.setattr(ProjectSUL, "refute", out_of_time)
    job = JobRegistry(project).start(**SMALL)
    report = wait_job(job)["time_limit"]
    assert not report["likely_final"] and report["contradicting_run"] == run_id
    assert job.model is None


def test_stored_trace_is_used_up_to_the_bound(project, tmp_path):
    # Store a run that exceeds the bound, whose last output contradicts the bounded model, and verify learning ends.
    load_counter(project, tmp_path)
    word = ["inc", "inc", "dec", "dec", "dec", "inc", "inc", "inc", "inc"]
    project.run_word(word)
    job = JobRegistry(project).start(bounds=[{"up": ["inc"], "down": ["dec"], "max": 3}],
                                     walks_per_state=30, walk_len=6)
    assert wait_job(job)["status"] == "done"
    assert _predicted(job, word) == ["ok"] * 4 + ["no"] + ["ok"] * 3 + ["(bounded)"]


def test_refute_returns_the_shortest_contradiction():
    # Disagree with a one-state model at two depths and verify that the shorter word and its run are returned.
    tree = ObservationTree()
    tree.insert(["a", "a", "a"], ["x", "x", "y"], run_id=1)
    tree.insert(["b", "a"], ["x", "y"], run_id=2)
    always_x = model_from_dict(mealy("s0", [("s0", "a", "x", "s0"), ("s0", "b", "x", "s0")]))
    assert tree.refute(always_x.initial_state) == (("b", "a"), 2)
    assert ObservationTree().refute(always_x.initial_state) is None
