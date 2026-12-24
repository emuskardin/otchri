"""Likely bugs found from a model alone, and whether two histories end in the same state."""

import pytest
from conftest import mealy

from otchri.analysis.model import run
from otchri.analysis.structure import compare_histories, suspicious
from otchri.core.bounds import BOUNDED, Bounds

# A transaction: put works inside it; a failed put aborts it when ABORTS, and nothing works until end.
ROWS = [("idle", "begin", "ok", "open"), ("idle", "put", "err no_txn", "idle"), ("idle", "end", "ok", "idle"),
        ("open", "begin", "err nested", "open"), ("open", "end", "ok", "idle"),
        ("full", "begin", "err nested", "full"), ("full", "end", "ok", "idle"), ("open", "put", "ok", "full")]
SAFE = mealy("idle", [*ROWS, ("full", "put", "err duplicate", "full")])
ABORTS = mealy("idle", [*ROWS, ("full", "put", "err duplicate", "dead"), ("dead", "put", "err aborted", "dead"),
                        ("dead", "begin", "err nested", "dead"), ("dead", "end", "ok", "idle")])
for model in (SAFE, ABORTS):
    access = {"idle": [], "open": ["begin"], "full": ["begin", "put"], "dead": ["begin", "put", "put"]}
    for state in model["states"]:
        state["access"] = access[state["id"]]


def test_an_error_that_changes_the_state_is_reported():
    # Compare a transaction that survives a failed put with one that aborts, and check the example's two words.
    assert suspicious(SAFE)["entries"] == []
    (entry,) = suspicious(ABORTS)["entries"]
    assert (entry["rule"], entry["input"], entry["states"], entry["of"]) == ("error_changes_state", "put", 1, 3)
    (example,) = entry["places"]
    assert example["word"] == ["begin", "put", "put"] and example["compare_with"] == ["begin", "put"]
    assert example["then"] == ["put"]
    assert (example["outputs_after_word"], example["outputs_after_compare_with"]) == (["err aborted"],
                                                                                      ["err duplicate"])


def test_a_successful_repeat_that_changes_the_state_is_reported():
    # Add to a cart twice: the second add succeeds and reaches a state in which the next add fails.
    cart = mealy("s0", [("s0", "add", "ok", "s1"), ("s1", "add", "ok", "s2"), ("s2", "add", "full", "s2")])
    for depth, state in enumerate(cart["states"]):
        state["access"] = ["add"] * depth
    res = suspicious(cart)
    assert [(e["rule"], e["input"], e["states"], e["of"]) for e in res["entries"]] == [("repeat_differs", "add", 1, 3)]
    assert res["entries"][0]["places"][0]["word"] == ["add", "add"] and res["error_outputs"] == []
    # 'full' is this model's error, which the default pattern does not know: the result says no error was tested
    assert "no error was tested" in res["note"] and "['full', 'ok']" in res["note"]
    assert "note" not in suspicious(cart, error="^full$")


def test_equivalent_states_are_not_a_change():
    # Move between two states that answer alike and verify that the error is not reported as a state change.
    twins = mealy("s0", [("s0", "a", "error", "s1"), ("s1", "a", "error", "s0")])
    assert suspicious(twins)["entries"] == []


def test_a_difference_only_at_the_bound_is_not_reported():
    # Bound a counter whose outputs never change: only the bound tells its states apart, never the system.
    model = mealy("s0", [("s0", "inc", "ok", "s1"), ("s1", "inc", "ok", "s2"), ("s2", "inc", BOUNDED, "s2")])
    for depth, state in enumerate(model["states"]):
        state["access"] = ["inc"] * depth
    assert suspicious(model)["entries"] == []
    assert compare_histories(model, ["inc"], [])["same_state"]


@pytest.mark.parametrize(("with_bounds", "blocked_output"), [(False, BOUNDED), (True, BOUNDED), (True, "STOP")])
def test_history_replay_omits_inputs_skipped_by_the_bound(with_bounds, blocked_output):
    rows = [("even", "inc", "ok", "odd"), ("even", "read", "even", "even"), ("odd", "read", "odd", "odd")]
    bounded = mealy("even", [*rows, ("odd", "inc", blocked_output, "odd")])
    actual = mealy("even", [*rows, ("odd", "inc", "ok", "even")])
    bounds = Bounds([{"up": ["inc"], "max": 1}]) if with_bounds else None

    result = compare_histories(bounded, ["inc", "inc"], [], bounds=bounds)
    first = result["differences"][0]
    assert first["then"] == ["read"]
    assert first["words"] == [["inc", "read"], ["read"]]
    for difference in result["differences"]:
        observed = [run(actual, word)["steps"][-1]["output"] for word in difference["words"]]
        assert observed == [difference["output_a"], difference["output_b"]] == ["odd", "even"]


