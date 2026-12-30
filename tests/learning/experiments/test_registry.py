"""Learning experiments: parameter checks, and that every experiment ends with a status and keeps what the system
answered."""

import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import CONN_OUTPUT_MAPPER, OUTPUT_MAPPER, VAULT, load_conn, load_counter, wait_experiment

from otchri.analysis.model import model_to_dict
from otchri.core.project.budget import BudgetExceeded
from otchri.core.project.project import Project
from otchri.core.store import PARALLEL_PENDING
from otchri.input_mapper.host import WorkerError
from otchri.learning.experiments import experiment as experiment_module
from otchri.learning.experiments import stop_reports
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.learning.refinement import determinism
from otchri.learning.refinement.probes import volatility
from otchri.learning.system import parallel
from otchri.learning.system.sul import RecordingSUL


@pytest.mark.parametrize(("kwargs", "match"), [
    ({"algorithm": "lstar"}, "algorithm must be"),
    ({"oracle": "magic"}, "oracle must be"),
    ({"alphabet": ["hello", "fly"]}, r"unknown inputs \['fly'\]"),
    ({"walk_len": 0}, "walk_len must be at least 1"),
    ({"walks_per_state": -1}, "walks_per_state must be at least 0"),
    ({"max_states": 0}, "max_states must be at least 1"),
    ({"max_outputs": 0}, "max_outputs must be at least 1"),
])
def test_bad_parameters_are_refused_before_the_experiment_starts(project, tmp_path, kwargs, match):
    # Pass invalid learning options and verify each error is raised before an experiment is registered.
    load_conn(project, tmp_path)
    experiments = ExperimentRegistry(project)
    with pytest.raises(ValueError, match=match):
        experiments.start(**kwargs)
    assert experiments.experiments == {}


def test_verifying_keeps_the_size_limits_of_the_model(project, tmp_path):
    # Both limits of the learning experiment hold for its verification, unless the call gives others.
    load_conn(project, tmp_path)
    experiments = ExperimentRegistry(project)
    learned = experiments.start(walks_per_state=5, max_outputs=99, max_states=None)
    assert wait_experiment(learned)["status"] == "done"
    kept = experiments.start(verify=learned.id, walks_per_state=5)
    wait_experiment(kept)
    assert kept.params["max_outputs"] == 99 and kept.params["max_states"] is None
    given = experiments.start(verify=learned.id, walks_per_state=5, max_outputs=50)
    wait_experiment(given)
    assert given.params["max_outputs"] == 50


def test_learning_from_stored_traces_alone_says_so(project, tmp_path):
    # The third experiment repeats the second, so stored traces answer all its queries: it says that nothing reached
    # the system, which the first does not. No terminal output, whose audit always sends one.
    load_conn(project, tmp_path, terminal=False)
    experiments = ExperimentRegistry(project)
    first = wait_experiment(experiments.start(walks_per_state=5))
    wait_experiment(experiments.start(walks_per_state=5))
    again = experiments.start(walks_per_state=5)
    wait_experiment(again)
    brief = again.brief()
    assert brief["status"] == "done" and brief["system_queries"] == 0 and brief["stored_evidence_only"]
    assert "from stored traces only" in brief["summary"] and "as old as the stored traces" in brief["next_tools"][0]
    assert "stored_evidence_only" not in first


def test_an_action_split_since_names_its_groups(vault):
    # An alphabet written before the split names the action; the error names the groups to use.
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    with pytest.raises(ValueError, match=r"; open is split into open\[right\], open\[right_spaced\], open\[wrong\];"):
        ExperimentRegistry(vault).start(alphabet=["open", "close"])


def test_a_bound_on_an_action_split_since_names_its_groups(vault):
    # A bound written before the split names the action; the error names the groups to use, as for the alphabet.
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    with pytest.raises(ValueError, match=r"alphabet: \['open'\]; open is split into open\[right\], "
                                         r"open\[right_spaced\], open\[wrong\]"):
        ExperimentRegistry(vault).start(bounds=[{"up": ["open"], "max": 1}])


