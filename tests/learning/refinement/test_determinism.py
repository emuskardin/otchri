"""A conflict's queries are replayed with their own concrete inputs: parameter classes that behave differently, a
modelling problem, system nondeterminism, or a query that does not recur."""

import textwrap
import threading

import pytest
from conftest import CONN, load_conn, wait_experiment

from otchri.core.project.query import Query
from otchri.core.store import COMPLETE, NOT_REPRODUCED
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.learning.refinement.probes import probe_params

# What `go` answers is decided by SCRIPT, indexed by how many resets this input mapper process has seen, so
# each test controls exactly which runs disagree (the input mapper process lives across resets, as a target would).
SCRIPTED = textwrap.dedent("""
    import uuid
    from otchri.input_mapper import InputMapper, action

    SCRIPT = {script!r}

    class Scripted(InputMapper):
        resets = -1

        def reset(self):
            Scripted.resets += 1

        @action()
        def prefix(self):
            return {{"msg": "ready", "id": uuid.uuid4().hex}}

        @action()
        def go(self):
            out = SCRIPT[Scripted.resets % len(SCRIPT)]
            if out is None:
                raise RuntimeError("replay failed in input mapper")
            return {{"msg": out, "id": uuid.uuid4().hex}}
""")

# The same target with a parameter that `go` ignores: both classes get the answer SCRIPT has for the query.
SCRIPTED_PARAM = SCRIPTED.replace("@action()\n    def go(self):",
                                  '@action(params={{"n": {{"small": 1, "big": 100}}}})\n    def go(self, n):')

MSG = "def abstract(raw):\n    return raw['msg']\n"
EVERYTHING = "import json\ndef abstract(raw):\n    return json.dumps(raw, sort_keys=True)\n"


def _setup(project, tmp_path, script, output_mapper, source=SCRIPTED):
    (tmp_path / "scripted.py").write_text(source.format(script=script))
    project.set_input_mapper(tmp_path / "scripted.py")
    (tmp_path / "output_mapper.py").write_text(output_mapper)
    project.set_output_mapper(tmp_path / "output_mapper.py")


def _seed_conflict(project, script, tmp_path, output_mapper=MSG, inputs=("go",)):
    _setup(project, tmp_path, script, output_mapper)
    return [project.query_sul(list(inputs))["query_id"] for _ in range(2)]


def _conflict(project, script, tmp_path, output_mapper=MSG, inputs=("go",)):
    """Record two disagreeing queries and read the learning experiment's refinement report."""
    _seed_conflict(project, script, tmp_path, output_mapper, inputs)
    experiments = ExperimentRegistry(project)
    st = wait_experiment(experiments.start(walks_per_state=2, walk_len=2))
    assert st["status"] == "needs_refinement", st
    report = st["refinement_report"]
    assert report["kind"] == "conflict"
    return experiments, report


def test_volatile_value_is_modelling(project, tmp_path):
    # The output mapper keeps a fresh id: every query differs, and the report points at the id, not at the target.
    _, report = _conflict(project, ["A"], tmp_path, output_mapper=EVERYTHING)
    assert report["cause"] == "nondeterministic" and report["lean"] == "modelling"
    check = report["determinism_check"]
    assert check["replays"] == 6 and len(check["outcomes"]) == 8  # each of the 8 queries is its own outcome
    diff = check["first_raw_difference"]
    assert [p["path"] for p in diff["paths"]] == ["id"] and diff["paths"][0]["new_in_every_query"]


def test_recurring_outcomes_point_at_the_system(project, tmp_path):
    # Identical inputs give A or B, again and again: the system chooses, which may be a bug.
    experiments, report = _conflict(project, ["A", "B", "A"], tmp_path)
    assert report["cause"] == "nondeterministic" and report["lean"] == "system"
    check = report["determinism_check"]
    assert sorted(o["outputs"][-1] for o in check["outcomes"]) == ["A", "B"]
    assert sum(o["queries"] for o in check["outcomes"]) == 8 and all(o["replays"] for o in check["outcomes"])
    msg = next(p for p in check["first_raw_difference"]["paths"] if p["path"] == "msg")
    assert msg["distinct_values"] == 2 and not msg["new_in_every_query"]
    assert "judge_suspected_bug" in report["next"]
    # kept as a suspected bug: the rarer outcome, with how often it came, and every query that showed an outcome
    suspected_bug = project.suspected_bugs.get(report["suspected_bug"])
    assert suspected_bug["category"] is None and suspected_bug["source"] == "nondeterminism"
    assert len(suspected_bug["query_ids"]) == suspected_bug["times_sent"] == 8
    assert suspected_bug["times_shown"] == check["outcomes"][-1]["queries"]

    experiment = experiments.get()
    queries = [r for r in project.store.list_queries() if r.get("experiment_id") == experiment.id]
    status = experiment.status_dict()
    assert len(queries) == status["system_queries"] == check["replays"]
    assert status["system_queries_by_purpose"] == {"determinism": {"queries": len(queries), "steps": len(queries)}}
    assert [p["phase"] for p in status["phases"]] == ["abstraction_check", "diagnose_conflict"]
    checked, diagnosis = status["phases"]
    assert checked["system_queries"] == 0 and diagnosis["system_queries"] == len(queries)
    assert checked["ended_at"] <= diagnosis["started_at"] <= diagnosis["ended_at"]
    restored = ExperimentRegistry(project).get(experiment.id).status_dict()
    assert restored["system_queries_by_purpose"] == status["system_queries_by_purpose"]


