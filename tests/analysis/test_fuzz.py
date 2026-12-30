"""Post-learning value fuzzing: values outside the declared classes, sent from every state of a learned model, with
one fuzzed value used for the whole episode. Fuzz queries are stored but never become evidence."""

import random
import textwrap

import anyio
import pytest
from conftest import call_tools, mealy, wait_experiment
from mcp import Client
from random_target import Target

from otchri.analysis.fuzzing import fuzz as fuzzing
from otchri.core.inputs import InputAbstraction
from otchri.input_mapper.host import WorkerError
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.server.app import build_server

# Accounts: register a name, log in with it, buy a quantity once logged in. Planted: a name with a NUL byte crashes
# registration (an output the model never shows), and a quantity past 2**31 is refused like a negative one.
ACCOUNTS = textwrap.dedent("""
    from otchri.input_mapper import InputMapper, action

    class Accounts(InputMapper):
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
    (tmp_path / "output_mapper.py").write_text("def abstract(raw):\n    return raw['r']\n")
    project.set_input_mapper(tmp_path / "accounts.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    project.set_partition(project.input_abstraction().split("buy", None), reason="test")
    experiment = ExperimentRegistry(project).start(walks_per_state=20, walk_len=6)
    status = wait_experiment(experiment)
    assert status["status"] == "done", status
    assert len(experiment.model["states"]) == 3
    return project, experiment


def _group(report, verdict, param, fuzz):
    return next((g for g in report.get(verdict, []) if g["param"] == param and fuzz in g["fuzz"]), None)


def test_deviations_errors_and_class_confusion_from_every_state(accounts):
    # A NUL byte crashes registration from every state; an overflowing quantity acts like a negative one.
    project, experiment = accounts
    traces = len(project.view().queries)
    report = fuzzing.fuzz(project, experiment.model, experiment_id=experiment.id, max_queries=500)
    assert report["next_start"] is None and report["queries"] <= 500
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
    # fuzz queries are kept for inspection, never as evidence
    assert len(project.view().queries) == traces
    query = project.store.query(crash["example"]["query_ids"][0])
    assert query["status"] == "fuzz" and query["purpose"] == "fuzz"
    assert any(s.get("values") == {"name": "alice\x00"} for s in query["steps"])


def test_one_fuzzed_value_for_the_whole_episode(accounts):
    # Logging in with a padded name from s1 registers that same name in the access word: one user, as learned.
    project, experiment = accounts
    report = fuzzing.fuzz(project, experiment.model, experiment_id=experiment.id, inputs=["login"], states=["s1"],
                          mutations=["padded"], suffix=[["buy[one]"]])
    assert report["tests"] == 1 and report["counts"]["same_class"] == 1, report
    query_id = max(r["query_id"] for r in project.store.list_queries(limit=5) if r["purpose"] == "fuzz")
    steps = project.store.query(query_id)["steps"]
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
    project, experiment = accounts
    page = fuzzing.fuzz(project, experiment.model, experiment_id=experiment.id, inputs=["buy[one]"], mutations=[],
                        values={"qty": [2**40, 7]}, suffix="none", max_queries=1, confirm=False)
    assert page["ran"] == 1 and page["values_not_sent"] == 1 and "1 fuzz values have not been sent" in page["next"]


def test_given_values_and_paging(accounts):
    # Given values are tested from every state before any mutation; a small run budget pages through the same order.
    project, experiment = accounts
    tests, _ = fuzzing.plan(experiment.model, project.input_abstraction(), project.sample_value, inputs=["buy[one]"],
                            values={"qty": [2**40, 7]})
    given = [t.spec.value for t in tests[:6]]
    assert sorted(given) == [7, 7, 7, 2**40, 2**40, 2**40] and all(t.spec.mutation for t in tests[6:])
    first = fuzzing.fuzz(project, experiment.model, experiment_id=experiment.id, inputs=["buy[one]"], mutations=[],
                         values={"qty": [2**40, 7]}, suffix="none", max_queries=3, confirm=False)
    assert first["tests"] == 6 and first["queries"] == 3 and first["next_start"] == 3
    rest = fuzzing.fuzz(project, experiment.model, experiment_id=experiment.id, inputs=["buy[one]"], mutations=[],
                        values={"qty": [2**40, 7]}, suffix="none", start=3, confirm=False)
    assert rest["next_start"] is None and rest["ran"] == 3
    counts = {k: first["counts"][k] + rest["counts"][k] for k in first["counts"]}
    assert counts["other_class"] == 1 and counts["same_class"] == 5  # 2**40 from s2 acts like negative
    with pytest.raises(ValueError, match="no input has parameters"):
        fuzzing.fuzz(project, experiment.model, experiment_id=experiment.id, values={"nope": [1]})
    with pytest.raises(ValueError, match="raise max_queries"):
        fuzzing.fuzz(project, experiment.model, experiment_id=experiment.id, suffix=[["login"], ["register"]],
                     max_queries=2)
    with pytest.raises(ValueError, match="unknown mutations"):
        fuzzing.fuzz(project, experiment.model, experiment_id=experiment.id, mutations=["bogus"])


@pytest.fixture
def labels(project, tmp_path):
    input_mapper = tmp_path / "labels.py"
    input_mapper.write_text(textwrap.dedent("""
        from otchri.input_mapper import InputMapper, action

        def unavailable():
            raise ValueError("class factory unavailable")

        class Labels(InputMapper):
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
    output_mapper = tmp_path / "identity.py"
    output_mapper.write_text("def abstract(raw):\n    return raw\n")
    project.set_input_mapper(input_mapper)
    project.set_output_mapper(output_mapper)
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
        "unavailable": WorkerError("sample unavailable"), "different value": "replacement", "different output": "a",
    }[confirmation]
    draws = iter(("a", "a", last_draw))

    def sample(action, param, cls):
        if cls == "b":
            return {"value": "b", "fresh": False}
        value = next(draws)
        if isinstance(value, WorkerError):
            raise value
        return {"value": value, "fresh": True}

    observed = []

    def map_raws(raws):
        observed.append(raws)
        return ["unexpected"] if len(observed) == 1 else ["different"]

    monkeypatch.setattr(project, "sample_value", sample)
    monkeypatch.setattr(project, "map_raws", map_raws)
    report = fuzzing.fuzz(project, model, experiment_id="labels", inputs=["pick[a]"], states=["s0"],
                          mutations=["padded"], suffix="none")
    example = report["deviations"][0]["example"]
    if confirmation == "different output":
        assert example["reproduced"] is False
        assert len(example["query_ids"]) == 2
    else:
        assert example["reproduced"] is None
        assert len(example["query_ids"]) == 1
        assert "confirmation_unavailable" in example