@pytest.mark.parametrize(("max_states", "status"), [(4, "needs_refinement"), (None, "done")])
def test_state_cap_can_be_lifted(project, tmp_path, max_states, status):
    # Learn a seven-state counter with a cap below its size and with no cap; only the uncapped experiment finishes.
    load_counter(project, tmp_path, limit=6)
    experiment = ExperimentRegistry(project).start(max_states=max_states, walks_per_state=20, stop_on_counter=False)
    st = wait_experiment(experiment)
    assert st["status"] == status
    assert status != "done" or len(experiment.model["states"]) == 7
    if max_states:  # the learning round that broke the cap shows which check stopped learning
        assert st["checks_per_learning_round"][st["learning_round"]] == {"state_budget": "stop: state_budget"}


def test_experiment_lookup(project, tmp_path):
    # Check empty and unknown experiment lookups, then verify the latest experiment can also be fetched by ID.
    experiments = ExperimentRegistry(project)
    with pytest.raises(ValueError, match="no learning experiment yet"):
        experiments.get()
    load_conn(project, tmp_path)
    experiment = experiments.start(walks_per_state=5)
    wait_experiment(experiment)
    assert experiments.get() is experiment and experiments.get(experiment.id) is experiment
    with pytest.raises(ValueError, match="no experiment experiment_nope"):
        experiments.get("experiment_nope")


def test_a_finished_experiments_duration_stops_when_it_ends(project, tmp_path, monkeypatch):
    # The duration and query rate of a finished experiment, live or reloaded later, do not grow with the time since.
    load_conn(project, tmp_path)
    experiment = ExperimentRegistry(project).start(walks_per_state=5)
    wait_experiment(experiment)
    experiments = (experiment, ExperimentRegistry(project).get(experiment.id))
    before = [j.progress() for j in experiments]
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 3600)
    for j, was in zip(experiments, before, strict=True):
        after = j.progress()
        assert after["elapsed_s"] == was["elapsed_s"] < 60 and after["queries_per_s"] == was["queries_per_s"]


def test_target_is_reserved_across_experiment_registries(project, tmp_path, monkeypatch):
    # Race two registries for the target and verify only one experiment starts and exploration resumes after it ends.
    load_conn(project, tmp_path)
    stop = threading.Event()
    start = threading.Barrier(2)
    monkeypatch.setattr(experiment_module.Experiment, "_learn", lambda _: stop.wait(10))

    def start_experiment():
        experiments = ExperimentRegistry(project)
        start.wait(timeout=5)
        try:
            return experiments.start()
        except ValueError as exc:
            assert "owns the target" in str(exc)
            return None

    with ThreadPoolExecutor(2) as pool:
        try:
            first, second = pool.map(lambda _: start_experiment(), range(2))
            assert (first is None) != (second is None)
            with pytest.raises(ValueError, match="owns the target"):
                project.query_sul(["hello"])
        finally:
            stop.set()
    (first or second).thread.join(timeout=5)
    assert project.query_sul(["hello"])["status"] == "complete"


def test_batch_keeps_target_ownership_through_child_experiments(project, tmp_path, monkeypatch):
    # Pause a child experiment and verify the batch keeps its target reservation until both children finish.
    load_conn(project, tmp_path)
    entered, finish = threading.Event(), threading.Event()

    def paused(_):
        entered.set()
        assert finish.wait(5)
        return "done"

    monkeypatch.setattr(experiment_module.Experiment, "_learn", paused)
    spec = {"path": str(tmp_path / "conn.py")}
    experiments = ExperimentRegistry(project)
    batch = experiments.start_batch([spec, spec])
    try:
        assert entered.wait(5)
        with pytest.raises(ValueError, match=f"learning {batch.id} is running"):
            experiments.start()
    finally:
        finish.set()
    batch.thread.join(timeout=5)
    assert batch.status == "done" and len(batch.brief()["experiments"]) == 2
    experiments.ensure_idle()


