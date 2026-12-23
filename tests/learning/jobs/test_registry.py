"""Learning jobs: parameter checks, and that every job ends with a status and keeps what the system answered."""

import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import CONN_MAPPER, MAPPER, VAULT, load_conn, load_counter, wait_job

from otchri.analysis.model import model_to_dict
from otchri.core.project import Project
from otchri.core.store import PARALLEL_PENDING
from otchri.learning.heuristics import determinism
from otchri.learning.heuristics.refinement import volatility
from otchri.learning.jobs import job as job_module
from otchri.learning.jobs.registry import JobRegistry
from otchri.learning.system import parallel


@pytest.mark.parametrize(("kwargs", "match"), [
    ({"algorithm": "lstar"}, "algorithm must be"),
    ({"oracle": "magic"}, "oracle must be"),
    ({"alphabet": ["hello", "fly"]}, r"unknown inputs \['fly'\]"),
    ({"walk_len": 0}, "walk_len must be at least 1"),
    ({"walks_per_state": -1}, "walks_per_state must be at least 0"),
    ({"max_states": 0}, "max_states must be at least 1"),
    ({"max_outputs": 0}, "max_outputs must be at least 1"),
])
def test_bad_parameters_are_refused_before_the_job_starts(project, tmp_path, kwargs, match):
    # Pass invalid learning options and verify each error is raised before a job is registered.
    load_conn(project, tmp_path)
    jobs = JobRegistry(project)
    with pytest.raises(ValueError, match=match):
        jobs.start(**kwargs)
    assert jobs.jobs == {}


def test_an_action_split_since_names_its_groups(vault):
    # An alphabet written before the split names the action; the error names the groups to use.
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    with pytest.raises(ValueError, match=r"; open is split into open\[right\], open\[right_spaced\], open\[wrong\];"):
        JobRegistry(vault).start(alphabet=["open", "close"])


def test_a_bound_on_an_action_split_since_names_its_groups(vault):
    # A bound written before the split names the action; the error names the groups to use, as for the alphabet.
    vault.set_partition(vault.input_abstraction().split("open", None), reason="test")
    with pytest.raises(ValueError, match=r"alphabet: \['open'\]; open is split into open\[right\], "
                                         r"open\[right_spaced\], open\[wrong\]"):
        JobRegistry(vault).start(bounds=[{"up": ["open"], "max": 1}])


@pytest.mark.parametrize(("max_states", "status"), [(4, "needs_refinement"), (None, "done")])
def test_state_cap_can_be_lifted(project, tmp_path, max_states, status):
    # Learn a seven-state counter with a cap below its size and with no cap; only the uncapped job finishes.
    load_counter(project, tmp_path, limit=6)
    job = JobRegistry(project).start(max_states=max_states, walks_per_state=20, stop_on_counter=False)
    st = wait_job(job)
    assert st["status"] == status
    assert status != "done" or len(job.model["states"]) == 7
    if max_states:  # the round that broke the cap shows which check stopped learning
        assert st["checks_per_round"][st["round"]] == {"state_budget": "stop: state_budget"}


def test_job_lookup(project, tmp_path):
    # Check empty and unknown job lookups, then verify the latest job can also be fetched by ID.
    jobs = JobRegistry(project)
    with pytest.raises(ValueError, match="no learning job yet"):
        jobs.get()
    load_conn(project, tmp_path)
    job = jobs.start(walks_per_state=5)
    wait_job(job)
    assert jobs.get() is job and jobs.get(job.id) is job
    with pytest.raises(ValueError, match="no job job_nope"):
        jobs.get("job_nope")


def test_a_finished_jobs_duration_stops_when_it_ends(project, tmp_path, monkeypatch):
    # The duration and query rate of a finished job, live or reloaded later, do not grow with the time since.
    load_conn(project, tmp_path)
    job = JobRegistry(project).start(walks_per_state=5)
    wait_job(job)
    jobs = (job, JobRegistry(project).get(job.id))
    before = [j.progress() for j in jobs]
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 3600)
    for j, was in zip(jobs, before, strict=True):
        after = j.progress()
        assert after["elapsed_s"] == was["elapsed_s"] < 60 and after["queries_per_s"] == was["queries_per_s"]


