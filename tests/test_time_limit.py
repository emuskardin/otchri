"""A job's time limit: running out during the last equivalence check keeps the hypothesis, as likely final."""

import pytest
from conftest import load_conn as _conn
from conftest import wait_job

from otchri.learning import jobs as jobs_module
from otchri.learning.jobs import Jobs


def test_time_running_out_in_the_last_check_keeps_the_model(project, tmp_path):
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


def test_time_running_out_while_refining_is_not_final(project, tmp_path, monkeypatch):
    _conn(project, tmp_path, terminal=False)
    job = Jobs(project).start(walks_per_state=20, time_limit_s=0.001)
    st = wait_job(job)
    assert st["status"] == "time_limit"
    assert st["time_limit"]["likely_final"] is False and job.model is None


def test_a_hypothesis_with_too_few_tests_is_not_called_final(project, tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_module, "LIKELY_FINAL_MIN_TESTS", 10**9)
    _conn(project, tmp_path, terminal=False)
    st = wait_job(Jobs(project).start(walks_per_state=100_000, seed=3, time_limit_s=1.5), timeout=60)
    assert st["status"] == "time_limit"
    assert st["time_limit"]["phase"] == "equivalence" and not st["time_limit"]["likely_final"]
    assert "use it with care" in st["time_limit"]["note"]


def test_time_limit_must_be_positive(project, tmp_path):
    _conn(project, tmp_path, terminal=False)
    with pytest.raises(ValueError, match="time_limit_s"):
        Jobs(project).start(time_limit_s=0)
