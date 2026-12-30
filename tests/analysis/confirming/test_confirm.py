"""What a check finds on a model is sent to the system, with the abstraction the model was learned with."""

import textwrap
from unittest.mock import Mock

import pytest
from conftest import load_conn, wait_experiment

from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.server.context import Tools
from otchri.server.tools import evidence, model

# Paints in the chosen colour. The file `finish` adds to every answer, and the file `odd` holds the numbers of the
# next queries that answer something else. With `down` in the file `finish`, every query fails.
PAINT = textwrap.dedent("""
    from pathlib import Path
    from otchri.input_mapper import InputMapper, action

    class Paint(InputMapper):
        def reset(self):
            odd = Path(self.config["odd"])
            turns = odd.read_text().split() if odd.exists() else []
            self.odd = "0" in turns
            odd.write_text(" ".join(str(int(turn) - 1) for turn in turns if turn != "0"))

        @action(params={"color": {"red": "red", "blue": "blue"}})
        def paint(self, color):
            finish = Path(self.config["finish"]).read_text()
            if finish == "down":
                raise ConnectionError("the target is down")
            return {"color": "odd" if self.odd else color + finish}
""")
WORD = ["paint[selected]"]
TARGET = r"^paint\[selected\] / "
RED = {"paint": {"selected": [{"color": "red"}], "other": [{"color": "blue"}]}}
BLUE = {"paint": {"selected": [{"color": "blue"}], "other": [{"color": "red"}]}}


class Paint:
    """A project with the paint input mapper, whose target a test can change."""

    def __init__(self, project, folder):
        self.project, self.folder = project, folder
        self.finish, self.odd = folder / "finish", folder / "odd"

    def implementation(self, name, finish=""):
        """Load a version of the input mapper whose answers end with `finish`, with red selected and its own output
        mapper."""
        (self.folder / f"{name}.py").write_text(PAINT)
        self.finish = self.folder / f"{name}-finish"
        self.finish.write_text(finish)
        self.project.set_input_mapper(self.folder / f"{name}.py", {"finish": str(self.finish), "odd": str(self.odd)})
        self.project.set_partition(RED, reason="select red")
        self.output_mapper(name)

    def output_mapper(self, prefix):
        """Install an output mapper that puts a prefix in front of the colour."""
        path = self.folder / f"{prefix}-output_mapper.py"
        path.write_text(f"def abstract(raw): return {prefix + ':'!r} + raw['color']\n")
        self.project.set_output_mapper(path)

    def learn(self, **options):
        experiment = ExperimentRegistry(self.project).start(**{"walks_per_state": 0} | options)
        assert wait_experiment(experiment)["status"] == "done"
        return experiment.id

    def tool(self, name, **arguments):
        """Call a registered tool with its guards, without an MCP session."""
        registered, server = {}, Mock()
        server.tool.return_value.side_effect = lambda fn: registered.setdefault(fn.__name__, fn)
        for group in (evidence, model):
            group.register(Tools(server, self.project, ExperimentRegistry(self.project)))
        return registered[name](**arguments)

    def never(self, experiment_id):
        """Check that nothing is ever painted, which is false in the only state of every model.

        :return: The result, and its one place.
        """
        result = self.tool("check_model", kind="never", target=TARGET, experiment_id=experiment_id)
        (group,) = result["found"]
        (place,) = group["places"]
        return result, place

    def queries(self):
        """:return: How many queries the project has made."""
        return self.project.store.counts()["queries"]


@pytest.fixture
def paint(project, tmp_path):
    target = Paint(project, tmp_path)
    target.implementation("original")
    return target


def test_a_finding_is_sent_with_the_abstraction_of_its_model(paint):
    # Change the output mapper and the groups after learning, then check the model: the word is sent as it was learned,
    # and
    # the project keeps its new abstraction.
    experiment_id = paint.learn()
    learned_with = paint.project.output_mapper_id
    paint.output_mapper("current")
    paint.project.set_partition(BLUE, reason="select blue")
    before, current = paint.queries(), paint.project.output_mapper_id
    result, place = paint.never(experiment_id)
    assert result["holds"] is False and "judge_suspected_bug" in result["next"]
    (query,) = paint.project.suspected_bugs.get(place["suspected_bug"])["queries"]
    assert query["output_mapper_id"] == learned_with and query["groups"] == {"paint[selected]": [{"color": "red"}]}
    assert query["steps"] == [["paint", {"color": "red"}]] and query["outputs"] == ["original:red"]
    assert paint.queries() == before + 1
    assert paint.project.output_mapper_id == current and paint.project.input_abstraction().partition == BLUE