def test_disjoint_suffixes_keep_the_queries_that_establish_the_deviation(labels, monkeypatch):
    project, model = labels
    draws = iter(("a", "custom", "unrelated"))
    monkeypatch.setattr(project, "sample_value",
                        lambda _action, _param, cls: {"value": next(draws) if cls == "a" else "b", "fresh": True})
    report = fuzzing.fuzz(project, model, experiment_id="labels", inputs=["pick[a]"], states=["s0"],
                          mutations=["padded"], suffix=[["first"], ["second"]])
    example = report["deviations"][0]["example"]
    assert [s["matches"] for s in example["suffix_matches"]] == [["b"], ["a"]]
    assert example["query_ids"] == [s["query_id"] for s in example["suffix_matches"]]
    assert "diverges_at" not in example
    assert example["reproduced"] is None
    for query_id in example["query_ids"]:
        assert project.store.query(query_id)["steps"][0]["values"] == {"name": " custom "}


def test_budget_during_confirmation_keeps_the_error_and_failed_step(labels):
    project, model = labels
    project.budget.set(max_queries=1)
    value = "invalid " + "x" * 100
    report = fuzzing.fuzz(project, model, experiment_id="labels", inputs=["pick[a]"], states=["s0"],
                          mutations=[], values={"name": [value, "other"]}, suffix="none")
    assert report["ran"] == report["queries"] == report["counts"]["error"] == 1
    assert report["next_start"] == 1 and report["stopped"].startswith("budget:")
    example = report["errors"][0]["example"]
    assert example["reproduced"] is None
    query = project.store.query(example["query_ids"][0])
    assert query["steps"] == []
    assert query["failed_step"] == {"index": 0, "input": "pick", "params": {"name": "a"}, "values": {"name": value}}
    assert not project.view().queries


