"""Comparing models: where any number of them answer differently, and what tells two states of one model apart."""

import itertools
import random

import pytest
from aalpy.utils import generate_random_mealy_machine
from conftest import mealy

from otchri.analysis.comparison import Difference, _with_new_answers, distinguish, find_differences
from otchri.analysis.confirming.confirm import Found
from otchri.analysis.model import model_to_dict

# a two-state toggle, and a variant whose second "on" fails
TOGGLE = mealy("s0", [("s0", "on", "ok", "s1"), ("s0", "off", "fail", "s0"),
                      ("s1", "on", "ok", "s1"), ("s1", "off", "ok", "s0")])
STRICT = mealy("s0", [("s0", "on", "ok", "s1"), ("s0", "off", "fail", "s0"),
                      ("s1", "on", "fail", "s1"), ("s1", "off", "ok", "s0")])


def test_equal_models_have_no_difference():
    # Compare three copies of the toggle.
    assert find_differences({"a": TOGGLE, "b": TOGGLE, "c": TOGGLE}) == []


def test_a_difference_has_the_answer_of_every_model():
    # Compare three toggles of which one fails the second on, and verify one entry with all three answers.
    assert find_differences({"a": TOGGLE, "b": STRICT, "c": TOGGLE}) == [
        Difference(["on", "on"], {"a": "ok", "b": "fail", "c": "ok"}, True)]


def test_the_same_answers_in_other_states_are_differences_of_their_own():
    # A write kept at once, from the start and also inside a (nested) transaction, against one that is not kept: the
    # same input gives the same answers in three states, which may be three bugs. The last two come after the first
    # only because begin leads there, not because the models differed before.
    def writes(kept):
        return mealy("idle", [(s, "write", f"ok kept={kept}", s) for s in ("idle", "txn", "nested")]
                     + [("idle", "begin", "ok", "txn"), ("txn", "begin", "ok", "nested"),
                        ("nested", "begin", "error", "nested")])
    found = find_differences({"a": writes("yes"), "b": writes("no")})
    assert [difference.word for difference in found] == [["write"], ["begin", "write"], ["begin", "begin", "write"]]
    assert all(difference.first for difference in found)


def test_models_that_agree_stay_compared_when_another_one_differs():
    # One of three models refuses open; the other two differ after it, which is a first difference between them.
    def shop(opens, sells):
        return mealy("closed", [("closed", "open", opens, "open" if opens == "ok" else "closed"),
                                ("closed", "sell", "closed", "closed"),
                                ("open", "open", "ok", "open"), ("open", "sell", sells, "open")])
    found = find_differences({"a": shop("ok", "sold"), "b": shop("refused", "sold"), "c": shop("ok", "sold out")})
    assert Difference(["open", "sell"], {"a": "sold", "b": "closed", "c": "sold out"}, True) in found


def test_what_comes_after_a_difference_is_found_too():
    # A system that is always in a transaction refuses begin; one that starts in autocommit keeps writes at once even
    # inside a transaction. The write differs only after begin did, so it comes second and is marked.
    always = mealy("p", [("p", "begin", "txn", "p"), ("p", "write", "pending", "p"), ("p", "read", "none", "p")])
    auto = mealy("idle", [("idle", "begin", "ok", "t"), ("idle", "write", "pending", "idle"),
                          ("idle", "read", "none", "idle"),
                          ("t", "begin", "txn", "t"), ("t", "write", "kept", "t"), ("t", "read", "none", "t")])
    assert find_differences({"a": always, "b": auto}) == [
        Difference(["begin"], {"a": "txn", "b": "ok"}, True),
        Difference(["begin", "write"], {"a": "pending", "b": "kept"}, False)]