def test_a_judged_behaviour_is_not_listed_or_sent_again(paint):
    # Check, judge, learn again and check again: the violation counts as judged, and there is no new query. Since it
    # breaks the property and is not judged a bug, the result says so until it is one.
    first = paint.learn()
    bug_id = paint.never(first)[1]["suspected_bug"]
    paint.tool("judge_suspected_bug", suspected_bug=bug_id, category="intended", reason="section 1")
    paint.project.set_partition({"paint": {"selected": RED["paint"]["selected"], "renamed": RED["paint"]["other"]}},
                                reason="rename the unused group")
    second = paint.learn()
    before = paint.queries()
    result = paint.tool("check_model", kind="never", target=TARGET, experiment_id=second)
    assert "also breaks this property in places judged intended" in result.pop("next")
    assert result == {"holds": False, "kind": "never", "to_judge": 0, "judged": {"intended": 1}, "found": []}
    assert paint.queries() == before
    paint.tool("judge_suspected_bug", suspected_bug=bug_id, category="bug", reason="it must not")
    assert "next" not in paint.tool("check_model", kind="never", target=TARGET, experiment_id=second)
    assert paint.project.suspected_bugs.get(bug_id)["experiment_ids"] == [first, second]


def test_a_word_the_system_answers_otherwise_is_a_model_error(project, tmp_path):
    # Learn without tests, which gives a model that is wrong after bye. The check says so and saves nothing, and
    # learning again from the stored queries corrects the model.
    load_conn(project, tmp_path)
    target = Paint(project, tmp_path)
    rule = {"kind": "absent_after", "trigger": "^bye / BYE", "target": "^bye / BYE"}
    wrong = target.learn()
    result = target.tool("check_model", experiment_id=wrong, **rule)
    (group,) = result["found"]
    error = group["places"][0]["model_error"]
    assert result["holds"] is None and "start_learning" in result["next"]
    assert error["experiment_id"] == wrong and error["sent"] == error["word"] == ["bye", "bye"]
    assert (error["predicted"], error["observed"]) == (["BYE", "BYE"], ["BYE", "NO_CONN"])
    assert error["times"] == len(error["query_ids"]) == 6 and project.suspected_bugs.all() == []
    assert target.tool("check_model", experiment_id=target.learn(), **rule)["holds"] is True


def test_a_behaviour_the_system_shows_only_sometimes_is_saved_with_how_often(paint):
    # The first, third and fourth query give another answer: the word is sent six times and seen three times.
    experiment_id = paint.learn()
    paint.odd.write_text("0 2 3")
    _, place = paint.never(experiment_id)
    assert place["seen"] == "3 of 6 times"
    bug = paint.project.suspected_bugs.get(place["suspected_bug"])
    assert len(bug["query_ids"]) == 3 and (bug["times_shown"], bug["times_sent"]) == (3, 6)


def test_what_cannot_be_sent_is_not_confirmed(paint):
    # Without budget the violation is reported with the reason and not saved. With budget again it is confirmed.
    experiment_id = paint.learn()
    paint.project.budget.set(max_queries=paint.queries())
    result, place = paint.never(experiment_id)
    assert result["holds"] is None and result["to_judge"] == 1 and "budget exhausted" in place["not_confirmed"]
    assert "check again" in result["next"] and paint.project.suspected_bugs.all() == []
    paint.project.budget.set(max_queries=None)
    assert "suspected_bug" in paint.never(experiment_id)[1]


def test_what_the_system_showed_is_kept_when_the_budget_ends(paint):
    # The first query gives another answer and the second the predicted one, and then the budget is used up: the system
    # did it, so the word is saved, with how often it was seen until then.
    experiment_id = paint.learn()
    paint.odd.write_text("0")
    paint.project.budget.set(max_queries=paint.queries() + 2)
    result, place = paint.never(experiment_id)
    assert result["holds"] is False and "not_confirmed" not in place and place["seen"] == "1 of 2 times"
    bug = paint.project.suspected_bugs.get(place["suspected_bug"])
    assert len(bug["query_ids"]) == 1


def test_a_check_during_an_experiment_does_not_use_the_system(paint):
    # Another experiment owns the target: a property that holds is answered, a violation is not confirmed.
    experiment_id = paint.learn()
    paint.project.target.claim("experiment_other", lambda: None)
    try:
        assert paint.tool("check_model", kind="never", target="green", experiment_id=experiment_id)["holds"] is True
        assert "experiment_other is running" in paint.never(experiment_id)[1]["not_confirmed"]
    finally:
        paint.project.target.release("experiment_other")


