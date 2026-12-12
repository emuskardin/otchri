"""The agent loop on the demo shop: mapper -> learn -> refinement report -> better mapper -> model -> analysis."""

import textwrap

import pytest
from conftest import EXPLOIT, SHOP_MAPPER, SHOP_SCENARIOS
from conftest import wait_job as _wait

from otchri.analysis import model as analysis
from otchri.learning.jobs import Jobs
from otchri.learning.refine import json_diff, volatility

NAIVE = textwrap.dedent("""
    import json
    def abstract(raw):
        return json.dumps(raw, sort_keys=True)   # everything, noise included
""")

WORDY = textwrap.dedent("""
    def abstract(raw):
        body = raw["body"]
        if "error" in body:
            return f"{raw['status']} {body['error']['message']}"   # message wording varies between runs
        return str(raw["status"])
""")

GOOD = SHOP_MAPPER.read_text()

FAST = {"walks_per_state": 10, "walk_len": 8}


def _mapper(tmp_path, name, source):
    path = tmp_path / f"{name}.py"
    path.write_text(source)
    return path


def test_json_diff():
    # Compare nested JSON objects and verify that only changed or added paths are reported.
    a = {"status": 200, "body": {"id": "x1", "items": [1, 2], "same": True}}
    b = {"status": 200, "body": {"id": "x2", "items": [1, 3], "extra": 1, "same": True}}
    assert {d["path"] for d in json_diff(a, b)} == {"body.id", "body.items[1]", "body.extra"}


def test_volatility_finds_noise(shop_project):
    # Repeat the same shop actions and verify that changing metadata is flagged while the cart count stays stable.
    report = volatility(shop_project, ["login", "add_item"], repeats=3)
    login, add = (s["volatile"] for s in report["steps"])
    assert {"body.token", "body.request_id", "body.server_time"} <= set(login)
    assert "body.cart.count" not in add  # deterministic, not volatile


def test_mapper_reabstracts_stored_traces(shop_project, tmp_path):
    # Remap the same two traces and verify that filtering volatile fields removes conflicts without replaying them.
    shop_project.run_word(["login", "add_item", "checkout"])
    shop_project.run_word(["login", "add_item", "checkout"])
    naive = shop_project.set_mapper(_mapper(tmp_path, "naive", NAIVE))
    assert naive["traces"] == 2 and naive["distinct_outputs"] == 6  # every response unique
    assert naive["conflicts"] == 1  # two identical runs disagree at their first step
    good = shop_project.set_mapper(_mapper(tmp_path, "good", GOOD))
    assert good["distinct_outputs"] == 3 and good["conflicts"] == 0
    kinds = [e["kind"] for e in shop_project.store.events()]
    assert kinds.count("mapper") == 2 and "adapter" in kinds


def test_bad_mapper_reports_error(shop_project, tmp_path):
    # Install a mapper that reads a missing field and check that re-abstraction reports the KeyError.
    shop_project.run_word(["login"])
    res = shop_project.set_mapper(_mapper(tmp_path, "bad", "def abstract(raw):\n    return raw['nope']\n"))
    assert "KeyError" in res["error"]


def test_refinement_loop(shop_project, tmp_path):
    # Refine two noisy mappers, then verify the final model reuses traces, exposes both demo bugs, and is logged.
    jobs = Jobs(shop_project)

    shop_project.set_mapper(_mapper(tmp_path, "naive", NAIVE))
    st = _wait(jobs.start(max_outputs=25, **FAST))
    assert st["status"] == "needs_refinement"
    rep = st["refinement_report"]
    # noise in the symbols shows up as a conflict (a shared prefix re-observed) or as output variety; both
    # reports must point at the noisy fields
    assert rep["kind"] in ("conflict", "output_variety")
    diffs = rep["raw_diff"] if rep["kind"] == "conflict" else [d for ex in rep["examples"] for d in ex["raw_diff"]]
    assert {d["path"] for d in diffs} & {"body.request_id", "body.server_time", "body.token"}

    shop_project.set_mapper(_mapper(tmp_path, "wordy", WORDY))
    st = _wait(jobs.start(**FAST))
    assert st["status"] == "needs_refinement"
    rep = st["refinement_report"]
    assert rep["kind"] == "conflict"
    assert any(d["path"] == "body.error.message" for d in rep["raw_diff"])

    shop_project.set_mapper(_mapper(tmp_path, "good", GOOD))
    shop_project.add_scenarios(SHOP_SCENARIOS)  # the deep bug is found from the scenarios, not by a huge budget
    job = jobs.start(**FAST)
    st = _wait(job)
    assert st["status"] == "done", st
    assert st["reused_from_store"] > 0  # earlier traces answered queries without touching the system
    model = job.model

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
    shop_project.set_mapper(_mapper(tmp_path, "good", GOOD))
    st = _wait(Jobs(shop_project).start(max_states=3))
    assert st["status"] == "needs_refinement"
    assert st["refinement_report"]["kind"] == "state_budget"
    assert st["refinement_report"]["cause"] == "budget"  # the shop just has more states; nothing repeats


def test_one_job_at_a_time_and_stop(shop_project, tmp_path):
    # Start a long job, reject a concurrent job, and verify that cancellation ends the first job.
    shop_project.set_mapper(_mapper(tmp_path, "good", GOOD))
    jobs = Jobs(shop_project)
    job = jobs.start(walks_per_state=500, walk_len=20)
    with pytest.raises(ValueError, match="is running"):
        jobs.start()
    job.stop_event.set()
    assert _wait(job)["status"] == "stopped"
