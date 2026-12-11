"""Questions about a learned model: runs, shortest paths, renderings, differences between models and states."""

import pytest
from conftest import mealy

from otchri.analysis.model import (
    differences,
    distinguish,
    equivalent_inputs,
    model_from_dict,
    run,
    shortest_path,
    to_dot,
    to_text,
)

# a two-state toggle, and a variant whose second "on" fails
A = mealy("s0", [("s0", "on", "ok", "s1"), ("s0", "off", "fail", "s0"),
                 ("s1", "on", "ok", "s1"), ("s1", "off", "ok", "s0")])
B = mealy("s0", [("s0", "on", "ok", "s1"), ("s0", "off", "fail", "s0"),
                 ("s1", "on", "fail", "s1"), ("s1", "off", "ok", "s0")])


def test_identical_models_are_equivalent():
    assert differences(A, A)["equivalent"]


def test_shortest_difference_per_kind():
    res = differences(A, B)
    assert not res["equivalent"] and res["difference_kinds"] == 1
    d = res["differences"][0]
    assert d["word"] == ["on", "on"] and (d["output_a"], d["output_b"]) == ("ok", "fail")
    assert d["outputs_a"] == ["ok", "ok"] and d["outputs_b"] == ["ok", "fail"]


def test_distinguishing_states_of_one_model():
    res = differences(A, A, start_a="s0", start_b="s1")
    assert res["differences"][0]["word"] == ["off"]
    assert distinguish(A, "s0", "s1", 1) == {"equivalent": False, "differences": res["differences"][:1]}
    assert distinguish(A, "s0", "s0", 1) == {"equivalent": True, "differences": []}


def test_restore_uses_the_explicit_initial_state():
    model = mealy("s1", [("s0", "a", "zero", "s0"), ("s1", "a", "one", "s0")])
    machine = model_from_dict(model)
    assert machine.initial_state.state_id == "s1"
    assert machine.compute_output_seq(machine.initial_state, ["a", "a"]) == ["one", "zero"]


def test_only_shared_inputs_are_compared():
    C = mealy("s0", [("s0", "on", "ok", "s0"), ("s0", "reset", "ok", "s0")])
    res = differences(A, C)
    assert res["shared_inputs"] == ["on"] and res["only_in_a"] == ["off"] and res["only_in_b"] == ["reset"]


def test_run_predicts_outputs_and_states():
    assert run(A, ["on", "off", "off"]) == {"start": "s0", "steps": [
        {"input": "on", "output": "ok", "state": "s1"}, {"input": "off", "output": "ok", "state": "s0"},
        {"input": "off", "output": "fail", "state": "s0"}]}
    assert run(A, ["off"], start="s1")["steps"][0]["output"] == "ok"
    with pytest.raises(ValueError, match="not in the model's alphabet"):
        run(A, ["jump"])


def test_unknown_states_are_named():
    with pytest.raises(ValueError, match="no state 's9'"):
        run(A, ["on"], start="s9")
    with pytest.raises(ValueError, match="no state 's9'"):
        shortest_path(A, "ok", start="s9")
    with pytest.raises(ValueError, match="no state 's9'"):
        differences(A, A, start_a="s0", start_b="s9")


def test_shortest_path_matches_the_last_output():
    assert shortest_path(A, "fail")["word"] == ["off"]
    assert shortest_path(B, "fail", start="s1")["word"] == ["on"]
    assert shortest_path(B, r"^f.il$", regex=True)["word"] == ["off"]
    assert shortest_path(A, "boom") is None
    # an output only reachable through another state
    assert shortest_path(B, "ok", start="s0")["word"] == ["on"]


def test_shortest_path_preserves_input_order_and_the_original_trace():
    model = mealy("s0", [("s0", "a", "waiting", "s0"), ("s0", "b", "waiting", "s0"),
                         ("s1", "a", "waiting", "s2"), ("s1", "b", "waiting", "s2"),
                         ("s2", "a", "found", "s0"), ("s2", "b", "found", "s2")])
    model["inputs"] = ["b", "a"]
    assert shortest_path(model, "found") is None
    assert shortest_path(model, r"^found$", regex=True, start="s1") == {
        "word": ["b", "b"], "start": "s1", "steps": [
            {"input": "b", "output": "waiting", "state": "s2"},
            {"input": "b", "output": "found", "state": "s2"},
        ],
    }


def test_renderings():
    text = to_text(A)
    assert text.startswith("2 states, inputs: off, on; initial s0")
    assert "  on / ok -> s1" in text and "  stays: off/fail" in text
    quoted = mealy("s0", [("s0", "say", 'he said "hi"', "s0")])
    assert r'label="say / he said \"hi\""' in to_dot(quoted)
    assert "s0 -> s0" not in to_dot(quoted, self_loops=False)


def test_equivalent_inputs_act_alike_in_every_state():
    m = mealy("s0", [("s0", "a", "x", "s1"), ("s0", "b", "x", "s1"), ("s0", "c", "y", "s0"),
                     ("s1", "a", "x", "s1"), ("s1", "b", "x", "s1"), ("s1", "c", "x", "s1")])
    assert equivalent_inputs(m) == [["a", "b"]]
    assert equivalent_inputs(A) == []
