"""The input abstraction: spelling of inputs, and how splits and merges partition an action's parameter classes."""

import random

import pytest

from otchri.core.inputs import InputAbstraction, concrete_name, unknown_inputs

DOCS = {"put": "put an item", "look": ""}
PARAMS = {"put": {"qty": ["one", "many", "zero", "negative"]}}
OK_BAD = {"ok": {"qty": ["one", "many"]}, "bad": {"qty": ["zero", "negative"]}}


def _ab(partition=None):
    return InputAbstraction(DOCS, PARAMS, partition)


def _then(ab, partition):
    """The abstraction under ``partition``; it must be valid, not silently dropped."""
    out = InputAbstraction(ab.docs, ab.params, partition)
    assert out.dropped == []
    return out


def test_abstraction_symbols_and_concrete_words():
    # Split an action into concrete classes and verify the resulting symbols, accepted spellings, and invalid groups.
    ab = InputAbstraction({"open": "open it", "take": ""}, {"open": {"code": ["right", "wrong"]}})
    assert set(ab.symbols()) == {"open", "take"}
    split = InputAbstraction(ab.docs, ab.params, ab.split("open", None))
    assert set(split.symbols()) == {"open[right]", "open[wrong]", "take"}
    assert split.abstract("open", {"code": "wrong"}) == "open[wrong]"
    assert split.parse("open(code=right)", random.Random(0)) == ("open", {"code": "right"})
    with pytest.raises(ValueError, match="no class"):
        split.parse("open(code=maybe)", random.Random(0))
    with pytest.raises(ValueError, match="must be in exactly one group"):
        ab.split("open", {"r": {"code": ["right"]}})
    with pytest.raises(ValueError, match="both"):
        ab.split("open", {"r": {"code": ["right"]}, "all": {}})


def test_spelling_errors():
    # Check the errors for unknown inputs, actions, and parameters, and for splitting a parameterless action.
    ab = _ab()
    with pytest.raises(ValueError, match="unknown input 'fly'"):
        ab.resolve("fly")
    with pytest.raises(ValueError, match="unknown action 'fly'"):
        ab.resolve("fly(qty=one)")
    with pytest.raises(ValueError, match="'size' has no class"):
        ab.resolve("put(size=one)")
    with pytest.raises(ValueError, match=r"'one~long' is a fuzzed value, not a class; query_sul\(suspected_bug="):
        ab.resolve("put(qty=one~long)")
    with pytest.raises(ValueError, match="no parameter classes to split"):
        ab.split("look", None)


def test_an_unknown_split_action_names_its_groups():
    # After `put` is split, its name is no longer an input: the message lists the groups to use instead.
    ab = _ab()
    inputs = _then(ab, ab.split("put", OK_BAD)).symbols()
    message = unknown_inputs(["put", "fly"], inputs)
    assert message.startswith("unknown inputs ['put', 'fly']; put is split into put[bad], put[ok]; the inputs are")
    assert "fly is split" not in message


def test_concrete_spelling_round_trips():
    # Format every parameter combination and resolve it back to the same action and classes.
    ab = _ab()
    assert ab.resolve("look()") == ("look", [{}])
    for combo in ab.all_combos("put"):
        assert ab.resolve(concrete_name("put", combo)) == ("put", [combo])
    assert concrete_name("look", {}) == "look"


def test_symbols_describe_the_classes_of_a_group():
    # Check that split input descriptions list exactly the parameter classes in each group.
    symbols = _then(_ab(), _ab().split("put", OK_BAD)).symbols()
    assert symbols == {"put[ok]": "put an item [qty: one, many]", "put[bad]": "put an item [qty: zero, negative]",
                       "look": ""}


def test_parse_draws_only_within_the_group():
    # Sample a named group and the bare action to verify their different sets of eligible classes.
    ab = _then(_ab(), _ab().split("put", OK_BAD))
    rng = random.Random(0)
    drawn = {ab.parse("put[bad]", rng)[1]["qty"] for _ in range(50)}
    assert drawn == {"zero", "negative"}
    # the action name stands for every class, split or not
    assert {ab.parse("put", rng)[1]["qty"] for _ in range(100)} == set(PARAMS["put"]["qty"])


def test_split_one_group_further_and_merge_part():
    # Split the bad group, merge its classes back together, then restore the coarse action.
    ab = _ab()
    ab2 = _then(ab, ab.split("put", OK_BAD))
    finer = _then(ab, ab2.split("put[bad]", None))  # only the bad group is split
    assert set(finer.symbols()) == {"put[ok]", "put[zero]", "put[negative]", "look"}
    merged = _then(ab, finer.merge(["put[zero]", "put[negative]"], "bad"))
    assert set(merged.symbols()) == {"put[ok]", "put[bad]", "look"}
    assert set(_then(ab, merged.merge(["put"])).symbols()) == {"put", "look"}


def test_splitting_a_partitioned_action_again_regroups_every_class():
    # Split the bare action again and verify that each class gets its own symbol.
    ab2 = _then(_ab(), _ab().split("put", OK_BAD))
    again = _then(ab2, ab2.split("put", None))
    assert set(again.symbols()) == {"put[one]", "put[many]", "put[zero]", "put[negative]", "look"}


