"""A finished model agrees with every stored trace, also those the learner and the random tests never ask for."""

import pytest
from conftest import load_counter, mealy, wait_job

from otchri.analysis.model import model_from_dict, run
from otchri.core.obstree import ObservationTree
from otchri.learning.checks.equivalence import Equivalence
from otchri.learning.checks.pipeline import Stop
from otchri.learning.jobs.registry import JobRegistry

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
    # Repeat a job after storing a contradicting run: the stored traces refute first, earlier tests come from the
    # store, and a third job is answered almost entirely from it.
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
    assert next(e["oracle"] for e in again.events if e["type"] == "counterexample") == "stored trace"
    third = wait_job(JobRegistry(project).start(**budget))
    assert third["system_queries"] < first_queries / 4


def test_time_limit_does_not_call_a_contradicted_model_final(project, tmp_path, monkeypatch):
    # A run stored after the stored-traces check passed (a parallel test cut off by the time limit is run but not
    # compared) contradicts the hypothesis: the report compares again and does not call the model final.
    load_counter(project, tmp_path, limit=8)
    run_id = project.run_word(["inc"] * 10 + ["dec"] * 9)["run_id"]
    refute = ObservationTree.refute

    def not_yet(self, initial_state):  # the stored-traces check before the tests sees nothing
        monkeypatch.setattr(ObservationTree, "refute", refute)
        return None

    def out_of_time(self, hypothesis):
        raise Stop("time_limit")

    monkeypatch.setattr(ObservationTree, "refute", not_yet)
    monkeypatch.setattr(Equivalence, "find_cex", out_of_time)
    job = JobRegistry(project).start(**SMALL, likely_final_factor=0, likely_final_min_tests=0)
    report = wait_job(job)["time_limit"]
    assert report["phase"] == "equivalence"
    assert not report["likely_final"] and report["contradicting_run"] == run_id
    assert job.model is None


def test_a_stored_trace_refutes_before_any_equivalence_test(project, tmp_path):
    # The stored traces are compared first: a hypothesis a stored run contradicts costs no equivalence test.
    load_counter(project, tmp_path, limit=8)
    project.run_word(["inc"] * 10 + ["dec"] * 9)
    job = JobRegistry(project).start(**SMALL)
    st = wait_job(job)
    assert st["status"] == "done", st
    refuted = [e["round"] for e in job.events if e["type"] == "counterexample" and e["oracle"] == "stored trace"]
    assert refuted
    rounds = {e["round"]: e["ran"] for e in job.events if e["type"] == "checks"}
    for r in refuted:
        assert list(rounds[r])[-1] == "stored_traces" and "equivalence_tests" not in rounds[r]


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
