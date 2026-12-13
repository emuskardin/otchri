"""Post-learning value fuzzing: values outside the declared classes, sent from every state of a learned model, with
one fuzzed value used for the whole episode. Fuzz runs are stored but never become evidence."""

import textwrap

import anyio
import pytest
from conftest import wait_job
from mcp import Client

from otchri.analysis import fuzz as fuzzing
from otchri.learning.jobs import Jobs
from otchri.server.app import build_server

# Accounts: register a name, log in with it, buy a quantity once logged in. Planted: a name with a NUL byte crashes
# registration (an output the model never shows), and a quantity past 2**31 is refused like a negative one.
ACCOUNTS = textwrap.dedent("""
    from otchri.adapter import Adapter, action

    class Accounts(Adapter):
        def reset(self):
            self.users, self.me = set(), None

        @action(params={"name": {"alice": "alice"}})
        def register(self, name):
            if "\\x00" in name:
                return {"r": "crash"}
            if name in self.users:
                return {"r": "taken"}
            self.users.add(name)
            return {"r": "ok"}

        @action(params={"name": {"alice": "alice"}})
        def login(self, name):
            if name in self.users:
                self.me = name
                return {"r": "ok"}
            return {"r": "no"}

        @action(params={"qty": {"one": 1, "negative": -1}})
        def buy(self, qty):
            if self.me is None:
                return {"r": "auth"}
            return {"r": "bad" if qty <= 0 or qty >= 2**31 else "ok"}
""")


@pytest.fixture
def accounts(project, tmp_path):
    """The accounts system learned with `buy` split by quantity class: three states."""
    (tmp_path / "accounts.py").write_text(ACCOUNTS)
    (tmp_path / "mapper.py").write_text("def abstract(raw):\n    return raw['r']\n")
    project.load_adapter(tmp_path / "accounts.py")
    project.set_mapper(tmp_path / "mapper.py")
    project.set_partition(project.input_abstraction().split("buy", None), reason="test")
    job = Jobs(project).start(walks_per_state=20, walk_len=6)
    status = wait_job(job)
    assert status["status"] == "done", status
    assert len(job.model["states"]) == 3
    return project, job


def _group(report, verdict, param, fuzz):
    return next((g for g in report.get(verdict, []) if g["param"] == param and fuzz in g["fuzz"]), None)


def test_deviations_errors_and_class_confusion_from_every_state(accounts):
    # A NUL byte crashes registration from every state; an overflowing quantity acts like a negative one.
    project, job = accounts
    traces = len(project.view().runs)
    report = fuzzing.fuzz(project, job.model, job_id=job.id, max_runs=500)
    assert report["next_start"] is None and report["runs"] <= 500
    # the only deviation: every other odd name is used consistently, so it behaves like alice
    (crash,) = report["deviations"]
    assert crash["fuzz"] == ["nul"] and crash["example"]["new_output"] == "crash"
    assert crash["states"] == ["s0", "s1", "s2"] and crash["example"]["reproduced"] is True
    # fuzzing login from s1 registers the same name in the access word, where it crashes
    assert set(crash["inputs"]) == {"register", "login"}
    assert crash["example"]["input_at_divergence"] == "register(name=alice~nul)"
    overflow = _group(report, "other_class", "qty", "int32_overflow")
    assert overflow["example"]["behaves_like"] == ["negative"] and overflow["states"] == ["s2"]
    assert {"zero", "int64_overflow"} <= set(overflow["fuzz"])
    assert _group(report, "errors", "qty", "string") is not None  # "1" <= 0 fails in the system
    # fuzz runs are kept for inspection, never as evidence
    assert len(project.view().runs) == traces
    run = project.store.run(crash["example"]["run_ids"][0])
    assert run["status"] == "fuzz" and run["purpose"] == "fuzz"
    assert any(s.get("values") == {"name": "alice\x00"} for s in run["steps"])


def test_one_fuzzed_value_for_the_whole_episode(accounts):
    # Logging in with a padded name from s1 registers that same name in the access word: one user, as learned.
    project, job = accounts
    report = fuzzing.fuzz(project, job.model, job_id=job.id, inputs=["login"], states=["s1"],
                          mutations=["padded"], suffix=[["buy[one]"]])
    assert report["tests"] == 1 and report["counts"]["same_class"] == 1, report
    run_id = max(r["run_id"] for r in project.store.list_runs(limit=5) if r["purpose"] == "fuzz")
    steps = project.store.run(run_id)["steps"]
    assert [s.get("values") for s in steps] == [{"name": " alice "}, {"name": " alice "}, None]
    assert [s["raw"]["r"] for s in steps] == ["ok", "ok", "ok"]


def test_given_values_and_paging(accounts):
    # Given values are tested alongside mutations; a small run budget pages through the same test order.
    project, job = accounts
    first = fuzzing.fuzz(project, job.model, job_id=job.id, inputs=["buy[one]"], mutations=[],
                         values={"qty": [2**40, 7]}, suffix="none", max_runs=3, confirm=False)
    assert first["tests"] == 6 and first["runs"] == 3 and first["next_start"] == 3
    rest = fuzzing.fuzz(project, job.model, job_id=job.id, inputs=["buy[one]"], mutations=[],
                        values={"qty": [2**40, 7]}, suffix="none", start=3, confirm=False)
    assert rest["next_start"] is None and rest["ran"] == 3
    counts = {k: first["counts"][k] + rest["counts"][k] for k in first["counts"]}
    assert counts["other_class"] == 1 and counts["same_class"] == 5  # 2**40 from s2 acts like negative
    with pytest.raises(ValueError, match="no input has parameters"):
        fuzzing.fuzz(project, job.model, job_id=job.id, values={"nope": [1]})
    with pytest.raises(ValueError, match="raise max_runs"):
        fuzzing.fuzz(project, job.model, job_id=job.id, suffix=[["login"], ["register"]], max_runs=2)
    with pytest.raises(ValueError, match="unknown mutations"):
        fuzzing.fuzz(project, job.model, job_id=job.id, mutations=["bogus"])


def test_fuzz_tool_checks_the_jobs_mapper(accounts, tmp_path):
    # Over MCP the tool fuzzes a finished job, and refuses once the mapper differs from the job's.
    project, job = accounts

    async def go():
        async with Client(build_server(project)) as client:
            ok = await client.call_tool("fuzz_values", {"job_id": job.id, "inputs": ["register"],
                                                        "mutations": ["nul"], "suffix": "none"})
            (tmp_path / "other.py").write_text("def abstract(raw):\n    return 'x'\n")
            project.set_mapper(tmp_path / "other.py")
            refused = await client.call_tool("fuzz_values", {"job_id": job.id})
            return ok, refused

    ok, refused = anyio.run(go)
    assert not ok.is_error and ok.structured_content["counts"]["deviation"] == 3
    assert refused.is_error and "mapper" in refused.content[0].text
