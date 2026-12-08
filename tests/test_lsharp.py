"""L# runs on otchri's SUL (its adaptive queries included) and learns what KV learns."""

import json

import pytest
from conftest import wait_job
from test_parallel_terminal import _conn

from otchri.learning.jobs import Jobs, ProjectSUL


@pytest.mark.parametrize("terminal", [False, True])
def test_lsharp_learns_the_same_model_as_kv(project, tmp_path, terminal, monkeypatch):
    adaptive = []
    original = ProjectSUL.adaptive_query
    monkeypatch.setattr(ProjectSUL, "adaptive_query",
                        lambda self, word, ads: adaptive.append(1) or original(self, word, ads))
    _conn(project, tmp_path, terminal=terminal)
    models = {}
    for algorithm in ("kv", "lsharp"):
        job = Jobs(project).start(algorithm=algorithm, walks_per_state=20, seed=3)
        st = wait_job(job)
        assert st["status"] == "done", st
        models[algorithm] = job.model
    assert adaptive, "L# made no adaptive query"  # its default separation rule (ADS) uses them
    assert len(models["kv"]["states"]) == len(models["lsharp"]["states"])
    assert sorted(json.dumps(t, sort_keys=True) for t in models["kv"]["transitions"]) == sorted(
        json.dumps(t, sort_keys=True) for t in models["lsharp"]["transitions"])