def test_a_test_counts_once_in_its_group(labels):
    # One value fails before each of two suffixes: the group has one test, as the counts say, and not one per suffix.
    project, model = labels
    report = fuzzing.fuzz(project, model, experiment_id="labels", inputs=["pick[a]"], states=["s0"], mutations=[],
                          values={"name": ["invalid x"]}, suffix=[["first"], ["second"]])
    (group,) = report["errors"]
    assert report["ran"] == report["counts"]["error"] == group["tests"] == 1


def test_budget_between_suffixes_keeps_what_the_test_showed(labels):
    # The budget runs out after the first of two suffixes, which failed: the failure is saved, and the test is next
    # again. With more budget it runs both suffixes and finds the same suspected bug.
    project, model = labels
    project.budget.set(max_queries=1)
    options = dict(experiment_id="labels", inputs=["pick[a]"], states=["s0"], mutations=[],
                   values={"name": ["invalid x"]}, suffix=[["first"], ["second"]])
    cut = fuzzing.fuzz(project, model, **options)
    assert cut["stopped"].startswith("budget:") and (cut["ran"], cut["next_start"], cut["queries"]) == (0, 0, 1)
    (bug,) = project.suspected_bugs.all()
    assert cut["errors"][0]["suspected_bugs"] == {"to_judge": [bug["id"]]}
    assert cut["errors"][0]["example"]["confirmation_unavailable"].startswith("budget:")
    project.budget.set(max_queries=None)
    rest = fuzzing.fuzz(project, model, **options, start=cut["next_start"])
    assert rest["ran"] == 1 and rest["next_start"] is None
    assert [bug["id"] for bug in project.suspected_bugs.all()] == [bug["id"]]


def test_paging_uses_the_original_factory_samples_for_planning(labels, monkeypatch):
    project, model = labels
    draws = iter(("a", "a", "", ""))
    monkeypatch.setattr(project, "sample_value",
                        lambda _action, _param, cls: {"value": next(draws) if cls == "a" else "b", "fresh": True})
    options = dict(experiment_id="labels", inputs=["pick[a]"], states=["s0"], mutations=["empty", "padded"],
                   suffix="none", max_queries=1, confirm=False)
    first = fuzzing.fuzz(project, model, **options)
    rest = fuzzing.fuzz(project, model, **options, start=first["next_start"])
    assert first["tests"] == rest["tests"] == 2
    assert rest["ran"] == 1 and rest["next_start"] is None
    last = project.store.query(project.store.list_queries(limit=1)[0]["query_id"])
    assert last["steps"][0]["values"] == {"name": "  "}
    with pytest.raises(ValueError, match="start must be non-negative"):
        fuzzing.fuzz(project, model, **options, start=-1)


def test_overrides_skip_the_replaced_factory(labels):
    project, _ = labels
    query = project.execute([("display", {"name": "ordinary"})], purpose="fuzz", values=[{"name": None}])
    assert query["error"] is None and query["steps"][0]["raw"] is None


def test_unrepresentable_mutation_is_omitted(labels):
    project, model = labels
    tests, notes = fuzzing.plan(model, project.input_abstraction(), lambda *_: {"value": 10**400, "fresh": False},
                                inputs=["pick[a]"], states=["s0"], mutations=["fraction", "plus_one"])
    assert [test.spec.mutation for test in tests] == ["plus_one"]
    assert notes["unavailable_mutations"] == ["pick.name=a~fraction"]


