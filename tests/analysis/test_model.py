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
    witness,
)

# a two-state toggle, and a variant whose second "on" fails
A = mealy("s0", [("s0", "on", "ok", "s1"), ("s0", "off", "fail", "s0"),
                 ("s1", "on", "ok", "s1"), ("s1", "off", "ok", "s0")])
B = mealy("s0", [("s0", "on", "ok", "s1"), ("s0", "off", "fail", "s0"),
                 ("s1", "on", "fail", "s1"), ("s1", "off", "ok", "s0")])


def test_identical_models_are_equivalent():
    # Compare the toggle model with itself and verify equivalence.
    assert differences(A, A)["equivalent"]


def test_a_difference_is_a_pair_of_states_with_its_inputs():
    # Compare two toggles and verify the one pair of states where a second on answers differently.
    res = differences(A, B)
    assert not res["equivalent"] and (res["contexts_total"], res["differences_total"]) == (1, 1)
    assert res["contexts"] == [{"word": ["on"], "state_a": "s1", "state_b": "s1", "outputs": ["ok"],
                                "differ": [{"input": "on", "output_a": "ok", "output_b": "fail"}]}]
    assert witness(*res["contexts"], res["contexts"][0]["differ"][0]) == {
        "word": ["on", "on"], "input": "on", "output_a": "ok", "output_b": "fail",
        "outputs_a": ["ok", "ok"], "outputs_b": ["ok", "fail"]}


def test_the_same_outputs_in_other_states_are_other_contexts():
    # A write kept at once, from the start and also inside a (nested) transaction: the same two outputs in three
    # pairs of states give three contexts, shortest word first, and limit cuts the list, not the totals.
    def writes(kept):
        return mealy("idle", [(s, "write", f"ok kept={kept}", s) for s in ("idle", "txn", "nested")]
                     + [("idle", "begin", "ok", "txn"), ("txn", "begin", "ok", "nested"),
                        ("nested", "begin", "error", "nested")])
    res = differences(writes("yes"), writes("no"))
    assert [c["word"] for c in res["contexts"]] == [[], ["begin"], ["begin", "begin"]]
    assert all([d["input"] for d in c["differ"]] == ["write"] for c in res["contexts"])
    res = differences(writes("yes"), writes("no"), limit=1)
    assert len(res["contexts"]) == 1 and (res["contexts_total"], res["differences_total"]) == (3, 3)


# A system that is always in a transaction, so it refuses begin, and one that starts in autocommit and keeps writes
# at once even inside a transaction: the difference behind begin shows only once begin is passed.
ALWAYS = mealy("p", [("p", "begin", "txn", "p"), ("p", "write", "pending", "p")])
AUTO = mealy("idle", [("idle", "begin", "ok", "t"), ("idle", "write", "kept", "idle"),
                      ("t", "begin", "txn", "t"), ("t", "write", "kept", "t")])


def test_a_known_difference_is_passed_to_compare_what_lies_behind_it():
    # Compare without and with begin known, and verify the write inside the transaction appears only with it.
    (only,) = differences(ALWAYS, AUTO)["contexts"]
    assert only["word"] == [] and [d["input"] for d in only["differ"]] == ["begin", "write"]
    res = differences(ALWAYS, AUTO, known=[["begin"]])
    assert [(c["word"], [d["input"] for d in c["differ"]]) for c in res["contexts"]] == [
        ([], ["write"]), (["begin"], ["write"])]
    assert res["contexts"][1]["outputs_a"] == ["txn"] and res["contexts"][1]["outputs_b"] == ["ok"]
    assert "known_unused" not in res


def test_known_words_that_pass_nothing_say_why():
    # Give a word that ends with no difference and one behind a difference not passed, and verify both are reported.
    res = differences(ALWAYS, AUTO, known=[["begin", "begin"], ["begin", "write"]])
    assert res["known_unused"] == [
        {"word": ["begin", "begin"], "reason": "both answer 'txn': no difference"},
        {"word": ["begin", "write"], "reason": "['begin'] differs first: add it to known"}]
    assert res["contexts_total"] == 1


def test_known_words_need_shared_inputs():
    # Pass an unknown input and an empty word, and verify each is refused with its reason.
    with pytest.raises(ValueError, match=r"unknown inputs \['commit'\]"):
        differences(ALWAYS, AUTO, known=[["commit"]])
    with pytest.raises(ValueError, match="an empty word"):
        differences(ALWAYS, AUTO, known=[[]])


def test_models_that_differ_only_in_known_places_are_not_equivalent():
    # Pass the only difference as known and verify no context is left, yet the models are not called equivalent.
    res = differences(mealy("s", [("s", "x", "a", "s")]), mealy("s", [("s", "x", "b", "s")]), known=[["x"]])
    assert res["contexts"] == [] and not res["equivalent"]


def test_distinguishing_states_of_one_model():
    # Compare both toggle states and verify the shortest witness, then check that a state equals itself.
    res = differences(A, A, start_a="s0", start_b="s1")
    first = witness(res["contexts"][0], res["contexts"][0]["differ"][0])
    assert first["word"] == ["off"]
    assert distinguish(A, "s0", "s1", 1) == {"equivalent": False, "differences": [first]}
    assert distinguish(A, "s0", "s1", 3) == {"equivalent": False, "differences": [first]}
    assert distinguish(A, "s0", "s0", 1) == {"equivalent": True, "differences": []}


def test_restore_uses_the_explicit_initial_state():
    # Restore a model whose initial state sorts second and verify its outputs start from that state.
    model = mealy("s1", [("s0", "a", "zero", "s0"), ("s1", "a", "one", "s0")])
    machine = model_from_dict(model)
    assert machine.initial_state.state_id == "s1"
    assert machine.compute_output_seq(machine.initial_state, ["a", "a"]) == ["one", "zero"]


def test_only_shared_inputs_are_compared():
    # Compare models with different alphabets and verify their shared and model-specific inputs.
    C = mealy("s0", [("s0", "on", "ok", "s0"), ("s0", "reset", "ok", "s0")])
    res = differences(A, C)
    assert res["shared_inputs"] == ["on"] and res["only_in_a"] == ["off"] and res["only_in_b"] == ["reset"]


def test_run_predicts_outputs_and_states():
    # Simulate the toggle from default and explicit states and check outputs, destinations, and unknown-input errors.
    assert run(A, ["on", "off", "off"]) == {"start": "s0", "steps": [
        {"input": "on", "output": "ok", "state": "s1"}, {"input": "off", "output": "ok", "state": "s0"},
        {"input": "off", "output": "fail", "state": "s0"}]}
    assert run(A, ["off"], start="s1")["steps"][0]["output"] == "ok"
    with pytest.raises(ValueError, match="not in the model's alphabet"):
        run(A, ["jump"])


def test_unknown_states_are_named():
    # Pass a missing state to run, path, and comparison queries and check that each error names it.
    with pytest.raises(ValueError, match="no state 's9'"):
        run(A, ["on"], start="s9")
    with pytest.raises(ValueError, match="no state 's9'"):
        shortest_path(A, "ok", start="s9")
    with pytest.raises(ValueError, match="no state 's9'"):
        differences(A, A, start_a="s0", start_b="s9")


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
