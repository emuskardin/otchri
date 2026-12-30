"""The section "Before learning" of docs/learning-workflow.md: each sign it lists shows up in the reply it names, and
the stopping condition it gives is what an experiment checks before its first query."""

import textwrap

import pytest
from conftest import CONN, CONN_OUTPUT_MAPPER, OUTPUT_MAPPER, VAULT, call_tools

SPLIT = ("input_partitioning", {"split": "open", "groups": {"right": {"code": ["right", "right_spaced"]},
                                                            "wrong": {"code": ["wrong"]}}})
LEARN = [("start_learning", {"oracle": {"walks_per_state": 5}}), ("experiment_status", {"wait_s": 30})]


@pytest.fixture
def tools(project, tmp_path):
    """Write an input mapper and an output mapper, set both, then run more tool calls; returns every reply."""
    def run(input_mapper, output_mapper, *calls):
        (tmp_path / "input_mapper.py").write_text(input_mapper)
        (tmp_path / "output_mapper.py").write_text(output_mapper)
        return call_tools(project, [("set_input_mapper", {"path": str(tmp_path / "input_mapper.py")}),
                                    ("set_output_mapper", {"path": str(tmp_path / "output_mapper.py")}), *calls])
    return run


def test_a_failing_input_shows_when_the_input_mapper_is_set_or_in_a_longer_word(tools):
    # take fails from reset in one input mapper and only once open in the other: validation names the first, query_sul
    # the
    # second.
    broken = VAULT.replace('return {"ok": self.open_}', "raise RuntimeError('no reply')")
    late = VAULT.replace('return {"ok": self.open_}', "assert not self.open_\n        return {'ok': False}")
    first, *_ = tools(broken, OUTPUT_MAPPER)
    second, _, ran = tools(late, OUTPUT_MAPPER, ("query_sul", {"inputs": ["open(code=right)", "take"]}))
    assert list(first.structured_content["validation"]["failed"]) == ["take"]
    assert second.structured_content["validation"]["all_ok"]
    assert ran.structured_content["status"] == "error" and "step 1 (take)" in ran.structured_content["error"]


def test_a_reset_that_leaves_state_shows_as_a_conflict_not_in_one_probe(tools):
    # The vault stays open across resets. Repeating a word in one probe agrees with itself, since every repeat starts
    # open; the same word after a query that closed the vault conflicts.
    leaky = VAULT.replace("def reset(self):\n        self.open_ = False",
                          "def reset(self):\n        self.open_ = getattr(self, 'open_', False)")
    assert leaky != VAULT
    *_, probe, _, _, seen = tools(leaky, OUTPUT_MAPPER, SPLIT, ("probe", {"kind": "volatility", "inputs": ["take"]}),
                                  ("query_sul", {"inputs": ["close"]}), ("query_sul", {"inputs": ["take"]}),
                                  ("observations", {}))
    assert probe.structured_content["output_mapper_stable"]
    assert seen.structured_content["conflicts"] == 1
    assert seen.structured_content["first_conflicts"][0]["inputs"] == ["take"]


def test_a_output_mapper_that_fails_on_a_stored_output_keeps_learning_from_starting(tools):
    # The output mapper knows only HELLO: setting it reports the error, and start_learning refuses with the same one.
    strict = "def abstract(raw):\n    return {'HELLO': 'x'}[raw['msg']]\n"
    _, mapped, started, _ = tools(CONN.format(reopens=False), strict, *LEARN)
    assert "abstract() failed" in mapped.structured_content["error"]
    assert started.is_error and "abstract() failed" in started.content[0].text


def test_a_value_that_changes_in_every_query_shows_in_a_probe(tools):
    # Each reply carries a new number that the output mapper keeps: the probe names the field and calls the output
    # mapper unstable.
    noisy = textwrap.dedent("""
        import itertools
        from otchri.input_mapper import InputMapper, action
        NUMBERS = itertools.count()

        class Noisy(InputMapper):
            def reset(self):
                pass

            @action()
            def ask(self):
                return {"id": next(NUMBERS)}
    """)
    *_, probe = tools(noisy, "def abstract(raw):\n    return str(raw['id'])\n",
                      ("probe", {"kind": "volatility", "inputs": ["ask"]}))
    assert list(probe.structured_content["steps"][0]["volatile"]) == ["id"]
    assert probe.structured_content["output_mapper_stable"] is False