def test_sending_again_says_whether_the_system_still_does_it(paint):
    # Change the target after a judgment and send the suspected bug again, then change it back.
    experiment_id = paint.learn()
    bug_id = paint.never(experiment_id)[1]["suspected_bug"]
    paint.tool("judge_suspected_bug", suspected_bug=bug_id, category="bug", reason="must not paint")
    paint.finish.write_text(" matt")
    missed = paint.tool("query_sul", suspected_bug=bug_id)
    assert not missed["matches"] and missed["seen"] == "1 of 2 times" and "did not do it" in missed["next"]
    assert missed["queries"][0]["observed"] == ["original:red matt"] and "raw" not in missed["queries"][0]
    paint.finish.write_text("")
    shown = paint.tool("query_sul", suspected_bug=bug_id, raw=True)
    assert shown["matches"] and shown["seen"] == "2 of 3 times" and shown["category"] == "bug"
    assert shown["queries"][0]["raw"] == [{"color": "red"}]


def test_sending_again_to_a_target_that_is_down_counts_nothing(paint):
    # The query fails, which does not mean that the system stopped doing it: no verdict, and the counts stay.
    _, place = paint.never(paint.learn())
    paint.finish.write_text("down")
    failed = paint.tool("query_sul", suspected_bug=place["suspected_bug"])
    assert failed["matches"] is None and failed["seen"] == "1 of 1 times"
    assert "the target is down" in failed["queries"][0]["error"] and "says nothing" in failed["next"]


def test_a_check_says_when_the_system_no_longer_does_it(paint):
    # Fix the target and send the suspected bug again, before and after judging it: the check no longer says that the
    # system breaks the property. When the system does it once more, the check says so again.
    experiment_id = paint.learn()
    _, place = paint.never(experiment_id)
    bug_id = place["suspected_bug"]
    paint.finish.write_text(" fixed")
    paint.tool("query_sul", suspected_bug=bug_id)
    result, _ = paint.never(experiment_id)
    assert result["holds"] is None and result["not_seen_last_time"] == [bug_id]
    assert "The system does this" not in result["next"] and "did not do" in result["next"]
    paint.tool("judge_suspected_bug", suspected_bug=bug_id, category="bug", reason="nothing may be painted")
    judged = paint.tool("check_model", kind="never", target=TARGET, experiment_id=experiment_id)
    assert judged["holds"] is None and judged["not_seen_last_time"] == [bug_id]
    paint.finish.write_text("")
    paint.tool("query_sul", suspected_bug=bug_id)
    again = paint.tool("check_model", kind="never", target=TARGET, experiment_id=experiment_id)
    assert again["holds"] is False and "not_seen_last_time" not in again


def test_names_of_two_output_mappers_are_no_difference(paint):
    # Two implementations that answer the same, learned with output mappers that name the answer differently: the raw
    # observations are equal, so nothing is saved, and the result names the output mappers.
    first = paint.learn()
    paint.implementation("other")
    second = paint.learn()
    result = paint.tool("compare_models", experiment_ids=[first, second])
    places = [place for group in result["found"] for place in group["places"]]
    assert places and all("same raw observations" in place["not_confirmed"] for place in places)
    assert not paint.project.suspected_bugs.all()
    assert set(result["different_output_mappers"]) == {first, second}


def test_every_violation_is_confirmed_with_its_own_word(project, tmp_path):
    # Forbid the answer to data, which three states give, and list one place per call. Each call confirms the next
    # one and says how many are left, until all have a suspected bug and a category.
    load_conn(project, tmp_path)
    target = Paint(project, tmp_path)
    experiment_id = target.learn(walks_per_state=20)
    arguments = {"kind": "never", "target": "^(data|bye|hello) / ", "experiment_id": experiment_id}
    states = len(ExperimentRegistry(project).get(experiment_id).model["states"])
    words, left = [], states * 3
    while (result := target.tool("check_model", limit=1, **arguments))["to_judge"]:
        assert result["to_judge"] == left and (left == 1 or f"{left - 1} more places" in result["next"])
        (group,) = result["found"]
        (place,) = group["places"]
        words.append(tuple(place["word"]))
        assert group["step"] == f"{place['word'][-1]} / {place['outputs'][-1]}"
        target.tool("judge_suspected_bug", suspected_bug=place["suspected_bug"], category="intended", reason="it may")
        left -= 1
    assert len(set(words)) == states * 3 and result["judged"] == {"intended": states * 3}


