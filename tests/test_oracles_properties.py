"""M4 (scenario oracles) and M5 (properties, labels) on the demo shop."""


import pytest
from conftest import ROOT
from conftest import wait_job as _wait

from otchri.analysis import model as analysis
from otchri.analysis import properties
from otchri.learning.jobs import Jobs

EXPLOIT = ["login", "add_item", "checkout", "pay", "cancel", "add_item", "checkout", "confirm"]




@pytest.fixture
def learned(shop_project):
    shop_project.set_mapper(ROOT / "demo" / "shop" / "mapper.py")
    job = Jobs(shop_project).start(walks_per_state=150, walk_len=20)
    assert _wait(job)["status"] == "done"
    return job.model


def test_properties_find_both_bugs(learned):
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


def test_property_arguments(learned):
    with pytest.raises(ValueError, match="needs `requires`"):
        properties.check(learned, "requires", "x")
    with pytest.raises(ValueError, match="kind must be"):
        properties.check(learned, "eventually", "x")


def test_labels_in_text(learned):
    assert "s1 [signed in]" in analysis.to_text(learned, {"s1": "signed in"})


def test_scenarios_needed_for_scenario_oracle(shop_project):
    shop_project.set_mapper(ROOT / "demo" / "shop" / "mapper.py")
    with pytest.raises(ValueError, match="propose_scenarios"):
        Jobs(shop_project).start(oracle="scenarios")
    with pytest.raises(ValueError, match="unknown input .fly."):
        shop_project.add_scenarios([{"inputs": ["login", "fly"]}])


def test_scenario_oracle_reaches_deep_behavior(shop_project):
    shop_project.set_mapper(ROOT / "demo" / "shop" / "mapper.py")
    shop_project.add_scenarios([{"inputs": EXPLOIT, "rationale": "does a payment outlive its cancelled order?"}])
    job = Jobs(shop_project).start(oracle="scenarios")
    st = _wait(job)
    assert st["status"] == "done", st
    assert analysis.run(job.model, EXPLOIT)["steps"][-1]["output"] == "200 confirmed"
    assert any(k.startswith("scenario") for k in st["counterexamples_by_oracle"])


def test_combined_oracle_with_small_random_budget(shop_project):
    shop_project.set_mapper(ROOT / "demo" / "shop" / "mapper.py")
    shop_project.add_scenarios([{"inputs": EXPLOIT, "rationale": "payment reuse"},
                                {"inputs": ["login", "logout", "orders"], "rationale": "session after logout"}])
    job = Jobs(shop_project).start(walks_per_state=5, walk_len=6)  # auto -> combined
    st = _wait(job)
    assert st["status"] == "done" and st["params"]["oracle"] == "combined"
    assert analysis.run(job.model, EXPLOIT)["steps"][-1]["output"] == "200 confirmed"
