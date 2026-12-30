"""An experiment's safety properties: checked on the finished model, with each violation run on the system."""

import random

import anyio
import pytest
from conftest import CONN, load_conn, load_counter, mealy, wait_experiment
from mcp import Client

from otchri.analysis.model import model_from_dict
from otchri.analysis.properties import check, parse
from otchri.learning.checks.final_model import Properties
from otchri.learning.checks.pipeline import Stop
from otchri.learning.experiments.experiment import Experiment
from otchri.learning.experiments.progress import DEFAULT_LIKELY_FINAL_MIN_TESTS
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.learning.system.oracles import RequiredThenRandomEqOracle
from otchri.learning.system.sul import RecordingSUL
from otchri.server.app import build_server

DATA = {"name": "no data", "kind": "never", "target": "^data / DATA"}
ONE_BYE = {"name": "one bye", "kind": "absent_after", "trigger": "^bye / BYE", "target": "^bye / BYE"}


def test_a_false_alarm_starts_learning_again(project, tmp_path):
    # Without tests AALpy returns a one-state model that breaks "one bye". The system refutes that, so AALpy learns
    # again with the witness, and the new model keeps the property.
    load_conn(project, tmp_path)
    experiment = ExperimentRegistry(project).start(walks_per_state=0, properties=[ONE_BYE])
    st = wait_experiment(experiment)
    assert st["status"] == "done", st
    assert st["counterexamples_by_oracle"] == {"property: one bye": 1}
    assert st["properties"] == [{"name": "one bye", "verdict": "holds"}]
    # each learning round's checks, in order: the finished model's come after AALpy's tests
    rounds = {e["round"]: e["ran"] for e in experiment.events if e["type"] == "checks"}
    assert [r["properties"]["outcome"] for r in rounds.values() if "properties" in r] == ["counterexample", "ok"]
    assert list(rounds[max(rounds)]) == ["state_budget", "growth", "equivalence_tests", "stored_traces", "properties"]


def test_violations_are_confirmed_on_the_system(project, tmp_path):
    # "no data" is violated for real: the experiment runs the witness, keeps it as a suspected bug and offers to judge
    # it.
    load_conn(project, tmp_path)
    renamed = {"name": "renamed", "kind": "never", "target": "^greet / HELLO"}  # names no input of the experiment
    experiment = ExperimentRegistry(project).start(walks_per_state=20, properties=[DATA, ONE_BYE, renamed])
    st = wait_experiment(experiment)
    assert st["status"] == "done", st
    violated, holds, vacuous = st["properties"]
    assert holds == {"name": "one bye", "verdict": "holds"}
    assert vacuous["verdict"] == "vacuous" and vacuous["unmatched_inputs"] == {"target": "^greet"}
    assert violated["verdict"] == "violated" and violated["word"] == ["hello", "data"]
    assert violated["outputs"] == ["HELLO", "DATA"]
    assert project.store.query(violated["query_id"])["inputs"][:2] == ["hello", "data"]
    (bug_id,) = violated["suspected_bugs"]
    suspected_bug = project.suspected_bugs.get(bug_id)
    assert suspected_bug["category"] is None and suspected_bug["query_ids"] == [violated["query_id"]]
    assert suspected_bug["title"] == "property 'no data' violated: data / DATA"
    assert [e["type"] for e in experiment.events].count("property_violation") == 1  # reported once, not per model
    brief = experiment.brief()
    assert "1 property violation confirmed" in brief["summary"]
    # the finished experiment points at its suspected bug, and at judging it
    assert brief["suspected_bugs"] == {"to_judge": 1}
    assert any("judge_suspected_bug(" in tool for tool in brief["next_tools"])

    restored = ExperimentRegistry(project).get(experiment.id)
    assert restored.brief()["properties"] == st["properties"]


def test_every_violation_of_a_property_is_confirmed(project, tmp_path):
    # Forbid NO_CONN, which every input answers after bye. The verdict shows the shortest word, and there is a suspected
    # bug for each input, each with its own word that the system answered so.
    load_conn(project, tmp_path)
    experiment = ExperimentRegistry(project).start(walks_per_state=20, properties=[
        {"name": "always connected", "kind": "never", "target": "/ NO_CONN$"}])
    (verdict,) = wait_experiment(experiment)["properties"]
    assert verdict["verdict"] == "violated" and len(verdict["word"]) == 2
    bugs = [project.suspected_bugs.get(bug_id) for bug_id in verdict["suspected_bugs"]]
    assert sorted(bug["queries"][0]["word"][-1] for bug in bugs) == ["bye", "data", "hello"]
    assert all(bug["queries"][0]["outputs"][-1] == "NO_CONN" for bug in bugs)


