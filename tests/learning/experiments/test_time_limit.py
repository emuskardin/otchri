"""An experiment's time limit: running out during the last equivalence check keeps the hypothesis, as likely final."""

import time
from types import SimpleNamespace

import pytest
from conftest import call_tools, wait_experiment
from conftest import load_conn as _conn

from otchri.learning.experiments.experiment import Experiment
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.learning.system import parallel, sul
from otchri.learning.system.oracles import RequiredThenRandomEqOracle
from otchri.learning.system.sul import RecordingSUL


def _expire_after_equivalence_tests(monkeypatch, passes, *, states=None):
    """Let the time run out once a hypothesis (of this many states, if given) has passed this many tests."""
    run_batch = RequiredThenRandomEqOracle.run_batch
    passed = 0

    def run(oracle):
        nonlocal passed
        tests, passed_before = len(oracle.batch), passed
        passed = 0  # unless this batch passes
        run_batch(oracle)
        if states is None or len(oracle.hypothesis.states) == states:
            passed = passed_before + tests
            if passed == passes:
                for worker in oracle.suls:
                    worker.deadline = 0.0

    monkeypatch.setattr(RequiredThenRandomEqOracle, "run_batch", run)


def test_time_running_out_in_the_last_check_keeps_the_model(project, tmp_path, monkeypatch):
    # Expire the final equivalence check and verify the likely-final model survives worker and tree cleanup.
    _conn(project, tmp_path, terminal=False)
    full = wait_experiment(ExperimentRegistry(project).start(walks_per_state=20, seed=3))
    assert full["status"] == "done"
    _expire_after_equivalence_tests(monkeypatch, 30, states=full["hypothesis_states"])
    experiment = ExperimentRegistry(project).start(walks_per_state=30, seed=3, time_limit_s=30)
    st = wait_experiment(experiment, timeout=60)
    assert st["status"] == "time_limit", st
    report = st["time_limit"]
    assert report["phase"] == "equivalence" and report["likely_final"], report
    assert report["equivalence_tests"]["passed"] == 30
    assert report["equivalence_tests"]["passed"] > report["longest_earlier_search"]
    assert st["hypothesis_states"] == full["hypothesis_states"]
    assert experiment.latest_model["transitions"] == experiment.model["transitions"]
    assert experiment._sul is None
    assert st["model_status"]["inspectable"] and st["model_status"]["eligible_for_verification"]
    assert not st["model_status"]["checks_completed"]
    assert st["phases"][-1]["phase"] == "equivalence"  # the report compares with the stored traces outside a phase


def test_a_check_on_a_cut_short_model_names_it_provisional(project, tmp_path, monkeypatch):
    # Compare a model cut short by the time limit with a finished one, and verify only the cut one is named.
    _conn(project, tmp_path, terminal=False)
    full = ExperimentRegistry(project).start(walks_per_state=20, seed=3)
    done = wait_experiment(full)
    _expire_after_equivalence_tests(monkeypatch, 30, states=done["hypothesis_states"])
    cut = ExperimentRegistry(project).start(walks_per_state=30, seed=3, time_limit_s=30)
    assert wait_experiment(cut, timeout=60)["status"] == "time_limit"
    compared, checked = call_tools(project, [
        ("compare_models", {"experiment_ids": [full.id, cut.id]}),
        ("check_model", {"kind": "never", "experiment_id": full.id, "target": "nothing matches this"})])
    assert compared.structured_content["provisional"] == [{"experiment_id": cut.id, "status": "time_limit",
                                                           "likely_final": True}]
    assert "provisional" not in checked.structured_content


def test_time_running_out_while_refining_is_not_final(project, tmp_path, monkeypatch):
    # Give learning a negligible time limit and verify the interrupted experiment has no final model.
    _conn(project, tmp_path, terminal=False)
    experiment = ExperimentRegistry(project).start(walks_per_state=20, time_limit_s=0.001)
    st = wait_experiment(experiment)
    assert st["status"] == "time_limit"
    assert st["time_limit"]["likely_final"] is False and experiment.model is None


def test_a_hypothesis_with_too_few_tests_is_not_called_final(project, tmp_path, monkeypatch):
    # Expire the check before it reaches the usual confidence threshold.
    _conn(project, tmp_path, terminal=False)
    _expire_after_equivalence_tests(monkeypatch, 1)
    st = wait_experiment(ExperimentRegistry(project).start(walks_per_state=20, seed=3, time_limit_s=30), timeout=60)
    assert st["status"] == "time_limit"
    assert st["time_limit"]["phase"] == "equivalence" and not st["time_limit"]["likely_final"]
    assert st["time_limit"]["equivalence_tests"]["passed"] == 1
    assert "use it with care" in st["time_limit"]["note"]


