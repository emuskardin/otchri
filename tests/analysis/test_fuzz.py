"""Post-learning value fuzzing: values outside the declared classes, sent from every state of a learned model, with
one fuzzed value used for the whole episode. Fuzz runs are stored but never become evidence."""

import random
import textwrap

import anyio
import pytest
from conftest import call_tools, mealy, wait_job
from mcp import Client
from random_target import Target

from otchri.adapter.host import AdapterError
from otchri.analysis import fuzz as fuzzing
from otchri.core.inputs import InputAbstraction
from otchri.learning.jobs.registry import JobRegistry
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
    project.set_input_adapter(tmp_path / "accounts.py")
    project.set_output_mapper(tmp_path / "mapper.py")
    project.set_partition(project.input_abstraction().split("buy", None), reason="test")
    job = JobRegistry(project).start(walks_per_state=20, walk_len=6)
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
    # counts are tests, groups are groups
    assert report["groups"] == {name: len(report[name]) for name in ("deviations", "errors", "other_class")}
    assert report["groups"]["deviations"] == 1 and report["counts"]["deviation"] == 5  # the crash, 5 tests
    # the only deviation: every other odd name is used consistently, so it behaves like alice
    (crash,) = report["deviations"]
    assert crash["fuzz"] == ["nul"] and crash["example"]["new_output"] == "crash"
    assert crash["states"] == ["s0", "s1", "s2"] and crash["example"]["reproduced"] is True
    # fuzzing login from s1 registers the same name in the access word, where it crashes
    assert set(crash["inputs"]) == {"register", "login"}
    assert crash["example"]["input_at_divergence"] == "register(name=alice~nul)"
    assert crash["example"]["output_at_divergence"] == "crash"  # not the last output of the episode
    overflow = _group(report, "other_class", "qty", "int32_overflow")
    assert overflow["example"]["behaves_like"] == ["negative"] and overflow["states"] == ["s2"]
    # what the value did instead of what its own class does, as for a deviation
    assert overflow["example"]["input_at_divergence"].startswith("buy(qty=one~int32_overflow")
    assert overflow["example"]["output_at_divergence"] == "bad" and overflow["example"]["class_value_gives"] == "ok"
    # one group per mutation: zero (meant to be refused) does not hide an overflow (meant to be accepted)
    assert overflow["fuzz"] == ["int32_overflow"]
    assert _group(report, "other_class", "qty", "zero")["fuzz"] == ["zero"]
    assert _group(report, "other_class", "qty", "int64_overflow")["example"]["behaves_like"] == ["negative"]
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


def _two_editors():
    """A plan for two entities' edit inputs, both with parameters `rev` and `text`, from two states."""
    params = {"rev": ["current"], "text": ["short"]}
    ab = InputAbstraction({"edit_a": "", "edit_b": ""}, {"edit_a": params, "edit_b": params})
    model = mealy("s0", [("s0", "edit_a", "ok", "s1"), ("s1", "edit_a", "ok", "s1"),
                         ("s0", "edit_b", "ok", "s0"), ("s1", "edit_b", "ok", "s1")])
    model["states"][1]["access"] = ["edit_a"]
    tests, _ = fuzzing.plan(model, ab, lambda action, param, cls: {"value": param, "fresh": False})
    return tests


