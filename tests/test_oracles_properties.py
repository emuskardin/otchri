"""Scenario oracles and safety properties on the demo shop."""

import pytest
from conftest import EXPLOIT, SHOP_MAPPER, SHOP_STATES, mealy
from conftest import wait_job as _wait

from otchri.analysis import model as analysis
from otchri.analysis import properties
from otchri.learning.jobs import Jobs


def test_combined_oracle_learns_the_whole_shop(shop_job):
    # Verify scenarios select the combined oracle and a small random budget reaches the planted shop behavior.
    st = shop_job.status_dict()
    assert st["status"] == "done" and st["params"]["oracle"] == "combined"
    assert st["hypothesis_states"] == SHOP_STATES
    assert any(k.startswith("scenario") for k in st["counterexamples_by_oracle"])
    assert analysis.run(shop_job.model, EXPLOIT)["steps"][-1]["output"] == "200 confirmed"


def test_properties_find_both_bugs(shop_job):
    # Check shop safety properties and verify witnesses for both planted bugs and the expected never verdicts.
    learned = shop_job.model
    b1 = properties.check(learned, "absent_after", r"^(orders|add_item|checkout|pay|cancel|confirm) / 2",
                          trigger=r"^logout / 200", release=r"^login / 200")
    assert not b1["holds"]
    word = b1["witness"]["word"]
    assert word[:2] == ["login", "logout"] and len(word) == 3  # any authenticated action right after logout
    assert b1["witness"]["steps"][-1]["output"].startswith("20")

    b2 = properties.check(learned, "requires", r"^confirm / 200", requires=r"^pay / 200", reset=r"^checkout / 201")
    assert not b2["holds"]
    steps = b2["witness"]["steps"]
    assert len(steps) == len(EXPLOIT) and steps[-1]["output"] == "200 confirmed"
    last_checkout = max(i for i, st in enumerate(steps) if st["input"] == "checkout" and st["output"] == "201 pending")
    assert not any(st["input"] == "pay" and st["output"] == "200 paid" for st in steps[last_checkout:])

    assert properties.check(learned, "never", r"/ 500")["holds"]
    assert not properties.check(learned, "never", r"^confirm / 200")["holds"]


# a door: the key unlocks it, then it opens; lock locks it again. With a broken lock it stays unlocked.
DOOR_ROWS = [("s0", "key", "ok", "s1"), ("s0", "open", "locked", "s0"), ("s0", "lock", "ok", "s0"),
             ("s1", "key", "ok", "s1"), ("s1", "open", "opened", "s1")]
DOOR = mealy("s0", [*DOOR_ROWS, ("s1", "lock", "ok", "s0")])
BROKEN_LOCK = mealy("s0", [*DOOR_ROWS, ("s1", "lock", "ok", "s1")])


def test_property_arguments():
    # Reject missing required patterns and unsupported property kinds.
    with pytest.raises(ValueError, match="needs `requires`"):
        properties.check(DOOR, "requires", "x")
    with pytest.raises(ValueError, match="needs `trigger`"):
        properties.check(DOOR, "absent_after", "x")
    with pytest.raises(ValueError, match="kind must be"):
        properties.check(DOOR, "eventually", "x")


def test_requires_is_cleared_by_reset():
    # Compare working and broken door locks and verify the witness for opening after a reset without a new key.
    for model in (DOOR, BROKEN_LOCK):
        assert properties.check(model, "requires", r"^open / opened", requires=r"^key")["holds"]
    since_lock = {"requires": r"^key", "reset": r"^lock"}
    assert properties.check(DOOR, "requires", r"^open / opened", **since_lock)["holds"]
    res = properties.check(BROKEN_LOCK, "requires", r"^open / opened", **since_lock)
    assert not res["holds"] and res["witness"]["word"] == ["key", "lock", "open"]


def test_absent_after_is_released():
    # Check that an open violates the armed restriction until the release action clears it.
    res = properties.check(DOOR, "absent_after", r"^open / opened", trigger=r"^key", release=r"^lock")
    assert not res["holds"] and res["witness"]["word"] == ["key", "open"]
    # armed by lock, released by key: an open between them would be a violation, and there is none
    assert properties.check(DOOR, "absent_after", r"^open / opened", trigger=r"^lock", release=r"^key")["holds"]


def test_never_reports_the_shortest_witness():
    # Check that a forbidden door output has the shortest witness and that an unreachable pattern passes.
    res = properties.check(DOOR, "never", r"opened")
    assert res["witness"]["word"] == ["key", "open"]
    assert [s["state"] for s in res["witness"]["steps"]] == ["s1", "s1"]
    assert properties.check(DOOR, "never", r"/ boom")["holds"]


def test_labels_in_text():
    # Render a labeled model and verify that the label appears beside its state ID.
    assert "s1 [unlocked]" in analysis.to_text(DOOR, {"s1": "unlocked"})


def test_scenarios_needed_for_scenario_oracle(shop_project):
    # Reject scenario-only learning without scenarios and reject a scenario with an unknown input.
    shop_project.set_mapper(SHOP_MAPPER)
    with pytest.raises(ValueError, match="propose_scenarios"):
        Jobs(shop_project).start(oracle="scenarios")
    with pytest.raises(ValueError, match="unknown input .fly."):
        shop_project.add_scenarios([{"inputs": ["login", "fly"]}])


def test_scenario_oracle_reaches_deep_behavior(shop_project):
    # Learn using only the supplied scenario and verify a scenario counterexample leads to the planted behavior.
    shop_project.set_mapper(SHOP_MAPPER)
    shop_project.add_scenarios([{"inputs": EXPLOIT, "rationale": "does a payment outlive its cancelled order?"}])
    job = Jobs(shop_project).start(oracle="scenarios")
    st = _wait(job)
    assert st["status"] == "done", st
    assert analysis.run(job.model, EXPLOIT)["steps"][-1]["output"] == "200 confirmed"
    assert any(k.startswith("scenario") for k in st["counterexamples_by_oracle"])
