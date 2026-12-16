"""Safety properties checked on every hypothesis while learning, with each violation run on the system."""

import random

import anyio
import pytest
from conftest import CONN, load_conn, load_counter, mealy, wait_job
from mcp import Client

from otchri.analysis.model import model_from_dict
from otchri.analysis.properties import check, parse
from otchri.learning.checks.equivalence import Properties
from otchri.learning.checks.pipeline import Stop
from otchri.learning.jobs.job import LearningJob
from otchri.learning.jobs.progress import DEFAULT_LIKELY_FINAL_MIN_TESTS
from otchri.learning.jobs.registry import JobRegistry
from otchri.learning.system import oracles
from otchri.learning.system.sul import ProjectSUL
from otchri.server.app import build_server

DATA = {"name": "no data", "kind": "never", "target": "^data / DATA"}
ONE_BYE = {"name": "one bye", "kind": "absent_after", "trigger": "^bye / BYE", "target": "^bye / BYE"}


def test_violations_are_confirmed_and_false_alarms_refine_the_model(project, tmp_path):
    # The one-state hypothesis breaks "one bye", which the system refutes; "no data" is violated for real.
    load_conn(project, tmp_path)
    renamed = {"name": "renamed", "kind": "never", "target": "^greet / HELLO"}  # names no input of the job
    job = JobRegistry(project).start(walks_per_state=20, properties=[DATA, ONE_BYE, renamed])
    st = wait_job(job)
    assert st["status"] == "done", st
    assert "property: one bye" in st["counterexamples_by_oracle"]
    # each round's checks, in order; the first counterexample ends the round
    rounds = st["checks_per_round"]
    first, last = rounds[min(rounds)], rounds[max(rounds)]
    assert first["properties"].startswith("counterexample") and "equivalence_tests" not in first
    assert list(last) == ["state_budget", "growth", "stored_traces", "properties", "equivalence_tests"]
    assert all(outcome.startswith("ok") for outcome in last.values())
    violated, holds, vacuous = st["properties"]
    assert holds == {"name": "one bye", "verdict": "holds"}
    assert vacuous["verdict"] == "vacuous" and vacuous["unmatched_inputs"] == {"target": "^greet"}
    assert violated["verdict"] == "violated" and violated["word"] == ["hello", "data"]
    assert violated["outputs"] == ["HELLO", "DATA"]
    assert project.store.run(violated["run_id"])["inputs"][:2] == ["hello", "data"]
    candidate = project.candidates.get(violated["candidate"])
    assert candidate["status"] == "reproduced" and candidate["run_ids"] == [violated["run_id"]]
    assert [e["type"] for e in job.events].count("property_violation") == 1  # reported once, not per hypothesis
    brief = job.brief()
    assert "1 property violation confirmed" in brief["summary"]
    # the finished job points at its reproduced candidate, and at recording it
    assert brief["candidates"] == [{"id": candidate["id"], "title": candidate["title"], "status": "reproduced"}]
    assert any(tool.startswith("record_finding(candidate_id=") for tool in brief["next_tools"])

    restored = JobRegistry(project).get(job.id)
    assert restored.brief()["properties"] == st["properties"]


def test_violation_past_a_terminal_output_is_run_to_the_end(project, tmp_path):
    # A word whose last step follows a terminal output must be observed, not inferred, before it counts as confirmed.
    load_conn(project, tmp_path)
    silent = {"kind": "absent_after", "trigger": "/ NO_CONN", "target": "/ NO_CONN"}
    (result,) = wait_job(JobRegistry(project).start(walks_per_state=5, properties=[silent]))["properties"]
    assert result["name"] == "absent_after / NO_CONN" and result["verdict"] == "violated"
    run = project.store.run(result["run_id"])
    assert len(run["steps"]) >= len(result["word"]) == 3
    assert all(step["raw"] == {"no_conn": True} for step in run["steps"][1:3])


