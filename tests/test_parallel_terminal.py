"""Terminal outputs (the mapper's TERMINAL) and parallel adapter workers, with their independence checks."""

import json
import textwrap

import pytest
from conftest import wait_job

from otchri.core.store import INTERFERED
from otchri.learning import jobs as jobs_module
from otchri.learning import parallel
from otchri.learning.jobs import Jobs

# A connection: hello greets, data is answered once greeted, bye closes it. After a close nothing answers, unless
# REOPENS, in which case hello opens it again (so "closed" is not terminal).
CONN = textwrap.dedent("""
    from otchri.adapter import Adapter, action

    REOPENS = {reopens}

    class Conn(Adapter):
        def reset(self):
            self.greeted, self.closed = False, False

        def _closed(self):
            return {{"no_conn": True}}

        @action()
        def hello(self):
            if self.closed and not REOPENS:
                return self._closed()
            self.closed, self.greeted = False, True
            return {{"msg": "HELLO"}}

        @action()
        def data(self):
            if self.closed:
                return self._closed()
            return {{"msg": "DATA" if self.greeted else "ERR"}}

        @action()
        def bye(self):
            if self.closed:
                return self._closed()
            self.closed = True
            return {{"msg": "BYE"}}
""")

CONN_MAPPER = "def abstract(raw):\n    return 'NO_CONN' if raw.get('no_conn') else raw['msg']\n"


def _conn(project, tmp_path, *, reopens=False, terminal=True):
    (tmp_path / "conn.py").write_text(CONN.format(reopens=reopens))
    project.load_adapter(tmp_path / "conn.py")
    mapper = CONN_MAPPER + ("TERMINAL = {'NO_CONN'}\n" if terminal else "")
    (tmp_path / "mapper.py").write_text(mapper)
    return project.set_mapper(tmp_path / "mapper.py")


def _transitions(transitions):
    return sorted(json.dumps(t, sort_keys=True) for t in transitions)


def test_lookup_fills_past_a_terminal_output():
    from otchri.core.obstree import ObservationTree

    tree = ObservationTree()
    tree.insert(["a", "b"], ["x", "END"])
    assert tree.lookup(["a", "b", "a", "a"]) is None
    assert tree.lookup(["a", "b", "a", "a"], frozenset({"END"})) == ["x", "END", "END", "END"]
    assert tree.lookup(["b"], frozenset({"END"})) is None
    tree.insert(["a", "b", "a"], ["x", "END", "y"], run_id=7)
    assert tree.terminal_violations(frozenset({"END"}))[0]["observed"] == "y"


def test_terminal_outputs_skip_dead_steps_and_learn_the_same_model(tmp_path):
    from otchri.core.project import Project

    models, counts = {}, {}
    for terminal in (False, True):
        project = Project(tmp_path / f"p{terminal}", step_timeout=2.0, reset_timeout=5.0)
        summary = _conn(project, tmp_path, terminal=terminal)
        assert ("terminal" in summary) == terminal
        st = wait_job(Jobs(project).start(walks_per_state=20, seed=3))
        assert st["status"] == "done", st
        models[terminal] = st["hypothesis_states"]
        counts[terminal] = (st["system_steps"], st["steps_skipped_after_terminal"])
        project.close()
    assert models[True] == models[False]
    assert counts[False][1] == 0
    assert counts[True][1] > 0 and counts[True][0] < counts[False][0]


def test_a_wrong_terminal_declaration_is_caught_while_learning(project, tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_module, "TERMINAL_CHECK_EVERY", 1)  # every query that reaches NO_CONN runs on
    _conn(project, tmp_path, reopens=True)
    st = wait_job(Jobs(project).start(walks_per_state=20))
    assert st["status"] == "needs_refinement"
    report = st["refinement_report"]
    assert report["kind"] == "terminal_violation" and report["terminal"] == "NO_CONN"
    assert report["observed"] != "NO_CONN" and "TERMINAL" in report["next"]


