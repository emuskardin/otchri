"""Questions about a learned model: predictions, shortest paths and renderings."""

import pytest
from conftest import mealy

from otchri.analysis.model import (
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


def test_restore_uses_the_explicit_initial_state():
    # Restore a model whose initial state sorts second and verify its outputs start from that state.
    model = mealy("s1", [("s0", "a", "zero", "s0"), ("s1", "a", "one", "s0")])
    machine = model_from_dict(model)
    assert machine.initial_state.state_id == "s1"
    assert machine.compute_output_seq(machine.initial_state, ["a", "a"]) == ["one", "zero"]


def test_run_predicts_outputs_and_states():
    # Simulate the toggle from default and explicit states and check outputs, destinations, and unknown-input errors.
    assert run(A, ["on", "off", "off"]) == {"start": "s0", "steps": [
        {"input": "on", "output": "ok", "state": "s1"}, {"input": "off", "output": "ok", "state": "s0"},
        {"input": "off", "output": "fail", "state": "s0"}]}
    assert run(A, ["off"], start="s1")["steps"][0]["output"] == "ok"
    with pytest.raises(ValueError, match="not in the model's alphabet"):
        run(A, ["jump"])


def test_unknown_states_are_named():
    # Pass a missing state to run and path queries and check that each error names it.
    with pytest.raises(ValueError, match="no state 's9'"):
        run(A, ["on"], start="s9")
    with pytest.raises(ValueError, match="no state 's9'"):
        shortest_path(A, "ok", start="s9")


def test_shortest_path_matches_the_last_output():
    # Find shortest paths to exact and regex outputs, including custom start states and an unreachable output.
    assert shortest_path(A, "fail")["word"] == ["off"]
    assert shortest_path(B, "fail", start="s1")["word"] == ["on"]
    assert shortest_path(B, r"^f.il$", regex=True)["word"] == ["off"]
    assert shortest_path(A, "boom") is None
    # an output only reachable through another state
    assert shortest_path(B, "ok", start="s0")["word"] == ["on"]


def test_shortest_path_preserves_input_order_and_the_original_trace():
    # Check unreachable output from the initial state and verify tie order and the full trace from another state.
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
    # Verify text output and stay transitions, DOT quoting, and optional suppression of self-loops.
    text = to_text(A)
    assert text.startswith("2 states, inputs: off, on; initial s0")
    assert "  on / ok -> s1" in text and "  stays: off/fail" in text
    quoted = mealy("s0", [("s0", "say", 'he said "hi"', "s0")])
    assert r'label="say / he said \"hi\""' in to_dot(quoted)
    assert "s0 -> s0" not in to_dot(quoted, self_loops=False)


def test_equivalent_inputs_act_alike_in_every_state():
    # Group inputs with identical outputs and successors in all states and verify a toggle has no such group.
    m = mealy("s0", [("s0", "a", "x", "s1"), ("s0", "b", "x", "s1"), ("s0", "c", "y", "s0"),
                     ("s1", "a", "x", "s1"), ("s1", "b", "x", "s1"), ("s1", "c", "x", "s1")])
    assert equivalent_inputs(m) == [["a", "b"]]
    assert equivalent_inputs(A) == []
