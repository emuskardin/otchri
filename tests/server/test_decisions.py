"""What was decided about a finding candidate, and the entries recorded from it, stay in step over the MCP tools."""

import json
import sqlite3
import textwrap

import pytest
from conftest import call_tools, wait_job

from otchri.core.project import Project
from otchri.learning.jobs.registry import JobRegistry

# a lamp that lights up when it is switched on, until the file `repaired` exists
LAMP = textwrap.dedent("""
    from pathlib import Path
    from otchri.adapter import Adapter, action

    class Lamp(Adapter):
        def reset(self):
            self.lit = False

        @action
        def on(self):
            self.lit = not Path(self.config["repaired"]).exists()
            return "ok"

        @action
        def peek(self):
            return "lit" if self.lit else "dark"
""")
REPLAY = ("run_word", {"candidate": "c1"})
RECORD = ("record_finding", {"candidate_id": "c1"})
QUESTION = ("record_finding", {"candidate_id": "c1", "kind": "question"})
DISMISS = ("record_finding", {"candidate_id": "c1", "kind": "retracted", "detail": "allowed"})


@pytest.fixture
def lamp(project, tmp_path):
    """A learned lamp with the open candidate c1; returns the file that repairs the lamp."""
    (tmp_path / "lamp.py").write_text(LAMP)
    (tmp_path / "mapper.py").write_text("def abstract(raw): return raw\n")
    project.set_input_adapter(tmp_path / "lamp.py", {"repaired": str(tmp_path / "repaired")})
    project.set_output_mapper(tmp_path / "mapper.py")
    assert wait_job(JobRegistry(project).start(walks_per_state=5))["status"] == "done"
    (found,) = call_tools(project, [("check_model", {"kind": "never", "target": "^peek / lit$"})])
    assert found.structured_content["witness"]["candidate"] == "c1"
    return tmp_path / "repaired"


def _status(project):
    """Status of c1 and the entry it names, then the kind of every entry."""
    c = project.candidates.get("c1")
    return c["status"], c.get("finding"), [f["kind"] for f in project.findings()]


@pytest.mark.parametrize("promote", [RECORD, ("record_finding", {"candidate_id": "c1", "id": "f1", "kind": "finding"}),
                                     ("record_finding", {"id": "f1", "kind": "finding"})])
def test_a_question_becomes_a_finding_only_once_a_run_showed_it(project, lamp, promote):
    # Record the unreproduced candidate as a question: no way to record it as a finding works before a replay.
    _, refused = call_tools(project, [QUESTION, promote])
    assert refused.is_error and "no run has shown candidate c1" in refused.content[0].text
    assert _status(project) == ("recorded", "f1", ["question"])
    replayed, recorded = call_tools(project, [REPLAY, promote])
    assert replayed.structured_content["matches"] and not recorded.is_error
    assert _status(project)[2][-1] == "finding"


def test_retracting_the_finding_dismisses_its_candidate(project, lamp):
    # Withdraw the finding by its ID, then bring it back: the candidate follows both times.
    *_, withdrawn, checked = call_tools(project, [
        REPLAY, RECORD, ("record_finding", {"id": "f1", "kind": "retracted"}),
        ("check_model", {"kind": "never", "target": "^peek / lit$"})])
    assert withdrawn.structured_content["candidates"] == ["c1"]
    assert checked.structured_content["witness"]["decision"] == "dismissed"
    assert _status(project) == ("dismissed", "f1", ["retracted"])
    call_tools(project, [("record_finding", {"id": "f1", "kind": "finding"})])
    assert _status(project) == ("recorded", "f1", ["finding"])


def test_dismissing_a_candidate_retracts_every_finding_from_it(project, lamp):
    # Record one candidate twice, withdraw one entry, then dismiss: the candidate stays recorded until none stands.
    call_tools(project, [REPLAY, RECORD, RECORD, ("record_finding", {"id": "f2", "kind": "retracted"})])
    assert _status(project) == ("recorded", "f1", ["finding", "retracted"])
    _, dismissed = call_tools(project, [("record_finding", {"id": "f2", "kind": "finding"}), DISMISS])
    assert dismissed.structured_content == {"dismissed": ["c1"], "retracted_findings": ["f1", "f2"]}
    assert _status(project)[2] == ["retracted", "retracted"]


def test_dismissing_names_a_candidate_that_shared_the_finding(project, lamp):
    # Join a second candidate to the finding of the first: dismissing the first leaves nothing recorded from either.
    other = [dict(project.candidates.get("c1")["expect"][0], outputs=["ok", "lit brightly"])]
    project.candidates.add("property", "finer", other, job_ids=["job_x"], status="reproduced", run_ids=[1])
    join = ("record_finding", {"candidate_id": "c2", "id": "f1"})
    *_, dismissed = call_tools(project, [REPLAY, RECORD, join, DISMISS])
    assert dismissed.structured_content == {"dismissed": ["c1", "c2"], "retracted_findings": ["f1"]}