def test_an_input_past_a_bound_is_no_violation(project, tmp_path):
    # The bound answers the fourth inc itself, so a rule about inc outputs holds; an observed output still counts.
    load_counter(project, tmp_path)
    specs = [{"name": "inc succeeds", "kind": "never", "target": "^inc / (?!ok)"},
             {"name": "dec succeeds", "kind": "never", "target": "^dec / (?!ok)"}]
    job = JobRegistry(project).start(bounds=[{"up": ["inc"], "down": ["dec"], "max": 3}],
                                     walks_per_state=30, walk_len=6,
                              properties=specs)
    inc, dec = wait_job(job)["properties"]
    assert inc == {"name": "inc succeeds", "verdict": "holds"}
    assert dec["verdict"] == "violated" and dec["outputs"] == ["no"]


def test_a_blocked_input_cannot_violate_a_property_after_a_terminal_output(project, tmp_path):
    load_conn(project, tmp_path)
    never_bye = {"kind": "absent_after", "trigger": "/ NO_CONN", "target": "^bye / NO_CONN"}
    repeated_data = {"kind": "absent_after", "trigger": "/ NO_CONN", "target": "^data / NO_CONN"}
    job = JobRegistry(project).start(bounds=[{"up": ["bye"], "max": 1}], walks_per_state=10,
                              properties=[never_bye, repeated_data])
    status = wait_job(job)
    assert status["status"] == "done", status
    never_bye_result, data_result = status["properties"]
    assert never_bye_result["verdict"] == "holds"
    assert check(job.model, **never_bye, bounds=job.bounds)["holds"]
    assert data_result["verdict"] == "violated"
    assert project.store.run(data_result["run_id"])["inputs"][:3] == ["bye", "data", "data"]


@pytest.mark.parametrize("phase", ["properties", "equivalence"])
def test_a_timeout_distinguishes_property_replays_from_equivalence_tests(project, tmp_path, monkeypatch, phase):
    load_conn(project, tmp_path)
    limit = DEFAULT_LIKELY_FINAL_MIN_TESTS
    specs = [{"name": f"no greeting {i}", "kind": "never", "target": "^hello / HELLO"} for i in range(limit + 1)]
    if phase == "properties":
        run_exact = ProjectSUL.run_exact
        replays = 0

        def replay(self, word, **kwargs):
            nonlocal replays
            replays += 1
            if replays > limit:
                raise Stop("time_limit")
            return run_exact(self, word, **kwargs)

        monkeypatch.setattr(ProjectSUL, "run_exact", replay)
    else:
        def start_tests(self, hypothesis):
            raise Stop("time_limit")

        monkeypatch.setattr(oracles.RandomW, "find_cex", start_tests)

    job = JobRegistry(project).start(properties=specs)
    status = wait_job(job)
    assert status["status"] == "time_limit", status
    assert status["time_limit"]["phase"] == phase
    assert status["time_limit"]["likely_final"] is False and job.model is None
    assert [p["verdict"] for p in status["properties"][:limit]] == ["violated"] * limit
    if phase == "properties":
        assert status["properties"][-1]["verdict"] == "open"
    else:
        assert status["properties"][-1]["verdict"] == "violated"
        assert status["time_limit"]["equivalence_tests"]["passed"] == 0


def test_property_replay_stops_at_the_first_disagreement(project, tmp_path):
    load_conn(project, tmp_path)
    project.set_budget(max_steps=1)
    job = LearningJob(project, {})
    sul = ProjectSUL(project, project.view(), job.stop_event, 10, random.Random(0), job.counts)
    model = mealy("s0", [("s0", "hello", "WRONG", "s0"), ("s0", "data", "ERR", "s0")])
    spec = {"name": "no data after wrong greeting", "kind": "absent_after", "trigger": "^hello / WRONG",
            "target": "^data / ERR"}
    expected = check(model, **{key: value for key, value in spec.items() if key != "name"})
    assert expected["witness"]["word"] == ["hello", "data"]
    violations = []
    prop = Properties(sul.run_exact, sul.bounds, [spec], lambda *args: violations.append(args))

    cex = prop.find_cex(model_from_dict(model))
    assert (cex.word, cex.source) == (("hello",), "property: no data after wrong greeting")
    assert not violations
    assert project.budget_status()["used"]["steps"] == 1