def test_fuzz_tool_checks_the_experiments_output_mapper(accounts, tmp_path):
    # Over MCP the tool fuzzes a finished experiment, and refuses once the output mapper differs from the experiment's.
    project, experiment = accounts

    async def go():
        async with Client(build_server(project)) as client:
            ok = await client.call_tool("fuzz_values", {"experiment_id": experiment.id, "inputs": ["register"],
                                                        "mutations": ["nul"], "suffix": "none"})
            # the crash is a suspected bug: sending it again sends the same NUL value
            (crash, *_) = ok.structured_content["deviations"][0]["suspected_bugs"]["to_judge"]
            replayed = await client.call_tool("query_sul", {"suspected_bug": crash})
            # so is a value treated like another class: 2**31 refused like a negative quantity
            other = await client.call_tool("fuzz_values", {"experiment_id": experiment.id, "inputs": ["buy[one]"],
                                                           "mutations": ["int32_overflow"], "suffix": "none"})
            (group,) = other.structured_content["other_class"]
            (behaves,) = group["suspected_bugs"]["to_judge"]
            other_replayed = await client.call_tool("query_sul", {"suspected_bug": behaves})
            (tmp_path / "other.py").write_text("def abstract(raw):\n    return 'x'\n")
            project.set_output_mapper(tmp_path / "other.py")
            refused = await client.call_tool("fuzz_values", {"experiment_id": experiment.id})
            return ok, replayed, other_replayed, refused

    ok, replayed, other_replayed, refused = anyio.run(go)
    assert not ok.is_error and ok.structured_content["counts"]["deviation"] == 3
    assert not replayed.is_error, replayed.content
    (query,) = replayed.structured_content["queries"]
    assert replayed.structured_content["matches"] and query["matches"] and "crash" in query["observed"]
    assert any(s.get("values") == {"name": "alice\x00"} for s in project.store.query(query["query_id"])["steps"])
    assert "register(name=alice~nul): crash, where the class value gives " in replayed.structured_content["title"]
    assert other_replayed.structured_content["matches"]
    assert "(one): behaves like negative, buy(qty=one~int32_overflow" in other_replayed.structured_content["title"]
    assert other_replayed.structured_content["title"].endswith(": bad, where the class value gives ok")
    assert refused.is_error and f"output mapper: {experiment.id} used" in refused.content[0].text
    assert "set_output_mapper(path=" in refused.content[0].text


@pytest.fixture
def echo(project, tmp_path):
    input_mapper = tmp_path / "echo.py"
    input_mapper.write_text(textwrap.dedent("""
        from otchri.input_mapper import InputMapper, action

        class Echo(InputMapper):
            def reset(self):
                pass

            @action(params={"value": {"normal": "x"}})
            def push(self, value):
                return {"value": value}
    """))
    project.set_input_mapper(input_mapper)
    return project


def test_fuzz_applies_the_experiments_bounds_to_targets_and_suffixes(echo, tmp_path):
    # At a cap of one, fuzz from reset and skip the cap-blocked suffix and the test from the full state.
    output_mapper = tmp_path / "output_mapper.py"
    output_mapper.write_text("def abstract(raw): return 'ok'\n")
    echo.set_output_mapper(output_mapper)
    echo.add_scenarios([{"inputs": ["push", "push"]}])
    experiment = ExperimentRegistry(echo).start(oracle="scenarios", bounds=[{"up": ["push"], "max": 1}])
    assert wait_experiment(experiment)["hypothesis_states"] == 2

    (result,) = call_tools(echo, [("fuzz_values", {"experiment_id": experiment.id, "mutations": [],
                                                  "values": {"value": ["other"]}, "suffix": [["push", "push"]]})])
    assert not result.is_error, result.content
    report = result.structured_content
    assert report["bounded_tests_skipped"] == 1 and report["counts"]["same_class"] == 1
    assert report["counts"]["deviation"] == 0 and report["queries"] == 1
    query = echo.store.query(echo.store.list_queries()[0]["query_id"])
    assert query["inputs"] == ["push"] and query["steps"][0]["values"] == {"value": "other"}