def test_run_that_does_not_recur_is_set_aside(project, tmp_path):
    # Only the second query ever answers B. The replays all answer A, so that query is set aside and learning goes on.
    experiments, report = _conflict(project, ["A", "B"] + ["A"] * 50, tmp_path)
    assert report["cause"] == "not_reproduced"
    check = report["determinism_check"]
    (odd,) = check["not_reproduced"]
    assert check["set_aside"] == [odd]
    assert project.store.query(odd)["status"] == NOT_REPRODUCED
    assert not project.view().conflicts
    st = wait_experiment(experiments.start(walks_per_state=2, walk_len=2))
    assert st["status"] == "done", st


def test_an_older_run_that_does_not_recur_may_mean_a_changed_target(project, tmp_path):
    # The target answered B when the first query was stored and answers A ever since. The report says that the target
    # may have changed, and what to do then.
    _, report = _conflict(project, ["B"] + ["A"] * 50, tmp_path)
    assert report["cause"] == "not_reproduced" and "changed since" in report["explanation"]
    assert "If the target changed" in report["next"] and "without same_as" in report["next"]


def test_a_query_of_the_experiment_that_does_not_recur_is_not_blamed_on_a_changed_target(project, tmp_path):
    # The experiment itself made the only run that answered B, moments before the replays: no change of the target
    # explains it.
    _setup(project, tmp_path, ["A", "A", "B"] + ["A"] * 50, MSG)
    report = wait_experiment(ExperimentRegistry(project).start(alphabet=["go"], walks_per_state=5,
                                                               walk_len=3))["refinement_report"]
    assert report["cause"] == "not_reproduced"
    assert "changed" not in report["explanation"] + report["next"] and "Restart learning" in report["next"]


@pytest.mark.parametrize(("script", "budget", "error"), [
    (["A", "B"], 3, "BudgetExceeded"),
    (["A", "B", "A", None], None, "WorkerError"),
])
def test_incomplete_replay_check_keeps_both_conflicting_runs(project, tmp_path, script, budget, error):
    original = _seed_conflict(project, script, tmp_path)
    if budget is not None:
        project.budget.set(max_queries=budget)

    st = wait_experiment(ExperimentRegistry(project).start())
    report = st["refinement_report"]
    check = report["determinism_check"]
    assert st["status"] == "needs_refinement" and report["cause"] == "output_or_reset"
    assert check["replays"] == 1 and check["replays_planned"] > 1
    assert error in check["replays_stopped"]
    assert all(project.store.query(i)["status"] == COMPLETE for i in original)
    assert project.view().conflicts


@pytest.mark.parametrize("status", ["stopped", "time_limit"])
def test_experiment_limits_interrupt_replays_of_a_stored_conflict(project, tmp_path, monkeypatch, status):
    original = _seed_conflict(project, ["A", "B"], tmp_path)
    replay_finished = threading.Event()
    resume = threading.Event()
    original_finish = Query.finish

    def finish(query, error=None):
        query_id = original_finish(query, error)
        if query.purpose == "determinism":
            replay_finished.set()
            assert resume.wait(5)
        return query_id

    monkeypatch.setattr(Query, "finish", finish)
    experiment = ExperimentRegistry(project).start(time_limit_s=60)
    try:
        assert replay_finished.wait(5)
        if status == "stopped":
            experiment.stop_event.set()
        else:
            experiment.deadline = 0
    finally:
        resume.set()

    st = wait_experiment(experiment)
    assert st["status"] == status, st
    report = st["time_limit"] if status == "time_limit" else st["refinement_report"]
    assert report["conflict"]["b"]["query_id"] == original[1]
    if status == "time_limit":
        assert report["likely_final"] is False
    assert project.store.counts()["queries"] == 3
    assert all(project.store.query(i)["status"] == COMPLETE for i in original)