def test_a_dismissed_candidate_can_be_recorded_after_a_replay(project, lamp):
    # Dismiss the candidate unseen, follow the advice of the refusal, and record it: the old reason is gone.
    _, refused, replayed, recorded = call_tools(project, [DISMISS, RECORD, REPLAY, RECORD])
    assert refused.is_error and "run_word(candidate='c1') first" in refused.content[0].text
    assert replayed.structured_content["status"] == "dismissed" and replayed.structured_content["matches"]
    assert recorded.structured_content["kind"] == "finding"
    assert _status(project) == ("recorded", "f1", ["finding"]) and "reason" not in project.candidates.get("c1")


def test_a_replay_that_misses_says_so(project, lamp):
    # Reproduce the candidate, repair the target and replay: the status stays, the result says this run missed.
    (shown,) = call_tools(project, [REPLAY])
    lamp.touch()
    (missed,) = call_tools(project, [REPLAY])
    assert shown.structured_content["matches"] and "The system shows it" in shown.structured_content["next"]
    assert missed.structured_content["status"] == "reproduced" and not missed.structured_content["matches"]
    assert "did not show it" in missed.structured_content["next"]


@pytest.fixture
def older(project, lamp):
    """A project as versions before the candidates' field ``reproduced`` left it, reopened. Its three candidates are
    saved as ``recorded``: c1 as the question f1, never replayed; c2 as the question f2, after a replay that missed; c3
    as the finding f3, after a replay that showed it."""
    call_tools(project, [QUESTION, ("check_model", {"kind": "absent_after", "trigger": "^peek ", "target": "/ lit$"})])
    lamp.touch()  # repaired, so that the replay of c2 misses
    (missed,) = call_tools(project, [("run_word", {"candidate": "c2"})])
    lamp.unlink()
    *_, shown, _ = call_tools(project, [
        ("record_finding", {"candidate_id": "c2", "kind": "question"}),
        ("check_model", {"kind": "never", "target": "^on / ok$"}),
        ("run_word", {"candidate": "c3"}), ("record_finding", {"candidate_id": "c3"})])
    assert (missed.structured_content["status"], shown.structured_content["status"]) == ("not_reproduced", "reproduced")
    project.close()
    with sqlite3.connect(project.root / "otchri.sqlite") as db:
        (saved,) = db.execute("SELECT value FROM meta WHERE key='candidates'").fetchone()
        candidates = [{k: v for k, v in c.items() if k != "reproduced"} for c in json.loads(saved)]
        assert [(c["id"], c["status"], c["replays"]) for c in candidates] == [
            ("c1", "recorded", 0), ("c2", "recorded", 1), ("c3", "recorded", 1)]
        db.execute("UPDATE meta SET value=? WHERE key='candidates'", (json.dumps(candidates),))
        db.execute("UPDATE events SET data=json_remove(data, '$.reproduced') WHERE kind='candidate'")
    db.close()
    reopened = Project(project.root, step_timeout=2.0, reset_timeout=5.0)
    yield reopened
    reopened.close()


@pytest.mark.parametrize("promote", [{"id": "f1"}, {"candidate_id": "c1"}, {"candidate_id": "c1", "id": "f1"}])
def test_a_question_from_an_older_version_becomes_a_finding_only_once_a_run_showed_it(older, promote):
    # Promote a question that was never replayed: refused, until a replay shows the candidate.
    promote = ("record_finding", {"kind": "finding"} | promote)
    (refused,) = call_tools(older, [promote])
    assert refused.is_error and "no run has shown candidate c1" in refused.content[0].text
    replayed, recorded = call_tools(older, [REPLAY, promote])
    assert replayed.structured_content["matches"] and not recorded.is_error


def test_a_replay_that_missed_in_an_older_version_shows_nothing(older, lamp):
    # The replay of c2 missed before the upgrade and misses again: it does not become a finding, nor claim a run.
    lamp.touch()
    promote = ("record_finding", {"kind": "finding", "id": "f2"})
    refused, replayed, again = call_tools(older, [promote, ("run_word", {"candidate": "c2"}), promote])
    assert refused.is_error and again.is_error and "no run has shown candidate c2" in again.content[0].text
    assert not replayed.structured_content["matches"]
    assert "an earlier run did" not in replayed.structured_content.get("next", "")
    assert older.candidates.get("c2")["reproduced"] is False


def test_a_finding_from_an_older_version_keeps_its_evidence(older):
    # c3 was saved with the same fields as c2, but its replay had shown it: it can be recorded without another one.
    assert older.candidates.get("c3")["reproduced"] is True
    (recorded,) = call_tools(older, [("record_finding", {"candidate_id": "c3", "title": "on answers ok"})])
    assert not recorded.is_error and recorded.structured_content["runs"] == older.candidates.get("c3")["run_ids"]