def test_fuzz_preserves_the_report_when_the_output_mapper_rejects_a_value(echo, tmp_path):
    # An output mapper exception appears in the fuzz report with its raw query and pagination cursor.
    output_mapper = tmp_path / "output_mapper.py"
    output_mapper.write_text("def abstract(raw):\n"
                      "    if raw['value'] == 'broken':\n"
                      "        raise ValueError('unsupported value')\n"
                      "    return 'ok'\n")
    echo.set_output_mapper(output_mapper)
    experiment = ExperimentRegistry(echo).start(walks_per_state=0)
    assert wait_experiment(experiment)["status"] == "done"

    (result,) = call_tools(echo, [("fuzz_values", {"experiment_id": experiment.id, "mutations": [],
                                                  "values": {"value": ["broken", "fine"]}, "suffix": "none",
                                                  "max_queries": 1, "confirm": False})])
    assert not result.is_error, result.content
    report = result.structured_content
    assert report["counts"]["error"] == 1 and report["next_start"] == 1
    (group,) = report["errors"]
    assert "suspected_bugs" not in group and "unsupported value" in group["example"]["error"]
    (query_id,) = group["example"]["query_ids"]
    query = echo.store.query(query_id)
    assert query["status"] == "fuzz" and query["steps"][0]["raw"] == {"value": "broken"}


def test_a_failure_of_the_input_mappers_own_code_is_no_suspected_bug(project, tmp_path):
    # A fuzzed value the input mapper's arithmetic cannot take (Python raises on the input mapper's line) is reported
    # as the
    # input mapper's own failure without a suspected bug; an error the input mapper raises on purpose, its way of
    # reporting a
    # target that dropped the connection, stays a suspected bug.
    input_mapper = tmp_path / "counter.py"
    input_mapper.write_text(textwrap.dedent("""
        from otchri.input_mapper import InputMapper, action

        class Counter(InputMapper):
            def reset(self):
                pass

            @action(params={"step": {"one": 1}})
            def add(self, step):
                if step == "drop":
                    raise ConnectionError("the target dropped the connection")
                return {"n": step + 1}
    """))
    project.set_input_mapper(input_mapper)
    (tmp_path / "output_mapper.py").write_text("def abstract(raw): return 'ok'\n")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    experiment = ExperimentRegistry(project).start(walks_per_state=0)
    assert wait_experiment(experiment)["status"] == "done"

    (result,) = call_tools(project, [("fuzz_values", {"experiment_id": experiment.id, "mutations": [],
                                                      "values": {"step": ["x", "drop"]}, "suffix": "none"})])
    errors = {g["example"]["value"]: g for g in result.structured_content["errors"]}
    own = errors['"x"']
    assert own["example"]["error"].startswith("step 0 (add): the input mapper's own code raised TypeError")
    assert "suspected_bugs" not in own
    dropped = errors['"drop"']
    assert dropped["example"]["error"] == "step 0 (add): ConnectionError: the target dropped the connection"
    assert len(dropped["suspected_bugs"]["to_judge"]) == 1


def test_a_reset_that_fails_while_fuzzing_makes_no_suspected_bug(project, tmp_path):
    # Learn a target, let its worker die at every reset and fuzz it: no input was sent, so nothing could be replayed.
    target = Target(random.Random(0), tmp_path, max_states=3)
    project.set_input_mapper(tmp_path / "base.py")
    project.set_output_mapper(tmp_path / "plain.py")
    project.set_partition(project.input_abstraction().split("send", None), reason="one class per input")
    assert wait_experiment(ExperimentRegistry(project).start(walks_per_state=5))["status"] == "done"
    target.switch("input_mapper", "exits 0")
    (report,) = call_tools(project, [("fuzz_values", {"values": {"kind": ["z"]}, "mutations": []})])
    assert "exited during 'reset'" in report.structured_content["errors"][0]["example"]["error"]
    assert project.suspected_bugs.all() == []