def test_a_parallel_batch_cut_off_by_the_time_limit_counts_no_test(project, tmp_path, monkeypatch):
    # Two workers pass a batch of two tests. In the second batch one worker runs out of time: the query of the other one
    # is stored, but no test of that batch counts as compared.
    _conn(project, tmp_path, terminal=False)
    experiments = ExperimentRegistry(project)
    source = experiments.start(alphabet=["hello", "data"], walks_per_state=10)
    assert wait_experiment(source)["status"] == "done"
    interrupted, later = ("hello",) * 20, ("data",) * 20
    assert all(project.view().tree.lookup(word) is None for word in (interrupted, later))
    words = [("hello",), ("data",), interrupted, later]
    project.add_scenarios([{"inputs": list(word)} for word in words])
    monkeypatch.setattr(parallel, "check", lambda *args, **kwargs: {"ok": True, "workers": 2})
    query = RecordingSUL.query

    def run_until_timeout(sul, word):
        if word == interrupted:
            sul.pre()
            sul.step("hello")
            sul.deadline = 0.0
            sul.step("hello")
        return query(sul, word)

    monkeypatch.setattr(RecordingSUL, "query", run_until_timeout)
    experiment = experiments.start(verify=source.id, workers=2, oracle="scenarios", time_limit_s=30,
                                   likely_final_min_tests=3)
    status = wait_experiment(experiment)

    assert status["status"] == "time_limit", status
    assert status["system_queries_by_purpose"] == {"equivalence": {"queries": 2, "steps": len(later) + 1}}
    assert status["system_queries"] == 2 and status["reused_from_store"] == 2
    tests = {"completed": 2, "passed": 2, "planned": 4}
    assert status["time_limit"]["phase"] == "equivalence"
    assert status["time_limit"]["equivalence_tests"] == tests
    assert status["time_limit"]["likely_final"] is False
    assert status["model_status"] == {"inspectable": True, "eligible_for_verification": False,
                                      "checks_completed": False, "oracle_comparisons": tests}
    assert status["phases"][-1]["oracle_passes"] == 2
    assert status["checks_per_learning_round"][1]["equivalence_tests"] == "stop: time_limit, 2 queries"
    assert ExperimentRegistry(project).get(experiment.id).status_dict()["model_status"] == status["model_status"]


def test_time_limit_must_be_positive(project, tmp_path):
    # Pass a zero time limit and verify experiment startup rejects it.
    _conn(project, tmp_path, terminal=False)
    with pytest.raises(ValueError, match="time_limit_s"):
        ExperimentRegistry(project).start(time_limit_s=0)


@pytest.mark.parametrize(("oracle", "planned"), [
    ("scenarios", 2),
    ("random_w", 15),
    ("combined", 15 + 2),
])
def test_planned_tests_reflect_the_selected_oracle(project, oracle, planned):
    # Check the planned test totals for scenario-only, Random-W, and combined experiments.
    experiment = Experiment(project, {"oracle": oracle, "walks_per_state": 5, "scenarios": [["a"], ["b"]]})
    assert experiment._planned_tests(states=3) == planned


def test_planned_tests_leave_out_walks_earlier_rounds_ran(project, tmp_path):
    # Random-W refutes two hypotheses; walks already run from an access word are not repeated, nor planned.
    _conn(project, tmp_path)
    # a seed with two refutations
    status = wait_experiment(ExperimentRegistry(project).start(walks_per_state=20, seed=4))
    assert status["counterexamples_by_oracle"] == {"random_w": 2} and status["hypothesis_states"] == 3
    tests = status["model_status"]["oracle_comparisons"]
    assert tests["completed"] == tests["passed"] == tests["planned"] < 20 * 3


def test_a_clock_that_jumps_does_not_use_up_the_time_limit(project, tmp_path, monkeypatch):
    # The wall clock is an hour ahead at every deadline check, as after a laptop slept: the experiment still finishes.
    _conn(project, tmp_path)
    monkeypatch.setattr(sul, "time", SimpleNamespace(time=lambda: time.time() + 3600, monotonic=time.monotonic))
    experiment = ExperimentRegistry(project).start(walks_per_state=5, time_limit_s=60)
    assert wait_experiment(experiment)["status"] == "done"