def test_target_is_reserved_across_job_registries(project, tmp_path, monkeypatch):
    # Race two registries for the target and verify only one job starts and exploration resumes after it ends.
    load_conn(project, tmp_path)
    stop = threading.Event()
    start = threading.Barrier(2)
    monkeypatch.setattr(job_module.LearningJob, "_learn", lambda _: stop.wait(10))

    def start_job():
        jobs = JobRegistry(project)
        start.wait(timeout=5)
        try:
            return jobs.start()
        except ValueError as exc:
            assert "owns the target" in str(exc)
            return None

    with ThreadPoolExecutor(2) as pool:
        try:
            first, second = pool.map(lambda _: start_job(), range(2))
            assert (first is None) != (second is None)
            with pytest.raises(ValueError, match="owns the target"):
                project.run_word(["hello"])
        finally:
            stop.set()
    (first or second).thread.join(timeout=5)
    assert project.run_word(["hello"])["status"] == "complete"


def test_batch_keeps_target_ownership_through_child_jobs(project, tmp_path, monkeypatch):
    # Pause a child job and verify the batch keeps its target reservation until both children finish.
    load_conn(project, tmp_path)
    entered, finish = threading.Event(), threading.Event()

    def paused(_):
        entered.set()
        assert finish.wait(5)
        return "done"

    monkeypatch.setattr(job_module.LearningJob, "_learn", paused)
    spec = {"path": str(tmp_path / "conn.py")}
    jobs = JobRegistry(project)
    batch = jobs.start_batch([spec, spec])
    try:
        assert entered.wait(5)
        with pytest.raises(ValueError, match=f"learning {batch.id} is running"):
            jobs.start()
    finally:
        finish.set()
    batch.thread.join(timeout=5)
    assert batch.status == "done" and len(batch.brief()["jobs"]) == 2
    jobs.ensure_idle()


def test_learning_honors_step_budget_at_dispatch(project, tmp_path):
    # Set a zero step budget and verify learning stops before dispatching any step.
    load_conn(project, tmp_path)
    project.set_budget(max_steps=0)
    status = wait_job(JobRegistry(project).start())
    assert status["status"] == "stopped" and "step budget" in status["error"]
    assert project.budget_status()["used"]["steps"] == 0


def test_parallel_independence_honors_query_budget(project, tmp_path):
    # Exhaust the query budget during the worker isolation check and verify it never overspends.
    load_conn(project, tmp_path)
    project.set_budget(max_queries=2)
    job = JobRegistry(project).start(alphabet=["hello"], walk_len=2, workers=2)
    status = wait_job(job)
    assert status["status"] == "stopped" and "query budget" in status["error"]
    assert project.budget_status()["used"]["queries"] <= 2


def test_scenario_replays_a_concrete_class_and_feature_view_ignores_other_inputs(project, tmp_path):
    # Verify a scenario replays the chosen class and a narrower feature excludes that scenario.
    (tmp_path / "vault.py").write_text(VAULT)
    (tmp_path / "mapper.py").write_text(MAPPER)
    project.set_input_adapter(tmp_path / "vault.py")
    project.set_output_mapper(tmp_path / "mapper.py")
    project.run_word(["open(code=right)", "take"])
    project.add_scenarios([{"inputs": ["open(code=wrong)"]}])
    status = wait_job(JobRegistry(project).start(alphabet=["open"], oracle="scenarios"))
    assert status["refinement_report"]["cause"] == "input"
    assert status["refinement_report"]["inputs"] == ["open"]
    observed = project.store.run(status["refinement_report"]["b"]["run_id"])
    assert observed["purpose"] == "equivalence"
    assert observed["steps"][0]["params"] == {"code": "wrong"}
    narrow = wait_job(JobRegistry(project).start(alphabet=["take"], walks_per_state=0))
    assert narrow["status"] == "done" and narrow["params"]["oracle"] == "random_w"


def test_a_failure_while_reporting_still_ends_the_job(project, tmp_path, monkeypatch):
    # Fail generation of a refinement report and verify the job ends and its error survives restoration.
    load_conn(project, tmp_path, reopens=True)
    project.run_word(["bye", "data", "hello"])  # a stored terminal violation: the job stops at once

    def broken(*args):
        raise RuntimeError("report failed")

    monkeypatch.setattr(job_module, "terminal_report", broken)
    job = JobRegistry(project).start()
    job.thread.join(timeout=30)
    assert not job.thread.is_alive()
    assert job.status == "failed" and job.error == "RuntimeError: report failed"
    history = JobRegistry(project)
    history.ensure_idle()
    assert history.get(job.id).status == "failed"
    assert history.get(job.id).error == job.error