def test_violation_past_a_terminal_output_is_run_to_the_end(project, tmp_path):
    # A word whose last step follows a terminal output must be observed, not inferred, before it counts as confirmed.
    load_conn(project, tmp_path)
    silent = {"kind": "absent_after", "trigger": "/ NO_CONN", "target": "/ NO_CONN"}
    (result,) = wait_experiment(ExperimentRegistry(project).start(walks_per_state=5, properties=[silent]))["properties"]
    assert result["name"] == "absent_after / NO_CONN" and result["verdict"] == "violated"
    query = project.store.query(result["query_id"])
    assert len(query["steps"]) >= len(result["word"]) == 3
    assert all(step["raw"] == {"no_conn": True} for step in query["steps"][1:3])


def test_an_input_past_a_bound_is_no_violation(project, tmp_path):
    # The bound answers the fourth inc itself, so a rule about inc outputs holds; an observed output still counts.
    load_counter(project, tmp_path)
    specs = [{"name": "inc succeeds", "kind": "never", "target": "^inc / (?!ok)"},
             {"name": "dec succeeds", "kind": "never", "target": "^dec / (?!ok)"}]
    experiment = ExperimentRegistry(project).start(bounds=[{"up": ["inc"], "down": ["dec"], "max": 3}],
                                                   walks_per_state=30, walk_len=6,
                              properties=specs)
    inc, dec = wait_experiment(experiment)["properties"]
    assert inc == {"name": "inc succeeds", "verdict": "holds"}
    assert dec["verdict"] == "violated" and dec["outputs"] == ["no"]


def test_a_blocked_input_cannot_violate_a_property_after_a_terminal_output(project, tmp_path):
    load_conn(project, tmp_path)
    never_bye = {"kind": "absent_after", "trigger": "/ NO_CONN", "target": "^bye / NO_CONN"}
    repeated_data = {"kind": "absent_after", "trigger": "/ NO_CONN", "target": "^data / NO_CONN"}
    experiment = ExperimentRegistry(project).start(bounds=[{"up": ["bye"], "max": 1}], walks_per_state=10,
                              properties=[never_bye, repeated_data])
    status = wait_experiment(experiment)
    assert status["status"] == "done", status
    never_bye_result, data_result = status["properties"]
    assert never_bye_result["verdict"] == "holds"
    assert check(experiment.model, **never_bye, bounds=experiment.bounds)["holds"]
    assert data_result["verdict"] == "violated"
    assert project.store.query(data_result["query_id"])["inputs"][:3] == ["bye", "data", "data"]


@pytest.mark.parametrize("phase", ["properties", "equivalence"])
def test_a_timeout_distinguishes_property_replays_from_equivalence_tests(project, tmp_path, monkeypatch, phase):
    load_conn(project, tmp_path)
    limit = DEFAULT_LIKELY_FINAL_MIN_TESTS
    # one violation each: hello answers HELLO only in the first state, once data has been answered nothing else can
    specs = [{"name": f"no greeting {i}", "kind": "never", "target": "^data / DATA"} for i in range(limit + 1)]
    if phase == "properties":
        query_exact = RecordingSUL.query_exact
        replays = 0

        def replay(self, word, **kwargs):
            nonlocal replays
            replays += 1
            if replays > limit:
                raise Stop("time_limit")
            return query_exact(self, word, **kwargs)

        monkeypatch.setattr(RecordingSUL, "query_exact", replay)
    else:
        def start_tests(self, hypothesis):
            raise Stop("time_limit")

        monkeypatch.setattr(RequiredThenRandomEqOracle, "find_cex", start_tests)

    experiment = ExperimentRegistry(project).start(properties=specs)
    status = wait_experiment(experiment)
    assert status["status"] == "time_limit", status
    assert status["time_limit"]["phase"] == phase
    verdicts = [p["verdict"] for p in status["properties"]]
    if phase == "properties":  # the model has passed every test, and only properties are left
        assert status["time_limit"]["likely_final"] and experiment.model is not None
        assert verdicts[:limit] == ["violated"] * limit and verdicts[-1] != "violated"
    else:
        assert not status["time_limit"]["likely_final"] and experiment.model is None
        assert status["time_limit"]["equivalence_tests"]["passed"] == 0
        assert set(verdicts) == {"open"}


def test_a_witness_the_system_contradicts_is_a_counterexample_up_to_the_first_wrong_output(project, tmp_path):
    # The model breaks the property and the system does not: the witness goes back to AALpy, and is no violation.
    load_conn(project, tmp_path)
    experiment = Experiment(project, {})
    sul = RecordingSUL(project, project.view(), experiment.stop_event, 10, random.Random(0), experiment.counts)
    model = mealy("s0", [("s0", "hello", "WRONG", "s0"), ("s0", "data", "ERR", "s0")])
    spec = {"name": "no data after wrong greeting", "kind": "absent_after", "trigger": "^hello / WRONG",
            "target": "^data / ERR"}
    expected = check(model, **{key: value for key, value in spec.items() if key != "name"})
    assert [violation["word"] for violation in expected["violations"]] == [["hello", "data"]]
    violations = []
    prop = Properties(sul.query_exact, sul.bounds, [spec], lambda *args: violations.append(args))

    cex = prop.find_cex(model_from_dict(model))
    assert (cex.word, cex.source) == (("hello",), "property: no data after wrong greeting")
    assert not violations


