"""Terminal outputs (the mapper's TERMINAL) and parallel adapter workers, with their independence checks."""

import json
import textwrap

import pytest
from conftest import COUNTER_ADAPTER, MAPPER, load_counter, wait_job
from conftest import load_conn as _conn

from otchri.analysis.model import run
from otchri.core.obstree import Conflict
from otchri.core.project import Run
from otchri.core.store import COMPLETE, INTERFERED, PARALLEL_PENDING
from otchri.learning.heuristics import determinism
from otchri.learning.heuristics.bounds import BOUNDED
from otchri.learning.heuristics.refinement import conflict_report
from otchri.learning.jobs.job import LearningJob
from otchri.learning.jobs.registry import JobRegistry
from otchri.learning.system import parallel


def _transitions(transitions):
    return sorted(json.dumps(t, sort_keys=True) for t in transitions)


def test_lookup_fills_past_a_terminal_output():
    # Infer a suffix from a known terminal output and verify a contradictory observation is reported.
    from otchri.core.obstree import ObservationTree

    tree = ObservationTree()
    tree.insert(["a", "b"], ["x", "END"])
    assert tree.lookup(["a", "b", "a", "a"]) is None
    assert tree.lookup(["a", "b", "a", "a"], frozenset({"END"})) == ["x", "END", "END", "END"]
    assert tree.lookup(["b"], frozenset({"END"})) is None
    tree.insert(["a", "b", "a"], ["x", "END", "y"], run_id=7)
    assert tree.terminal_violations(frozenset({"END"}))[0]["observed"] == "y"


def test_terminal_outputs_skip_dead_steps_and_learn_the_same_model(tmp_path):
    # Learn with and without terminal declarations and verify the same state count with fewer live steps.
    from otchri.core.project import Project

    models, counts = {}, {}
    for terminal in (False, True):
        project = Project(tmp_path / f"p{terminal}", step_timeout=2.0, reset_timeout=5.0)
        summary = _conn(project, tmp_path, terminal=terminal)
        assert ("terminal" in summary) == terminal
        st = wait_job(JobRegistry(project).start(walks_per_state=20, seed=3))
        assert st["status"] == "done", st
        models[terminal] = st["hypothesis_states"]
        counts[terminal] = (st["system_steps"], st["steps_skipped_after_terminal"])
        project.close()
    assert models[True] == models[False]
    assert counts[False][1] == 0
    assert counts[True][1] > 0 and counts[True][0] < counts[False][0]


def test_a_wrong_terminal_declaration_is_caught_while_learning(project, tmp_path):
    # Audit every terminal shortcut and verify that a live contradiction produces a refinement report.
    _conn(project, tmp_path, reopens=True)
    st = wait_job(JobRegistry(project).start(walks_per_state=20, terminal_audit_every=1))  # every NO_CONN runs on
    assert st["status"] == "needs_refinement"
    report = st["refinement_report"]
    assert report["kind"] == "terminal_violation" and report["terminal"] == "NO_CONN"
    assert report["observed"] != "NO_CONN" and "TERMINAL" in report["next"]


@pytest.mark.parametrize("stored", [True, False], ids=["already-stored", "worker-setup"])
def test_a_terminal_violation_stops_before_learning(project, tmp_path, monkeypatch, stored):
    # Check evidence already in the store and evidence added by the isolation probes.
    summary = _conn(project, tmp_path, reopens=True)
    assert summary["terminal"]["violations"] == 0
    word = ["bye", "data", "hello"]
    if stored:
        project.run_word(word)
    monkeypatch.setattr(parallel, "_words", lambda *args: [tuple(word)])
    job = JobRegistry(project).start(workers=2, walks_per_state=0)
    st = wait_job(job)
    assert st["status"] == "needs_refinement" and st["round"] == 0
    assert st["refinement_report"]["kind"] == "terminal_violation"
    assert st["refinement_report"]["inputs"] == word
    probes = [event for event in job.events if event["type"] == "independence_check"]
    assert len(probes) == (0 if stored else 1)