def test_learning_honors_step_budget_at_dispatch(project, tmp_path):
    # Set a zero step budget and verify learning stops before dispatching any step.
    load_conn(project, tmp_path)
    project.budget.set(max_steps=0)
    status = wait_experiment(ExperimentRegistry(project).start())
    assert status["status"] == "stopped" and "step budget" in status["error"]
    assert project.budget.status()["used"]["steps"] == 0


def test_parallel_independence_honors_query_budget(project, tmp_path):
    # Exhaust the query budget during the worker isolation check and verify it never overspends.
    load_conn(project, tmp_path)
    project.budget.set(max_queries=2)
    experiment = ExperimentRegistry(project).start(alphabet=["hello"], walk_len=2, workers=2)
    status = wait_experiment(experiment)
    assert status["status"] == "stopped" and "query budget" in status["error"]
    assert project.budget.status()["used"]["queries"] <= 2


def test_scenario_replays_a_concrete_class_and_feature_view_ignores_other_inputs(project, tmp_path):
    # Verify a scenario replays the chosen class and a narrower feature excludes that scenario.
    (tmp_path / "vault.py").write_text(VAULT)
    (tmp_path / "output_mapper.py").write_text(OUTPUT_MAPPER)
    project.set_input_mapper(tmp_path / "vault.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    project.query_sul(["open(code=right)", "take"])
    project.add_scenarios([{"inputs": ["open(code=wrong)"]}])
    status = wait_experiment(ExperimentRegistry(project).start(alphabet=["open"], oracle="scenarios"))
    assert status["refinement_report"]["cause"] == "input"
    assert status["refinement_report"]["inputs"] == ["open"]
    observed = project.store.query(status["refinement_report"]["b"]["query_id"])
    assert observed["purpose"] == "equivalence"
    assert observed["steps"][0]["params"] == {"code": "wrong"}
    narrow = wait_experiment(ExperimentRegistry(project).start(alphabet=["take"], walks_per_state=0))
    assert narrow["status"] == "done" and narrow["params"]["oracle"] == "random_w"


def test_a_failure_while_reporting_still_ends_the_experiment(project, tmp_path, monkeypatch):
    # Fail generation of a refinement report and verify the experiment ends and its error survives restoration.
    load_conn(project, tmp_path, reopens=True)
    project.query_sul(["bye", "data", "hello"])  # a stored terminal violation: the experiment stops at once

    def broken(*args):
        raise RuntimeError("report failed")

    monkeypatch.setattr(stop_reports, "terminal_report", broken)
    experiment = ExperimentRegistry(project).start()
    experiment.thread.join(timeout=30)
    assert not experiment.thread.is_alive()
    assert experiment.status == "failed" and experiment.error == "RuntimeError: report failed"
    history = ExperimentRegistry(project)
    history.ensure_idle()
    assert history.get(experiment.id).status == "failed"
    assert history.get(experiment.id).error == experiment.error


def _load_worker_dependent(project, tmp_path, monkeypatch):
    """Load a target whose additional workers answer differently, past an independence check that missed it. Real
    workers and replays still run."""
    (tmp_path / "workers.py").write_text(textwrap.dedent("""
        from otchri.input_mapper import InputMapper, action

        class WorkerDependent(InputMapper):
            def reset(self):
                pass

            @action()
            def ping(self):
                return 'other' if self.worker else 'main'
    """))
    (tmp_path / "output_mapper.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_input_mapper(tmp_path / "workers.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    monkeypatch.setattr(parallel, "check", lambda *a, **k: {"ok": True, "workers": 4})


def test_a_stop_during_the_replays_keeps_parallel_queries_out_of_the_evidence(project, tmp_path, monkeypatch):
    # Cancel the experiment when the replays of a parallel conflict begin: nothing shows yet whether the workers
    # interfere, so its parallel queries stay pending and the workers are not trusted by the next experiment.
    _load_worker_dependent(project, tmp_path, monkeypatch)
    check = determinism.check
    started = threading.Event()

    def stop_first(*args, **kwargs):
        assert started.wait(5)
        experiment.stop_event.set()
        return check(*args, **kwargs)

    monkeypatch.setattr(determinism, "check", stop_first)
    experiment = ExperimentRegistry(project).start(walks_per_state=12, workers=4, seed=3)
    started.set()
    assert wait_experiment(experiment)["status"] == "stopped"
    pending = project.store.pending_parallel_queries(experiment.id)
    assert pending and set(pending).isdisjoint(r.trace.query_id for r in project.view().queries)
    assert project.store.get_meta("independence")[project.input_mapper_id]["ok"] is False


def test_budget_interrupted_replays_preserve_the_conflict_across_restart(tmp_path, monkeypatch):
    # Interrupt the conflict's replays and verify reopening keeps the report and excludes pending parallel evidence.
    check = determinism.check

    def allow_one_replay(proj, *args, **kwargs):
        proj.budget.set(max_queries=proj.store.counts()["queries"] + 1)
        return check(proj, *args, **kwargs)

    monkeypatch.setattr(determinism, "check", allow_one_replay)
    root = tmp_path / "project"
    project = Project(root)
    try:
        _load_worker_dependent(project, tmp_path, monkeypatch)
        experiment = ExperimentRegistry(project).start(walks_per_state=12, workers=4, seed=3)
        status = wait_experiment(experiment)
        report = status["refinement_report"]
        assert status["status"] == "needs_refinement"
        assert report["kind"] == "conflict" and "stay out of the evidence" in report["explanation"]
        assert "query budget exhausted" in report["determinism_check"]["replays_stopped"]
        assert {report["a"]["symbol"], report["b"]["symbol"]} == {"main", "other"}
        pending = project.store.pending_parallel_queries(experiment.id)
        assert pending and any(report[key]["query_id"] in pending for key in ("a", "b"))
        assert {project.store.query(query_id)["worker"] for query_id in pending} >= {0, 1}
        replays = [query for query in project.store.list_queries(limit=100) if query["purpose"] == "determinism"]
        assert len(replays) == 1 and replays[0]["status"] == "complete"
    finally:
        project.close()

    reopened = Project(root)
    try:
        experiments = ExperimentRegistry(reopened)
        assert experiments.get(experiment.id).report == report
        for query_id in pending:
            record = reopened.store.query(query_id)
            assert record["experiment_id"] == experiment.id and record["status"] == PARALLEL_PENDING
            assert record["steps"] and record["worker"] in range(4)
        view = reopened.view()
        assert not view.conflicts and set(pending).isdisjoint(r.trace.query_id for r in view.queries)
        reopened.budget.set(max_queries=None)
        assert wait_experiment(experiments.start(walks_per_state=5, workers=1))["status"] == "done"
        assert reopened.store.pending_parallel_queries(experiment.id) == pending
    finally:
        reopened.close()


@pytest.mark.parametrize("error", [BudgetExceeded("query budget exhausted"), WorkerError("no reply")],
                         ids=["budget", "input_mapper"])
def test_a_conflict_goes_before_an_error_of_another_worker(project, tmp_path, monkeypatch, error):
    # The first worker of a batch fails and the second meets a conflict. The experiment replays and reports the
    # conflict, and the contradicted parallel query does not become evidence.
    _load_worker_dependent(project, tmp_path, monkeypatch)
    query = RecordingSUL.query

    def fail_on_the_first(sul, word):
        if sul.worker == 0:
            raise error
        return query(sul, word)

    monkeypatch.setattr(RecordingSUL, "query", fail_on_the_first)
    status = wait_experiment(ExperimentRegistry(project).start(walks_per_state=12, workers=2))
    assert status["status"] == "needs_refinement", status
    assert status["refinement_report"]["kind"] == "interference"
    assert not project.view().conflicts


def test_a_output_mapper_failure_keeps_the_query_for_a_fixed_output_mapper(project, tmp_path):
    # Fail mapping after a successful target response and verify a corrected output mapper can reuse the raw query.
    load_conn(project, tmp_path, terminal=False)
    (tmp_path / "strict.py").write_text(CONN_OUTPUT_MAPPER.replace("raw['msg']", "{'HELLO': 'HELLO'}[raw['msg']]"))
    project.set_output_mapper(tmp_path / "strict.py")  # fails on everything but HELLO
    st = wait_experiment(ExperimentRegistry(project).start(walks_per_state=5))
    assert st["status"] == "failed" and "abstract() failed" in st["error"]
    queries = project.store.list_queries(limit=1)
    assert queries[0]["status"] == "complete"  # the system answered: only the output mapper failed
    project.set_output_mapper(tmp_path / "output_mapper.py")
    assert queries[0]["query_id"] in [r.trace.query_id for r in project.view().queries]


def test_volatility_repeats_the_same_concrete_steps(project, tmp_path):
    # Repeat a coarse input with one fixed class and verify class differences are excluded from volatility.
    (tmp_path / "vault.py").write_text(VAULT)
    (tmp_path / "output_mapper.py").write_text(OUTPUT_MAPPER)
    project.set_input_mapper(tmp_path / "vault.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    report = volatility(project, ["open", "take"], repeats=10)
    assert all(step["volatile"] == {} for step in report["steps"])
    assert report["output_mapper_stable"]
    classes = {project.store.query(r)["steps"][0]["params"]["code"] for r in report["query_ids"]}
    assert len(classes) == 1
    assert report["steps"][0]["sent"] == f"open(code={classes.pop()})" and "sent" not in report["steps"][1]


def test_volatility_reports_a_failing_query(project, tmp_path):
    # Force an action to fail during volatility probing and verify the report includes the error and all query IDs.
    (tmp_path / "vault.py").write_text(VAULT.replace("return {\"ok\": self.open_}", "raise KeyError('x')"))
    project.set_input_mapper(tmp_path / "vault.py")
    report = volatility(project, ["take"])
    assert "KeyError" in report["error"] and len(report["query_ids"]) == 3


def test_model_to_dict_names_states_in_breadth_first_order():
    # Serialize a model and verify breadth-first state IDs, access words, and transition endpoints.
    from aalpy.automata import MealyMachine, MealyState

    s0, s1, s2 = MealyState("a"), MealyState("b"), MealyState("c")
    for s, (x, y) in ((s0, (s0, s1)), (s1, (s2, s0)), (s2, (s2, s2))):
        s.transitions.update({"x": x, "y": y})
        s.output_fun.update({"x": "0", "y": "1"})
    model = model_to_dict(MealyMachine(s0, [s0, s1, s2]))
    assert model["initial"] == "s0" and model["inputs"] == ["x", "y"]
    assert [(st["id"], st["access"]) for st in model["states"]] == [("s0", []), ("s1", ["y"]), ("s2", ["y", "x"])]
    assert {"src": "s1", "input": "y", "output": "1", "dst": "s0"} in model["transitions"]


def test_verify_tests_a_finished_model_and_a_refutation_feeds_the_next_experiment(project, tmp_path):
    # An untested one-state model is refuted by verify; learning again starts from the stored counterexample,
    # and verify passes the corrected model without learning it again.
    load_conn(project, tmp_path)
    experiments = ExperimentRegistry(project)
    untested = experiments.start(alphabet=["hello", "data"], walks_per_state=0)
    assert wait_experiment(untested)["hypothesis_states"] == 1
    refuted = experiments.start(verify=untested.id, walks_per_state=10)
    status = wait_experiment(refuted)
    assert status["status"] == "refuted" and refuted.model is None
    assert status["params"]["alphabet"] == ["hello", "data"]
    assert "start_learning()" in status["next_tools"][0]
    relearned = experiments.start(alphabet=["hello", "data"], walks_per_state=0)
    assert wait_experiment(relearned)["hypothesis_states"] > 1
    verified = experiments.start(verify=relearned.id, walks_per_state=10)
    status = wait_experiment(verified)
    assert status["status"] == "verified" and verified.model == relearned.model
    assert [e["type"] for e in verified.events].count("hypothesis") == 1 and status["last_counterexample"] is None
    assert any(tool.startswith("check_model") for tool in status["next_tools"])
    with pytest.raises(ValueError, match="no finished model"):
        experiments.start(verify=refuted.id)


@pytest.mark.parametrize(("saved", "requested"), [(None, 1), (1, None), (1, 2)])
def test_verify_rejects_changed_bounds(project, tmp_path, saved, requested):
    # A verification experiment must use the source's bounds even when the caller tries to add, clear or change a cap.
    load_counter(project, tmp_path, limit=2)
    experiments = ExperimentRegistry(project)
    original = experiments.start(alphabet=["inc"], walks_per_state=0,
                                 bounds=[{"up": ["inc"], "max": saved}] if saved else None)
    assert wait_experiment(original)["status"] == "done"
    changed = [{"up": ["inc"], "max": requested}] if requested else []

    with pytest.raises(ValueError, match=r"saved bounds: leave checks\.bounds out"):
        experiments.start(verify=original.id, bounds=changed)
    assert len(experiments.experiments) == 1


@pytest.mark.parametrize("oracle", ["random_w", "scenarios"])
def test_verify_reports_an_observed_counterexample_when_recheck_has_no_budget(vault, oracle):
    # A known disagreement still refutes the model when checking another class would require a new query.
    vault.set_partition({"open": {"good": [{"code": "right"}, {"code": "right_spaced"}],
                                 "bad": [{"code": "wrong"}]}}, reason="group equivalent codes")
    experiments = ExperimentRegistry(vault)
    original = experiments.start(alphabet=["open[good]", "take"], walks_per_state=0)
    assert wait_experiment(original)["hypothesis_states"] == 1
    word = ["open[good]", "take"]
    vault.query_sul(word)
    vault.add_scenarios([{"inputs": word}])
    vault.budget.set(max_queries=vault.store.counts()["queries"])

    result = wait_experiment(experiments.start(verify=original.id, oracle=oracle, walks_per_state=0))
    assert result["status"] == "refuted"
    assert result["last_counterexample"] == word and result["system_queries"] == 0


# A door that opens with `enter` after `knock`, unless the file CHANGED exists: a target that changes while its input
# mapper
# stays the same version.
DOOR = textwrap.dedent("""
    from pathlib import Path

    from otchri.input_mapper import InputMapper, action

    class Door(InputMapper):
        def reset(self):
            self.knocked = False

        @action()
        def knock(self):
            self.knocked = True
            return {{"msg": "heard"}}

        @action()
        def enter(self):
            opens = self.knocked and not Path({changed!r}).exists()
            return {{"msg": "open" if opens else "shut"}}
""")


def _load_door(project, tmp_path):
    """Load the door input mapper; returns the file whose existence changes the target."""
    changed = tmp_path / "changed"
    (tmp_path / "door.py").write_text(DOOR.format(changed=str(changed)))
    project.set_input_mapper(tmp_path / "door.py")
    (tmp_path / "output_mapper.py").write_text("def abstract(raw):\n    return raw['msg']\n")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    return changed


def test_every_verification_draws_new_tests(project, tmp_path):
    # Verify a model twice with the options of its learning experiment: each time tests reach the system, with a seed
    # that no experiment has used, also after a restart.
    _load_door(project, tmp_path)
    source = ExperimentRegistry(project).start(walks_per_state=5)
    assert wait_experiment(source)["status"] == "done"
    seeds = [source.params["seed"]]
    for _ in range(2):
        experiment = ExperimentRegistry(project).start(verify=source.id, walks_per_state=5)
        status = wait_experiment(experiment)
        assert status["status"] == "verified" and status["system_queries"] > 0, status
        assert experiment.params["seed"] not in seeds
        seeds.append(experiment.params["seed"])


def test_verify_notices_that_the_target_changed(project, tmp_path):
    # Change the target after learning and verify with the same options: the old model must not pass. Learning twice
    # leaves a stored answer for each of the experiment's own tests, so only new tests can notice the change.
    changed = _load_door(project, tmp_path)
    experiments = ExperimentRegistry(project)
    for _ in range(2):
        source = experiments.start(walks_per_state=5)
        assert wait_experiment(source)["status"] == "done"
    changed.touch()
    assert wait_experiment(experiments.start(verify=source.id, walks_per_state=5))["status"] in ("refuted",
                                                                                                 "needs_refinement")


def test_a_new_input_mapper_version_learns_a_changed_target_in_one_experiment(project, tmp_path):
    # After a change, the stored traces stop the next experiment, whose report says to load a new version. That one
    # starts without them, so a single experiment learns what the target does now.
    changed = _load_door(project, tmp_path)
    experiments = ExperimentRegistry(project)
    assert wait_experiment(experiments.start(walks_per_state=5))["hypothesis_states"] == 2
    changed.touch()
    stopped = wait_experiment(experiments.start(walks_per_state=5, seed=2))
    assert stopped["refinement_report"]["cause"] == "not_reproduced"
    assert "without same_as" in stopped["refinement_report"]["next"]
    project.set_input_mapper(tmp_path / "door.py", {"deployment": 2})
    relearned = wait_experiment(experiments.start(walks_per_state=5))
    assert relearned["status"] == "done" and relearned["hypothesis_states"] == 1


def test_a_verification_answered_by_stored_traces_is_not_tested(project, tmp_path):
    # Repeat a verify experiment's own tests by naming its seed. No test reaches the system, so the experiment does not
    # say verified, says how to test, and still offers the model, also after a restart.
    _load_door(project, tmp_path)
    experiments = ExperimentRegistry(project)
    source = experiments.start(walks_per_state=5)
    assert wait_experiment(source)["status"] == "done"
    first = experiments.start(verify=source.id, walks_per_state=5)
    assert wait_experiment(first)["status"] == "verified"
    experiment = experiments.start(verify=source.id, walks_per_state=5, seed=first.params["seed"])
    status = wait_experiment(experiment)
    assert status["status"] == "not_tested" and status["system_queries"] == 0
    assert status["verification"] == {"source_experiment": source.id, "stored_evidence_only": True}
    assert status["next_tools"][0].startswith(f"start_learning(verify='{source.id}'")
    restored = ExperimentRegistry(project).get(experiment.id)
    assert restored.status == "not_tested" and restored.model == experiment.model == source.model
    assert restored.verification_ready and restored.provisional() is None


def test_a_refuted_model_names_both_ways_on(project, tmp_path):
    # The counterexample may correct a wrong model or come from a target that changed, which needs a new version.
    _load_door(project, tmp_path)
    experiments = ExperimentRegistry(project)
    untested = experiments.start(walks_per_state=0)
    assert wait_experiment(untested)["hypothesis_states"] == 1
    status = wait_experiment(experiments.start(verify=untested.id, walks_per_state=10))
    assert status["status"] == "refuted"
    (hint,) = status["next_tools"]
    assert "learning again corrects the model" in hint
    assert "If the target changed" in hint and "without same_as" in hint


def test_verify_uses_saved_bounds_for_its_queries(project, tmp_path):
    # A verification experiment answers a blocked input with the same bound as the source model.
    load_counter(project, tmp_path, limit=2)
    project.add_scenarios([{"inputs": ["inc", "inc"]}])
    experiments = ExperimentRegistry(project)
    original = experiments.start(alphabet=["inc"], oracle="scenarios", bounds=[{"up": ["inc"], "max": 1}])
    assert wait_experiment(original)["status"] == "done"

    result = wait_experiment(experiments.start(verify=original.id, oracle="scenarios"))
    assert result["status"] == "not_tested"  # the learning experiment already ran the only scenario
    assert result["params"]["bounds"] == original.params["bounds"] and result["synthetic_steps"] == 1


def test_experiment_status_identifies_verification_using_only_stored_evidence(project, tmp_path):
    load_conn(project, tmp_path, terminal=False)
    experiments = ExperimentRegistry(project)
    original = experiments.start(alphabet=["hello"], walks_per_state=0)
    assert wait_experiment(original)["status"] == "done"
    project.query_sul(["hello", "hello"])
    project.add_scenarios([{"inputs": ["hello", "hello"]}])
    checked = experiments.start(verify=original.id, oracle="scenarios",
                                properties=[{"kind": "never", "target": "hello / ERR"}])
    status = wait_experiment(checked)

    assert status["status"] == "not_tested"
    assert status["verification"] == {"source_experiment": original.id, "stored_evidence_only": True}
    assert status["model_status"] == {"inspectable": True, "eligible_for_verification": True, "checks_completed": True,
                                      "oracle_comparisons": {"completed": 1, "passed": 1, "planned": 1}}
    assert status["system_queries"] == 0 and status["system_queries_by_purpose"] == {}
    assert status["reused_from_store"] == 1 and status["synthetic_steps"] == 0
    assert [phase["phase"] for phase in status["phases"]] == [
        "abstraction_check", "load_model", "stored_traces", "equivalence", "properties",
    ]
    oracle = status["phases"][3]
    assert oracle["oracle_comparisons"] == oracle["oracle_passes"] == oracle["reused_from_store"] == 1
    restored = ExperimentRegistry(project).get(checked.id)
    assert restored.brief()["verification"] == status["verification"]
    assert restored.status_dict()["phases"] == status["phases"]


@pytest.mark.parametrize("attributed", [False, True])
def test_restored_legacy_experiment_keeps_saved_live_totals(project, tmp_path, attributed):
    load_conn(project, tmp_path, terminal=False)
    source = ExperimentRegistry(project).start(alphabet=["hello"], walks_per_state=0)
    assert wait_experiment(source)["status"] == "done"
    legacy = {"experiment": "experiment_legacy", "t": source.started_at}
    project.store.log_event("learning", legacy | {"type": "started", "params": source.params | {"verify": source.id},
                                                  "seeded_traces": 1})
    project.store.log_event("learning", legacy | {"type": "hypothesis", "round": 1, "states": 1, "model": source.model})
    project.store.add_query(project.input_mapper_id, ["hello"], [{"msg": "HELLO"}], purpose="equivalence",
                            experiment_id=legacy["experiment"] if attributed else None)
    project.store.log_event("learning", legacy | {"type": "verified", "model": source.model, "queries": 3,
                                                  "steps": 4, "reused": 1})

    restored = ExperimentRegistry(project).get(legacy["experiment"])
    status = restored.status_dict()
    assert restored.brief()["system_queries"] == status["system_queries"] == 3
    assert status["system_steps"] == 4
    expected = {"unattributed": {"queries": 3 - attributed, "steps": 4 - attributed}}
    if attributed:
        expected["equivalence"] = {"queries": 1, "steps": 1}
    assert status["system_queries_by_purpose"] == expected
    assert status["model_status"]["oracle_comparisons"] is None
    assert status["verification"] == {"source_experiment": source.id, "stored_evidence_only": False}


@pytest.mark.parametrize("algorithm", ["kv", "lsharp"])
def test_aalpy_runs_the_loop_in_one_call_and_the_oracle_keeps_it_going(project, tmp_path, monkeypatch, algorithm):
    # Count the calls to AALpy. A learning experiment makes one, whatever number of rounds it takes, and a verify
    # experiment none. Without equivalence tests AALpy stops at its first hypothesis, one state of the connection's
    # three.
    load_conn(project, tmp_path)
    learn, calls = experiment_module.ALGORITHMS[algorithm], []

    def counted(*args, **kwargs):
        calls.append(algorithm)
        return learn(*args, **kwargs)

    monkeypatch.setitem(experiment_module.ALGORITHMS, algorithm, counted)
    experiments = ExperimentRegistry(project)
    untested = experiments.start(algorithm=algorithm, walks_per_state=0)
    assert wait_experiment(untested)["hypothesis_states"] == 1 and untested.round == 1
    tested = experiments.start(algorithm=algorithm, walks_per_state=30)
    assert wait_experiment(tested)["hypothesis_states"] == 3 and tested.round > 1
    assert len(calls) == 2
    assert wait_experiment(experiments.start(verify=tested.id, walks_per_state=60))["status"] == "verified"
    assert len(calls) == 2