@pytest.mark.parametrize("seed", range(20))
def test_no_difference_between_two_models_is_left_out(seed):
    # Compare three random machines, and list by brute force, for every two of them, each input that they answer
    # differently in each pair of states they reach by one word, with and without an earlier difference. Every one is
    # covered by a word of the comparison, a first difference by a first one, and each word gives the listed answers.
    random.seed(seed)
    machines = {name: generate_random_mealy_machine(random.randint(2, 5), ["x", "y"], ["0", "1"]) for name in "abc"}
    found = find_differences({name: model_to_dict(machine) for name, machine in machines.items()})

    def walk(names, word):
        """The states two machines are in before the last input, whether they answered alike, and both outputs."""
        states, alike = [machines[name].initial_state for name in names], True
        for letter in word:
            before, outputs = (*states, letter), [state.output_fun[letter] for state in states]
            alike_before, alike = alike, alike and outputs[0] == outputs[1]
            states = [state.transitions[letter] for state in states]
        return before, alike_before, outputs

    for names in itertools.combinations("abc", 2):
        differ, first = set(), set()
        reached, todo = set(), [((machines[names[0]].initial_state, machines[names[1]].initial_state), True)]
        while todo:
            node = todo.pop()
            if node in reached:
                continue
            reached.add(node)
            (one, other), alike = node
            for letter in "xy":
                same = one.output_fun[letter] == other.output_fun[letter]
                if not same:
                    differ.add((one, other, letter))
                    if alike:
                        first.add((one, other, letter))
                todo.append(((one.transitions[letter], other.transitions[letter]), alike and same))
        listed, listed_first = set(), set()
        for difference in found:
            before, alike, outputs = walk(names, difference.word)
            assert [difference.answers[name] for name in names] == outputs
            if outputs[0] != outputs[1]:
                listed.add(before)
                if difference.first and alike:
                    listed_first.add(before)
        assert listed == differ and listed_first == first


def place(word, unsendable=None):
    """:return: The place of a difference, with only what the choice of places reads."""
    return Found("comparison", " ".join(word), [], {}, {"word": word}, unsendable=unsendable)


@pytest.mark.parametrize("seed", range(20))
def test_every_answer_that_differs_is_listed(seed):
    # Compare three random machines: every first difference is listed, and the later ones that are left out show only
    # answers that listed places show. Each later one that is listed shows a new answer.
    random.seed(seed)
    machines = {name: generate_random_mealy_machine(random.randint(3, 6), ["x", "y"], ["0", "1"]) for name in "abc"}
    found = [(one, place(one.word)) for one in
             find_differences({name: model_to_dict(machine) for name, machine in machines.items()})]
    listed = [one.place["word"] for one in _with_new_answers(found)]
    shown = set()
    for difference, _ in found:
        if difference.word in listed:
            assert difference.first or difference.shows - shown
            shown |= difference.shows
        else:
            assert not difference.first and difference.shows <= shown
    assert shown == set().union(*(difference.shows for difference, _ in found))


def test_a_place_that_cannot_be_sent_shows_no_answer():
    # Two later differences with the same answers: the second repeats the first, unless the first cannot be sent.
    shows = frozenset({("a", "s1", "x"), ("b", "s2", "x")})
    one, other = (Difference(word, {"a": "0", "b": "1"}, False, shows) for word in (["y", "x"], ["y", "y", "x"]))
    assert len(_with_new_answers([(one, place(one.word)), (other, place(other.word))])) == 1
    assert len(_with_new_answers([(one, place(one.word, "blocked")), (other, place(other.word))])) == 2


def test_only_shared_inputs_are_compared():
    # Give one of three models another output for an input that not every model has.
    other = mealy("s0", [("s0", "on", "ok", "s0"), ("s0", "off", "never", "s0")])
    only_on = mealy("s0", [("s0", "on", "ok", "s0")])
    assert find_differences({"a": other, "b": only_on, "c": only_on}) == []


def test_distinguishing_states_of_one_model():
    # Compare both toggle states and verify the shortest word, then check that a state equals itself.
    first = {"word": ["off"], "input": "off", "output_a": "fail", "output_b": "ok", "outputs_a": ["fail"],
             "outputs_b": ["ok"]}
    assert distinguish(TOGGLE, "s0", "s1", 3) == {"equivalent": False, "differences": [first]}
    assert distinguish(TOGGLE, "s0", "s0", 3) == {"equivalent": True, "differences": []}


def test_an_unknown_state_is_named():
    # Compare with a state the model does not have.
    with pytest.raises(ValueError, match="no state 's9'"):
        distinguish(TOGGLE, "s0", "s9", 3)