def fuzz_every_state(project, experiment, **arguments):
    """Fuzz with small calls until the plan ends.

    :return: The reports.
    """
    start, reports = 0, []
    while start is not None:
        (result,) = call_tools(project, [("fuzz_values", {"experiment_id": experiment.id, "start": start} | arguments)])
        assert not result.is_error, result.content
        reports.append(result.structured_content)
        start = reports[-1]["next_start"]
    return reports


def learned(project, folder, source, *, split):
    """Learn an input mapper whose observations are its symbols, with one input split by class.

    :return: The finished experiment.
    """
    (folder / "target.py").write_text(textwrap.dedent(source))
    (folder / "output_mapper.py").write_text("def abstract(raw): return raw\n")
    project.set_input_mapper(folder / "target.py")
    project.set_output_mapper(folder / "output_mapper.py")
    if split:
        project.set_partition(project.input_abstraction().split(split, None), reason="the classes differ")
    experiment = ExperimentRegistry(project).start(walks_per_state=10)
    assert wait_experiment(experiment)["status"] == "done"
    return experiment


def test_a_value_treated_like_another_class_is_one_suspected_bug(project, tmp_path):
    # A box takes small numbers and refuses big ones, open or closed. Send an overflowing number from both states, one
    # per call: that it is treated like a big one is one behaviour, whose suspected bug lists the queries of both.
    experiment = learned(project, tmp_path, """
        from otchri.input_mapper import InputMapper, action

        class Box(InputMapper):
            def reset(self):
                self.open = False

            @action
            def flip(self):
                self.open = not self.open
                return "open" if self.open else "closed"

            @action(params={"n": {"small": 1, "big": 1000}})
            def put(self, n):
                return "too big" if n > 10 else "ok"
    """, split="put")
    reports = fuzz_every_state(project, experiment, inputs=["put[small]"], mutations=["int32_overflow"], suffix="none",
                               max_queries=1, confirm=False)
    found = [group for report in reports for group in report["other_class"]]
    assert [group["states"] for group in found] == [["s0"], ["s1"]]
    (bug,) = project.suspected_bugs.all()
    assert all(group["suspected_bugs"] == {"to_judge": [bug["id"]]} for group in found)
    assert bug["query_ids"] == [i for group in found for i in group["example"]["query_ids"]]


def test_every_deviating_word_is_a_suspected_bug(accounts):
    # A NUL in the name crashes the target. List one group per call at most: the report names a suspected bug for
    # every state in which the value deviates, each with its own word, and they are saved for the unlisted groups too.
    project, experiment = accounts
    reports = fuzz_every_state(project, experiment, inputs=["register"], mutations=["nul"], suffix="none", limit=1)
    deviating = sum(report["counts"]["deviation"] for report in reports)
    bugs = project.suspected_bugs.all()
    assert deviating == len(bugs) == len({tuple(bug["queries"][0]["word"]) for bug in bugs}) > 1
    assert {bug_id for report in reports for group in report["deviations"]
            for bug_id in group["suspected_bugs"]["to_judge"]} <= {bug["id"] for bug in bugs}


