"""Safety properties on models: arguments, every violation, and the shop's two bugs."""


import pytest
from conftest import EXPLOIT, mealy

from otchri.analysis import model as analysis
from otchri.analysis import properties

# a door: the key unlocks it, then it opens; lock locks it again. With a broken lock it stays unlocked.
DOOR_ROWS = [("s0", "key", "ok", "s1"), ("s0", "open", "locked", "s0"), ("s0", "lock", "ok", "s0"),
             ("s1", "key", "ok", "s1"), ("s1", "open", "opened", "s1")]


DOOR = mealy("s0", [*DOOR_ROWS, ("s1", "lock", "ok", "s0")])


BROKEN_LOCK = mealy("s0", [*DOOR_ROWS, ("s1", "lock", "ok", "s1")])


def test_properties_find_both_bugs(shop_experiment):
    # Check shop safety properties and verify a violation for both planted bugs and the expected never verdicts.
    learned = shop_experiment.model
    b1 = properties.check(learned, "absent_after", r"^(orders|add_item|checkout|pay|cancel|confirm) / 2",
                          trigger=r"^logout / 200", release=r"^login / 200")
    assert not b1["holds"]
    first = b1["violations"][0]
    assert first["word"][:2] == ["login", "logout"] and len(first["word"]) == 3  # any action right after logout
    assert first["outputs"][-1].startswith("20")

    b2 = properties.check(learned, "requires", r"^confirm / 200", requires=r"^pay / 200", reset=r"^checkout / 201")
    assert not b2["holds"]
    steps = list(zip(b2["violations"][0]["word"], b2["violations"][0]["outputs"], strict=True))
    assert len(steps) == len(EXPLOIT) and steps[-1] == ("confirm", "200 confirmed")
    last_checkout = max(i for i, step in enumerate(steps) if step == ("checkout", "201 pending"))
    assert ("pay", "200 paid") not in steps[last_checkout:]

    assert properties.check(learned, "never", r"/ 500")["holds"]
    assert not properties.check(learned, "never", r"^confirm / 200")["holds"]


def test_property_arguments():
    # Reject missing required patterns and unsupported property kinds.
    with pytest.raises(ValueError, match="needs `requires`"):
        properties.check(DOOR, "requires", "x")
    with pytest.raises(ValueError, match="needs `trigger`"):
        properties.check(DOOR, "absent_after", "x")
    with pytest.raises(ValueError, match="kind must be"):
        properties.check(DOOR, "eventually", "x")


def test_requires_is_cleared_by_reset():
    # Compare working and broken door locks and verify the word for opening after a reset without a new key.
    for model in (DOOR, BROKEN_LOCK):
        assert properties.check(model, "requires", r"^open / opened", requires=r"^key")["holds"]
    since_lock = {"requires": r"^key", "reset": r"^lock"}
    assert properties.check(DOOR, "requires", r"^open / opened", **since_lock)["holds"]
    res = properties.check(BROKEN_LOCK, "requires", r"^open / opened", **since_lock)
    assert not res["holds"] and [violation["word"] for violation in res["violations"]] == [["key", "lock", "open"]]


def test_absent_after_is_released():
    # Check that an open violates the armed restriction until the release action clears it.
    res = properties.check(DOOR, "absent_after", r"^open / opened", trigger=r"^key", release=r"^lock")
    assert not res["holds"] and [violation["word"] for violation in res["violations"]] == [["key", "open"]]
    # armed by lock, released by key: an open between them would be a violation, and there is none
    assert properties.check(DOOR, "absent_after", r"^open / opened", trigger=r"^lock", release=r"^key")["holds"]
    # the monitor doubles some states; the count is of model states
    res = properties.check(DOOR, "absent_after", r"^open / opened", trigger=r"^lock", release=r"^key")
    assert res["checked_states"] == len(DOOR["states"])


def test_every_violation_is_listed():
    # Forbid every ok: it breaks in each state and with each input that gives it, also after another violation, with a
    # shortest word for each. An output that no state gives breaks nothing.
    res = properties.check(DOOR, "never", r"/ ok$")
    assert res["violations"] == [{"word": ["key"], "outputs": ["ok"]}, {"word": ["lock"], "outputs": ["ok"]},
                                 {"word": ["key", "key"], "outputs": ["ok", "ok"]},
                                 {"word": ["key", "lock"], "outputs": ["ok", "ok"]}]
    assert properties.check(DOOR, "never", r"/ boom")["holds"]
    # a pattern whose input part names no input of the model can never fire: it holds without testing anything
    renamed = properties.check(DOOR, "never", r"^unlock / opened")
    assert renamed["holds"] and renamed["vacuous"] and renamed["unmatched_inputs"] == {"target": "^unlock"}
    assert "vacuous" not in properties.check(DOOR, "never", r"^open / boom")


def test_a_split_input_without_escaped_brackets_gets_its_spelling():
    # Brackets in a pattern are a character set: 'key[old]' never matches the input key[old], with or without the
    # ' / ' separator. The note gives the escaped spelling; a real character set (an output part) is left alone.
    door = mealy("s0", [("s0", "key[old]", "ok", "s1"), ("s0", "open", "locked", "s0"),
                        ("s1", "key[old]", "ok", "s1"), ("s1", "open", "opened", "s1")])
    for target in ("key[old] / ok", "^key[old]"):
        res = properties.check(door, "never", target)
        assert res["holds"] and res["vacuous"], res
        assert res["escaped"] == {"target": target.partition(" / ")[0].replace("[old]", r"\[old\]")}
        assert f"escape them: write '{res['escaped']['target']}'" in res["note"]
    assert not properties.check(door, "never", r"key\[old\] / ok")["holds"]
    assert "escaped" not in properties.check(door, "never", "/ opene[d]")


def test_labels_in_text():
    # Render a labeled model and verify that the label appears beside its state ID.
    assert "s1 [unlocked]" in analysis.to_text(DOOR, {"s1": "unlocked"})
