"""The project: budgets, scenarios, the abstracted view of stored traces, and adapter versions, on a fast local
target."""

import subprocess
import sys
import textwrap

import pytest
from conftest import CONN, call_tools, load_conn

from otchri.core import project as project_module
from otchri.core.project import BudgetExceeded, NoMapper, Project, ProjectBusy, Run
from otchri.core.store import INTERFERED, PARALLEL_PENDING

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
    # Reject unknown limits and verify that step and wall-time budgets prevent runs once exhausted.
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
    # Reject an empty scenario and verify that repeats keep the original rationale without duplicating the word.
    load_conn(project, tmp_path)
    assert project.scenarios() == []
    with pytest.raises(ValueError, match="at least one input"):
        project.add_scenarios([{"inputs": []}])
    project.add_scenarios([{"inputs": ["hello", "bye"], "rationale": "close"}])
    out = project.add_scenarios([{"inputs": ["hello", "bye"], "rationale": "again"}, {"inputs": ["data"]}])
    assert out == [{"inputs": ["hello", "bye"], "rationale": "close"}, {"inputs": ["data"], "rationale": ""}]


def test_the_view_picks_up_new_runs_and_drops_discarded_ones(project, tmp_path):
    # Refresh a cached view after a new run and verify that discarding evidence keeps its stored record.
    load_conn(project, tmp_path, terminal=False)
    a = project.run_word(["hello", "data"])["run_id"]
    assert [r.outputs for r in project.view().runs] == [("HELLO", "DATA")]
    b = project.run_word(["data"])["run_id"]
    view = project.view()
    assert [r.trace.run_id for r in view.runs] == [a, b]
    assert view.per_input() == {"hello": ["HELLO"], "data": ["DATA", "ERR"]}
    capped = view.summary(top=1)  # a capped list says how much it leaves out
    assert len(capped["outputs"]) == 1 and capped["outputs_shown"].startswith("the 1 most frequent of 3")
    assert "outputs_shown" not in view.summary(top=None) and len(view.summary(top=None)["outputs"]) == 3
    project.discard_runs([a], INTERFERED)
    assert [r.trace.run_id for r in project.view().runs] == [b]
    assert project.store.run(a)["status"] == INTERFERED  # kept, but no longer evidence


def test_the_view_needs_a_mapper(project, tmp_path):
    # Open an adapter without a mapper and verify that installing one makes an empty evidence view available.
    (tmp_path / "conn.py").write_text(CONN.format(reopens=False))
    project.set_input_adapter(tmp_path / "conn.py")
    with pytest.raises(NoMapper):
        project.view()
    assert project.set_output_mapper(_write(tmp_path, "m.py", "def abstract(raw):\n    return 'x'\n"))["traces"] == 0


def test_a_mapper_without_an_adapter_reports_no_traces(project, tmp_path):
    # Install a mapper before loading an adapter and verify that it reports zero traces.
    summary = project.set_output_mapper(_write(tmp_path, "m.py", "def abstract(raw):\n    return 'x'\n"))
    assert summary == {"mapper_id": project.mapper_id, "traces": 0}


def test_a_failed_reset_is_recorded(project, tmp_path):
    # Force a reset failure and verify that the run record contains the error and zero steps.
    broken = tmp_path / "broken"
    project.set_input_adapter(_write(tmp_path, "flaky.py", FLAKY), {"broken": str(broken)})
    broken.touch()
    res = project.run_word(["ping"])
    assert res["status"] == "error" and res["steps"] == []
    assert res["error"].startswith("reset: ConnectionError: target down")


def test_reopened_adapter_retries_setup_before_executing(tmp_path):
    # Reopen a project with failing adapter setup and verify that a later command recovers once setup succeeds.
    marker = tmp_path / "blocked"
    adapter = tmp_path / "adapter.py"
    adapter.write_text(FLAKY.replace("def reset(self):", "def setup(self):")
                       .replace("    @action()", "    def reset(self): pass\n\n    @action()"))
    root = tmp_path / "project"
    first = Project(root)
    try:
        first.set_input_adapter(adapter, {"broken": str(marker)})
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


