"""Learning jobs: parameter checks, and that every job ends with a status and keeps what the system answered."""

import pytest
from conftest import CONN_MAPPER, load_conn, wait_job
from test_input_refinement import MAPPER, VAULT

from otchri.core.project import BudgetExceeded
from otchri.learning import jobs as jobs_module
from otchri.learning import parallel
from otchri.learning.jobs import Jobs, model_to_dict
from otchri.learning.refine import volatility


@pytest.mark.parametrize(("kwargs", "match"), [
    ({"algorithm": "lstar"}, "algorithm must be"),
    ({"oracle": "magic"}, "oracle must be"),
    ({"alphabet": ["hello", "fly"]}, r"unknown inputs \['fly'\]"),
    ({"walk_len": 0}, "walk_len must be at least 1"),
    ({"walks_per_state": -1}, "walks_per_state must be at least 0"),
    ({"max_states": 0}, "max_states must be at least 1"),
    ({"max_outputs": 0}, "max_outputs must be at least 1"),
])
def test_bad_parameters_are_refused_before_the_job_starts(project, tmp_path, kwargs, match):
    load_conn(project, tmp_path)
    jobs = Jobs(project)
    with pytest.raises(ValueError, match=match):
        jobs.start(**kwargs)
    assert jobs.jobs == {}


def test_job_lookup(project, tmp_path):
    jobs = Jobs(project)
    with pytest.raises(ValueError, match="no learning job yet"):
        jobs.get()
    load_conn(project, tmp_path)
    job = jobs.start(walks_per_state=5)
    wait_job(job)
    assert jobs.get() is job and jobs.get(job.id) is job
    with pytest.raises(ValueError, match="no job job_nope"):
        jobs.get("job_nope")


def test_a_failure_while_reporting_still_ends_the_job(project, tmp_path, monkeypatch):
    load_conn(project, tmp_path, reopens=True)
    project.run_word(["bye", "data", "hello"])  # a stored terminal violation: the job stops at once

    def broken(*args):
        raise RuntimeError("report failed")

    monkeypatch.setattr(jobs_module, "terminal_report", broken)
    job = Jobs(project).start()
    job.thread.join(timeout=30)
    assert not job.thread.is_alive()
    assert job.status == "failed" and job.error == "RuntimeError: report failed"
    Jobs(project).ensure_idle()  # the target is free again


def test_running_out_of_budget_while_checking_interference(project, tmp_path, monkeypatch):
    """The interference check re-runs the conflict's word; without budget left the job stops, it does not hang."""
    from test_parallel_terminal import _vault

    def no_budget(*args):
        raise BudgetExceeded("query budget exhausted")

    _vault(project, tmp_path, shared=True)
    monkeypatch.setattr(parallel, "check", lambda *a, **k: {"ok": True, "workers": 4})  # a check that missed it
    monkeypatch.setattr(parallel, "confirm", no_budget)
    st = wait_job(Jobs(project).start(walks_per_state=40, workers=4))
    assert st["status"] == "stopped" and st["error"] == "query budget exhausted"


def test_a_mapper_failure_keeps_the_run_for_a_fixed_mapper(project, tmp_path):
    load_conn(project, tmp_path, terminal=False)
    (tmp_path / "strict.py").write_text(CONN_MAPPER.replace("raw['msg']", "{'HELLO': 'HELLO'}[raw['msg']]"))
    project.set_mapper(tmp_path / "strict.py")  # fails on everything but HELLO
    st = wait_job(Jobs(project).start(walks_per_state=5))
    assert st["status"] == "failed" and "abstract() failed" in st["error"]
    runs = project.store.list_runs(limit=1)
    assert runs[0]["status"] == "complete"  # the system answered: only the mapper failed
    project.set_mapper(tmp_path / "mapper.py")
    assert runs[0]["run_id"] in [r.trace.run_id for r in project.view().runs]


def test_volatility_repeats_the_same_concrete_steps(project, tmp_path):
    """A coarse input stands for classes that behave differently; that is not noise between identical runs."""
    (tmp_path / "vault.py").write_text(VAULT)
    (tmp_path / "mapper.py").write_text(MAPPER)
    project.load_adapter(tmp_path / "vault.py")
    project.set_mapper(tmp_path / "mapper.py")
    report = volatility(project, ["open", "take"], repeats=10)
    assert all(step["volatile"] == {} for step in report["steps"])
    assert report["mapper_stable"]
    classes = {project.store.run(r)["steps"][0]["params"]["code"] for r in report["run_ids"]}
    assert len(classes) == 1


def test_volatility_reports_a_failing_run(project, tmp_path):
    (tmp_path / "vault.py").write_text(VAULT.replace("return {\"ok\": self.open_}", "raise KeyError('x')"))
    project.load_adapter(tmp_path / "vault.py")
    report = volatility(project, ["take"])
    assert "KeyError" in report["error"] and len(report["run_ids"]) == 3


def test_model_to_dict_names_states_in_breadth_first_order():
    from aalpy.automata import MealyMachine, MealyState

    s0, s1, s2 = MealyState("a"), MealyState("b"), MealyState("c")
    for s, (x, y) in ((s0, (s0, s1)), (s1, (s2, s0)), (s2, (s2, s2))):
        s.transitions.update({"x": x, "y": y})
        s.output_fun.update({"x": "0", "y": "1"})
    model = model_to_dict(MealyMachine(s0, [s0, s1, s2]))
    assert model["initial"] == "s0" and model["inputs"] == ["x", "y"]
    assert [(st["id"], st["access"]) for st in model["states"]] == [("s0", []), ("s1", ["y"]), ("s2", ["y", "x"])]
    assert {"src": "s1", "input": "y", "output": "1", "dst": "s0"} in model["transitions"]