def test_suspicious_places_with_the_same_words_are_judged_apart(project, tmp_path):
    # Two refused inputs in a row each change the state, and both places are shown by `push push look` against `push
    # look`. List one place per call: judging the first leaves the second to judge, with an ID of its own.
    (tmp_path / "door.py").write_text("""
from otchri.input_mapper import InputMapper, action

class Door(InputMapper):
    def reset(self):
        self.pushed = 0

    @action
    def push(self):
        self.pushed = min(self.pushed + 1, 2)
        return "error"

    @action
    def look(self):
        return "broken" if self.pushed == 2 else "fine"
""")
    (tmp_path / "door_output_mapper.py").write_text("def abstract(raw): return raw\n")
    project.set_input_mapper(tmp_path / "door.py")
    project.set_output_mapper(tmp_path / "door_output_mapper.py")
    target = Paint(project, tmp_path)
    arguments = {"kind": "suspicious", "experiment_id": target.learn(walks_per_state=20), "limit": 1}
    found = []
    for left in (2, 1):
        result = target.tool("check_model", **arguments)
        assert result["to_judge"] == left
        found.append(result["found"][0]["places"][0])
        target.tool("judge_suspected_bug", suspected_bug=found[-1]["suspected_bug"], category="bug", reason="shut")
    assert [place["word"] for place in found] == [["push"], ["push", "push"]]
    words = [[query["word"] for query in bug["queries"]] for bug in project.suspected_bugs.all()]
    assert words == [[["push", "push", "look"], ["push", "look"]]] * 2
    assert target.tool("check_model", **arguments)["to_judge"] == 0


# -- comparing implementations ----------------------------------------------------------------------------------------
def test_a_difference_is_confirmed_on_every_implementation(paint):
    # Learn three implementations with one output mapper, of which the second answers otherwise. The one difference per
    # input
    # has all three answers, each from its own input mapper version, whose files are written again when they are
    # missing.
    ids = [paint.learn()]
    output_mapper_id = paint.project.output_mapper_id
    for name, finish in (("second", " gloss"), ("third", "")):
        paint.implementation(name, finish)
        paint.project.set_output_mapper(paint.folder / "original-output_mapper.py")
        ids.append(paint.learn())
    (paint.project.root / "input_mappers" / f"{paint.project.input_mappers()[0]['id']}.py").unlink()
    paint.output_mapper("current")
    result = paint.tool("compare_models", experiment_ids=ids)
    assert result["equivalent"] is False and result["to_judge"] == 2
    group = next(group for group in result["found"] if group["input"] == WORD[0])
    assert group["answers"] == {"original:red": [ids[0], ids[2]], "original:red gloss": [ids[1]]}
    (place,) = group["places"]
    assert place["word"] == WORD and "after_a_difference" not in place
    bug = paint.project.suspected_bugs.get(place["suspected_bug"])
    assert [query["outputs"][0] for query in bug["queries"]] == ["original:red", "original:red gloss", "original:red"]
    assert [paint.project.store.query(query_id)["input_mapper_id"] for query_id in sorted(bug["query_ids"])] == [
        version["id"] for version in paint.project.input_mappers()]
    assert {query["output_mapper_id"] for query in bug["queries"]} == {output_mapper_id}
    assert "original.py" in bug["title"] and "second.py" in bug["title"]


def two_servers(project, tmp_path, changes, **options):
    """Learn the connection server and a changed copy of it.

    :param changes: Replacements in the source of the copy.
    :return: The target, and both experiment IDs.
    """
    target = Paint(project, tmp_path)
    load_conn(project, tmp_path)
    source = (tmp_path / "conn.py").read_text()
    for old, new in changes:
        assert old in source
        source = source.replace(old, new)
    (tmp_path / "other.py").write_text(source)
    ids = []
    for file in ("conn.py", "other.py"):
        project.set_input_mapper(tmp_path / file)
        ids.append(target.learn(walks_per_state=20, **options))
    return target, ids


def test_a_judged_difference_is_a_hint_for_another_check(project, tmp_path):
    # Learn two servers, one of which answers data otherwise, and judge the difference: comparing again has nothing
    # left. Another check that finds the same answer is to judge, with the judged difference as a hint.
    target, ids = two_servers(project, tmp_path, [('"DATA" if', '"DATA2" if')], alphabet=["data", "hello"])
    (group,) = target.tool("compare_models", experiment_ids=ids)["found"]
    (place,) = group["places"]
    assert place["word"] == ["hello", "data"] and place["outputs_before"] == ["HELLO"]
    target.tool("judge_suspected_bug", suspected_bug=place["suspected_bug"], category="bug", reason="RFC 1")
    done = target.tool("compare_models", experiment_ids=ids)
    assert (done["to_judge"], done["judged"], done["found"]) == (0, {"bug": 1}, [])
    checked = target.tool("check_model", kind="never", target="/ DATA2$", experiment_id=ids[1])
    assert checked["to_judge"] == 1 and checked["found"][0]["judged_alike"] == {"bug": place["suspected_bug"]}