def test_deep_states_reached_by_interchangeable_inputs_are_compared_quickly():
    # Tell apart cart sizes 30 steps before the cart is full, with three inputs that all add one item.
    sizes = [f"s{i:02d}" for i in range(31)]
    cart = mealy("s00", [(s, f"add{k}", "ok" if i < 30 else "full", sizes[min(i + 1, 30)])
                         for i, s in enumerate(sizes) for k in range(3)])
    for depth, state in enumerate(cart["states"]):
        state["access"] = ["add0"] * depth
    assert [e["states"] for e in suspicious(cart)["entries"]] == [29] * 3
    assert len(compare_histories(cart, ["add0"], [])["differences"][0]["then"]) == 30


@pytest.mark.parametrize("output", ["409_conflict", "409 conflict", "500"])
def test_status_codes_are_errors(output):
    # Recognize a status code whatever separates it from the rest of the symbol, but not a longer number.
    model = mealy("s0", [("s0", "a", output, "s0"), ("s0", "b", "4096 bytes", "s0")])
    assert suspicious(model)["error_outputs"] == [output]


def test_a_success_status_is_never_an_error():
    # "200 rejected" and "OK rejected" name the state a request reached; alone, "rejected" still reads as an error.
    model = mealy("s0", [("s0", "a", "200 rejected", "s1"), ("s1", "a", "rejected", "s1"),
                         ("s0", "b", "OK rejected", "s0"), ("s1", "b", "OK rejected", "s1")])
    assert suspicious(model)["error_outputs"] == ["rejected"]


def test_error_pattern_is_configurable_and_checked():
    # Recognize errors by a custom pattern, leave ordinary words alone by default, and reject a broken pattern.
    model = mealy("s0", [("s0", "a", "nope", "s1"), ("s1", "a", "deferred", "s1")])
    assert suspicious(model)["error_outputs"] == []
    res = suspicious(model, error="^nope")
    assert res["error_outputs"] == ["nope"] and res["entries"][0]["rule"] == "error_changes_state"
    with pytest.raises(ValueError, match="not a valid regular expression"):
        suspicious(model, error="(")


def test_everything_that_differs_after_two_histories_is_found():
    # Logging out keeps the cart, which is harmless, and the right to pay, which is not. Both are listed, and so is what
    # differs only after a word that had a difference already.
    login, logout = ("login", "ok", "in"), ("logout", "ok", "out")
    rows = {"new": [login, ("logout", "ok", "new"), ("cart", "empty", "new"), ("pay", "denied", "new")],
            "in": [login, logout, ("cart", "1 item", "in"), ("pay", "paid", "paid")],
            "out": [login, logout, ("cart", "1 item", "out"), ("pay", "paid", "paid")],
            "paid": [login, ("logout", "ok", "paid"), ("cart", "gone", "paid"), ("pay", "twice", "paid")]}
    model = mealy("new", [(state, *row) for state, answers in rows.items() for row in answers])
    result = compare_histories(model, ["login", "logout"], [])
    assert result["same_state"] is False
    assert [(one["then"], one["output_a"], one["output_b"]) for one in result["differences"] if one["first"]] == [
        (["cart"], "1 item", "empty"), (["pay"], "paid", "denied")]
    assert [(one["then"], one["output_a"], one["output_b"]) for one in result["differences"] if not one["first"]] == [
        (["pay", "cart"], "gone", "empty"), (["pay", "pay"], "twice", "denied")]
    assert result["differences"][1]["words"] == [["login", "logout", "pay"], ["pay"]]


def test_histories_are_compared_by_behaviour():
    # An ended transaction equals a fresh start; an aborted one differs, with both full words to replay.
    assert compare_histories(ABORTS, ["begin", "put", "end"], []) == {"same_state": True, "state_a": "idle",
                                                                      "state_b": "idle", "differences": []}
    res = compare_histories(ABORTS, ["put", "put"], ["put"], start="open")
    assert not res["same_state"] and (res["state_a"], res["state_b"]) == ("dead", "full")
    assert res["differences"][0]["then"] == ["put"]
    assert res["differences"][0]["words"] == [["begin", "put", "put", "put"], ["begin", "put", "put"]]
    with pytest.raises(ValueError, match="not in the model's alphabet"):
        compare_histories(ABORTS, ["fly"], [])
