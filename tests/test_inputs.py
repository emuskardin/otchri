"""The input abstraction: spelling of inputs, and how splits and merges partition an action's parameter classes."""

import random

import pytest

from otchri.core.inputs import InputAbstraction, concrete_name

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
    ab = InputAbstraction({"open": "open it", "take": ""}, {"open": {"code": ["right", "wrong"]}})
    assert set(ab.symbols()) == {"open", "take"}
    split = InputAbstraction(ab.docs, ab.params, ab.split("open", None))
    assert set(split.symbols()) == {"open[right]", "open[wrong]", "take"}
    assert split.abstract("open", {"code": "wrong"}) == "open[wrong]"
    assert split.parse("open(code=right)", random.Random(0)) == ("open", {"code": "right"})
    with pytest.raises(ValueError, match="no class"):
        split.parse("open(code=maybe)", random.Random(0))
    with pytest.raises(ValueError, match="cover exactly"):
        ab.split("open", {"r": {"code": ["right"]}})
    with pytest.raises(ValueError, match="both"):
        ab.split("open", {"r": {"code": ["right"]}, "all": {}})


def test_spelling_errors():
    ab = _ab()
    with pytest.raises(ValueError, match="unknown input 'fly'"):
        ab.resolve("fly")
    with pytest.raises(ValueError, match="unknown action 'fly'"):
        ab.resolve("fly(qty=one)")
    with pytest.raises(ValueError, match="'size' has no class"):
        ab.resolve("put(size=one)")
    with pytest.raises(ValueError, match="no parameter classes to split"):
        ab.split("look", None)


def test_concrete_spelling_round_trips():
    ab = _ab()
    assert ab.resolve("look()") == ("look", [{}])
    for combo in ab.all_combos("put"):
        assert ab.resolve(concrete_name("put", combo)) == ("put", [combo])
    assert concrete_name("look", {}) == "look"


def test_symbols_describe_the_classes_of_a_group():
    symbols = _then(_ab(), _ab().split("put", OK_BAD)).symbols()
    assert symbols == {"put[ok]": "put an item [qty: one, many]", "put[bad]": "put an item [qty: zero, negative]",
                       "look": ""}


def test_parse_draws_only_within_the_group():
    ab = _then(_ab(), _ab().split("put", OK_BAD))
    rng = random.Random(0)
    drawn = {ab.parse("put[bad]", rng)[1]["qty"] for _ in range(50)}
    assert drawn == {"zero", "negative"}
    # the action name stands for every class, split or not
    assert {ab.parse("put", rng)[1]["qty"] for _ in range(100)} == set(PARAMS["put"]["qty"])


def test_split_one_group_further_and_merge_part():
    ab = _ab()
    ab2 = _then(ab, ab.split("put", OK_BAD))
    finer = _then(ab, ab2.split("put[bad]", None))  # only the bad group is split
    assert set(finer.symbols()) == {"put[ok]", "put[zero]", "put[negative]", "look"}
    merged = _then(ab, finer.merge(["put[zero]", "put[negative]"], "bad"))
    assert set(merged.symbols()) == {"put[ok]", "put[bad]", "look"}
    assert set(_then(ab, merged.merge(["put"])).symbols()) == {"put", "look"}


def test_splitting_a_partitioned_action_again_regroups_every_class():
    ab2 = _then(_ab(), _ab().split("put", OK_BAD))
    again = _then(ab2, ab2.split("put", None))
    assert set(again.symbols()) == {"put[one]", "put[many]", "put[zero]", "put[negative]", "look"}


def test_one_class_can_be_split_out_of_its_group():
    ab2 = _then(_ab(), _ab().split("put", OK_BAD))
    out = _then(ab2, ab2.split("put(qty=zero)", None))
    assert set(out.symbols()) == {"put[ok]", "put[bad]", "put[zero]", "look"}
    assert out.abstract("put", {"qty": "zero"}) == "put[zero]"
    assert out.abstract("put", {"qty": "negative"}) == "put[bad]"


def test_part_of_a_coarse_input_cannot_be_split_alone():
    with pytest.raises(ValueError, match="split the coarse input 'put' itself"):
        _ab().split("put(qty=zero)", None)


def test_merging_a_group_with_a_class_of_another_group():
    ab2 = _then(_ab(), _ab().split("put", OK_BAD))
    out = _then(ab2, ab2.merge(["put[ok]", "put(qty=zero)"]))
    assert set(out.symbols()) == {"put[ok-zero]", "put[bad]", "look"}
    assert out.abstract("put", {"qty": "negative"}) == "put[bad]"


def test_merge_errors():
    ab2 = _then(_ab(), _ab().split("put", None))
    with pytest.raises(ValueError, match="one action at a time"):
        ab2.merge(["put[one]", "look"])
    with pytest.raises(ValueError, match="already used"):
        ab2.merge(["put[one]", "put[many]"], "zero")


def test_empty_groups_are_rejected():
    with pytest.raises(ValueError, match="'none' of 'put' has no class combinations"):
        _ab().split("put", {"all": {}, "none": {"qty": []}})


def test_group_specs():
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


def test_a_partition_this_adapter_cannot_use_is_dropped():
    """A partition carries over to a new adapter version by action name; if the classes changed, it is dropped."""
    partition = _ab().split("put", OK_BAD)
    fewer = InputAbstraction(DOCS, {"put": {"qty": ["one", "zero"]}}, partition)
    assert fewer.dropped == ["put"] and "put" in fewer.symbols()
    # a stored step with a class this version lacks keeps its action as its abstract input
    assert fewer.abstract("put", {"qty": "negative"}) == "put"