def test_a_judged_difference_stays_judged_in_another_order(project, tmp_path):
    # Compare two servers, judge the difference, and compare them again with the experiments in the other order: it is
    # the same suspected bug, so nothing is left to judge and nothing is sent.
    target, ids = two_servers(project, tmp_path, [('"DATA" if', '"DATA2" if')], alphabet=["data", "hello"])
    (group,) = target.tool("compare_models", experiment_ids=ids)["found"]
    bug_id = group["places"][0]["suspected_bug"]
    target.tool("judge_suspected_bug", suspected_bug=bug_id, category="bug", reason="RFC 1")
    before = target.queries()
    again = target.tool("compare_models", experiment_ids=ids[::-1])
    assert (again["to_judge"], again["judged"], again["found"]) == (0, {"bug": 1}, [])
    assert target.queries() == before and [bug["id"] for bug in project.suspected_bugs.all()] == [bug_id]


def test_differences_after_a_difference_are_listed_last_and_marked(project, tmp_path):
    # Two servers greet differently and also answer data differently afterwards. Both are found by one call, the
    # greeting first; the data comes only after the greetings differed.
    target, ids = two_servers(project, tmp_path, [('"HELLO"', '"HI"'), ('"DATA" if', '"DATA2" if')],
                              alphabet=["data", "hello"])
    result = target.tool("compare_models", experiment_ids=ids)
    places = [place for group in result["found"] for place in group["places"]]
    assert places[0]["word"] == ["hello"] and "after_a_difference" not in places[0]
    behind = next(place for place in places if place["word"] == ["hello", "data"])
    assert behind["after_a_difference"] and "suspected_bug" in behind and "outputs_before" not in behind
    assert result["to_judge"] == len(places) == len(project.suspected_bugs.all())


def test_a_difference_that_no_query_can_show_is_not_confirmed(paint):
    # Compare two models of one input mapper version with different output mappers, then two whose bounds let different
    # steps
    # through. Neither difference is sent or saved, and both are counted.
    paint.project.add_scenarios([{"inputs": WORD * 2}])
    first = paint.learn()
    bounded = paint.learn(oracle="scenarios", bounds=[{"up": WORD, "max": 1}])
    paint.output_mapper("other")
    same = paint.tool("compare_models", experiment_ids=[first, paint.learn()])
    places = [place for group in same["found"] for place in group["places"]]
    assert places and all("same input mapper version" in place["not_confirmed"] for place in places)
    paint.implementation("second")
    paint.project.set_output_mapper(paint.folder / "original-output_mapper.py")
    result = paint.tool("compare_models", experiment_ids=[bounded, paint.learn()])
    (group,) = result["found"]
    assert "(bounded)" in group["answers"] and all("bounds" in place["not_confirmed"] for place in group["places"])
    assert result["to_judge"] == len(group["places"]) and paint.project.suspected_bugs.all() == []


# -- what the system has shown already ---------------------------------------------------------------------------------
def test_a_violation_while_learning_keeps_the_steps_that_showed_it(paint):
    # Learn with a property that is false: its suspected bug has the query of the experiment, and can be sent again
    # after the project moved on.
    experiment_id = paint.learn(properties=[{"kind": "never", "name": "no paint", "target": TARGET}])
    (bug,) = paint.project.suspected_bugs.all()
    assert bug["source"] == "property" and bug["experiment_ids"] == [experiment_id] and bug["category"] is None
    assert bug["queries"][0]["steps"] == [["paint", {"color": "red"}]] and len(bug["query_ids"]) == 1
    paint.output_mapper("current")
    paint.project.set_partition(BLUE, reason="select blue")
    assert paint.tool("query_sul", suspected_bug=bug["id"])["matches"]


def test_a_fuzz_deviation_is_sent_again_with_its_value(paint):
    # Fuzz a colour outside the classes, change the abstraction, and send the deviation again with the same value.
    paint.learn()
    report = paint.tool("fuzz_values", values={"color": ["purple"]}, mutations=[], suffix="none")
    (bug_id,) = report["deviations"][0]["suspected_bugs"]["to_judge"]
    paint.output_mapper("current")
    again = paint.tool("query_sul", suspected_bug=bug_id)
    assert again["matches"] and again["queries"][0]["observed"] == ["original:purple"]
    record = paint.project.store.query(again["queries"][0]["query_id"])
    assert record["status"] == "fuzz" and record["steps"][0]["values"] == {"color": "purple"}