def test_conflict_uses_original_symbols_for_an_impure_output_mapper(project, tmp_path):
    load_conn(project, tmp_path)
    output_mapper = tmp_path / "impure.py"
    output_mapper.write_text("calls = 0\ndef abstract(raw):\n    global calls\n    calls += 1\n"
                      "    return 'B' if calls == 2 else 'A'\n")
    project.set_output_mapper(output_mapper)
    a, b = [project.query_sul(["hello"])["query_id"] for _ in range(2)]

    report = wait_experiment(ExperimentRegistry(project).start())["refinement_report"]
    assert report["cause"] == "nondeterministic" and report["lean"] == "modelling"
    outcomes = {o["outputs"][0]: o["query_ids"] for o in report["determinism_check"]["outcomes"]}
    assert a in outcomes["A"] and outcomes["B"] == [b]
    assert report["determinism_check"]["first_raw_difference"] is None
    assert project.store.query(b)["status"] == COMPLETE


def test_earlier_ignored_noise_does_not_explain_recurring_outputs(project, tmp_path):
    _, report = _conflict(project, ["A", "B"], tmp_path, inputs=("prefix", "go"))
    assert report["cause"] == "nondeterministic" and report["lean"] == "system"
    difference = report["determinism_check"]["first_raw_difference"]
    assert difference["step"] == 1 and any(path["path"] == "msg" for path in difference["paths"])


def test_inherited_disagreement_withdraws_only_the_inherited_trace(project, tmp_path):
    load_conn(project, tmp_path)
    parent = project.input_mapper_id
    stale = project.query_sul(["hello", "data"])["query_id"]
    matching = project.query_sul(["hello"])["query_id"]
    revision = tmp_path / "revised.py"
    revision.write_text(CONN.format(reopens=False).replace('"DATA" if', '"CHANGED" if'))
    inherited = project.set_input_mapper(revision, same_as=parent, sample=1)["same_as"]
    assert inherited["ok"] and inherited["inherited_traces"] == 2
    project.query_sul(["hello", "data"])

    experiments = ExperimentRegistry(project)
    report = wait_experiment(experiments.start())["refinement_report"]
    assert report["cause"] == "inherited_evidence_mismatch"
    assert report["determinism_check"]["inherited_query"] == {
        "query_id": stale,
        "input_mapper_id": parent,
        "excluded": True,
    }
    view = project.view()
    assert not view.conflicts
    eligible = {r.trace.query_id for r in view.queries}
    assert stale not in eligible and matching in eligible
    assert stale in {t.query_id for t in project.store.traces(parent, output_mapper=project.output_mapper_id)}
    assert wait_experiment(experiments.start())["status"] == "done"


def _load_param(project, tmp_path):
    """Load a deterministic target whose two parameter classes behave differently."""
    (tmp_path / "param.py").write_text(textwrap.dedent("""
        from otchri.input_mapper import InputMapper, action

        class Param(InputMapper):
            def reset(self):
                pass

            @action(params={"n": {"small": 1, "big": 100}})
            def go(self, n):
                return {"msg": "big" if n > 10 else "small"}
    """))
    project.set_input_mapper(tmp_path / "param.py")
    (tmp_path / "output_mapper.py").write_text(MSG)
    project.set_output_mapper(tmp_path / "output_mapper.py")


def _learn_after(project, words):
    """Run each word once, then learn ``go``: the registry and the refinement report."""
    for word in words:
        project.query_sul([word])
    experiments = ExperimentRegistry(project)
    st = wait_experiment(experiments.start(alphabet=["go"], walks_per_state=2, walk_len=2))
    assert st["status"] == "needs_refinement", st
    assert st["refinement_report"]["kind"] == "conflict"
    return experiments, st["refinement_report"]


def test_classes_that_behave_differently_are_the_cause_once_both_runs_repeat(project, tmp_path):
    # Each class always gets its own answer: both queries are replayed six times, repeat, and the classes are blamed.
    _load_param(project, tmp_path)
    _, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["cause"] == "input" and report["parameter_classes_differ"][0]["input"] == "go"
    assert report["determinism_check"] == {"replays": 12, "replays_planned": 12}
    assert "suspected_bug" not in report
    assert project.store.counts()["queries"] == 2 + 12