def test_a_wrong_terminal_output_says_what_to_do_and_stops_the_experiment(tools, tmp_path):
    # The connection opens again after NO_CONN, which the output mapper declares terminal. Setting the output mapper
    # once a stored
    # trace shows it says so in `next`, as observations counts it, and the experiment stops before its first query.
    remap = ("set_output_mapper", {"path": str(tmp_path / "output_mapper.py")})
    _, before, _, mapped, seen, _, status = tools(
        CONN.format(reopens=True), CONN_OUTPUT_MAPPER + "TERMINAL = {'NO_CONN'}\n",
        ("query_sul", {"inputs": ["bye", "data", "hello"]}), remap, ("observations", {}), *LEARN)
    assert before.structured_content["terminal"]["violations"] == 0 and "next" not in before.structured_content
    assert mapped.structured_content["terminal"]["violations"] == 1
    assert "TERMINAL" in mapped.structured_content["next"]
    assert seen.structured_content["terminal"]["violations"] == 1
    status = status.structured_content
    assert status["refinement_report"]["kind"] == "terminal_violation" and status["system_queries"] == 0


def test_classes_that_differ_are_split_before_learning(tools, tmp_path):
    # The way through the diagram: setting the output mapper already shows that the codes behave differently, the probe
    # groups them, the split leaves no sign, and the experiment finishes. Setting the input mapper again keeps the
    # output mapper.
    again = ("set_input_mapper", {"path": str(tmp_path / "input_mapper.py")})
    _, mapped, probe, split, _, seen, started, status = tools(
        VAULT, OUTPUT_MAPPER, ("probe", {"kind": "params", "input": "open"}), SPLIT, again, ("observations", {}), *LEARN
    )
    assert mapped.structured_content["conflicts"] == 1
    assert probe.structured_content["behaviour_classes"] == 2
    assert split.structured_content["view"]["conflicts"] == 0
    assert seen.structured_content["output_mapper_id"] == mapped.structured_content["output_mapper_id"]
    assert seen.structured_content["conflicts"] == 0
    assert "stored_conflicts" not in started.structured_content
    assert status.structured_content["status"] == "done"


def test_a_probe_suggests_no_groups_when_a_query_fails(tools):
    # The input mapper fails for one class only: that query says nothing about the class, so it is named and nothing is
    # suggested. The other two are still compared.
    failing = VAULT.replace("def open(self, code):",
                            "def open(self, code):\n        assert code != ' 1234 ', 'no reply'")
    _, _, probe = tools(failing, OUTPUT_MAPPER, ("probe", {"kind": "params", "input": "open"}))
    probe = probe.structured_content
    assert probe["not_compared"] == ["open(code=right_spaced)"] and "suggested_groups" not in probe
    assert probe["behaviour_classes"] == 2
    assert [("error" in query, "outputs" in query) for query in probe["queries"]].count((True, False)) == 1


def test_a_probe_keeps_its_answers_when_the_budget_ends(tools):
    # Both probes have two queries left: they return those, and say that the rest is missing.
    left = ("set_budget", {"max_queries": 7})
    _, _, _, params = tools(VAULT, OUTPUT_MAPPER, left, ("probe", {"kind": "params", "input": "open"}))
    params = params.structured_content
    assert len(params["queries"]) == 2 and "budget" in params["stopped"] and len(params["not_compared"]) == 1


def test_a_volatility_probe_names_its_queries_when_the_budget_ends(tools):
    # One query is left for three repeats: the reply is an error that names the query that was sent.
    _, _, _, probe = tools(VAULT, OUTPUT_MAPPER, ("set_budget", {"max_queries": 6}),
                           ("probe", {"kind": "volatility", "inputs": ["take"]}))
    probe = probe.structured_content
    assert "budget" in probe["error"] and len(probe["query_ids"]) == 1


def test_a_probe_shows_its_queries_when_the_output_mapper_fails(tools):
    # The output mapper fails on every output: the raw comparison and the query IDs stay, next to the output mapper's
    # error.
    _, _, probe = tools(VAULT, "def abstract(raw):\n    raise ValueError('new output')\n",
                        ("probe", {"kind": "volatility", "inputs": ["take"]}))
    probe = probe.structured_content
    assert "new output" in probe["output_mapper_error"] and len(probe["query_ids"]) == 3 and probe["steps"]


def test_a_output_mapper_that_is_too_coarse_raises_no_sign(tools):
    # One symbol for everything: no conflict, classes that look alike, and a finished model with one state.
    _, mapped, probe, _, status = tools(VAULT, "def abstract(raw):\n    return 'x'\n",
                                        ("probe", {"kind": "params", "input": "open", "suffixes": [["take"]]}), *LEARN)
    assert mapped.structured_content["conflicts"] == 0
    assert probe.structured_content["behaviour_classes"] == 1
    assert status.structured_content["status"] == "done" and status.structured_content["hypothesis_states"] == 1
