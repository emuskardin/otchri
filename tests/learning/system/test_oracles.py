"""Equivalence oracles on the demo shop: combined, and scenarios only."""

import pytest
from conftest import EXPLOIT, SHOP_MAPPER, SHOP_STATES
from conftest import wait_job as _wait

from otchri.analysis import model as analysis
from otchri.learning.jobs.registry import JobRegistry


def test_combined_oracle_learns_the_whole_shop(shop_job):
    # Verify scenarios select the combined oracle and a small random budget reaches the planted shop behavior.
    st = shop_job.status_dict()
    assert st["status"] == "done" and st["params"]["oracle"] == "combined"
    assert st["hypothesis_states"] == SHOP_STATES
    assert any(k.startswith("scenario") for k in st["counterexamples_by_oracle"])
    assert analysis.run(shop_job.model, EXPLOIT)["steps"][-1]["output"] == "200 confirmed"


def test_scenarios_needed_for_scenario_oracle(shop_project):
    # Reject scenario-only learning without scenarios and reject a scenario with an unknown input.
    shop_project.set_output_mapper(SHOP_MAPPER)
    with pytest.raises(ValueError, match="propose_scenarios"):
        JobRegistry(shop_project).start(oracle="scenarios")
    with pytest.raises(ValueError, match="unknown input .fly."):
        shop_project.add_scenarios([{"inputs": ["login", "fly"]}])


def test_scenario_oracle_reaches_deep_behavior(shop_project):
    # Learn using only the supplied scenario and verify a scenario counterexample leads to the planted behavior.
    shop_project.set_output_mapper(SHOP_MAPPER)
    shop_project.add_scenarios([{"inputs": EXPLOIT, "rationale": "does a payment outlive its cancelled order?"}])
    job = JobRegistry(shop_project).start(oracle="scenarios")
    st = _wait(job)
    assert st["status"] == "done", st
    assert analysis.run(job.model, EXPLOIT)["steps"][-1]["output"] == "200 confirmed"
    assert any(k.startswith("scenario") for k in st["counterexamples_by_oracle"])
