"""Judging suspected bugs over the MCP tools: categories, one bug found twice, and bugs found by hand."""

import textwrap

import pytest
from conftest import call_tools, wait_experiment

from otchri.learning.experiments.registry import ExperimentRegistry

# a lamp that lights up when it is switched on, and whose input mapper fails when it is smashed
LAMP = textwrap.dedent("""
    from otchri.input_mapper import InputMapper, action

    class Lamp(InputMapper):
        def reset(self):
            self.lit = False

        @action
        def on(self):
            self.lit = True
            return "ok"

        @action
        def peek(self):
            return "lit" if self.lit else "dark"

        @action(params={"tool": {"hammer": "hammer", "feather": "feather"}})
        def smash(self, tool):
            if tool == "hammer":
                raise ConnectionError("the lamp is gone")
            return "ok"
""")
LIT = ("check_model", {"kind": "never", "target": "^peek / lit$"})
ON_TWICE = ("check_model", {"kind": "absent_after", "trigger": "^on / ", "target": "^on / ok$"})


def judge(**arguments):
    """:return: A call of the tool, with a reason unless one is given."""
    return "judge_suspected_bug", {"reason": "section 1"} | arguments


@pytest.fixture
def lamp(project, tmp_path):
    """A learned lamp with the suspected bugs b1 (peek shows that it is lit) and b2 (on answers ok when it is lit)."""
    (tmp_path / "lamp.py").write_text(LAMP)
    (tmp_path / "output_mapper.py").write_text("def abstract(raw): return raw\n")
    project.set_input_mapper(tmp_path / "lamp.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    experiment = ExperimentRegistry(project).start(alphabet=["on", "peek"], walks_per_state=5)
    assert wait_experiment(experiment)["status"] == "done"
    call_tools(project, [LIT, ON_TWICE])
    assert [bug["queries"][0]["word"] for bug in project.suspected_bugs.all()] == [["on", "peek"], ["on", "on"]]
    return project


def test_a_category_shows_wherever_the_suspected_bug_does(lamp):
    # Judge one of two suspected bugs: the check, the status and the summary show its category, and what is left.
    judged, checked, status, summary, listed = call_tools(lamp, [
        judge(suspected_bug="b1", category="bug", title="a lamp must stay dark"), LIT, ("experiment_status", {}),
        ("project_summary", {}), ("project_summary", {"section": "suspected_bugs"})])
    assert judged.structured_content == {"judged": ["b1"], "category": "bug", "to_judge": 1}
    assert checked.structured_content["judged"] == {"bug": 1} and "next" not in checked.structured_content
    assert status.structured_content["suspected_bugs"] == {"bug": 1, "to_judge": 1}
    assert any("judge_suspected_bug(" in tool for tool in status.structured_content["next_tools"])
    assert summary.structured_content["suspected_bugs"] == {"bug": 1, "to_judge": 1}
    assert summary.structured_content["bugs"] == ["b1: a lamp must stay dark"]
    (bug, _) = listed.structured_content["suspected_bugs"]
    assert bug["reason"] == "section 1" and bug["seen"] == "1 of 1 times"
    assert bug["queries"][0]["word"] == ["on", "peek"] and bug["queries"][0]["outputs"] == ["ok", "lit"]


def test_the_list_can_be_cut_and_filtered(lamp):
    # Judge one of two: the list gives those without a category, those with one, and says how many a limit leaves out.
    _, open_ones, bugs, cut = call_tools(lamp, [
        judge(suspected_bug="b1", category="bug"),
        *[("project_summary", {"section": "suspected_bugs"} | more)
          for more in ({"category": "to_judge"}, {"category": "bug"}, {"limit": 1})]])
    assert [[bug["id"] for bug in reply.structured_content["suspected_bugs"]] for reply in (open_ones, bugs, cut)] == [
        ["b2"], ["b1"], ["b1"]]
    assert cut.structured_content["more"] == 1 and "more" not in bugs.structured_content


def test_words_of_one_bug_share_a_line_in_the_summary(lamp):
    # Judge both words at once with one title: the summary names the bug once, with both IDs.
    _, summary = call_tools(lamp, [judge(suspected_bug=["b1", "b2"], category="bug", title="does not stay dark"),
                                   ("project_summary", {})])
    assert summary.structured_content["bugs"] == ["b1, b2: does not stay dark"]


def test_judging_again_replaces_the_category_and_the_reason(lamp):
    # Judge both as unclear, then one of them as intended.
    call_tools(lamp, [judge(suspected_bug=["b1", "b2"], category="unclear", reason="no document"),
                      judge(suspected_bug="b2", category="intended")])
    assert [(bug["category"], bug["reason"]) for bug in lamp.suspected_bugs.all()] == [
        ("unclear", "no document"), ("intended", "section 1")]


def test_the_same_bug_found_again_follows_the_first_one(lamp):
    # Mark b2 as the same bug as b1: it has the category of b1, also after b1 is judged again, until b2 is judged on
    # its own. The summary names the bug once.
    _, marked, summary = call_tools(lamp, [judge(suspected_bug="b1", category="bug"),
                                           judge(suspected_bug="b2", same_as="b1"), ("project_summary", {})])
    assert marked.structured_content["to_judge"] == 0 and len(summary.structured_content["bugs"]) == 1
    call_tools(lamp, [judge(suspected_bug="b1", category="intended", reason="section 9")])
    assert [(bug["category"], bug["reason"]) for bug in lamp.suspected_bugs.all()] == [("intended", "section 9")] * 2
    call_tools(lamp, [judge(suspected_bug="b2", category="bug")])
    assert [bug["category"] for bug in lamp.suspected_bugs.all()] == ["intended", "bug"]
    assert "same_as" not in lamp.suspected_bugs.get("b2")


@pytest.mark.parametrize(("arguments", "message"), [
    ({"suspected_bug": "b1", "category": "rumour"}, "category must be one of bug, underspecification, intended"),
    ({"suspected_bug": "b1"}, "category must be one of"),
    ({"suspected_bug": "b1", "category": "bug", "reason": " "}, "reason is empty"),
    ({"suspected_bug": ["b1", "b9"], "category": "bug"}, "no suspected bug b9"),
    ({"suspected_bug": "b1", "same_as": "b2"}, "b2 has no category yet"),
    ({"suspected_bug": "b1", "same_as": "b2", "category": "bug"}, "give category or same_as"),
    ({"category": "bug"}, "exactly one of suspected_bug or query_id"),
    ({"suspected_bug": [], "category": "bug"}, "exactly one of suspected_bug or query_id"),
    ({"query_id": 10**6, "category": "bug"}, "no query 1000000"),
    ({"query_id": 1, "category": "rumour"}, "category must be one of"),
])
def test_a_judgment_that_makes_no_sense_changes_nothing(lamp, arguments, message):
    # Each call is refused with the reason, and the list stays as it was.
    before = lamp.suspected_bugs.all()
    (refused,) = call_tools(lamp, [judge(**arguments)])
    assert refused.is_error and message in refused.content[0].text
    assert lamp.suspected_bugs.all() == before


def test_a_bug_cannot_be_the_same_as_itself(lamp):
    # b2 is the same as b1, so b1 cannot be the same as b2.
    *_, refused = call_tools(lamp, [judge(suspected_bug="b1", category="bug"), judge(suspected_bug="b2", same_as="b1"),
                                    judge(suspected_bug="b1", same_as="b2")])
    assert refused.is_error and "cannot be the same as itself" in refused.content[0].text


def test_a_bug_cannot_follow_one_that_follows_it(lamp):
    # b3 is the same as b2, and b2 the same as b1: b2 cannot be the same as b3, neither alone nor together with b3.
    # Both are refused, and every suspected bug keeps the judgment of b1.
    (sent,) = call_tools(lamp, [("query_sul", {"inputs": ["on", "smash(tool=feather)"]})])
    *_, alone, together = call_tools(lamp, [
        judge(suspected_bug="b1", category="bug"), judge(suspected_bug="b2", same_as="b1"),
        judge(query_id=sent.structured_content["query_id"], same_as="b2"),
        judge(suspected_bug="b2", same_as="b3"), judge(suspected_bug=["b2", "b3"], same_as="b3")])
    for refused in (alone, together):
        assert refused.is_error and "cannot be the same as itself" in refused.content[0].text
    assert [(bug["id"], bug.get("same_as"), bug["category"]) for bug in lamp.suspected_bugs.all()] == [
        ("b1", None, "bug"), ("b2", "b1", "bug"), ("b3", "b2", "bug")]


def test_a_refused_judgment_does_not_add_its_query(lamp):
    # Pass a query that shows b1 again and call it the same as b1: refused, and b1 has no new evidence.
    (sent,) = call_tools(lamp, [("query_sul", {"inputs": ["on", "peek"]})])
    call_tools(lamp, [judge(suspected_bug="b1", category="bug")])
    before = lamp.suspected_bugs.all()
    (refused,) = call_tools(lamp, [judge(query_id=sent.structured_content["query_id"], same_as="b1")])
    assert refused.is_error and lamp.suspected_bugs.all() == before


def test_a_bug_found_by_hand_joins_the_list_with_its_query(lamp):
    # Send a word, add its query as a bug, and send it again like any other suspected bug.
    (sent,) = call_tools(lamp, [("query_sul", {"inputs": ["on", "smash(tool=feather)"]})])
    added, again = call_tools(lamp, [
        judge(query_id=sent.structured_content["query_id"], category="bug", title="survives a feather"),
        ("query_sul", {"suspected_bug": "b3"})])
    assert added.structured_content == {"judged": ["b3"], "category": "bug", "to_judge": 2}
    bug = lamp.suspected_bugs.get("b3")
    assert (bug["source"], bug["title"]) == ("by hand", "survives a feather")
    assert bug["queries"][0]["word"] == ["on", "smash"] and bug["queries"][0]["outputs"] == ["ok", "ok"]
    assert again.structured_content["matches"] and again.structured_content["seen"] == "2 of 2 times"
    assert lamp.suspected_bugs.get("b3")["queries"][0]["steps"] == [["on", {}], ["smash", {"tool": "feather"}]]


def test_a_crash_found_by_hand_is_sent_again_up_to_the_input_that_crashed(lamp):
    # The last input of the query fails: the suspected bug includes it, and sending it again has to fail again.
    (sent,) = call_tools(lamp, [("query_sul", {"inputs": ["on", "smash(tool=hammer)"]})])
    assert sent.structured_content["status"] == "error"
    added, again = call_tools(lamp, [judge(query_id=sent.structured_content["query_id"], category="bug"),
                                     ("query_sul", {"suspected_bug": "b3"})])
    assert added.structured_content["judged"] == ["b3"]
    bug = lamp.suspected_bugs.get("b3")
    assert bug["title"] == "on smash(tool=hammer)" and bug["queries"][0]["error"] is True
    assert again.structured_content["matches"], again.structured_content
    assert "the lamp is gone" in again.structured_content["queries"][0]["error"]