def test_replays_cut_short_leave_the_cause_of_different_classes_open(project, tmp_path):
    # The budget ends during the second query's replays: the report still names the classes, and says what is unproven.
    _load_param(project, tmp_path)
    project.budget.set(max_queries=2 + 6 + 1)
    _, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["cause"] == "input" and "not ruled out" in report["explanation"]
    check = report["determinism_check"]
    assert check["replays"] == 7 and check["replays_planned"] == 12 and "BudgetExceeded" in check["replays_stopped"]
    assert project.view().conflicts


def test_a_class_conflict_without_budget_for_replays_still_says_how_to_split(project, tmp_path):
    # No query is left: the split needs none, so the report keeps that advice next to how to finish the check.
    _load_param(project, tmp_path)
    project.budget.set(max_queries=2)
    _, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["determinism_check"]["replays"] == 0 and report["cause"] == "input"
    assert "input_partitioning(split=...)" in report["next"] and "project budget" in report["next"]


def test_replays_that_already_disagree_clear_the_classes_when_cut_short(project, tmp_path):
    # The target ignores the parameter and answers A, B, A, ... The budget ends after three replays of the first query,
    # which already disagree: the report shows them and does not blame the classes or advise a split.
    _setup(project, tmp_path, ["A", "B"], MSG, source=SCRIPTED_PARAM)
    project.budget.set(max_queries=2 + 3)
    _, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["cause"] == "output_or_reset" and "parameter_classes_differ" not in report
    assert "do not split" in report["explanation"] and "input_partitioning" not in report["next"]
    check = report["determinism_check"]
    assert check["replays"] == 3 and check["replays_planned"] == 12 and check["inputs"] == ["go(n=small)"]
    assert {o["outputs"][-1]: o["replays"] for o in check["outcomes"]} == {"A": 2, "B": 1}


NOTES = textwrap.dedent("""
    from otchri.input_mapper import InputMapper, action

    class Notes(InputMapper):
        def reset(self):
            self.text = "short"

        @action(params={"text": {"short": "short", "long": "a longer text"}})
        def write(self, text):
            self.text = text
            return {"msg": "ok"}

        @action(params={"color": {"red": 1, "blue": 2}})
        def paint(self, color):
            return {"msg": "ok"}

        @action()
        def read(self):
            return {"msg": "long" if len(self.text) > 5 else "short"}
""")
LONG_WORD = ["paint", "write", "paint", "write", "paint", "paint", "paint", "read"]  # only the second write matters


def _long_conflict(project, tmp_path, max_queries=None):
    """Two queries that differ in the class of every step but the last: the experiment and its refinement report."""
    (tmp_path / "notes.py").write_text(NOTES)
    project.set_input_mapper(tmp_path / "notes.py")
    (tmp_path / "output_mapper.py").write_text(MSG)
    project.set_output_mapper(tmp_path / "output_mapper.py")
    first = {"paint": "paint(color=red)", "write": "write(text=short)", "read": "read"}
    second = {"paint": "paint(color=blue)", "write": "write(text=long)", "read": "read"}
    for classes in (first, second):
        project.query_sul([classes[letter] for letter in LONG_WORD])
    if max_queries is not None:
        project.budget.set(max_queries=project.store.counts()["queries"] + max_queries)
    experiment = ExperimentRegistry(project).start(walks_per_state=2, walk_len=2)
    status = wait_experiment(experiment)
    assert status["status"] == "needs_refinement", status
    return status["refinement_report"]


def test_a_long_conflict_names_the_class_that_makes_the_difference(project, tmp_path):
    # Seven steps differ, and only the text of the second write matters. The report names that step, and its two
    # queries differ in nothing else.
    report = _long_conflict(project, tmp_path)
    assert len(report["parameter_classes_differ"]) == 7
    deciding = report["deciding_class"]
    assert (deciding["step"], deciding["input"], deciding["output_step"]) == (3, "write", 7)
    a, b = (project.store.query(deciding[side]["query_id"])["steps"] for side in "ab")
    assert [i for i in range(8) if a[i].get("params") != b[i].get("params")] == [3]
    assert [deciding[side]["params"] for side in "ab"] == [{"text": "short"}, {"text": "long"}]
    assert [deciding[side]["output"] for side in "ab"] == ["short", "long"]
    assert "Split 'write'" in report["next"]
    # the words of the report are what the probe needs to show the same difference
    probe = probe_params(project, "write", prefixes=[deciding["before"]], suffixes=[deciding["after"]])
    assert probe["behaviour_classes"] == 2


