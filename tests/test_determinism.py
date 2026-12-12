"""A conflict whose runs used the same concrete inputs is replayed: modelling problem, system nondeterminism, or a
run that does not recur."""

import textwrap

from conftest import wait_job

from otchri.core.store import NOT_REPRODUCED
from otchri.learning.jobs import Jobs

# One input. What `go` answers is decided by SCRIPT, indexed by how many resets this adapter process has seen, so
# each test controls exactly which runs disagree (the adapter process lives across resets, as a target would).
SCRIPTED = textwrap.dedent("""
    import uuid
    from otchri.adapter import Adapter, action

    SCRIPT = {script!r}

    class Scripted(Adapter):
        resets = -1

        def reset(self):
            Scripted.resets += 1

        @action()
        def go(self):
            out = SCRIPT[Scripted.resets % len(SCRIPT)]
            return {{"msg": out, "id": uuid.uuid4().hex}}
""")

MSG = "def abstract(raw):\n    return raw['msg']\n"
EVERYTHING = "import json\ndef abstract(raw):\n    return json.dumps(raw, sort_keys=True)\n"


def _setup(project, tmp_path, script, mapper):
    (tmp_path / "scripted.py").write_text(SCRIPTED.format(script=script))
    project.load_adapter(tmp_path / "scripted.py")
    (tmp_path / "mapper.py").write_text(mapper)
    project.set_mapper(tmp_path / "mapper.py")


def _conflict(project, script, tmp_path, mapper=MSG):
    """Two runs of `go` that disagree, then a learning job that stops on their conflict: its report."""
    _setup(project, tmp_path, script, mapper)
    project.run_word(["go"])
    project.run_word(["go"])
    jobs = Jobs(project)
    st = wait_job(jobs.start(walks_per_state=2, walk_len=2))
    assert st["status"] == "needs_refinement", st
    report = st["refinement_report"]
    assert report["kind"] == "conflict"
    return jobs, report


def test_volatile_value_is_modelling(project, tmp_path):
    # The mapper keeps a fresh id: every run differs, and the report points at the id, not at the target.
    _, report = _conflict(project, ["A"], tmp_path, mapper=EVERYTHING)
    assert report["cause"] == "nondeterministic" and report["lean"] == "modelling"
    check = report["determinism_check"]
    assert check["replays"] == 5 and len(check["outcomes"]) == 7  # each of the 7 runs is its own outcome
    diff = check["first_raw_difference"]
    assert [p["path"] for p in diff["paths"]] == ["id"] and diff["paths"][0]["new_in_every_run"]


def test_recurring_outcomes_point_at_the_system(project, tmp_path):
    # Identical inputs give A or B, again and again: the system chooses, which may be a bug.
    _, report = _conflict(project, ["A", "B", "A"], tmp_path)
    assert report["cause"] == "nondeterministic" and report["lean"] == "system"
    check = report["determinism_check"]
    assert sorted(o["outputs"][-1] for o in check["outcomes"]) == ["A", "B"]
    assert sum(o["runs"] for o in check["outcomes"]) == 7 and all(o["replays"] for o in check["outcomes"])
    msg = next(p for p in check["first_raw_difference"]["paths"] if p["path"] == "msg")
    assert msg["distinct_values"] == 2 and not msg["new_in_every_run"]
    assert "record_finding" in report["next"]


def test_run_that_does_not_recur_is_set_aside(project, tmp_path):
    # Only the second run ever answers B. The replays all answer A, so that run is set aside and learning goes on.
    jobs, report = _conflict(project, ["A", "B"] + ["A"] * 50, tmp_path)
    assert report["cause"] == "not_reproduced"
    check = report["determinism_check"]
    (odd,) = check["not_reproduced"]
    assert check["set_aside"] == [odd]
    assert project.store.run(odd)["status"] == NOT_REPRODUCED
    assert not project.view().conflicts
    st = wait_job(jobs.start(walks_per_state=2, walk_len=2))
    assert st["status"] == "done", st


def test_different_parameter_classes_are_not_replayed(project, tmp_path):
    # A conflict between parameter classes is the input abstraction's: no replays, no new cause.
    (tmp_path / "param.py").write_text(textwrap.dedent("""
        from otchri.adapter import Adapter, action

        class Param(Adapter):
            def reset(self):
                pass

            @action(params={"n": {"small": 1, "big": 100}})
            def go(self, n):
                return {"msg": "big" if n > 10 else "small"}
    """))
    project.load_adapter(tmp_path / "param.py")
    (tmp_path / "mapper.py").write_text(MSG)
    project.set_mapper(tmp_path / "mapper.py")
    project.run_word(["go(n=small)"])
    project.run_word(["go(n=big)"])
    st = wait_job(Jobs(project).start(walks_per_state=2, walk_len=2))
    report = st["refinement_report"]
    assert report["cause"] == "input" and "determinism_check" not in report