def test_parameters_take_turns_and_a_mutation_repeats_on_another_input_last():
    # The plan alternates rev and text, and tries every mutation of text once before it repeats one on the other
    # entity's input.
    tests = _two_editors()
    text = [t.spec for t in tests[:len(tests) // 2] if t.spec.param == "text"]  # each text value once
    first = [s.mutation for s in text if s.action == text[0].action]
    assert [t.spec.param for t in tests[:4]] == ["rev", "text", "rev", "text"]
    assert [s.mutation for s in text[:len(first)]] == first and len(set(first)) == len(first)


def test_each_value_is_sent_from_one_state_before_any_repeats():
    # Every value is sent once, from rotating states, before the second half sends each from the other state.
    tests = _two_editors()
    half = len(tests) // 2
    assert [t.state for t in tests[:4]] == ["s0", "s1", "s0", "s1"]
    assert len({id(t.spec) for t in tests[:half]}) == half
    assert all(b.spec is a.spec and b.state != a.state for a, b in zip(tests[:half], tests[half:], strict=True))


def test_a_page_says_how_many_values_no_state_has_been_sent(accounts):
    # Stop after the first of two given values: one value has not been sent from any state yet.
    project, job = accounts
    page = fuzzing.fuzz(project, job.model, job_id=job.id, inputs=["buy[one]"], mutations=[],
                        values={"qty": [2**40, 7]}, suffix="none", max_runs=1, confirm=False)
    assert page["ran"] == 1 and page["values_not_sent"] == 1 and "1 fuzz values have not been sent" in page["next"]


def test_given_values_and_paging(accounts):
    # Given values are tested from every state before any mutation; a small run budget pages through the same order.
    project, job = accounts
    tests, _ = fuzzing.plan(job.model, project.input_abstraction(), project.sample_value, inputs=["buy[one]"],
                            values={"qty": [2**40, 7]})
    given = [t.spec.value for t in tests[:6]]
    assert sorted(given) == [7, 7, 7, 2**40, 2**40, 2**40] and all(t.spec.mutation for t in tests[6:])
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


@pytest.fixture
def labels(project, tmp_path):
    adapter = tmp_path / "labels.py"
    adapter.write_text(textwrap.dedent("""
        from otchri.adapter import Adapter, action

        def unavailable():
            raise ValueError("class factory unavailable")

        class Labels(Adapter):
            def reset(self):
                self.name = "a"

            @action(params={"name": {"a": "a", "b": "b"}})
            def pick(self, name):
                if name.startswith("invalid "):
                    raise ValueError("invalid label")
                self.name = name
                return "picked"

            @action()
            def first(self):
                return "a" if self.name == "a" else "b"

            @action()
            def second(self):
                return "b" if self.name == "b" else "a"

            @action(params={"name": {"ordinary": unavailable}})
            def display(self, name):
                return name
    """))
    mapper = tmp_path / "identity.py"
    mapper.write_text("def abstract(raw):\n    return raw\n")
    project.set_input_adapter(adapter)
    project.set_output_mapper(mapper)
    project.set_partition(project.input_abstraction().split("pick", None), reason="test")
    transitions = [
        (state, symbol, output, dest)
        for state, name in (("s0", "a"), ("s1", "b"))
        for symbol, output, dest in (
            ("pick[a]", "picked", "s0"), ("pick[b]", "picked", "s1"),
            ("first", name, state), ("second", name, state),
        )
    ]
    return project, mealy("s0", transitions)


@pytest.mark.parametrize("confirmation", ["unavailable", "different value", "different output"])
def test_confirmation_compares_the_value_and_outcome(labels, monkeypatch, confirmation):
    project, model = labels
    last_draw = {
        "unavailable": AdapterError("sample unavailable"), "different value": "replacement", "different output": "a",
    }[confirmation]
    draws = iter(("a", "a", last_draw))

    def sample(action, param, cls):
        if cls == "b":
            return {"value": "b", "fresh": False}
        value = next(draws)
        if isinstance(value, AdapterError):
            raise value
        return {"value": value, "fresh": True}

    observed = []

    def map_raws(raws):
        observed.append(raws)
        return ["unexpected"] if len(observed) == 1 else ["different"]

    monkeypatch.setattr(project, "sample_value", sample)
    monkeypatch.setattr(project, "map_raws", map_raws)
    report = fuzzing.fuzz(project, model, job_id="labels", inputs=["pick[a]"], states=["s0"],
                          mutations=["padded"], suffix="none")
    example = report["deviations"][0]["example"]
    if confirmation == "different output":
        assert example["reproduced"] is False
        assert len(example["run_ids"]) == 2
    else:
        assert example["reproduced"] is None
        assert len(example["run_ids"]) == 1
        assert "confirmation_unavailable" in example


def test_disjoint_suffixes_keep_the_runs_that_establish_the_deviation(labels, monkeypatch):
    project, model = labels
    draws = iter(("a", "custom", "unrelated"))
    monkeypatch.setattr(project, "sample_value",
                        lambda _action, _param, cls: {"value": next(draws) if cls == "a" else "b", "fresh": True})
    report = fuzzing.fuzz(project, model, job_id="labels", inputs=["pick[a]"], states=["s0"],
                          mutations=["padded"], suffix=[["first"], ["second"]])
    example = report["deviations"][0]["example"]
    assert [s["matches"] for s in example["suffix_matches"]] == [["b"], ["a"]]
    assert example["run_ids"] == [s["run_id"] for s in example["suffix_matches"]]
    assert "diverges_at" not in example
    assert example["reproduced"] is None
    for run_id in example["run_ids"]:
        assert project.store.run(run_id)["steps"][0]["values"] == {"name": " custom "}


def test_budget_during_confirmation_keeps_the_error_and_failed_step(labels):
    project, model = labels
    project.set_budget(max_queries=1)
    value = "invalid " + "x" * 100
    report = fuzzing.fuzz(project, model, job_id="labels", inputs=["pick[a]"], states=["s0"],
                          mutations=[], values={"name": [value, "other"]}, suffix="none")
    assert report["ran"] == report["runs"] == report["counts"]["error"] == 1
    assert report["next_start"] == 1 and report["stopped"].startswith("budget:")
    example = report["errors"][0]["example"]
    assert example["reproduced"] is None
    run = project.store.run(example["run_ids"][0])
    assert run["steps"] == []
    assert run["failed_step"] == {"index": 0, "input": "pick", "params": {"name": "a"}, "values": {"name": value}}
    assert not project.view().runs


def test_paging_uses_the_original_factory_samples_for_planning(labels, monkeypatch):
    project, model = labels
    draws = iter(("a", "a", "", ""))
    monkeypatch.setattr(project, "sample_value",
                        lambda _action, _param, cls: {"value": next(draws) if cls == "a" else "b", "fresh": True})
    options = dict(job_id="labels", inputs=["pick[a]"], states=["s0"], mutations=["empty", "padded"],
                   suffix="none", max_runs=1, confirm=False)
    first = fuzzing.fuzz(project, model, **options)
    rest = fuzzing.fuzz(project, model, **options, start=first["next_start"])
    assert first["tests"] == rest["tests"] == 2
    assert rest["ran"] == 1 and rest["next_start"] is None
    last = project.store.run(project.store.list_runs(limit=1)[0]["run_id"])
    assert last["steps"][0]["values"] == {"name": "  "}
    with pytest.raises(ValueError, match="start must be non-negative"):
        fuzzing.fuzz(project, model, **options, start=-1)


def test_overrides_skip_the_replaced_factory(labels):
    project, _ = labels
    run = project.execute([("display", {"name": "ordinary"})], purpose="fuzz", values=[{"name": None}])
    assert run["error"] is None and run["steps"][0]["raw"] is None


def test_unrepresentable_mutation_is_omitted(labels):
    project, model = labels
    tests, notes = fuzzing.plan(model, project.input_abstraction(), lambda *_: {"value": 10**400, "fresh": False},
                                inputs=["pick[a]"], states=["s0"], mutations=["fraction", "plus_one"])
    assert [test.spec.mutation for test in tests] == ["plus_one"]
    assert notes["unavailable_mutations"] == ["pick.name=a~fraction"]


def test_fuzz_tool_checks_the_jobs_mapper(accounts, tmp_path):
    # Over MCP the tool fuzzes a finished job, and refuses once the mapper differs from the job's.
    project, job = accounts

    async def go():
        async with Client(build_server(project)) as client:
            ok = await client.call_tool("fuzz_values", {"job_id": job.id, "inputs": ["register"],
                                                        "mutations": ["nul"], "suffix": "none"})
            # the crash is a candidate: its replay sends the same NUL value again
            replayed = await client.call_tool("run_word", {"candidate": ok.structured_content["deviations"][0]
                                                           ["candidate"]})
            # so is a value treated like another class: 2**31 refused like a negative quantity
            other = await client.call_tool("fuzz_values", {"job_id": job.id, "inputs": ["buy[one]"],
                                                           "mutations": ["int32_overflow"], "suffix": "none"})
            (group,) = other.structured_content["other_class"]
            other_replayed = await client.call_tool("run_word", {"candidate": group["candidate"]})
            (tmp_path / "other.py").write_text("def abstract(raw):\n    return 'x'\n")
            project.set_output_mapper(tmp_path / "other.py")
            refused = await client.call_tool("fuzz_values", {"job_id": job.id})
            return ok, replayed, other_replayed, refused

    ok, replayed, other_replayed, refused = anyio.run(go)
    assert not ok.is_error and ok.structured_content["counts"]["deviation"] == 3
    assert not replayed.is_error, replayed.content
    (run,) = replayed.structured_content["runs"]
    assert replayed.structured_content["status"] == "reproduced" and run["matches"] and "crash" in run["observed"]
    assert any(s.get("values") == {"name": "alice\x00"} for s in project.store.run(run["run_id"])["steps"])
    assert "register(name=alice~nul): crash, where the class value gives " in replayed.structured_content["title"]
    assert other_replayed.structured_content["status"] == "reproduced"
    assert "(one): behaves like negative, buy(qty=one~int32_overflow" in other_replayed.structured_content["title"]
    assert other_replayed.structured_content["title"].endswith(": bad, where the class value gives ok")
    assert refused.is_error and f"mapper: {job.id} used" in refused.content[0].text
    assert "set_output_mapper(path=" in refused.content[0].text


@pytest.fixture
def echo(project, tmp_path):
    adapter = tmp_path / "echo.py"
    adapter.write_text(textwrap.dedent("""
        from otchri.adapter import Adapter, action

        class Echo(Adapter):
            def reset(self):
                pass

            @action(params={"value": {"normal": "x"}})
            def push(self, value):
                return {"value": value}
    """))
    project.set_input_adapter(adapter)
    return project


def test_fuzz_applies_the_jobs_bounds_to_targets_and_suffixes(echo, tmp_path):
    # At a cap of one, fuzz from reset and skip the cap-blocked suffix and the test from the full state.
    mapper = tmp_path / "mapper.py"
    mapper.write_text("def abstract(raw): return 'ok'\n")
    echo.set_output_mapper(mapper)
    echo.add_scenarios([{"inputs": ["push", "push"]}])
    job = JobRegistry(echo).start(oracle="scenarios", bounds=[{"up": ["push"], "max": 1}])
    assert wait_job(job)["hypothesis_states"] == 2

    (result,) = call_tools(echo, [("fuzz_values", {"job_id": job.id, "mutations": [],
                                                  "values": {"value": ["other"]}, "suffix": [["push", "push"]]})])
    assert not result.is_error, result.content
    report = result.structured_content
    assert report["bounded_tests_skipped"] == 1 and report["counts"]["same_class"] == 1
    assert report["counts"]["deviation"] == 0 and report["runs"] == 1
    run = echo.store.run(echo.store.list_runs()[0]["run_id"])
    assert run["inputs"] == ["push"] and run["steps"][0]["values"] == {"value": "other"}


def test_fuzz_preserves_the_report_when_the_mapper_rejects_a_value(echo, tmp_path):
    # A mapper exception appears in the fuzz report with its raw run and pagination cursor.
    mapper = tmp_path / "mapper.py"
    mapper.write_text("def abstract(raw):\n"
                      "    if raw['value'] == 'broken':\n"
                      "        raise ValueError('unsupported value')\n"
                      "    return 'ok'\n")
    echo.set_output_mapper(mapper)
    job = JobRegistry(echo).start(walks_per_state=0)
    assert wait_job(job)["status"] == "done"

    (result,) = call_tools(echo, [("fuzz_values", {"job_id": job.id, "mutations": [],
                                                  "values": {"value": ["broken", "fine"]}, "suffix": "none",
                                                  "max_runs": 1, "confirm": False})])
    assert not result.is_error, result.content
    report = result.structured_content
    assert report["counts"]["error"] == 1 and report["next_start"] == 1
    (group,) = report["errors"]
    assert "candidate" not in group and "unsupported value" in group["example"]["error"]
    (run_id,) = group["example"]["run_ids"]
    run = echo.store.run(run_id)
    assert run["status"] == "fuzz" and run["steps"][0]["raw"] == {"value": "broken"}


def test_a_failure_of_the_adapters_own_code_is_no_candidate(project, tmp_path):
    # A fuzzed value the adapter's arithmetic cannot take (Python raises on the adapter's line) is reported as the
    # adapter's own failure without a candidate; an error the adapter raises on purpose, its way of reporting a
    # target that dropped the connection, stays a candidate.
    adapter = tmp_path / "counter.py"
    adapter.write_text(textwrap.dedent("""
        from otchri.adapter import Adapter, action

        class Counter(Adapter):
            def reset(self):
                pass

            @action(params={"step": {"one": 1}})
            def add(self, step):
                if step == "drop":
                    raise ConnectionError("the target dropped the connection")
                return {"n": step + 1}
    """))
    project.set_input_adapter(adapter)
    (tmp_path / "mapper.py").write_text("def abstract(raw): return 'ok'\n")
    project.set_output_mapper(tmp_path / "mapper.py")
    job = JobRegistry(project).start(walks_per_state=0)
    assert wait_job(job)["status"] == "done"

    (result,) = call_tools(project, [("fuzz_values", {"job_id": job.id, "mutations": [],
                                                      "values": {"step": ["x", "drop"]}, "suffix": "none"})])
    errors = {g["example"]["value"]: g for g in result.structured_content["errors"]}
    own = errors['"x"']
    assert own["example"]["error"].startswith("step 0 (add): the adapter's own code raised TypeError")
    assert "candidate" not in own
    dropped = errors['"drop"']
    assert dropped["example"]["error"] == "step 0 (add): ConnectionError: the target dropped the connection"
    assert "candidate" in dropped


def test_a_reset_that_fails_while_fuzzing_makes_no_candidate(project, tmp_path):
    # Learn a target, let its worker die at every reset and fuzz it: no input was sent, so nothing could be replayed.
    target = Target(random.Random(0), tmp_path, max_states=3)
    project.set_input_adapter(tmp_path / "base.py")
    project.set_output_mapper(tmp_path / "plain.py")
    project.set_partition(project.input_abstraction().split("send", None), reason="one class per input")
    assert wait_job(JobRegistry(project).start(walks_per_state=5))["status"] == "done"
    target.switch("adapter", "exits 0")
    (report,) = call_tools(project, [("fuzz_values", {"values": {"kind": ["z"]}, "mutations": []})])
    assert "exited during 'reset'" in report.structured_content["errors"][0]["example"]["error"]
    assert project.candidates.all() == []
