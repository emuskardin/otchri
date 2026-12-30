"""Terminal outputs (the output mapper's TERMINAL) and parallel input mapper workers, with their independence checks."""

import itertools
import json
import textwrap
from contextlib import nullcontext

import pytest
from aalpy.oracles import ParallelOracleWrapper
from conftest import COUNTER_INPUT_MAPPER, OUTPUT_MAPPER, load_counter, wait_experiment
from conftest import load_conn as _conn

from otchri.analysis.model import run
from otchri.core.bounds import BOUNDED
from otchri.core.obstree import Conflict
from otchri.core.store import COMPLETE, INTERFERED, PARALLEL_PENDING
from otchri.input_mapper.host import WorkerError
from otchri.learning.checks.pipeline import Stop
from otchri.learning.experiments.experiment import Experiment
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.learning.refinement import determinism
from otchri.learning.refinement.reports import conflict_report
from otchri.learning.system import parallel


def _check_words(monkeypatch, *words):
    """Let the isolation check run these words, in turn, instead of random ones."""
    turn = itertools.cycle(words)
    monkeypatch.setattr(ParallelOracleWrapper, "random_word", lambda *args: next(turn))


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
    tree.insert(["a", "b", "a"], ["x", "END", "y"], query_id=7)
    assert tree.terminal_violations(frozenset({"END"}))[0]["observed"] == "y"


def test_terminal_outputs_skip_dead_steps_and_learn_the_same_model(tmp_path):
    # Learn with and without terminal declarations and verify the same state count with fewer live steps.
    from otchri.core.project.project import Project

    models, counts = {}, {}
    for terminal in (False, True):
        project = Project(tmp_path / f"p{terminal}", step_timeout=2.0, reset_timeout=5.0)
        summary = _conn(project, tmp_path, terminal=terminal)
        assert ("terminal" in summary) == terminal
        st = wait_experiment(ExperimentRegistry(project).start(walks_per_state=20, seed=3))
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
    # every NO_CONN runs on
    st = wait_experiment(ExperimentRegistry(project).start(walks_per_state=20, terminal_audit_every=1))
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
        project.query_sul(word)
    _check_words(monkeypatch, tuple(word))
    experiment = ExperimentRegistry(project).start(workers=2, walks_per_state=0)
    st = wait_experiment(experiment)
    assert st["status"] == "needs_refinement" and st["learning_round"] == 0
    assert st["refinement_report"]["kind"] == "terminal_violation"
    assert st["refinement_report"]["inputs"] == word
    probes = [event for event in experiment.events if event["type"] == "independence_check"]
    assert len(probes) == (0 if stored else 1)


def test_equivalence_audits_an_inferred_suffix_after_a_cached_terminal(project, tmp_path):
    # Verify that an equivalence test audits a cached terminal shortcut and reports a reopening connection.
    _conn(project, tmp_path, reopens=True)
    project.query_sul(["bye", "data"])
    word = ["bye", "data", "hello"]
    project.add_scenarios([{"inputs": word}])
    st = wait_experiment(ExperimentRegistry(project).start(oracle="scenarios", terminal_audit_every=1))
    assert st["status"] == "needs_refinement"
    assert st["refinement_report"]["kind"] == "terminal_violation"
    assert st["refinement_report"]["inputs"] == word


