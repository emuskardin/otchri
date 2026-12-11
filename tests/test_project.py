"""The project: budgets, scenarios, the abstracted view of stored traces, and adapter versions, on a fast local
target."""

import textwrap

import pytest
from conftest import CONN, load_conn

from otchri.core.project import BudgetExceeded, NoMapper, Project, Run
from otchri.core.store import INTERFERED

# resets fail while the file named in config exists
FLAKY = textwrap.dedent("""
    from pathlib import Path
    from otchri.adapter import Adapter, action

    class Flaky(Adapter):
        def reset(self):
            if Path(self.config["broken"]).exists():
                raise ConnectionError("target down")

        @action()
        def ping(self):
            return "pong"
""")


def test_budget_on_steps_and_wall_time(project, tmp_path):
    load_conn(project, tmp_path)
    with pytest.raises(ValueError, match="unknown budget keys"):
        project.set_budget(max_states=3)
    project.set_budget(max_steps=3)
    project.run_word(["hello", "data"])
    with pytest.raises(BudgetExceeded, match="step budget"):
        project.run_word(["hello", "data"])
    project.run_word(["hello"])  # still fits
    assert project.budget_status()["remaining"] == {"max_steps": 0}
    project.set_budget(max_steps=None, max_wall_s=0)
    assert project.budget_status()["limits"] == {"max_wall_s": 0}
    with pytest.raises(BudgetExceeded, match="wall-time"):
        project.run_word(["hello"])


def test_scenarios_are_deduplicated_and_validated(project, tmp_path):
    load_conn(project, tmp_path)
    assert project.scenarios() == []
    with pytest.raises(ValueError, match="at least one input"):
        project.add_scenarios([{"inputs": []}])
    project.add_scenarios([{"inputs": ["hello", "bye"], "rationale": "close"}])
    out = project.add_scenarios([{"inputs": ["hello", "bye"], "rationale": "again"}, {"inputs": ["data"]}])
    assert out == [{"inputs": ["hello", "bye"], "rationale": "close"}, {"inputs": ["data"], "rationale": ""}]


def test_the_view_picks_up_new_runs_and_drops_discarded_ones(project, tmp_path):
    load_conn(project, tmp_path, terminal=False)
    a = project.run_word(["hello", "data"])["run_id"]
    assert [r.outputs for r in project.view().runs] == [("HELLO", "DATA")]
    b = project.run_word(["data"])["run_id"]
    view = project.view()
    assert [r.trace.run_id for r in view.runs] == [a, b]
    assert view.per_input() == {"hello": ["HELLO"], "data": ["DATA", "ERR"]}
    project.discard_runs([a], INTERFERED)
    assert [r.trace.run_id for r in project.view().runs] == [b]
    assert project.store.run(a)["status"] == INTERFERED  # kept, but no longer evidence


def test_the_view_needs_a_mapper(project, tmp_path):
    (tmp_path / "conn.py").write_text(CONN.format(reopens=False))
    project.load_adapter(tmp_path / "conn.py")
    with pytest.raises(NoMapper):
        project.view()
    assert project.set_mapper(_write(tmp_path, "m.py", "def abstract(raw):\n    return 'x'\n"))["traces"] == 0


def test_a_mapper_without_an_adapter_reports_no_traces(project, tmp_path):
    summary = project.set_mapper(_write(tmp_path, "m.py", "def abstract(raw):\n    return 'x'\n"))
    assert summary == {"mapper_id": project.mapper_id, "traces": 0}


def test_a_failed_reset_is_recorded(project, tmp_path):
    broken = tmp_path / "broken"
    project.load_adapter(_write(tmp_path, "flaky.py", FLAKY), {"broken": str(broken)})
    broken.touch()
    res = project.run_word(["ping"])
    assert res["status"] == "error" and res["steps"] == []
    assert res["error"].startswith("reset: ConnectionError: target down")


def test_reopened_adapter_retries_setup_before_executing(tmp_path):
    marker = tmp_path / "blocked"
    adapter = tmp_path / "adapter.py"
    adapter.write_text(FLAKY.replace("def reset(self):", "def setup(self):")
                       .replace("    @action()", "    def reset(self): pass\n\n    @action()"))
    root = tmp_path / "project"
    first = Project(root)
    try:
        first.load_adapter(adapter, {"broken": str(marker)})
    finally:
        first.close()
    marker.touch()
    reopened = Project(root)
    try:
        for _ in range(2):
            res = reopened.run_word(["ping"])
            assert res["status"] == "error" and "target down" in res["error"]
        marker.unlink()
        assert reopened.run_word(["ping"])["steps"] == [{"input": "ping", "raw": "pong"}]
    finally:
        reopened.close()


def test_a_run_is_recorded_once(project, tmp_path):
    load_conn(project, tmp_path)
    run = Run(project, "explore")
    run.reset()
    run.step("hello", {})
    first = run.finish()
    assert run.finish(RuntimeError("late")) == first
    assert project.store.counts()["queries"] == 1 and project.store.run(first)["status"] == "complete"


def test_same_as_errors(project, tmp_path):
    load_conn(project, tmp_path, terminal=False)
    old = project.adapter_id
    project.run_word(["hello", "data"])
    with pytest.raises(ValueError, match="no adapter ad_nope"):
        project.load_adapter(tmp_path / "conn.py", same_as="ad_nope")
    same = project.load_adapter(tmp_path / "conn.py", same_as=old)["same_as"]
    assert same["ok"] and same["inherited_traces"] == 0 and "same version" in same["note"]


def test_a_new_version_that_fails_inherits_nothing(project, tmp_path):
    load_conn(project, tmp_path, terminal=False)
    old = project.adapter_id
    project.run_word(["hello", "data"])
    data = 'return {"msg": "DATA"'
    failing = CONN.format(reopens=False).replace(data, 'raise OSError("gone")\n        ' + data)
    res = project.load_adapter(_write(tmp_path, "conn2.py", failing), same_as=old)["same_as"]
    assert not res["ok"] and res["inherited_traces"] == 0
    assert res["reason"] == "the new version failed: step 1 (data): OSError: gone"
    versions = {a["id"]: a for a in project.adapters()}
    assert versions[project.adapter_id]["inherits"] is None and versions[old]["current"] is False


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text)
    return path
