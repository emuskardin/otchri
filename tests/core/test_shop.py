"""M0 against the demo shop: the reference input mapper drives it, traces are stored, both planted bugs are
observable."""

import pytest

from otchri.core.project.budget import BudgetExceeded
from otchri.core.project.current import NoInputMapper
from otchri.core.project.project import Project


def _statuses(res):
    return [s["raw"]["status"] for s in res["steps"]]


def test_no_input_mapper(project):
    # Run a word on an empty project and verify that it raises NoInputMapper.
    with pytest.raises(NoInputMapper):
        project.query_sul(["login"])


def test_validate(shop_project):
    # Validate shop actions from fresh state and verify that login succeeds while checkout requires authentication.
    report = shop_project.validate_input_mapper()
    assert report["all_ok"], report
    assert report["inputs"]["login"]["raw"]["status"] == 200
    assert report["inputs"]["checkout"]["raw"]["status"] == 401  # fresh state: not signed in


def test_happy_path_and_noise(shop_project):
    # Repeat a successful checkout and verify stable response statuses alongside different raw login tokens.
    word = ["login", "add_item", "checkout", "pay", "confirm"]
    a, b = shop_project.query_sul(word), shop_project.query_sul(word)
    assert _statuses(a) == _statuses(b) == [200, 201, 201, 200, 200]
    assert a["steps"][4]["raw"]["body"]["order"]["status"] == "confirmed"
    # same abstract word, different raw responses: what the volatility detector (M2) has to see through
    assert a["steps"][0]["raw"]["body"]["token"] != b["steps"][0]["raw"]["body"]["token"]


def test_unknown_input(shop_project):
    # Submit an input absent from the shop input mapper and verify that the error names it.
    with pytest.raises(ValueError, match="unknown input .fly."):
        shop_project.query_sul(["login", "fly"])


def test_bug_b1_session_survives_logout(shop_project):
    # Check the planted shop bug where the session still authorizes a request after logout.
    res = shop_project.query_sul(["login", "logout", "orders"])
    assert _statuses(res) == [200, 200, 200]  # a correct server answers 401 to the last step


def test_bug_b2_stale_payment_flag(shop_project):
    # Check the planted shop bug where a stale payment flag allows an unpaid order to be confirmed.
    honest = shop_project.query_sul(["login", "add_item", "checkout", "confirm"])
    assert _statuses(honest)[-1] == 402
    exploit = shop_project.query_sul(["login", "add_item", "checkout", "pay", "cancel", "add_item", "checkout",
                                      "confirm"])
    assert _statuses(exploit)[-1] == 200
    assert exploit["steps"][-1]["raw"]["body"]["order"]["status"] == "confirmed"


def test_traces_persist_and_input_mapper_restarts(tmp_path, shop_url):
    # Reopen the project and verify that the saved input mapper can run again and append to the existing traces.
    from conftest import SHOP_INPUT_MAPPER

    p = Project(tmp_path / "p")
    aid = p.set_input_mapper(SHOP_INPUT_MAPPER, {"base_url": shop_url})["input_mapper_id"]
    p.query_sul(["login", "orders"])
    p.close()
    p2 = Project(tmp_path / "p")  # new server process: input mapper comes back from the snapshot
    assert p2.input_mapper_id == aid
    assert _statuses(p2.query_sul(["login"])) == [200]
    assert len(p2.store.traces(aid)) == 2
    p2.close()


def test_budget(shop_project):
    # Exhaust the query budget, verify the next query is blocked, then clear the limit and run again.
    shop_project.budget.set(max_queries=2)
    shop_project.query_sul(["login"])
    shop_project.query_sul(["login"])
    with pytest.raises(BudgetExceeded):
        shop_project.query_sul(["login"])
    assert shop_project.budget.status()["remaining"]["max_queries"] == 0
    shop_project.budget.set(max_queries=None)
    shop_project.query_sul(["login"])


def test_input_mapper_failure_is_recorded(project, shop_url, tmp_path):
    # Fail the middle action and verify the stored query keeps its successful prefix and the exact step error.
    bad = tmp_path / "bad_input_mapper.py"
    bad.write_text(
        "from otchri.input_mapper import InputMapper, action\n"
        "class A(InputMapper):\n"
        "    def reset(self):\n        pass\n"
        "    @action()\n    def ok(self):\n        return 1\n"
        "    @action()\n    def broken(self):\n        raise ValueError('nope')\n"
    )
    project.set_input_mapper(bad)
    res = project.query_sul(["ok", "broken", "ok"])
    assert res["status"] == "error"
    assert res["error"].startswith("step 1 (broken): ValueError: nope")
    assert [s["raw"] for s in res["steps"]] == [1]
    assert project.store.query(res["query_id"])["status"] == "error"