def test_project_directory_has_one_owner_across_processes(tmp_path):
    # Check exclusive ownership across processes and verify that closing an old owner leaves the new lock intact.
    root = tmp_path / "project"
    project = Project(root)
    try:
        load_conn(project, tmp_path)
        with pytest.raises(ProjectBusy, match="already open"):
            Project(root)
        result = subprocess.run([sys.executable, "-m", "otchri.server.app", "--project", str(root)],
                                capture_output=True, text=True, timeout=10, check=False)
        assert result.returncode == 2 and "already open" in result.stderr
        assert result.stdout == ""
        assert project.run_word(["hello"])["steps"][0]["raw"] == {"msg": "HELLO"}
    finally:
        project.close()
    code = """
import os, sys
from pathlib import Path
from otchri.core.project import Project
project = Project(Path(sys.argv[1]))
project.store.set_meta('child_owned_project', True)
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", code, str(root)], timeout=10, check=True)
    reopened = Project(root)
    try:
        assert reopened.store.get_meta("child_owned_project") is True
        assert reopened.view().runs[0].outputs == ("HELLO",)
        project.close()  # A repeated close must leave the new owner's lock alone.
        with pytest.raises(ProjectBusy, match="already open"):
            Project(root)
    finally:
        reopened.close()


def test_project_lock_is_released_when_storage_cannot_open(tmp_path, monkeypatch):
    # Fail store initialization and verify a second project can open the same directory.
    def broken_store(*args):
        raise OSError("storage unavailable")

    root = tmp_path / "project"
    with monkeypatch.context() as patch:
        patch.setattr(project_module, "TraceStore", broken_store)
        with pytest.raises(OSError, match="storage unavailable"):
            Project(root)
    Project(root).close()


def test_admitting_parallel_evidence_refreshes_an_already_cached_view(project, tmp_path):
    # Admit an older pending run into a warm view and verify that retrying admission preserves its later discard.
    load_conn(project, tmp_path)
    with Run(project, "equivalence", job_id="job_test", worker=0) as run:
        run.reset()
        run.step("hello", {})
        parallel_id = run.finish()
    serial_id = project.run_word(["bye"])["run_id"]
    assert [r.trace.run_id for r in project.view().runs] == [serial_id]
    assert project.store.run(parallel_id)["status"] == PARALLEL_PENDING
    assert project.store.pending_parallel_runs("job_test") == [parallel_id]
    project.accept_parallel_runs([parallel_id])
    assert [r.trace.run_id for r in project.view().runs] == [parallel_id, serial_id]
    project.discard_runs([parallel_id], INTERFERED)
    project.accept_parallel_runs([parallel_id])  # Retrying admission must leave discarded evidence out.
    assert [r.trace.run_id for r in project.view().runs] == [serial_id]


def test_a_run_is_recorded_once(project, tmp_path):
    # Finish a run twice and verify that the original ID, status, and usage count are preserved.
    load_conn(project, tmp_path)
    run = Run(project, "explore")
    run.reset()
    run.step("hello", {})
    first = run.finish()
    assert run.finish(RuntimeError("late")) == first
    assert project.store.counts()["queries"] == 1 and project.store.run(first)["status"] == "complete"


def test_same_as_errors(project, tmp_path):
    # Check that an unknown parent is rejected before anything is loaded, and that using the current adapter as its
    # own parent is a no-op.
    load_conn(project, tmp_path, terminal=False)
    old = project.adapter_id
    project.run_word(["hello", "data"])
    other = _write(tmp_path, "conn2.py", CONN.format(reopens=True))
    with pytest.raises(ValueError, match="no adapter ad_nope.*nothing was loaded"):
        project.set_input_adapter(other, same_as="ad_nope")
    assert [a["id"] for a in project.adapters()] == [old] and project.adapter_id == old
    same = project.set_input_adapter(tmp_path / "conn.py", same_as=old)["same_as"]
    assert same["ok"] and same["inherited_traces"] == 0 and "same version" in same["note"]


def test_a_new_version_that_fails_inherits_nothing(project, tmp_path):
    # Fail a replay step on the new adapter and verify the report identifies the step and leaves no inheritance.
    load_conn(project, tmp_path, terminal=False)
    old = project.adapter_id
    project.run_word(["hello", "data"])
    data = 'return {"msg": "DATA"'
    failing = CONN.format(reopens=False).replace(data, 'raise OSError("gone")\n        ' + data)
    res = project.set_input_adapter(_write(tmp_path, "conn2.py", failing), same_as=old)["same_as"]
    assert not res["ok"] and res["inherited_traces"] == 0
    assert res["reason"] == "the new version failed: step 1 (data): OSError: gone"
    versions = {a["id"]: a for a in project.adapters()}
    assert versions[project.adapter_id]["inherits"] is None and versions[old]["current"] is False


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text)
    return path


def test_an_update_by_id_keeps_what_it_does_not_give(project):
    # Changing a finding's title keeps its word and runs; a finding never silently becomes a note.
    first = project.record_finding("Edit after approval", "seen in job_1", inputs=["edit", "approve", "edit"],
                                   jobs=["job_1"], runs=[3])
    renamed = project.record_finding("Approved text can change", finding_id=first["id"])
    assert renamed == first | {"title": "Approved text can change"}
    with pytest.raises(ValueError, match="f1 is a finding: record the note without id"):
        project.record_finding("about f1", "a cap at 64", "note", finding_id="f1")
    asked = project.record_finding("May bob publish?", kind="question")
    promoted = project.record_finding(None, "bob publishes in job_2", "finding", finding_id=asked["id"])
    assert promoted["kind"] == "finding" and promoted["title"] == "May bob publish?"
    withdrawn = project.record_finding(None, "allowed after all", "retracted", finding_id="f1")
    assert withdrawn["inputs"] == first["inputs"] and withdrawn["runs"] == [3]
    assert [f["kind"] for f in project.findings()] == ["retracted", "finding"]


def test_a_candidate_joining_a_retracted_entry_brings_it_back_as_a_finding(project):
    # Retract a finding, then join a reproduced candidate to it without a kind: it is a finding again.
    first = project.record_finding("Edit after approval", inputs=["edit"])
    project.record_finding(None, "allowed after all", "retracted", finding_id=first["id"])
    candidate = {"id": "c1", "status": "reproduced", "reproduced": True, "title": "edit after approval",
                 "job_ids": ["job_2"], "run_ids": [7], "expect": [{"word": ["edit"]}]}
    joined = project.record_finding(None, "seen again", finding_id=first["id"], candidate=candidate)
    assert joined["kind"] == "finding" and joined["runs"] == [7]


def test_budget_limits_left_out_stay(project):
    # Set one limit over MCP, then another, then none: each limit stays until it is null, and none is negative.
    first, second, read, lifted, negative = call_tools(project, [
        ("set_budget", {"max_queries": 5}), ("set_budget", {"max_steps": 9}), ("set_budget", {}),
        ("set_budget", {"max_queries": None}), ("set_budget", {"max_steps": -1})])
    assert first.structured_content["limits"] == {"max_queries": 5}
    assert second.structured_content["limits"] == {"max_queries": 5, "max_steps": 9}
    assert read.structured_content["limits"] == second.structured_content["limits"]
    assert lifted.structured_content["limits"] == {"max_steps": 9}
    assert negative.is_error and "max_steps must be 0 or more" in negative.content[0].text