def test_a_long_conflict_without_budget_to_narrow_it_lists_the_steps_left(project, tmp_path):
    # The replays use twelve queries and one is left: it halves the steps, and the report lists the rest and the reason.
    report = _long_conflict(project, tmp_path, max_queries=13)
    assert report["cause"] == "input" and "replays_stopped" not in report["determinism_check"]
    deciding = report["deciding_class"]
    assert 3 in deciding["one_of_steps"] and 1 < len(deciding["one_of_steps"]) < 7
    assert "BudgetExceeded" in deciding["stopped"] and "input_partitioning(split=...)" in report["next"]


@pytest.mark.parametrize(("status", "reason"), [("stopped", "was stopped"), ("time_limit", "time limit")])
def test_an_experiment_that_ends_during_the_replays_leaves_the_cause_open(project, tmp_path, monkeypatch, status,
                                                                          reason):
    # End the experiment after the first replay of a class conflict: its report says what stopped the replays and that
    # the cause is not proven, as when the budget ends.
    _load_param(project, tmp_path)
    for word in ("go(n=small)", "go(n=big)"):
        project.query_sul([word])
    started, finish = threading.Event(), Query.finish

    def finish_then_end(query, error=None):
        query_id = finish(query, error)
        if query.purpose == "determinism":
            assert started.wait(5)
            if status == "stopped":
                experiment.stop_event.set()
            else:
                experiment.deadline = 0
        return query_id

    monkeypatch.setattr(Query, "finish", finish_then_end)
    experiment = ExperimentRegistry(project).start(alphabet=["go"], time_limit_s=60)
    started.set()
    st = wait_experiment(experiment)
    assert st["status"] == status, st
    conflict = (st["time_limit"] if status == "time_limit" else st["refinement_report"])["conflict"]
    assert reason in conflict["determinism_check"]["replays_stopped"]
    assert conflict["determinism_check"]["replays"] == 1 and "not ruled out" in conflict["explanation"]


@pytest.mark.parametrize("second", ["small", "big"])
def test_nondeterminism_is_found_whatever_classes_the_queries_drew(project, tmp_path, second):
    # The target answers A, B, A, B, ... and ignores the parameter, so the class sent cannot explain the conflict.
    # The report names the system's nondeterminism whether both queries sent the same class or not, with a suspected
    # bug.
    _setup(project, tmp_path, ["A", "B"], MSG, source=SCRIPTED_PARAM)
    _, report = _learn_after(project, ["go(n=small)", f"go(n={second})"])
    assert {report["a"]["symbol"], report["b"]["symbol"]} == {"A", "B"}
    assert report["cause"] == "nondeterministic" and report["lean"] == "system"
    assert "parameter_classes_differ" not in report
    check = report["determinism_check"]
    assert sorted(o["outputs"][-1] for o in check["outcomes"]) == ["A", "B"]
    assert check["replays"] == 6 and all(o["replays"] for o in check["outcomes"])
    assert project.suspected_bugs.get(report["suspected_bug"])["source"] == "nondeterminism"


def test_a_volatile_value_is_not_blamed_on_different_classes(project, tmp_path):
    # The output mapper keeps a fresh id, so the first query already fails to repeat: modelling, after its six replays
    # only.
    _setup(project, tmp_path, ["A"], EVERYTHING, source=SCRIPTED_PARAM)
    _, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["cause"] == "nondeterministic" and report["lean"] == "modelling"
    check = report["determinism_check"]
    assert check["replays"] == 6 and check["inputs"] == ["go(n=small)"]
    assert [p["path"] for p in check["first_raw_difference"]["paths"]] == ["id"]


def test_a_query_of_another_class_that_does_not_recur_is_set_aside(project, tmp_path):
    # Only the second query, the only one with its class, ever answers B. Its replays all answer A, so that query is set
    # aside and learning goes on with one input for both classes.
    _setup(project, tmp_path, ["A", "B"] + ["A"] * 50, MSG, source=SCRIPTED_PARAM)
    experiments, report = _learn_after(project, ["go(n=small)", "go(n=big)"])
    assert report["cause"] == "not_reproduced"
    check = report["determinism_check"]
    (odd,) = check["not_reproduced"]
    assert check["inputs"] == ["go(n=big)"] and project.store.query(odd)["status"] == NOT_REPRODUCED
    assert not project.view().conflicts
    st = wait_experiment(experiments.start(alphabet=["go"], walks_per_state=2, walk_len=2))
    assert st["status"] == "done", st
