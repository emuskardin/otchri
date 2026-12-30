"""Projects of versions before 0.2.0: their finding candidates and findings become suspected bugs."""

import json
import sqlite3

import pytest

from otchri.core.project.project import Project

INPUT_MAPPER = """
from otchri.input_mapper import InputMapper, action

class Door(InputMapper):
    def reset(self):
        pass

    @action(params={"key": {"right": 1, "wrong": 2}})
    def open(self, key):
        return key
"""
WRONG = {"open": {"right": [{"key": "right"}], "wrong": [{"key": "wrong"}]}}


@pytest.fixture
def reopened(project, tmp_path):
    """Saves candidates and findings as an earlier version did, and reopens the project."""
    (tmp_path / "door.py").write_text(INPUT_MAPPER)
    project.set_input_mapper(tmp_path / "door.py")
    input_mapper_id = project.input_mapper_id
    projects = []

    def candidate(number, status, **fields):
        expect = [
            {
                "input_mapper_id": input_mapper_id,
                "output_mapper_id": "mp_1",
                "input_partition": WRONG,
                "word": ["open[wrong]"],
                "outputs": [str(number)],
            }
        ]
        return {
            "id": f"c{number}",
            "source": "check_model:never",
            "title": f"title {number}",
            "status": status,
            "expect": expect,
            "job_ids": ["job_1"],
            "run_ids": [number],
            "replays": 1,
        } | fields

    def reopen(candidates, findings):
        project.close()
        with sqlite3.connect(project.root / "otchri.sqlite") as db:
            db.execute("INSERT INTO meta VALUES ('candidates', ?)",
                       (json.dumps([candidate(*args, **fields) for args, fields in candidates]),))
            db.execute("INSERT INTO meta VALUES ('findings', ?)", (json.dumps(findings),))
        db.close()
        projects.append(Project(project.root))
        return projects[-1]

    yield reopen
    for each in projects:
        each.close()


def test_candidates_keep_their_id_and_what_was_decided(reopened):
    # One candidate per state: what a query showed or the agent decided is kept, what neither did is left out.
    project = reopened([(("1", "reproduced"), {}), (("2", "dismissed"), {"reason": "allowed"}),
                        (("3", "recorded"), {"finding": "f1"}), (("4", "open"), {}), (("5", "not_reproduced"), {})],
                       [{"id": "f1", "kind": "finding", "title": "opens", "detail": "section 2", "candidates": ["c3"]}])
    bugs = project.suspected_bugs.all()
    assert [(bug["id"], bug["title"], bug["category"], bug.get("reason")) for bug in bugs] == [
        ("c1", "title 1", None, None), ("c2", "title 2", "dismissed", "allowed"), ("c3", "opens", "bug", "section 2")]
    assert bugs[0]["source"] == "never" and bugs[0]["experiment_ids"] == ["job_1"] and bugs[0]["query_ids"] == ["1"]
    assert bugs[0]["queries"][0]["groups"] == {"open[wrong]": [{"key": "wrong"}]}
    assert project.suspected_bugs.to_judge() == ["c1"]


def test_an_entry_without_a_candidate_stays_as_one_found_by_hand(reopened):
    # Every kind of entry becomes a category; the word is kept, and the next new ID does not repeat an earlier one.
    entries = [{"id": f"f{i}", "kind": kind, "title": kind, "inputs": ["open"], "runs": [7]}
               for i, kind in enumerate(("finding", "question", "note", "retracted"), 1)]
    project = reopened([], entries)
    bugs = project.suspected_bugs.all()
    assert [bug["category"] for bug in bugs] == ["bug", "unclear", "note", "dismissed"]
    assert bugs[0]["queries"] == [{"word": ["open"]}] and bugs[0]["query_ids"] == [7]
    new = project.suspected_bugs.add(
        "never",
        "new",
        [{"input_mapper_id": "a", "output_mapper_id": "m", "word": ["open"], "outputs": ["1"]}],
        experiment_ids=[],
        query_ids=[8],
    )
    assert new["id"] == "b5"


def test_candidates_of_one_finding_share_its_judgment(reopened):
    # Two candidates behind one finding: the second is the same bug as the first.
    project = reopened([(("1", "recorded"), {}), (("2", "recorded"), {})],
                       [{"id": "f1", "kind": "finding", "title": "opens", "candidates": ["c1", "c2"]}])
    first, second = project.suspected_bugs.all()
    assert first["category"] == second["category"] == "bug" and second["same_as"] == "c1"


def test_the_earlier_lists_are_read_once(reopened):
    # Judge a converted suspected bug and reopen the project: the judgment stays.
    project = reopened([(("1", "reproduced"), {})], [])
    project.suspected_bugs.judge(["c1"], "intended", "section 3 allows it")
    project.close()
    again = Project(project.root)
    try:
        assert [bug["category"] for bug in again.suspected_bugs.all()] == ["intended"]
    finally:
        again.close()