def test_a_run_made_next_to_other_workers_confirms_nothing(project, tmp_path):
    # Record a word on a parallel worker and verify that confirming it runs the word again alone, and only once.
    load_conn(project, tmp_path)
    job = LearningJob(project, {})
    sul = ProjectSUL(project, project.view(), job.stop_event, 10, random.Random(0), job.counts)
    hosts = project.worker_hosts(2)
    try:
        word = ("hello", "data")
        sul.execute(word, hosts[1], parallel=True)
        outputs, run_id = sul.run_exact(word)
        assert outputs == ["HELLO", "DATA"]
        assert project.store.run(run_id)["status"] == "complete"
        assert sul.run_exact(word) == (outputs, run_id)
        assert sul.run_exact(("hello",)) == (["HELLO"], run_id)
        assert job.counts["queries"] == 2 and job.counts["reused"] == 2
        sul.run_exact(("hello", "bye"))
        sul.run_exact(("hello", "bye"))
        assert job.counts["queries"] == 3 and job.counts["reused"] == 3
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
def test_bad_properties_are_refused_before_the_job_starts(project, tmp_path, specs, match):
    # Reject malformed properties without registering a job.
    with pytest.raises(ValueError, match=match):
        parse(specs)
    load_conn(project, tmp_path)
    jobs = JobRegistry(project)
    with pytest.raises(ValueError, match=match):
        jobs.start(properties=specs)
    assert jobs.jobs == {}


def test_waiting_returns_on_a_new_violation(project, tmp_path):
    # Wait on a long job over MCP: the first wait returns with the violation, later analysis tools read its model.
    load_conn(project, tmp_path)

    async def go():
        async with Client(build_server(project)) as client:
            await client.call_tool("start_learning", {"oracle": {"walks_per_state": 100_000},
                                                      "checks": {"properties": [DATA]}})
            with anyio.fail_after(30):
                status = await client.call_tool("job_status", {"wait_s": 60})
            await client.call_tool("stop_job", {})
            suspicious = await client.call_tool("check_model", {"kind": "suspicious", "error": "^ERR"})
            histories = await client.call_tool("check_model", {"kind": "same_state", "history_a": ["hello", "bye"],
                                                                  "history_b": []})
            return status, suspicious, histories

    status, suspicious, histories = anyio.run(go)
    assert status.structured_content["status"] == "running"
    assert status.structured_content["properties"][0]["verdict"] == "violated"
    assert suspicious.structured_content["found"] == 0 and suspicious.structured_content["error_outputs"] == ["ERR"]
    assert not histories.structured_content["same_state"]


def test_waiting_on_a_batch_returns_a_violation_of_a_finished_job(project, tmp_path):
    # Let the first adapter's job finish with a violation, then wait while the second, slow one is being learned.
    load_conn(project, tmp_path)
    slow = CONN.format(reopens=False).replace('"DATA"', '"DATA2"').replace(
        "class Conn", "import time\n\nclass Conn").replace(
        "def data(self):", "def data(self):\n        time.sleep(0.05)")
    (tmp_path / "slow.py").write_text(slow)
    adapters = [{"path": str(tmp_path / "conn.py")}, {"path": str(tmp_path / "slow.py")}]

    def started():
        return sum(e["data"]["type"] == "started" for e in project.store.events(kind="learning"))

    async def go():
        async with Client(build_server(project)) as client:
            await client.call_tool("start_learning", {
                "oracle": {"walks_per_state": 300}, "adapters": adapters,
                "checks": {"properties": [{**DATA, "target": "^data / DATA$"}]}})
            with anyio.fail_after(60):
                while started() < 2:
                    await anyio.sleep(0.05)
                status = await client.call_tool("job_status", {"wait_s": 60})
            await client.call_tool("stop_job", {})
            return status.structured_content

    status = anyio.run(go)
    assert status["status"] == "running"
    assert status["jobs"][0]["status"] == "done" and status["jobs"][0]["properties"][0]["verdict"] == "violated"