def test_one_class_can_be_split_out_of_its_group():
    # Split out zero and verify that negative still belongs to the original group.
    ab2 = _then(_ab(), _ab().split("put", OK_BAD))
    out = _then(ab2, ab2.split("put(qty=zero)", None))
    assert set(out.symbols()) == {"put[ok]", "put[bad]", "put[zero]", "look"}
    assert out.abstract("put", {"qty": "zero"}) == "put[zero]"
    assert out.abstract("put", {"qty": "negative"}) == "put[bad]"


def test_part_of_a_coarse_input_cannot_be_split_alone():
    # Try splitting one concrete class before partitioning its action and check the suggested correction.
    with pytest.raises(ValueError, match="split the coarse input 'put' itself"):
        _ab().split("put(qty=zero)", None)


def test_merging_a_group_with_a_class_of_another_group():
    # Merge the good group with zero and check that negative stays in the bad group.
    ab2 = _then(_ab(), _ab().split("put", OK_BAD))
    out = _then(ab2, ab2.merge(["put[ok]", "put(qty=zero)"]))
    assert set(out.symbols()) == {"put[ok-zero]", "put[bad]", "look"}
    assert out.abstract("put", {"qty": "negative"}) == "put[bad]"


def test_merge_errors():
    # Reject merges across actions and merges that reuse the name of an existing group.
    ab2 = _then(_ab(), _ab().split("put", None))
    with pytest.raises(ValueError, match="one action at a time"):
        ab2.merge(["put[one]", "look"])
    with pytest.raises(ValueError, match="already used"):
        ab2.merge(["put[one]", "put[many]"], "zero")


def test_empty_groups_are_rejected():
    # Pass a group with no class combinations and check that the split names it in the error.
    with pytest.raises(ValueError, match="'none' of 'put' has no class combinations"):
        _ab().split("put", {"all": {}, "none": {"qty": []}})


def test_group_specs():
    # Accept explicit class combinations and reject invalid group names, parameters, values, and combinations.
    ab = _ab()
    as_list = ab.split("put", {"pos": [{"qty": "one"}, {"qty": "many"}], "rest": {"qty": ["zero", "negative"]}})
    assert set(_then(ab, as_list).symbols()) == {"put[pos]", "put[rest]", "look"}
    with pytest.raises(ValueError, match="letters, digits"):
        ab.split("put", {"no good": {}})
    with pytest.raises(ValueError, match="no parameters"):
        ab.split("put", {"all": {"size": ["one"]}})
    with pytest.raises(ValueError, match="no classes"):
        ab.split("put", {"all": {"qty": ["huge"]}})
    with pytest.raises(ValueError, match="not a combination"):
        ab.split("put", {"all": [{"qty": "huge"}]})


def test_a_partition_is_fitted_to_another_input_mapper_version():
    # Groups saved under one version fit another: classes it lacks leave their group, new classes get their own
    # group, and groups that cannot be fitted make the action coarse again.
    partition = _ab().split("put", OK_BAD)
    fewer = InputAbstraction(DOCS, {"put": {"qty": ["one", "zero"]}}, partition)
    assert sorted(fewer.symbols()) == ["look", "put[bad]", "put[ok]"] and fewer.fitted == {"put": []}
    # a stored step with a class this version lacks keeps its action as its abstract input
    assert fewer.abstract("put", {"qty": "negative"}) == "put"
    more = InputAbstraction(DOCS, {"put": {"qty": ["one", "many", "zero", "negative", "huge"]}}, partition)
    assert more.fitted == {"put": ["huge"]} and more.abstract("put", {"qty": "huge"}) == "put[huge]"
    assert more.abstract("put", {"qty": "many"}) == "put[ok]"
    clash = _ab().split("put", {"huge": {"qty": ["one", "many"]}, "bad": {"qty": ["zero", "negative"]}})
    dropped = InputAbstraction(DOCS, {"put": {"qty": ["one", "many", "zero", "negative", "huge"]}}, clash)
    assert dropped.dropped == ["put"] and "put" in dropped.symbols()


def test_a_group_listing_partial_combinations_is_explained():
    # A list of combinations that leaves out a parameter covers only that parameter's first class: the error names
    # the combinations no group has and says to give the group as an object instead.
    ab = InputAbstraction({"edit": ""}, {"edit": {"text": ["short", "empty"], "rev": ["current", "older"]}})
    groups = {"send": [{"text": "short"}], "empty": [{"text": "empty"}]}
    with pytest.raises(ValueError) as err:
        ab.split("edit", groups)
    message = str(err.value)
    assert "no group has 2 combination(s)" in message and "{'rev': 'older', 'text': 'empty'}" in message
    assert "group 'send' left out ['rev']" in message and "{'text': [...], 'rev': [...]}" in message
    assert "not among them" not in message  # nothing extra was given: no empty list


def test_a_class_in_brackets_before_a_split_names_the_concrete_spelling():
    # Before put is split, put[zero] is not an input: the error spells the concrete input with that class.
    with pytest.raises(ValueError, match=r"unknown input 'put\[zero\]'.*spell it put\(qty=zero\)"):
        _ab().resolve("put[zero]")


def test_a_value_with_a_line_break_is_refused_as_a_class():
    # The value is no declared class: the error names the parameter and its classes, not an unknown input.
    with pytest.raises(ValueError, match="'qty' has no class .*'one', 'many', 'zero', 'negative'"):
        _ab().resolve("put(qty=two\nlines)")