def test_every_suffix_is_sent_after_a_deviation(project, tmp_path):
    # The target answers a long text otherwise at once, and crashes at save only after it. The first suffix shows the
    # deviation; the crash behind the second is found all the same, by the same test.
    experiment = learned(project, tmp_path, """
        from otchri.input_mapper import InputMapper, action

        class Note(InputMapper):
            def reset(self):
                self.text = ""

            @action(params={"text": {"short": "a"}})
            def write(self, text):
                self.text = text
                return "cut" if len(text) > 100 else "ok"

            @action
            def read(self):
                return "text" if self.text else "nothing"

            @action
            def save(self):
                if len(self.text) > 100:
                    raise ConnectionError("the target dropped the connection")
                return "saved"
    """, split=None)
    (report,) = fuzz_every_state(project, experiment, inputs=["write"], states=["s0"], mutations=["long"],
                                 suffix=[["read"], ["save"]])
    assert report["counts"]["error"] == 1 and report["counts"]["deviation"] == 0  # one test, by its worst query
    (cut,), (crash,) = report["deviations"], report["errors"]
    assert cut["example"]["output_at_divergence"] == "cut" and "dropped" in crash["example"]["error"]
    words = {bug["id"]: bug["queries"][0]["word"] for bug in project.suspected_bugs.all()}
    # what follows the deviation is as expected, so its word ends there, whatever the suffix
    assert [words[i] for i in cut["suspected_bugs"]["to_judge"]] == [["write(text=short~long)"]]
    assert [words[i] for i in crash["suspected_bugs"]["to_judge"]] == [["write(text=short~long)", "save"]]


def test_a_deviation_that_only_several_suffixes_show_is_saved(project, tmp_path):
    # A value answers one suffix like the first class and another like the second, so no class is right about both.
    # The suspected bug has both queries, and sending it again sends both.
    experiment = learned(project, tmp_path, """
        from otchri.input_mapper import InputMapper, action

        class File(InputMapper):
            def reset(self):
                self.kind = None

            @action(params={"kind": {"public": 1, "secret": 2}})
            def make(self, kind):
                self.kind = kind
                return "ok"

            @action
            def owner(self):
                return "none" if self.kind is None else "other" if self.kind == 1 else "me"

            @action
            def share(self):
                return "none" if self.kind is None else "yes" if self.kind == 1 else "no"

            @action
            def leak(self):
                return "none" if self.kind is None else "yes" if self.kind in (1, 3) else "no"
    """, split="make")
    (report,) = fuzz_every_state(project, experiment, inputs=["make[secret]"], states=["s0"], mutations=[],
                                 values={"kind": [3]}, suffix=[["owner"], ["leak"]])
    (group,) = report["deviations"]
    (bug_id,) = group["suspected_bugs"]["to_judge"]
    bug = project.suspected_bugs.get(bug_id)
    assert [query["outputs"] for query in bug["queries"]] == [["ok", "me"], ["ok", "yes"]]
    (again,) = call_tools(project, [("query_sul", {"suspected_bug": bug_id})])
    assert again.structured_content["matches"] and len(again.structured_content["queries"]) == 2


def test_another_class_shows_also_when_another_suffix_crashes(project, tmp_path):
    # A value acts like the admin's name when it reads, and crashes the target when it saves. Both are suspected bugs:
    # the crash does not hide that the value has the admin's rights, whichever suffix comes first.
    experiment = learned(project, tmp_path, """
        from otchri.input_mapper import InputMapper, action

        class Rights(InputMapper):
            def reset(self):
                self.name = ""

            @action(params={"name": {"guest": "bob", "admin": "root"}})
            def login(self, name):
                self.name = name
                return "ok"

            @action
            def read(self):
                return "everything" if self.name.startswith("root") else "nothing"

            @action
            def save(self):
                if self.name == "root?":
                    raise ConnectionError("the target dropped the connection")
                return "saved"
    """, split="login")
    for suffix in ([["read"], ["save"]], [["save"], ["read"]]):
        (report,) = fuzz_every_state(project, experiment, inputs=["login[guest]"], states=["s0"], mutations=[],
                                     values={"name": ["root?"]}, suffix=suffix)
        (like_admin,), (crash,) = report["other_class"], report["errors"]
        assert like_admin["example"]["behaves_like"] == ["admin"]
        assert like_admin["example"]["output_at_divergence"] == "everything"
        assert crash["suspected_bugs"]["to_judge"] != like_admin["suspected_bugs"]["to_judge"]
    assert len(project.suspected_bugs.all()) == 2