def _load_worker_dependent(project, tmp_path, monkeypatch):
    """Load a target whose additional workers answer differently, past an independence check that missed it. Real
    workers and replays still run."""
    (tmp_path / "workers.py").write_text(textwrap.dedent("""
        from otchri.adapter import Adapter, action

        class WorkerDependent(Adapter):
            def reset(self):
                pass

            @action()
            def ping(self):
                return 'other' if self.worker else 'main'
    """))
    (tmp_path / "mapper.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_input_adapter(tmp_path / "workers.py")
    project.set_output_mapper(tmp_path / "mapper.py")
    monkeypatch.setattr(parallel, "check", lambda *a, **k: {"ok": True, "workers": 4})


def test_a_stop_during_the_replays_keeps_parallel_runs_out_of_the_evidence(project, tmp_path, monkeypatch):
    # Cancel the job when the replays of a parallel conflict begin: nothing shows yet whether the workers interfere,
    # so its parallel runs stay pending and the workers are not trusted by the next job.
    _load_worker_dependent(project, tmp_path, monkeypatch)
    check = determinism.check
    started = threading.Event()

    def stop_first(*args, **kwargs):
        assert started.wait(5)
        job.stop_event.set()
        return check(*args, **kwargs)

    monkeypatch.setattr(determinism, "check", stop_first)
    job = JobRegistry(project).start(walks_per_state=12, workers=4, seed=3)
    started.set()
    assert wait_job(job)["status"] == "stopped"
    pending = project.store.pending_parallel_runs(job.id)
    assert pending and set(pending).isdisjoint(r.trace.run_id for r in project.view().runs)
    assert project.store.get_meta("independence")[project.adapter_id]["ok"] is False


def test_budget_interrupted_replays_preserve_the_conflict_across_restart(tmp_path, monkeypatch):
    # Interrupt the conflict's replays and verify reopening keeps the report and excludes pending parallel evidence.
    check = determinism.check

    def allow_one_replay(proj, *args, **kwargs):
        proj.set_budget(max_queries=proj.store.counts()["queries"] + 1)
        return check(proj, *args, **kwargs)

    monkeypatch.setattr(determinism, "check", allow_one_replay)
    root = tmp_path / "project"
    project = Project(root)
    try:
        _load_worker_dependent(project, tmp_path, monkeypatch)
        job = JobRegistry(project).start(walks_per_state=12, workers=4, seed=3)
        status = wait_job(job)
        report = status["refinement_report"]
        assert status["status"] == "needs_refinement"
        assert report["kind"] == "conflict" and "stay out of the evidence" in report["explanation"]
        assert "query budget exhausted" in report["determinism_check"]["replays_stopped"]
        assert {report["a"]["symbol"], report["b"]["symbol"]} == {"main", "other"}
        pending = project.store.pending_parallel_runs(job.id)
        assert pending and any(report[key]["run_id"] in pending for key in ("a", "b"))
        assert {project.store.run(run_id)["worker"] for run_id in pending} >= {0, 1}
        replays = [run for run in project.store.list_runs(limit=100) if run["purpose"] == "determinism"]
        assert len(replays) == 1 and replays[0]["status"] == "complete"
    finally:
        project.close()

    reopened = Project(root)
    try:
        jobs = JobRegistry(reopened)
        assert jobs.get(job.id).report == report
        for run_id in pending:
            record = reopened.store.run(run_id)
            assert record["job_id"] == job.id and record["status"] == PARALLEL_PENDING
            assert record["steps"] and record["worker"] in range(4)
        view = reopened.view()
        assert not view.conflicts and set(pending).isdisjoint(r.trace.run_id for r in view.runs)
        reopened.set_budget(max_queries=None)
        assert wait_job(jobs.start(walks_per_state=5, workers=1))["status"] == "done"
        assert reopened.store.pending_parallel_runs(job.id) == pending
    finally:
        reopened.close()


def test_a_mapper_failure_keeps_the_run_for_a_fixed_mapper(project, tmp_path):
    # Fail mapping after a successful target response and verify a corrected mapper can reuse the raw run.
    load_conn(project, tmp_path, terminal=False)
    (tmp_path / "strict.py").write_text(CONN_MAPPER.replace("raw['msg']", "{'HELLO': 'HELLO'}[raw['msg']]"))
    project.set_output_mapper(tmp_path / "strict.py")  # fails on everything but HELLO
    st = wait_job(JobRegistry(project).start(walks_per_state=5))
    assert st["status"] == "failed" and "abstract() failed" in st["error"]
    runs = project.store.list_runs(limit=1)
    assert runs[0]["status"] == "complete"  # the system answered: only the mapper failed
    project.set_output_mapper(tmp_path / "mapper.py")
    assert runs[0]["run_id"] in [r.trace.run_id for r in project.view().runs]


def test_volatility_repeats_the_same_concrete_steps(project, tmp_path):
    # Repeat a coarse input with one fixed class and verify class differences are excluded from volatility.
    (tmp_path / "vault.py").write_text(VAULT)
    (tmp_path / "mapper.py").write_text(MAPPER)
    project.set_input_adapter(tmp_path / "vault.py")
    project.set_output_mapper(tmp_path / "mapper.py")
    report = volatility(project, ["open", "take"], repeats=10)
    assert all(step["volatile"] == {} for step in report["steps"])
    assert report["mapper_stable"]
    classes = {project.store.run(r)["steps"][0]["params"]["code"] for r in report["run_ids"]}
    assert len(classes) == 1
    assert report["steps"][0]["sent"] == f"open(code={classes.pop()})" and "sent" not in report["steps"][1]


def test_volatility_reports_a_failing_run(project, tmp_path):
    # Force an action to fail during volatility probing and verify the report includes the error and all run IDs.
    (tmp_path / "vault.py").write_text(VAULT.replace("return {\"ok\": self.open_}", "raise KeyError('x')"))
    project.set_input_adapter(tmp_path / "vault.py")
    report = volatility(project, ["take"])
    assert "KeyError" in report["error"] and len(report["run_ids"]) == 3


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


def test_verify_tests_a_finished_model_and_a_refutation_feeds_the_next_job(project, tmp_path):
    # An untested one-state model is refuted by verify; learning again starts from the stored counterexample,
    # and verify passes the corrected model without learning it again.
    load_conn(project, tmp_path)
    jobs = JobRegistry(project)
    untested = jobs.start(alphabet=["hello", "data"], walks_per_state=0)
    assert wait_job(untested)["hypothesis_states"] == 1
    refuted = jobs.start(verify=untested.id, walks_per_state=10)
    status = wait_job(refuted)
    assert status["status"] == "refuted" and refuted.model is None
    assert status["params"]["alphabet"] == ["hello", "data"]
    assert "start_learning()" in status["next_tools"][0]
    relearned = jobs.start(alphabet=["hello", "data"], walks_per_state=0)
    assert wait_job(relearned)["hypothesis_states"] > 1
    verified = jobs.start(verify=relearned.id, walks_per_state=10)
    status = wait_job(verified)
    assert status["status"] == "verified" and verified.model == relearned.model
    assert [e["type"] for e in verified.events].count("hypothesis") == 1 and status["last_counterexample"] is None
    assert any(tool.startswith("check_model") for tool in status["next_tools"])
    with pytest.raises(ValueError, match="no finished model"):
        jobs.start(verify=refuted.id)


@pytest.mark.parametrize(("saved", "requested"), [(None, 1), (1, None), (1, 2)])
def test_verify_rejects_changed_bounds(project, tmp_path, saved, requested):
    # A verification job must use the source's bounds even when the caller tries to add, clear or change a cap.
    load_counter(project, tmp_path, limit=2)
    jobs = JobRegistry(project)
    original = jobs.start(alphabet=["inc"], walks_per_state=0,
                          bounds=[{"up": ["inc"], "max": saved}] if saved else None)
    assert wait_job(original)["status"] == "done"
    changed = [{"up": ["inc"], "max": requested}] if requested else []

    with pytest.raises(ValueError, match=r"saved bounds: leave checks\.bounds out"):
        jobs.start(verify=original.id, bounds=changed)
    assert len(jobs.jobs) == 1


@pytest.mark.parametrize("oracle", ["random_w", "scenarios"])
def test_verify_reports_an_observed_counterexample_when_recheck_has_no_budget(vault, oracle):
    # A known disagreement still refutes the model when checking another class would require a new query.
    vault.set_partition({"open": {"good": [{"code": "right"}, {"code": "right_spaced"}],
                                 "bad": [{"code": "wrong"}]}}, reason="group equivalent codes")
    jobs = JobRegistry(vault)
    original = jobs.start(alphabet=["open[good]", "take"], walks_per_state=0)
    assert wait_job(original)["hypothesis_states"] == 1
    word = ["open[good]", "take"]
    vault.run_word(word)
    vault.add_scenarios([{"inputs": word}])
    vault.set_budget(max_queries=vault.store.counts()["queries"])

    result = wait_job(jobs.start(verify=original.id, oracle=oracle, walks_per_state=0))
    assert result["status"] == "refuted"
    assert result["last_counterexample"] == word and result["system_queries"] == 0


# A door that opens with `enter` after `knock`, unless the file CHANGED exists: a target that changes while its adapter
# stays the same version.
DOOR = textwrap.dedent("""
    from pathlib import Path

    from otchri.adapter import Adapter, action

    class Door(Adapter):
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
    """Load the door adapter; returns the file whose existence changes the target."""
    changed = tmp_path / "changed"
    (tmp_path / "door.py").write_text(DOOR.format(changed=str(changed)))
    project.set_input_adapter(tmp_path / "door.py")
    (tmp_path / "mapper.py").write_text("def abstract(raw):\n    return raw['msg']\n")
    project.set_output_mapper(tmp_path / "mapper.py")
    return changed


def test_every_verification_draws_new_tests(project, tmp_path):
    # Verify a model twice with the options of its learning job: each time tests reach the system, with a seed that no
    # job has used, also after a restart.
    _load_door(project, tmp_path)
    source = JobRegistry(project).start(walks_per_state=5)
    assert wait_job(source)["status"] == "done"
    seeds = [source.params["seed"]]
    for _ in range(2):
        job = JobRegistry(project).start(verify=source.id, walks_per_state=5)
        status = wait_job(job)
        assert status["status"] == "verified" and status["system_queries"] > 0, status
        assert job.params["seed"] not in seeds
        seeds.append(job.params["seed"])


def test_verify_notices_that_the_target_changed(project, tmp_path):
    # Change the target after learning and verify with the same options: the old model must not pass. Learning twice
    # leaves a stored answer for each of the job's own tests, so only new tests can notice the change.
    changed = _load_door(project, tmp_path)
    jobs = JobRegistry(project)
    for _ in range(2):
        source = jobs.start(walks_per_state=5)
        assert wait_job(source)["status"] == "done"
    changed.touch()
    assert wait_job(jobs.start(verify=source.id, walks_per_state=5))["status"] in ("refuted", "needs_refinement")


def test_a_new_adapter_version_learns_a_changed_target_in_one_job(project, tmp_path):
    # After a change, the stored traces stop the next job, whose report says to load a new version. That one starts
    # without them, so a single job learns what the target does now.
    changed = _load_door(project, tmp_path)
    jobs = JobRegistry(project)
    assert wait_job(jobs.start(walks_per_state=5))["hypothesis_states"] == 2
    changed.touch()
    stopped = wait_job(jobs.start(walks_per_state=5, seed=2))
    assert stopped["refinement_report"]["cause"] == "not_reproduced"
    assert "without same_as" in stopped["refinement_report"]["next"]
    project.set_input_adapter(tmp_path / "door.py", {"deployment": 2})
    relearned = wait_job(jobs.start(walks_per_state=5))
    assert relearned["status"] == "done" and relearned["hypothesis_states"] == 1


def test_a_verification_answered_by_stored_traces_is_not_tested(project, tmp_path):
    # Repeat the learning job's own tests by naming its seed. No test reaches the system, so the job does not say
    # verified, says how to test, and still offers the model, also after a restart.
    _load_door(project, tmp_path)
    jobs = JobRegistry(project)
    for _ in range(2):  # the second job also finishes the test that stopped early at the first one's counterexample
        source = jobs.start(walks_per_state=5)
        assert wait_job(source)["status"] == "done"
    job = jobs.start(verify=source.id, walks_per_state=5, seed=source.params["seed"])
    status = wait_job(job)
    assert status["status"] == "not_tested" and status["system_queries"] == 0
    assert status["verification"] == {"source_job": source.id, "stored_evidence_only": True}
    assert status["next_tools"][0].startswith(f"start_learning(verify='{source.id}'")
    restored = JobRegistry(project).get(job.id)
    assert restored.status == "not_tested" and restored.model == job.model == source.model
    assert restored.verification_ready and restored.provisional() is None


def test_a_refuted_model_names_both_ways_on(project, tmp_path):
    # The counterexample may correct a wrong model or come from a target that changed, which needs a new version.
    _load_door(project, tmp_path)
    jobs = JobRegistry(project)
    untested = jobs.start(walks_per_state=0)
    assert wait_job(untested)["hypothesis_states"] == 1
    status = wait_job(jobs.start(verify=untested.id, walks_per_state=10))
    assert status["status"] == "refuted"
    (hint,) = status["next_tools"]
    assert "learning again corrects the model" in hint
    assert "If the target changed" in hint and "without same_as" in hint


def test_verify_uses_saved_bounds_for_its_queries(project, tmp_path):
    # A verification job answers a blocked input with the same bound as the source model.
    load_counter(project, tmp_path, limit=2)
    project.add_scenarios([{"inputs": ["inc", "inc"]}])
    jobs = JobRegistry(project)
    original = jobs.start(alphabet=["inc"], oracle="scenarios", bounds=[{"up": ["inc"], "max": 1}])
    assert wait_job(original)["status"] == "done"

    result = wait_job(jobs.start(verify=original.id, oracle="scenarios"))
    assert result["status"] == "not_tested"  # the learning job already ran the only scenario
    assert result["params"]["bounds"] == original.params["bounds"] and result["synthetic_steps"] == 1


def test_job_status_identifies_verification_using_only_stored_evidence(project, tmp_path):
    load_conn(project, tmp_path, terminal=False)
    jobs = JobRegistry(project)
    original = jobs.start(alphabet=["hello"], walks_per_state=0)
    assert wait_job(original)["status"] == "done"
    project.run_word(["hello", "hello"])
    project.add_scenarios([{"inputs": ["hello", "hello"]}])
    checked = jobs.start(verify=original.id, oracle="scenarios",
                         properties=[{"kind": "never", "target": "hello / ERR"}])
    status = wait_job(checked)

    assert status["status"] == "not_tested"
    assert status["verification"] == {"source_job": original.id, "stored_evidence_only": True}
    assert status["model_status"] == {"inspectable": True, "eligible_for_verification": True, "checks_completed": True,
                                      "oracle_comparisons": {"completed": 1, "passed": 1, "planned": 1}}
    assert status["system_queries"] == 0 and status["system_runs_by_purpose"] == {}
    assert status["reused_from_store"] == 1 and status["synthetic_steps"] == 0
    assert [phase["phase"] for phase in status["phases"]] == [
        "preflight", "load_model", "stored_traces", "properties", "equivalence",
    ]
    oracle = status["phases"][4]
    assert oracle["oracle_comparisons"] == oracle["oracle_passes"] == oracle["reused_from_store"] == 1
    restored = JobRegistry(project).get(checked.id)
    assert restored.brief()["verification"] == status["verification"]
    assert restored.status_dict()["phases"] == status["phases"]


@pytest.mark.parametrize("attributed", [False, True])
def test_restored_legacy_job_keeps_saved_live_totals(project, tmp_path, attributed):
    load_conn(project, tmp_path, terminal=False)
    source = JobRegistry(project).start(alphabet=["hello"], walks_per_state=0)
    assert wait_job(source)["status"] == "done"
    legacy = {"job": "job_legacy", "t": source.started_at}
    project.store.log_event("learning", legacy | {"type": "started", "params": source.params | {"verify": source.id},
                                                  "seeded_traces": 1})
    project.store.log_event("learning", legacy | {"type": "hypothesis", "round": 1, "states": 1, "model": source.model})
    project.store.add_run(project.adapter_id, ["hello"], [{"msg": "HELLO"}], purpose="equivalence",
                          job_id=legacy["job"] if attributed else None)
    project.store.log_event("learning", legacy | {"type": "verified", "model": source.model, "queries": 3,
                                                  "steps": 4, "reused": 1})

    restored = JobRegistry(project).get(legacy["job"])
    status = restored.status_dict()
    assert restored.brief()["system_queries"] == status["system_queries"] == 3
    assert status["system_steps"] == 4
    expected = {"unattributed": {"queries": 3 - attributed, "steps": 4 - attributed}}
    if attributed:
        expected["equivalence"] = {"queries": 1, "steps": 1}
    assert status["system_runs_by_purpose"] == expected
    assert status["model_status"]["oracle_comparisons"] is None
    assert status["verification"] == {"source_job": source.id, "stored_evidence_only": False}