# The vault keeps its state either in the input mapper (one per worker: independent) or in a file all workers share.
VAULT = textwrap.dedent("""
    from pathlib import Path
    from otchri.input_mapper import InputMapper, action

    class Vault(InputMapper):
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
    project.set_input_mapper(tmp_path / "vault.py", {"shared": str(tmp_path / "state")} if shared else {})
    (tmp_path / "m.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_output_mapper(tmp_path / "m.py")


def test_independent_workers_learn_the_same_model(project, tmp_path):
    # Compare serial and parallel models, verify accepted worker traces, and check reuse of the isolation result.
    _vault(project, tmp_path)
    experiments = ExperimentRegistry(project)
    one = wait_experiment(experiments.start(walks_per_state=15))
    three = wait_experiment(experiments.start(walks_per_state=15, workers=3, seed=2))
    assert one["status"] == three["status"] == "done"
    assert one["hypothesis_states"] == three["hypothesis_states"] == 2
    assert three["parallel"]["workers"] == 3 and three["parallel"]["independence"]["ok"]
    assert _transitions(experiments.get(three["experiment_id"]).model["transitions"]) == _transitions(
        experiments.get(one["experiment_id"]).model["transitions"])
    concurrent = [run for run in project.store.list_queries(limit=10_000)
                  if run.get("experiment_id") == three["experiment_id"] and "worker" in run]
    assert {run["worker"] for run in concurrent} == {0, 1, 2}
    assert {run["status"] for run in concurrent} == {"complete"}
    assert project.store.pending_parallel_queries(three["experiment_id"]) == []
    # Reuse the earlier isolation check without scheduling another random walk.
    again = wait_experiment(experiments.start(walks_per_state=0, workers=2, seed=4))
    assert again["status"] == "done"
    assert again["parallel"]["independence"]["checked"].startswith("earlier")
    restored = ExperimentRegistry(project).get(again["experiment_id"]).status_dict()
    assert restored["parallel"] == again["parallel"]


@pytest.mark.parametrize("workers_match", [True, False], ids=["parallel", "fallback"])
@pytest.mark.parametrize("verify", [False, True], ids=["learn", "verify"])
def test_the_isolation_checks_queries_are_evidence_when_the_workers_agree(project, tmp_path, monkeypatch, workers_match,
                                                                          verify):
    # The check runs the word that exposes the cap. When the workers agree, its queries refute a model without the cap.
    # When one hides the failed decrement, none of its queries count and the experiment goes on with one worker.
    input_mapper = tmp_path / "counter.py"
    input_mapper.write_text(COUNTER_INPUT_MAPPER.read_text().replace(
        'raw = {"ok": ok}', 'raw = {"ok": ok or bool(self.worker and self.config["worker_mismatch"])}'
    ))
    project.set_input_mapper(input_mapper, {"limit": 8, "worker_mismatch": not workers_match})
    output_mapper = tmp_path / "output_mapper.py"
    output_mapper.write_text(OUTPUT_MAPPER)
    project.set_output_mapper(output_mapper)
    word = ["inc"] * 10 + ["dec"] * 9
    expected = ["ok"] * (len(word) - 1) + ["no"]
    _check_words(monkeypatch, tuple(word))
    experiments = ExperimentRegistry(project)
    options = {"walks_per_state": 0, "stop_on_counter": False}
    if verify:
        source = experiments.start(**options)
        assert wait_experiment(source)["status"] == "done"
        assert [step["output"] for step in run(source.model, word)["steps"]] != expected
        options["verify"] = source.id

    experiment = experiments.start(workers=2, **options)
    status = wait_experiment(experiment)
    assert status["parallel"]["independence"]["ok"] is workers_match
    assert status["parallel"]["workers"] == (2 if workers_match else 1)
    probes = [r for r in project.store.list_queries(limit=1000)
              if r.get("experiment_id") == experiment.id and r["purpose"] == "independence"]
    assert {r["worker"] for r in probes} == {0, 1}
    assert {r["status"] for r in probes} == {COMPLETE if workers_match else INTERFERED}
    assert not project.store.pending_parallel_queries(experiment.id)
    counterexamples = [event for event in experiment.events if event["type"] == "counterexample"]
    if not workers_match:
        assert status["status"] == ("not_tested" if verify else "done"), status
        assert not counterexamples and project.view().tree.lookup(word) is None
        return
    assert status["status"] == ("refuted" if verify else "done"), status
    assert counterexamples[0]["oracle"] == "stored trace"
    assert counterexamples[0]["query_id"] in {r["query_id"] for r in probes}
    if verify:
        assert set(status["system_queries_by_purpose"]) == {"independence"}
    else:
        assert [step["output"] for step in run(experiment.model, word)["steps"]] == expected


def test_worker_setup_evidence_can_exceed_the_output_budget_before_learning(project, tmp_path, monkeypatch):
    load_counter(project, tmp_path, limit=1)
    _check_words(monkeypatch, ("inc", "dec", "dec"))

    status = wait_experiment(ExperimentRegistry(project).start(workers=2, max_outputs=1, walks_per_state=0))

    assert status["status"] == "needs_refinement" and status["learning_round"] == 0
    assert status["system_queries"] == status["system_queries_by_purpose"]["independence"]["queries"] > 0
    report = status["refinement_report"]
    assert report["kind"] == "output_variety" and report["distinct_outputs"] == 2


def test_worker_setup_outputs_count_towards_the_budget_during_learning(project, tmp_path, monkeypatch):
    load_counter(project, tmp_path, limit=1)
    _check_words(monkeypatch, ("inc", "dec", "dec"), ("dec",))
    project.add_scenarios([{"inputs": ["inc", "inc"]}])
    bounds = [{"up": ["inc"], "down": ["dec"], "max": 1}]

    status = wait_experiment(ExperimentRegistry(project).start(workers=2, oracle="scenarios", max_outputs=2,
                                                               bounds=bounds))

    assert status["status"] == "needs_refinement"
    report = status["refinement_report"]
    assert report["kind"] == "output_variety" and report["distinct_outputs"] == 3
    assert report["bounded_output"] == BOUNDED
    assert status["system_queries_by_purpose"]["independence"]["queries"] > 0
    # the stored isolation queries refute the first hypothesis, so learning queries too; it never sends inc, so the
    # output that passes the budget came from the worker setup's queries
    learning = [r for r in project.store.list_queries(limit=50) if r["purpose"] != "independence"]
    assert all("inc" not in r["inputs"] for r in learning)


def test_independence_replays_the_same_parameter_classes(project, tmp_path):
    # Compare solo and concurrent queries of a parameterized action using the same concrete class choices.
    input_mapper = tmp_path / "input_mapper.py"
    input_mapper.write_text(VAULT + """
    @action(params={"value": {"left": "left", "right": "right"}})
    def echo(self, value):
        return value
""")
    project.set_input_mapper(input_mapper)
    output_mapper = tmp_path / "output_mapper.py"
    output_mapper.write_text("def abstract(raw): return raw\n")
    project.set_output_mapper(output_mapper)
    hosts = project.hosts.workers(2)
    try:
        result = parallel.check(project, project.input_abstraction(), hosts, ["echo"], 2)
        assert result["ok"], result
    finally:
        hosts[1].close()


@pytest.mark.parametrize("error", [WorkerError("port in use"), Stop("stopped")], ids=["input_mapper", "stop"])
def test_an_isolation_query_cut_short_by_another_worker_leaves_the_budget(project, tmp_path, monkeypatch, error):
    # One copy fails while another is in the middle of a word. The interrupted query is recorded with an error, and no
    # longer counts as running: the one query left in the budget can still be used.
    _vault(project, tmp_path)
    interrupt = ParallelOracleWrapper.query_with_interruption

    def fail_in_between(oracle, sul, other, word):
        def fail():
            raise error
        other.check_running = fail
        return interrupt(oracle, sul, other, word)

    monkeypatch.setattr(ParallelOracleWrapper, "query_with_interruption", fail_in_between)
    hosts = project.hosts.workers(2)
    try:
        with pytest.raises(Stop) if isinstance(error, Stop) else nullcontext():
            assert not parallel.check(project, project.input_abstraction(), hosts, ["open", "take"], 4)["ok"]
    finally:
        hosts[1].close()
    cut = [r for r in project.store.list_queries(limit=100) if r["status"] == "error"]
    assert len(cut) == 1 and "another worker" in project.store.query(cut[0]["query_id"])["error"]
    project.budget.set(max_queries=project.store.counts()["queries"] + 1)
    assert project.query_sul(["open"])["status"] == "complete"


FLIP = textwrap.dedent("""
    from otchri.input_mapper import InputMapper, action

    class Flip(InputMapper):
        calls = 0

        def reset(self):
            pass

        @action()
        def ping(self):
            Flip.calls += 1
            return "even" if Flip.calls % 2 == 0 else "odd"
""")


def test_a_system_that_varies_by_itself_fails_the_isolation_check_and_is_reported(project, tmp_path, monkeypatch):
    # Each copy answers odd and even in turn, also alone. The check fails, and the experiment goes on with one worker
    # and reports the system instead of the workers.
    (tmp_path / "flip.py").write_text(FLIP)
    (tmp_path / "output_mapper.py").write_text("def abstract(raw): return raw\n")
    project.set_input_mapper(tmp_path / "flip.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    _check_words(monkeypatch, ("ping",))
    status = wait_experiment(ExperimentRegistry(project).start(workers=2, walks_per_state=5))
    assert not status["parallel"]["independence"]["ok"]
    assert status["status"] == "needs_refinement" and status["parallel"]["workers"] == 1
    assert status["refinement_report"]["cause"] == "nondeterministic"


def test_an_isolation_query_that_contradicts_the_evidence_stops_before_learning(project, tmp_path):
    # The target changes after a query was stored. The workers agree with each other and not with that query: the
    # experiment reports the conflict without learning.
    (tmp_path / "answer").write_text("old")
    (tmp_path / "told.py").write_text(textwrap.dedent("""
        from pathlib import Path
        from otchri.input_mapper import InputMapper, action

        class Told(InputMapper):
            def reset(self):
                pass

            @action()
            def ask(self):
                return Path(self.config["answer"]).read_text()
    """))
    (tmp_path / "output_mapper.py").write_text("def abstract(raw): return raw\n")
    project.set_input_mapper(tmp_path / "told.py", {"answer": str(tmp_path / "answer")})
    project.set_output_mapper(tmp_path / "output_mapper.py")
    project.query_sul(["ask"])
    (tmp_path / "answer").write_text("new")
    status = wait_experiment(ExperimentRegistry(project).start(workers=2, walks_per_state=5))
    assert status["parallel"]["independence"]["ok"]
    assert status["status"] == "needs_refinement" and status["learning_round"] == 0
    assert status["refinement_report"]["cause"] == "not_reproduced"


def test_shared_state_fails_the_independence_check_and_learns_on_one_worker(project, tmp_path):
    # Share worker state and verify isolation fails, affected traces are excluded, and serial learning succeeds.
    _vault(project, tmp_path, shared=True)
    st = wait_experiment(ExperimentRegistry(project).start(walks_per_state=30, workers=4))
    assert st["status"] == "done"
    par = st["parallel"]
    assert par["workers"] == 1 and par["requested"] == 4
    assert not par["independence"]["ok"] and "copies" in par["independence"]["error"]
    assert "self.worker" in par["independence"]["next"]
    interfered = [r for r in project.store.list_queries(limit=1000) if r["status"] == INTERFERED]
    assert interfered and all(r["purpose"] == "independence" for r in interfered)
    assert len(project.view().conflicts) == 0  # interfered queries are not evidence


def test_interference_during_learning_stops_the_experiment(project, tmp_path, monkeypatch):
    # Bypass the initial isolation check and verify that a later conflict stops learning and invalidates the result.
    _vault(project, tmp_path, shared=True)
    monkeypatch.setattr(parallel, "check", lambda *a, **k: {"ok": True, "workers": 4})  # a check that missed it
    st = wait_experiment(ExperimentRegistry(project).start(walks_per_state=40, workers=4))
    assert st["status"] == "needs_refinement", st
    report = st["refinement_report"]
    assert report["kind"] == "interference"
    assert project.store.query(report["parallel_query"]["query_id"])["status"] == INTERFERED
    # one set of replays, made alone, decides it
    assert len(report["alone"]["query_ids"]) == 6 and report["alone"]["output"] != report["parallel_query"]["output"]
    assert st["system_queries_by_purpose"]["determinism"]["queries"] == 6
    assert len(project.view().conflicts) == 0
    assert project.store.get_meta("independence")[project.input_mapper_id]["ok"] is False


def test_nondeterminism_met_in_parallel_is_not_blamed_on_the_workers(project, tmp_path, monkeypatch):
    # Every worker answers A and B in turn by itself. The replays alone disagree too, so the system is named.
    (tmp_path / "turns.py").write_text(textwrap.dedent("""
        from otchri.input_mapper import InputMapper, action

        class Turns(InputMapper):
            resets = 0

            def reset(self):
                Turns.resets += 1

            @action()
            def go(self):
                return "AB"[Turns.resets % 2]
    """))
    (tmp_path / "output_mapper.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_input_mapper(tmp_path / "turns.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    monkeypatch.setattr(parallel, "check", lambda *a, **k: {"ok": True, "workers": 2})
    experiment = ExperimentRegistry(project).start(walks_per_state=20, workers=2)
    st = wait_experiment(experiment)
    report = st["refinement_report"]
    assert report["kind"] == "conflict" and report["cause"] == "nondeterministic" and report["lean"] == "system"
    assert "suspected_bug" in report and not project.store.pending_parallel_queries(experiment.id)


def test_two_parallel_queries_that_are_both_wrong_show_interference(project, tmp_path):
    # Two workers give two different answers, and neither is the one given alone: both queries are the workers' fault.
    (tmp_path / "named.py").write_text(textwrap.dedent("""
        from otchri.input_mapper import InputMapper, action

        class Named(InputMapper):
            def reset(self):
                pass

            @action()
            def go(self):
                return f"worker {self.worker}" if self.worker else "alone"
    """))
    (tmp_path / "output_mapper.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_input_mapper(tmp_path / "named.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    hosts, ids = project.hosts.workers(3), []
    try:
        for host in hosts[1:]:
            with project.new_query("equivalence", host, experiment_id="experiment_test", worker=host.worker) as made:
                made.reset(required_steps=1)
                made.step("go", {})
                ids.append(made.finish())
            project.evidence.remember_symbols(project.output_mapper_id, ids[-1], project.map_raws(made.raws))
    finally:
        for host in hosts[1:]:
            host.close()
    conflict = Conflict(("go",), "worker 1", "worker 2", *ids)
    report = determinism.check(project, conflict, conflict_report(project, conflict), parallel=ids)
    assert report["kind"] == "interference" and report["alone"]["output"] == "alone"
    assert {project.store.query(i)["status"] for i in ids} == {INTERFERED}


def _class_conflict(project, tmp_path, answer, workers):
    """Run ``go`` once per worker number, with another parameter class each time, and report the conflict.

    :param answer: Expression for what ``go`` returns, from ``self.worker`` and ``S.resets``.
    :param workers: The worker of each of the two queries; 0 makes the query alone, on the project's own.
    :return: The experiment, the IDs of the two queries, and the experiment's report.
    """
    (tmp_path / "classes.py").write_text(textwrap.dedent(f"""
        from otchri.input_mapper import InputMapper, action

        class S(InputMapper):
            resets = 0

            def reset(self):
                S.resets += 1

            @action(params={{"n": {{"small": 1, "big": 100}}}})
            def go(self, n):
                return {answer}
    """))
    (tmp_path / "output_mapper.py").write_text("def abstract(raw):\n    return raw\n")
    project.set_input_mapper(tmp_path / "classes.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    experiment = Experiment(
        project,
        {
            "input_mapper_id": project.input_mapper_id,
            "output_mapper_id": project.output_mapper_id,
            "alphabet": ["go"],
            "walk_len": 2,
            "workers": 2,
        },
    )
    hosts, ids, symbols = project.hosts.workers(max(workers) + 1), [], []
    try:
        for worker, label in zip(workers, ("small", "big"), strict=True):
            with project.new_query("equivalence", hosts[worker], experiment_id=experiment.id,
                                   worker=worker or None) as made:
                made.reset(required_steps=1)
                made.step("go", {"n": label})
                ids.append(made.finish())
            symbols.append(project.map_raws(made.raws))
            project.evidence.remember_symbols(project.output_mapper_id, ids[-1], symbols[-1])
    finally:
        for host in hosts[1:]:
            host.close()
    conflict = Conflict(("go",), symbols[0][0], symbols[1][0], *ids)
    return experiment, ids, experiment._diagnosis.report(Stop("conflict", conflict=conflict))


def test_the_parallel_query_of_a_class_conflict_is_replayed_first(project, tmp_path):
    # Both queries are wrong: the lone one met leftover state, the parallel one was disturbed. The parallel query is
    # replayed first, so it is discarded as interference instead of becoming evidence unchecked.
    _, (lone, disturbed), report = _class_conflict(
        project, tmp_path, "'disturbed' if self.worker else 'leftover' if S.resets == 1 else 'normal'", (0, 1))
    assert report["kind"] == "interference" and report["parallel_query"]["query_id"] == disturbed
    assert project.store.query(disturbed)["status"] == INTERFERED
    assert project.store.query(lone)["status"] == COMPLETE


def test_a_parallel_query_that_was_not_replayed_keeps_parallel_queries_out(project, tmp_path):
    # Two parallel queries drew different classes on a target that answers at random. The first one's replays settle the
    # diagnosis, so the second is never replayed: the report names it and the experiment does not accept its parallel
    # runs.
    experiment, (first, second), report = _class_conflict(
        project, tmp_path, "'AB'[(S.resets + self.worker) % 2]", (1, 2))
    assert report["cause"] == "nondeterministic"
    assert report["determinism_check"]["not_replayed"] == [second]
    assert "stay out of the evidence" in report["explanation"] and experiment._diagnosis.unconfirmed
    assert {project.store.query(i)["status"] for i in (first, second)} == {PARALLEL_PENDING}


def test_workers_out_of_range(project, tmp_path):
    # Request zero workers and verify that experiment parameter validation rejects it.
    _vault(project, tmp_path)
    with pytest.raises(ValueError, match="workers"):
        ExperimentRegistry(project).start(workers=0)