def test_a_query_made_next_to_other_workers_confirms_nothing(project, tmp_path):
    # Record a word on a parallel worker and verify that confirming it runs the word again alone, and only once.
    load_conn(project, tmp_path)
    experiment = Experiment(project, {})
    sul = RecordingSUL(project, project.view(), experiment.stop_event, 10, random.Random(0), experiment.counts)
    hosts = project.hosts.workers(2)
    try:
        word = ("hello", "data")
        sul.on_worker(hosts[1], parallel=True).query(word)
        outputs, query_id = sul.query_exact(word)
        assert outputs == ["HELLO", "DATA"]
        assert project.store.query(query_id)["status"] == "complete"
        assert sul.query_exact(word) == (outputs, query_id)
        assert sul.query_exact(("hello",)) == (["HELLO"], query_id)
        assert experiment.counts["queries"] == 2 and experiment.counts["reused"] == 2
        sul.query_exact(("hello", "bye"))
        sul.query_exact(("hello", "bye"))
        assert experiment.counts["queries"] == 3 and experiment.counts["reused"] == 3
    finally:
        hosts[1].close()


@pytest.mark.parametrize(("specs", "match"), [
    ([{"kind": "never"}], "a property is"),
    ([{"kind": None, "target": "x"}], "kind must be a string"),
    ([{"kind": "never", "target": None}], "target must be a string"),
    ([{"kind": "never", "target": "x", "until": "y"}], "a property is"),
    ([{"kind": "eventually", "target": "x"}], "kind must be"),
    ([{"kind": "requires", "target": "x"}], "needs `requires`"),
    ([{"kind": "never", "target": "("}], "not a valid regular expression"),
    ([{"kind": "never", "target": "x"}, {"kind": "never", "target": "x"}], "two properties are named"),
    ([{"kind": "never", "target": "x", "name": 1}], "name must be a string"),
])
def test_bad_properties_are_refused_before_the_experiment_starts(project, tmp_path, specs, match):
    # Reject malformed properties without registering an experiment.
    with pytest.raises(ValueError, match=match):
        parse(specs)
    load_conn(project, tmp_path)
    experiments = ExperimentRegistry(project)
    with pytest.raises(ValueError, match=match):
        experiments.start(properties=specs)
    assert experiments.experiments == {}


def test_a_finished_experiment_reports_its_violation_over_mcp(project, tmp_path):
    # Wait for an experiment over MCP: the status has the violation, and the analysis tools read its model.
    load_conn(project, tmp_path)

    async def go():
        async with Client(build_server(project)) as client:
            await client.call_tool("start_learning", {"oracle": {"walks_per_state": 20},
                                                      "checks": {"properties": [DATA]}})
            with anyio.fail_after(30):
                status = await client.call_tool("experiment_status", {"wait_s": 60})
            suspicious = await client.call_tool("check_model", {"kind": "suspicious", "error": "^ERR"})
            histories = await client.call_tool("check_model", {"kind": "same_state", "history_a": ["hello", "bye"],
                                                                  "history_b": []})
            return status, suspicious, histories

    status, suspicious, histories = anyio.run(go)
    assert status.structured_content["status"] == "done"
    assert status.structured_content["properties"][0]["verdict"] == "violated"
    assert "found" not in suspicious.structured_content and suspicious.structured_content["error_outputs"] == ["ERR"]
    assert not histories.structured_content["same_state"]


def test_waiting_on_a_batch_returns_a_violation_of_a_finished_experiment(project, tmp_path):
    # Let the first input mapper's experiment finish with a violation, then wait while the second, slow one is being
    # learned.
    load_conn(project, tmp_path)
    slow = CONN.format(reopens=False).replace('"DATA"', '"DATA2"').replace(
        "class Conn", "import time\n\nclass Conn").replace(
        "def data(self):", "def data(self):\n        time.sleep(0.05)")
    (tmp_path / "slow.py").write_text(slow)
    input_mappers = [{"path": str(tmp_path / "conn.py")}, {"path": str(tmp_path / "slow.py")}]

    def started():
        return sum(e["data"]["type"] == "started" for e in project.store.events(kind="learning"))

    async def go():
        async with Client(build_server(project)) as client:
            await client.call_tool("start_learning", {
                "oracle": {"walks_per_state": 300}, "input_mappers": input_mappers,
                "checks": {"properties": [{**DATA, "target": "^data / DATA$"}]}})
            with anyio.fail_after(60):
                while started() < 2:
                    await anyio.sleep(0.05)
                status = await client.call_tool("experiment_status", {"wait_s": 60})
            await client.call_tool("stop_experiment", {})
            return status.structured_content

    status = anyio.run(go)
    assert status["status"] == "running"
    first = status["experiments"][0]
    assert first["status"] == "done" and first["properties"][0]["verdict"] == "violated"
