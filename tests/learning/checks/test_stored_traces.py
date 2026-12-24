"""A finished model agrees with every stored trace, also those the learner and the random tests never ask for."""

import pytest
from conftest import load_counter, mealy, wait_experiment

from otchri.analysis.model import model_from_dict, run
from otchri.core.obstree import ObservationTree
from otchri.learning.checks.pipeline import Stop
from otchri.learning.experiments import experiment as experiment_module
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.learning.system.oracles import RequiredThenRandomEqOracle

SMALL = {"walks_per_state": 1, "walk_len": 2, "stop_on_counter": False}  # too few tests to find the counter's cap


def _predicted(experiment, word):
    return [step["output"] for step in run(experiment.model, word)["steps"]]


@pytest.mark.parametrize("algorithm", ["kv", "lsharp"])
def test_stored_trace_refutes_a_hypothesis_the_tests_accept(project, tmp_path, algorithm):
    # Store a query that shows a counter's cap, learn with few tests, and verify that the model reproduces the query.
    load_counter(project, tmp_path, limit=8)
    word = ["inc"] * 10 + ["dec"] * 9  # only the last dec fails, and only if the cap is in the model
    query_id = project.query_sul(word)["query_id"]
    observed = list(project.view().queries[0].outputs)
    assert observed[-2:] == ["ok", "no"]

    experiment = ExperimentRegistry(project).start(algorithm=algorithm, **SMALL)
    status = wait_experiment(experiment)
    assert status["status"] == "done", status
    assert _predicted(experiment, word) == observed
    assert status["counterexamples_by_oracle"]["stored trace"] >= 1
    assert query_id in {event.get("query_id") for event in experiment.events if event["type"] == "counterexample"}


def test_new_evidence_keeps_a_repeated_experiment_cheap(project, tmp_path):
    # Repeat an experiment after storing a contradicting query: the new model has it, and a third experiment with the
    # same tests finds every answer in the store.
    load_counter(project, tmp_path, limit=8)
    budget = {"walks_per_state": 10, "walk_len": 2, "stop_on_counter": False}
    first = ExperimentRegistry(project).start(**budget)
    assert wait_experiment(first)["system_queries"] > 0
    word = ["inc"] * 10 + ["dec"] * 9
    observed = project.map_raws([step["raw"] for step in project.query_sul(word)["steps"]])
    assert _predicted(first, word) != observed
    again = ExperimentRegistry(project).start(**budget)
    assert wait_experiment(again)["counterexamples_by_oracle"]["stored trace"] >= 1
    assert _predicted(again, word) == observed
    assert wait_experiment(ExperimentRegistry(project).start(**budget))["system_queries"] == 0


def test_time_limit_does_not_call_a_contradicted_model_final(project, tmp_path, monkeypatch):
    # The time runs out during the equivalence tests, before the comparison with the stored traces: the report makes
    # that comparison and does not call the model final.
    load_counter(project, tmp_path, limit=8)
    query_id = project.query_sul(["inc"] * 10 + ["dec"] * 9)["query_id"]

    def out_of_time(self, hypothesis):
        raise Stop("time_limit")

    monkeypatch.setattr(RequiredThenRandomEqOracle, "find_cex", out_of_time)
    experiment = ExperimentRegistry(project).start(**SMALL, likely_final_factor=0, likely_final_min_tests=0)
    report = wait_experiment(experiment)["time_limit"]
    assert report["phase"] == "equivalence"
    assert not report["likely_final"] and report["contradicting_query"] == query_id
    assert experiment.model is None


def test_a_contradicted_model_is_learned_again_from_what_is_known(project, tmp_path, monkeypatch):
    # The stored traces are compared with the model AALpy returns. A contradiction starts AALpy again; the
    # counterexamples found before are tested first, so the hypotheses that led there cost no new query.
    load_counter(project, tmp_path, limit=8)
    project.query_sul(["inc"] * 10 + ["dec"] * 9)
    calls, run_kv = [], experiment_module.ALGORITHMS["kv"]

    def learn(*args, **kwargs):
        calls.append(experiment.counts["queries"])
        return run_kv(*args, **kwargs)

    monkeypatch.setitem(experiment_module.ALGORITHMS, "kv", learn)
    with project.target.lock:  # the experiment waits for its name
        experiment = ExperimentRegistry(project).start(walks_per_state=10, walk_len=2, stop_on_counter=False)
    status = wait_experiment(experiment)
    assert status["status"] == "done", status
    refuted = [e["round"] for e in experiment.events if e["type"] == "counterexample" and e["oracle"] == "stored trace"]
    assert refuted and len(calls) >= 2
    rounds = {e["round"]: e["ran"] for e in experiment.events if e["type"] == "checks"}
    for r in refuted:
        assert list(rounds[r])[-2:] == ["equivalence_tests", "stored_traces"]
        assert rounds[r]["stored_traces"] == {"outcome": "counterexample", "queries": 0}
        again = rounds[r + 1]["equivalence_tests"]
        assert again["outcome"] == "counterexample" and again["queries"] == 0


def test_stored_trace_is_used_up_to_the_bound(project, tmp_path):
    # Store a query that exceeds the bound, whose last output contradicts the bounded model, and verify learning ends.
    load_counter(project, tmp_path)
    word = ["inc", "inc", "dec", "dec", "dec", "inc", "inc", "inc", "inc"]
    project.query_sul(word)
    experiment = ExperimentRegistry(project).start(bounds=[{"up": ["inc"], "down": ["dec"], "max": 3}],
                                                   walks_per_state=30, walk_len=6)
    assert wait_experiment(experiment)["status"] == "done"
    assert _predicted(experiment, word) == ["ok"] * 4 + ["no"] + ["ok"] * 3 + ["(bounded)"]


def test_refute_returns_the_shortest_contradiction():
    # Disagree with a one-state model at two depths and verify that the shorter word and its query are returned.
    tree = ObservationTree()
    tree.insert(["a", "a", "a"], ["x", "x", "y"], query_id=1)
    tree.insert(["b", "a"], ["x", "y"], query_id=2)
    always_x = model_from_dict(mealy("s0", [("s0", "a", "x", "s0"), ("s0", "b", "x", "s0")]))
    assert tree.refute(always_x.initial_state) == (("b", "a"), 2)
    assert ObservationTree().refute(always_x.initial_state) is None
