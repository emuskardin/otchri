"""The agent loop on the demo shop: output mapper -> learn -> refinement report -> better output mapper -> model ->
analysis."""


import textwrap

import pytest
from conftest import EXPLOIT, SHOP_OUTPUT_MAPPER, SHOP_SCENARIOS
from conftest import wait_experiment as _wait

from otchri.analysis import model as analysis
from otchri.learning.experiments.registry import ExperimentRegistry

NAIVE = textwrap.dedent("""
    import json
    def abstract(raw):
        return json.dumps(raw, sort_keys=True)   # everything, noise included
""")


WORDY = textwrap.dedent("""
    def abstract(raw):
        body = raw["body"]
        if "error" in body:
            return f"{raw['status']} {body['error']['message']}"   # message wording varies between queries
        return str(raw["status"])
""")


GOOD = SHOP_OUTPUT_MAPPER.read_text()


FAST = {"walks_per_state": 10, "walk_len": 8}


def _output_mapper(tmp_path, name, source):
    path = tmp_path / f"{name}.py"
    path.write_text(source)
    return path


def test_output_mapper_reabstracts_stored_traces(shop_project, tmp_path):
    # Remap the same two traces and verify that filtering volatile fields removes conflicts without replaying them.
    shop_project.query_sul(["login", "add_item", "checkout"])
    shop_project.query_sul(["login", "add_item", "checkout"])
    naive = shop_project.set_output_mapper(_output_mapper(tmp_path, "naive", NAIVE))
    assert naive["traces"] == 2 and naive["distinct_outputs"] == 6  # every response unique
    assert naive["conflicts"] == 1  # two identical queries disagree at their first step
    stopped = _wait(ExperimentRegistry(shop_project).start(**FAST))  # learning stops on them before its first query
    assert "1 conflict(s)" in stopped["refinement_report"]["before_first_query"]
    good = shop_project.set_output_mapper(_output_mapper(tmp_path, "good", GOOD))
    assert good["distinct_outputs"] == 3 and good["conflicts"] == 0
    kinds = [e["kind"] for e in shop_project.store.events()]
    assert kinds.count("output_mapper") == 2 and "input_mapper" in kinds


def test_bad_output_mapper_reports_error(shop_project, tmp_path):
    # Install an output mapper that reads a missing field and check that re-abstraction reports the KeyError.
    shop_project.query_sul(["login"])
    res = shop_project.set_output_mapper(
        _output_mapper(tmp_path, "bad", "def abstract(raw):\n    return raw['nope']\n")
    )
    assert "KeyError" in res["error"]


def test_refinement_loop(shop_project, tmp_path):
    # Refine two noisy output mappers, then verify the final model reuses traces, exposes both demo bugs, and is logged.
    experiments = ExperimentRegistry(shop_project)

    shop_project.set_output_mapper(_output_mapper(tmp_path, "naive", NAIVE))
    st = _wait(experiments.start(max_outputs=25, **FAST))
    assert st["status"] == "needs_refinement"
    rep = st["refinement_report"]
    # noise in the symbols shows up as a conflict (a shared prefix re-observed) or as output variety; both
    # reports must point at the noisy fields
    assert rep["kind"] in ("conflict", "output_variety")
    diffs = rep["raw_diff"] if rep["kind"] == "conflict" else [d for ex in rep["examples"] for d in ex["raw_diff"]]
    assert {d["path"] for d in diffs} & {"body.request_id", "body.server_time", "body.token"}

    shop_project.set_output_mapper(_output_mapper(tmp_path, "wordy", WORDY))
    st = _wait(experiments.start(**FAST))
    assert st["status"] == "needs_refinement"
    rep = st["refinement_report"]
    assert rep["kind"] == "conflict"
    assert any(d["path"] == "body.error.message" for d in rep["raw_diff"])

    shop_project.set_output_mapper(_output_mapper(tmp_path, "good", GOOD))
    shop_project.add_scenarios(SHOP_SCENARIOS)  # the deep bug is found from the scenarios, not by a huge budget
    experiment = experiments.start(**FAST)
    st = _wait(experiment)
    assert st["status"] == "done", st
    assert st["reused_from_store"] > 0  # earlier traces answered queries without touching the system
    model = experiment.model

    # B1 in the model: after logout the old token still lists orders
    assert analysis.run(model, ["login", "logout", "orders"])["steps"][-1]["output"] == "200 orders"
    # B2 in the model: an order confirmed without paying for it
    assert analysis.run(model, EXPLOIT)["steps"][-1]["output"] == "200 confirmed"
    honest = analysis.shortest_path(model, "200 confirmed")
    assert honest["word"] == ["login", "add_item", "checkout", "pay", "confirm"]
    assert "reached by" in analysis.to_text(model) and "digraph" in analysis.to_dot(model)

    kinds = [e["data"]["type"] for e in shop_project.store.events() if e["kind"] == "learning"]
    assert kinds.count("refinement") == 2 and kinds[-1] == "final" and "hypothesis" in kinds


def test_state_budget(shop_project, tmp_path):
    # Learn the shop with a small state cap and verify that the report attributes the stop to the budget.
    shop_project.set_output_mapper(_output_mapper(tmp_path, "good", GOOD))
    # seed 2: with some seeds the stop comes so early that 3 of 13 real outputs were seen once, and the leak rule
    # calls that outputs_too_fine (see Open bugs in AGENTS.md)
    st = _wait(ExperimentRegistry(shop_project).start(max_states=3, seed=2))
    assert st["status"] == "needs_refinement"
    assert st["refinement_report"]["kind"] == "state_budget"
    assert st["refinement_report"]["cause"] == "budget"  # the shop just has more states; nothing repeats


def test_one_experiment_at_a_time_and_stop(shop_project, tmp_path):
    # Start a long experiment, reject a concurrent experiment, and verify that cancellation ends the first experiment.
    shop_project.set_output_mapper(_output_mapper(tmp_path, "good", GOOD))
    experiments = ExperimentRegistry(shop_project)
    experiment = experiments.start(walks_per_state=500, walk_len=20)
    with pytest.raises(ValueError, match="is running"):
        experiments.start()
    experiment.stop_event.set()
    assert _wait(experiment)["status"] == "stopped"