def test_a_stored_violation_stops_before_learning(project, tmp_path):
    summary = _conn(project, tmp_path, reopens=True)
    assert summary["terminal"]["violations"] == 0
    project.run_word(["bye", "data", "hello"])
    assert project.view().summary(terminal=project.terminal_outputs())["terminal"]["violations"] == 1
    st = wait_job(Jobs(project).start())
    assert st["refinement_report"]["kind"] == "terminal_violation"
    assert st["refinement_report"]["inputs"] == ["bye", "data", "hello"]


# The vault keeps its state either in the adapter (one per worker: independent) or in a file all workers share.
VAULT = textwrap.dedent("""
    from pathlib import Path
    from otchri.adapter import Adapter, action

    class Vault(Adapter):
        def setup(self):
            shared = self.config.get("shared")
            self.file = Path(shared) if shared else None
            self.mem = "closed"

        def _get(self):
            return self.file.read_text() if self.file else self.mem

        def _set(self, v):
            if self.file:
                self.file.write_text(v)
            else:
                self.mem = v

        def reset(self):
            self._set("closed")

        @action()
        def open(self):
            self._set("open")
            return "ok"

        @action()
        def take(self):
            return "ok" if self._get() == "open" else "no"

        @action()
        def close(self):
            self._set("closed")
            return "ok"
""")


def _vault(project, tmp_path, shared=False):
    (tmp_path / "vault.py").write_text(VAULT)
    project.load_adapter(tmp_path / "vault.py", {"shared": str(tmp_path / "state")} if shared else {})
    (tmp_path / "m.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_mapper(tmp_path / "m.py")


def test_independent_workers_learn_the_same_model(project, tmp_path):
    _vault(project, tmp_path)
    jobs = Jobs(project)
    one = wait_job(jobs.start(walks_per_state=30))
    three = wait_job(jobs.start(walks_per_state=30, workers=3, seed=2))
    assert one["status"] == three["status"] == "done"
    assert three["parallel"]["workers"] == 3 and three["parallel"]["independence"]["ok"]
    assert _transitions(jobs.get(three["job_id"]).model["transitions"]) == _transitions(
        jobs.get(one["job_id"]).model["transitions"])
    again = wait_job(jobs.start(workers=2, seed=4))  # checked before for as many workers or more: not again
    assert again["parallel"]["independence"]["checked"].startswith("earlier")


def test_shared_state_fails_the_independence_check_and_learns_on_one_worker(project, tmp_path):
    _vault(project, tmp_path, shared=True)
    st = wait_job(Jobs(project).start(walks_per_state=30, workers=4))
    assert st["status"] == "done"
    par = st["parallel"]
    assert par["workers"] == 1 and par["requested"] == 4
    assert not par["independence"]["ok"] and par["independence"]["differences"]
    assert "self.worker" in par["independence"]["next"]
    interfered = [r for r in project.store.list_runs(limit=1000) if r["status"] == INTERFERED]
    assert interfered and all(r["purpose"] == "independence" for r in interfered)
    assert len(project.view().conflicts) == 0  # interfered runs are not evidence


def test_interference_during_learning_stops_the_job(project, tmp_path, monkeypatch):
    _vault(project, tmp_path, shared=True)
    monkeypatch.setattr(parallel, "check", lambda *a, **k: {"ok": True, "workers": 4})  # a check that missed it
    st = wait_job(Jobs(project).start(walks_per_state=40, workers=4))
    assert st["status"] == "needs_refinement", st
    report = st["refinement_report"]
    assert report["kind"] == "interference"
    assert project.store.run(report["parallel_run"]["run_id"])["status"] == INTERFERED
    assert len(project.view().conflicts) == 0
    assert project.store.get_meta("independence")[project.adapter_id]["ok"] is False


def test_workers_out_of_range(project, tmp_path):
    _vault(project, tmp_path)
    with pytest.raises(ValueError, match="workers"):
        Jobs(project).start(workers=0)