def test_equivalence_audits_an_inferred_suffix_after_a_cached_terminal(project, tmp_path):
    # Verify that an equivalence test audits a cached terminal shortcut and reports a reopening connection.
    _conn(project, tmp_path, reopens=True)
    project.run_word(["bye", "data"])
    word = ["bye", "data", "hello"]
    project.add_scenarios([{"inputs": word}])
    st = wait_job(JobRegistry(project).start(oracle="scenarios", terminal_audit_every=1))
    assert st["status"] == "needs_refinement"
    assert st["refinement_report"]["kind"] == "terminal_violation"
    assert st["refinement_report"]["inputs"] == word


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
    project.set_input_adapter(tmp_path / "vault.py", {"shared": str(tmp_path / "state")} if shared else {})
    (tmp_path / "m.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_output_mapper(tmp_path / "m.py")


def test_independent_workers_learn_the_same_model(project, tmp_path):
    # Compare serial and parallel models, verify accepted worker traces, and check reuse of the isolation result.
    _vault(project, tmp_path)
    jobs = JobRegistry(project)
    one = wait_job(jobs.start(walks_per_state=15))
    three = wait_job(jobs.start(walks_per_state=15, workers=3, seed=2))
    assert one["status"] == three["status"] == "done"
    assert one["hypothesis_states"] == three["hypothesis_states"] == 2
    assert three["parallel"]["workers"] == 3 and three["parallel"]["independence"]["ok"]
    assert _transitions(jobs.get(three["job_id"]).model["transitions"]) == _transitions(
        jobs.get(one["job_id"]).model["transitions"])
    concurrent = [run for run in project.store.list_runs(limit=10_000)
                  if run.get("job_id") == three["job_id"] and "worker" in run]
    assert {run["worker"] for run in concurrent} == {0, 1, 2}
    assert {run["status"] for run in concurrent} == {"complete"}
    assert project.store.pending_parallel_runs(three["job_id"]) == []
    # Reuse the earlier isolation check without scheduling another random walk.
    again = wait_job(jobs.start(walks_per_state=0, workers=2, seed=4))
    assert again["status"] == "done"
    assert again["parallel"]["independence"]["checked"].startswith("earlier")
    restored = JobRegistry(project).get(again["job_id"]).status_dict()
    assert restored["parallel"] == again["parallel"]


@pytest.mark.parametrize("workers_match", [True, False], ids=["parallel", "fallback"])
@pytest.mark.parametrize("verify", [False, True], ids=["learn", "verify"])
def test_worker_setup_evidence_reaches_the_current_job(project, tmp_path, monkeypatch, workers_match, verify):
    # Startup probes introduce the word that exposes the cap. A mismatching worker hides the failed decrement.
    adapter = tmp_path / "counter.py"
    adapter.write_text(COUNTER_ADAPTER.read_text().replace(
        'raw = {"ok": ok}', 'raw = {"ok": ok or bool(self.worker and self.config["worker_mismatch"])}'
    ))
    project.set_input_adapter(adapter, {"limit": 8, "worker_mismatch": not workers_match})
    mapper = tmp_path / "mapper.py"
    mapper.write_text(MAPPER)
    project.set_output_mapper(mapper)
    word = ["inc"] * 10 + ["dec"] * 9
    expected = ["ok"] * (len(word) - 1) + ["no"]
    monkeypatch.setattr(parallel, "_words", lambda *args: [tuple(word)])
    jobs = JobRegistry(project)
    options = {"walks_per_state": 0, "stop_on_counter": False}
    if verify:
        source = jobs.start(**options)
        assert wait_job(source)["status"] == "done"
        assert [step["output"] for step in run(source.model, word)["steps"]] != expected
        assert project.view().tree.lookup(word) is None
        options["verify"] = source.id

    job = jobs.start(workers=2, **options)
    status = wait_job(job)
    assert status["status"] == ("refuted" if verify else "done"), status
    assert status["parallel"]["independence"]["ok"] is workers_match
    assert status["parallel"]["workers"] == (2 if workers_match else 1)
    probes = [r for r in project.store.list_runs(limit=1000)
              if r.get("job_id") == job.id and r["purpose"] == "independence"]
    concurrent = [r for r in probes if "worker" in r]
    assert concurrent and {r["status"] for r in concurrent} == {COMPLETE if workers_match else INTERFERED}
    assert not project.store.pending_parallel_runs(job.id)
    evidence_ids = {r["run_id"] for r in probes if r["status"] == COMPLETE}
    counterexamples = [event for event in job.events if event["type"] == "counterexample"]
    assert counterexamples and counterexamples[0]["oracle"] == "stored trace"
    assert counterexamples[0]["run_id"] in evidence_ids
    if verify:
        assert status["system_queries"] == len(probes)
        assert set(status["system_runs_by_purpose"]) == {"independence"}
    else:
        assert [step["output"] for step in run(job.model, word)["steps"]] == expected


def test_worker_setup_evidence_can_exceed_the_output_budget_before_learning(project, tmp_path, monkeypatch):
    load_counter(project, tmp_path, limit=1)
    monkeypatch.setattr(parallel, "_words", lambda *args: [("inc", "dec", "dec")])

    status = wait_job(JobRegistry(project).start(workers=2, max_outputs=1, walks_per_state=0))

    assert status["status"] == "needs_refinement" and status["round"] == 0
    assert status["system_queries"] == status["system_runs_by_purpose"]["independence"]["queries"] > 0
    report = status["refinement_report"]
    assert report["kind"] == "output_variety" and report["distinct_outputs"] == 2


def test_worker_setup_outputs_count_towards_the_budget_during_learning(project, tmp_path, monkeypatch):
    load_counter(project, tmp_path, limit=1)
    monkeypatch.setattr(parallel, "_words", lambda *args: [("inc", "dec", "dec"), ("dec",)])
    project.add_scenarios([{"inputs": ["inc", "inc"]}])
    bounds = [{"up": ["inc"], "down": ["dec"], "max": 1}]

    status = wait_job(JobRegistry(project).start(workers=2, oracle="scenarios", max_outputs=2, bounds=bounds))

    assert status["status"] == "needs_refinement"
    report = status["refinement_report"]
    assert report["kind"] == "output_variety" and report["distinct_outputs"] == 3
    assert report["bounded_output"] == BOUNDED
    assert status["system_runs_by_purpose"]["independence"]["queries"] > 0
    # the stored isolation runs refute the first hypothesis, so learning queries too; it never sends inc, so the
    # output that passes the budget came from the worker setup's runs
    learning = [r for r in project.store.list_runs(limit=50) if r["purpose"] != "independence"]
    assert all("inc" not in r["inputs"] for r in learning)


def test_independence_replays_the_same_parameter_classes(project, tmp_path):
    # Compare solo and concurrent runs of a parameterized action using the same concrete class choices.
    adapter = tmp_path / "adapter.py"
    adapter.write_text(VAULT + """
    @action(params={"value": {"left": "left", "right": "right"}})
    def echo(self, value):
        return value
""")
    project.set_input_adapter(adapter)
    mapper = tmp_path / "mapper.py"
    mapper.write_text("def abstract(raw): return raw\n")
    project.set_output_mapper(mapper)
    hosts = project.worker_hosts(2)
    try:
        result = parallel.check(project, project.view(), hosts, ["echo"], 2, seed=3)
        assert result["ok"], result
    finally:
        hosts[1].close()


def test_independence_hands_each_run_made_alone_to_admit(project, tmp_path):
    # The isolation check gives every run it made one at a time to `admit`, with its abstract inputs and outputs,
    # so a job adds it to its evidence through the on-run checks.
    load_counter(project, tmp_path)
    admitted = []
    hosts = project.worker_hosts(2)
    try:
        result = parallel.check(project, project.view(), hosts, ["inc", "dec"], 3, seed=1,
                                admit=lambda *run: admitted.append(run))
    finally:
        hosts[1].close()
    assert result["ok"], result
    assert admitted and len(admitted) == len({inputs for inputs, _, _ in admitted})
    for inputs, outputs, run_id in admitted:
        stored = project.store.run(run_id)
        assert stored["purpose"] == "independence" and "worker" not in stored
        assert tuple(stored["inputs"]) == inputs and len(outputs) == len(inputs)


FLIP = textwrap.dedent("""
    from otchri.adapter import Adapter, action

    class Flip(Adapter):
        calls = 0

        def reset(self):
            pass

        @action()
        def ping(self):
            Flip.calls += 1
            return "even" if Flip.calls % 2 == 0 else "odd"
""")


def test_isolation_run_that_conflicts_stops_before_the_concurrent_runs(project, tmp_path, monkeypatch):
    # A run the isolation check makes alone goes through the job's on-run checks at once: one that contradicts the
    # stored evidence stops the job with a conflict before any concurrent round, and the report does not claim the
    # conflict was in the stored traces before the job.
    (tmp_path / "flip.py").write_text(FLIP)
    (tmp_path / "mapper.py").write_text("def abstract(raw): return raw\n")
    project.set_input_adapter(tmp_path / "flip.py")  # validation stores ping / odd
    project.set_output_mapper(tmp_path / "mapper.py")
    monkeypatch.setattr(parallel, "_words", lambda *args: [("ping",), ("ping", "ping")])
    job = JobRegistry(project).start(workers=2, walks_per_state=0)
    status = wait_job(job)
    assert status["status"] == "needs_refinement", status
    assert status["refinement_report"]["kind"] in ("conflict", "nondeterministic")
    assert "before_first_query" not in status["refinement_report"]
    runs = [r for r in project.store.list_runs(limit=100) if r.get("job_id") == job.id]
    assert not any("worker" in r for r in runs if r["purpose"] == "independence")


def test_shared_state_fails_the_independence_check_and_learns_on_one_worker(project, tmp_path):
    # Share worker state and verify isolation fails, affected traces are excluded, and serial learning succeeds.
    _vault(project, tmp_path, shared=True)
    st = wait_job(JobRegistry(project).start(walks_per_state=30, workers=4))
    assert st["status"] == "done"
    par = st["parallel"]
    assert par["workers"] == 1 and par["requested"] == 4
    assert not par["independence"]["ok"] and par["independence"]["differences"]
    assert "self.worker" in par["independence"]["next"]
    interfered = [r for r in project.store.list_runs(limit=1000) if r["status"] == INTERFERED]
    assert interfered and all(r["purpose"] == "independence" for r in interfered)
    assert len(project.view().conflicts) == 0  # interfered runs are not evidence


def test_interference_during_learning_stops_the_job(project, tmp_path, monkeypatch):
    # Bypass the initial isolation check and verify that a later conflict stops learning and invalidates the result.
    _vault(project, tmp_path, shared=True)
    monkeypatch.setattr(parallel, "check", lambda *a, **k: {"ok": True, "workers": 4})  # a check that missed it
    st = wait_job(JobRegistry(project).start(walks_per_state=40, workers=4))
    assert st["status"] == "needs_refinement", st
    report = st["refinement_report"]
    assert report["kind"] == "interference"
    assert project.store.run(report["parallel_run"]["run_id"])["status"] == INTERFERED
    # one set of replays, made alone, decides it
    assert len(report["alone"]["run_ids"]) == 6 and report["alone"]["output"] != report["parallel_run"]["output"]
    assert st["system_runs_by_purpose"]["determinism"]["queries"] == 6
    assert len(project.view().conflicts) == 0
    assert project.store.get_meta("independence")[project.adapter_id]["ok"] is False


def test_nondeterminism_met_in_parallel_is_not_blamed_on_the_workers(project, tmp_path, monkeypatch):
    # Every worker answers A and B in turn by itself. The replays alone disagree too, so the system is named.
    (tmp_path / "turns.py").write_text(textwrap.dedent("""
        from otchri.adapter import Adapter, action

        class Turns(Adapter):
            resets = 0

            def reset(self):
                Turns.resets += 1

            @action()
            def go(self):
                return "AB"[Turns.resets % 2]
    """))
    (tmp_path / "mapper.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_input_adapter(tmp_path / "turns.py")
    project.set_output_mapper(tmp_path / "mapper.py")
    monkeypatch.setattr(parallel, "check", lambda *a, **k: {"ok": True, "workers": 2})
    job = JobRegistry(project).start(walks_per_state=20, workers=2)
    st = wait_job(job)
    report = st["refinement_report"]
    assert report["kind"] == "conflict" and report["cause"] == "nondeterministic" and report["lean"] == "system"
    assert "candidate" in report and not project.store.pending_parallel_runs(job.id)


def test_two_parallel_runs_that_are_both_wrong_show_interference(project, tmp_path):
    # Two workers give two different answers, and neither is the one given alone: both runs are the workers' fault.
    (tmp_path / "named.py").write_text(textwrap.dedent("""
        from otchri.adapter import Adapter, action

        class Named(Adapter):
            def reset(self):
                pass

            @action()
            def go(self):
                return f"worker {self.worker}" if self.worker else "alone"
    """))
    (tmp_path / "mapper.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_input_adapter(tmp_path / "named.py")
    project.set_output_mapper(tmp_path / "mapper.py")
    hosts, ids = project.worker_hosts(3), []
    try:
        for host in hosts[1:]:
            with Run(project, "equivalence", host, job_id="job_test", worker=host.worker) as made:
                made.reset(required_steps=1)
                made.step("go", {})
                ids.append(made.finish())
            project.remember_symbols(project.mapper_id, ids[-1], project.map_raws(made.raws))
    finally:
        for host in hosts[1:]:
            host.close()
    conflict = Conflict(("go",), "worker 1", "worker 2", *ids)
    report = determinism.check(project, conflict, conflict_report(project, conflict), parallel=ids)
    assert report["kind"] == "interference" and report["alone"]["output"] == "alone"
    assert {project.store.run(i)["status"] for i in ids} == {INTERFERED}


def _class_conflict(project, tmp_path, answer, workers):
    """Run ``go`` once per worker number, with another parameter class each time, and report the conflict.

    :param answer: Expression for what ``go`` returns, from ``self.worker`` and ``S.resets``.
    :param workers: The worker of each of the two runs; 0 makes the run alone, on the project's own.
    :return: The job, the IDs of the two runs, and the job's report.
    """
    (tmp_path / "classes.py").write_text(textwrap.dedent(f"""
        from otchri.adapter import Adapter, action

        class S(Adapter):
            resets = 0

            def reset(self):
                S.resets += 1

            @action(params={{"n": {{"small": 1, "big": 100}}}})
            def go(self, n):
                return {answer}
    """))
    (tmp_path / "mapper.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_input_adapter(tmp_path / "classes.py")
    project.set_output_mapper(tmp_path / "mapper.py")
    job = LearningJob(project, {"adapter_id": project.adapter_id, "mapper_id": project.mapper_id, "alphabet": ["go"],
                                "walk_len": 2, "workers": 2})
    hosts, ids, symbols = project.worker_hosts(max(workers) + 1), [], []
    try:
        for worker, label in zip(workers, ("small", "big"), strict=True):
            with Run(project, "equivalence", hosts[worker], job_id=job.id, worker=worker or None) as made:
                made.reset(required_steps=1)
                made.step("go", {"n": label})
                ids.append(made.finish())
            symbols.append(project.map_raws(made.raws))
            project.remember_symbols(project.mapper_id, ids[-1], symbols[-1])
    finally:
        for host in hosts[1:]:
            host.close()
    return job, ids, job._report_conflict(Conflict(("go",), symbols[0][0], symbols[1][0], *ids))


def test_the_parallel_run_of_a_class_conflict_is_replayed_first(project, tmp_path):
    # Both runs are wrong: the lone one met leftover state, the parallel one was disturbed. The parallel run is
    # replayed first, so it is discarded as interference instead of becoming evidence unchecked.
    _, (lone, disturbed), report = _class_conflict(
        project, tmp_path, "'disturbed' if self.worker else 'leftover' if S.resets == 1 else 'normal'", (0, 1))
    assert report["kind"] == "interference" and report["parallel_run"]["run_id"] == disturbed
    assert project.store.run(disturbed)["status"] == INTERFERED
    assert project.store.run(lone)["status"] == COMPLETE


def test_a_parallel_run_that_was_not_replayed_keeps_parallel_runs_out(project, tmp_path):
    # Two parallel runs drew different classes on a target that answers at random. The first one's replays settle the
    # diagnosis, so the second is never replayed: the report names it and the job does not accept its parallel runs.
    job, (first, second), report = _class_conflict(
        project, tmp_path, "'AB'[(S.resets + self.worker) % 2]", (1, 2))
    assert report["cause"] == "nondeterministic"
    assert report["determinism_check"]["not_replayed"] == [second]
    assert "stay out of the evidence" in report["explanation"] and job._parallel_unconfirmed
    assert {project.store.run(i)["status"] for i in (first, second)} == {PARALLEL_PENDING}


def test_workers_out_of_range(project, tmp_path):
    # Request zero workers and verify that job parameter validation rejects it.
    _vault(project, tmp_path)
    with pytest.raises(ValueError, match="workers"):
        JobRegistry(project).start(workers=0)
