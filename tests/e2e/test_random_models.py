"""Learn randomly generated Mealy machines through the MCP tools and compare every answer with the machine."""

import random
import re

import pytest
from live_session import LiveSession
from random_target import OUTPUT_MAPPERS, Machine, Target, difference, learned
from seeds import run_seeds

TIMEOUT = 5  # seconds a worker may take to answer


class Case:
    """One random machine, abstraction and session, with what the answers must be."""

    def __init__(self, seed, folder):
        """:param seed: Seed of every choice.
        :param folder: Existing directory for the files and the project."""
        self.rng = random.Random(seed)
        self.target = Target(self.rng, folder, max_states=6)
        self.session = LiveSession(folder / "project", timeout=TIMEOUT)
        self.output_mapper = self.rng.choice(["plain.py", "upper.py", "merged.py"])

    def path(self, file):
        """:return: The path of a target file, as a tool takes it."""
        return str(self.target.folder / file)

    async def reference(self, file):
        """The machine an input mapper file serves, under the current input groups and the case's output mapper.

        :param file: Input mapper file name.
        :return: The machine over the abstract inputs, every one of which sends one letter.
        """
        listed = await self.session.get("input_partitioning")
        inputs = {name: name for name in listed["inputs"]}
        for group, combos in listed["groups"].get("send", {}).items():
            inputs[f"send[{group}]"] = self.target.letter("send", combos[0])
        if "send" in inputs:
            inputs["send"] = self.target.letter("send", {"kind": "a"})
        return self.target.machine(file).seen_as(inputs, OUTPUT_MAPPERS[self.output_mapper][1])

    async def split(self):
        """Split `send` so that each group sends one letter, unless all its classes do and it stays whole."""
        letters = self.target.classes
        if len(set(letters.values())) == 1 and self.rng.random() < 0.5:
            return
        groups = {}
        if self.rng.random() < 0.5:
            for name, letter in letters.items():
                groups.setdefault(letter, []).append({"kind": name})
        await self.session.get("input_partitioning", split="send", **({"groups": groups} if groups else {}))

    async def explore(self, reference):
        """Run random words and compare their outputs with the machine's."""
        for _ in range(self.rng.randint(1, 4)):
            word = self.word(reference)
            query = await self.session.get("query_sul", inputs=word)
            assert [step["output"] for step in query["steps"]] == reference.outputs(word)

    def word(self, reference):
        """:return: A random word over the machine's inputs."""
        return self.rng.choices(list(reference.table[reference.initial]), k=self.rng.randint(1, 8))

    async def learn(self, file):
        """Learn the current input mapper with tests that tell its machine from every other of its size.

        :param file: Input mapper file name.
        :return: The experiment ID, the learned machine and the reference.
        """
        reference = await self.reference(file)
        words = self.target.tests(reference, list(reference.table[reference.initial]))
        await self.session.get("propose_scenarios", scenarios=[{"inputs": word} for word in words])
        kind = self.rng.choice(["scenarios", "combined"])
        done = await self.session.get(
            "start_learning", algorithm=self.rng.choice(["kv", "lsharp"]),
            oracle={"kind": kind, "seed": self.rng.randint(0, 999), "walks_per_state": 2,
                    "workers": self.rng.choice([1, 1, 1, 2])})
        assert done["status"] == "done", done
        model = learned(await self.session.get("get_hypothesis", experiment_id=done["experiment_id"], format="json"))
        assert difference(model, reference) is None
        assert len(model.table) <= len(reference.table)
        return done["experiment_id"], model, reference

    async def disturb(self, file):
        """Do something before learning that must not change what is learned."""
        session, reference = self.session, await self.reference(file)
        match self.rng.choice(["explore", "restart", "budget", "output_mapper", "revision"]):
            case "explore":
                await self.explore(reference)
            case "restart":
                await session.restart()
            case "budget":  # an experiment that runs out of queries leaves its evidence to the next
                used = (await session.get("project_summary", section="budget"))["budget"]["used"]["queries"]
                await session.get("set_budget", max_queries=used + self.rng.randint(0, 30))
                await session.get("start_learning", oracle={"kind": "random_w", "walks_per_state": 5})
                used = (await session.get("project_summary", section="budget"))["budget"]
                assert used["used"]["queries"] <= used["limits"]["max_queries"]
                await session.get("set_budget", max_queries=None)
            case "output_mapper":  # another level of outputs, and back
                await session.get("set_output_mapper", path=self.path(self.rng.choice(list(OUTPUT_MAPPERS))))
                await session.get("set_output_mapper", path=self.path(self.output_mapper))
            case "revision" if file == "base.py":
                old = (await session.get("project_summary"))["current_input_mapper"]
                loaded = await session.get("set_input_mapper", path=self.path("same.py"), same_as=old,
                                           validate=self.rng.random() < 0.5)
                assert loaded["same_as"]["ok"], loaded["same_as"]


async def check_verification(case, experiment_id):
    """Verify a right model: with the tests of its own experiment, which are all stored, and with the default ones,
    which are new. Only an experiment that asked the system says ``verified``."""
    stored = await case.session.get("start_learning", verify=experiment_id, oracle={"kind": "scenarios"})
    assert stored["status"] == "not_tested" and stored["system_queries"] == 0, stored
    tested = await case.session.get("start_learning", verify=experiment_id,
                                    oracle={"kind": "random_w", "walks_per_state": 2})
    assert tested["status"] == ("verified" if tested["system_queries"] else "not_tested"), tested


async def check_queries(case, experiment_id, model, reference):
    """Compare what the model tools answer with what the reference machine does."""
    session, rng = case.session, case.rng
    word = case.word(reference)
    predicted = await session.get("query_model", kind="predict", experiment_id=experiment_id, inputs=word)
    assert [step["output"] for step in predicted["steps"]] == reference.outputs(word)

    output = rng.choice(sorted(set(OUTPUT_MAPPERS[case.output_mapper][1].values())))
    nearest = reference.shortest(lambda symbol: symbol == output)
    path = await session.get("query_model", kind="path", experiment_id=experiment_id, output=f"^{output}$", regex=True)
    assert (path["word"] and len(path["word"])) == nearest
    assert not nearest or reference.outputs(path["word"])[-1] == output

    if len(model.table) > 1:
        a, b = rng.sample(sorted(model.table), k=2)
        for found in (await session.get("query_model", kind="distinguish", experiment_id=experiment_id, state_a=a,
                                        state_b=b))["differences"]:
            assert model.outputs(found["word"], a) == found["outputs_a"] != found["outputs_b"]
            assert model.outputs(found["word"], b) == found["outputs_b"]


async def check_histories(case, experiment_id, reference):
    """Compare two random histories: every input that is answered differently after them is found and confirmed."""
    one, other = (case.word(reference)[:3] for _ in range(2))
    states, start, other_start = reference.states(), reference.after(one), reference.after(other)
    met, groups = await case.session.judge_all("check_model", kind="same_state", experiment_id=experiment_id,
                                               history_a=one, history_b=other, limit=15)
    every, first = differences(reference, reference, start, other_start)
    assert met["same_state"] == (not every)
    found, found_first = [], []
    for group in groups:
        for place in group["places"]:
            assert place["words"] == [one + place["then"], other + place["then"]]
            assert [reference.outputs(word)[-1] for word in place["words"]] == [group["output_a"], group["output_b"]]
            before = place["then"][:-1]
            found.append((states[reference.after(one + before)], states[reference.after(other + before)],
                          group["input"]))
            if "after_a_difference" not in place:
                found_first.append(found[-1])
    assert len(found) == len(set(found)) and set(found) == every and set(found_first) == first


async def check_suspicious(case, experiment_id, reference):
    """Take one output as the error: every state is found in which it comes with another state, or in which an input
    without it changes the state again when repeated."""
    error = case.rng.choice(sorted(set(OUTPUT_MAPPERS[case.output_mapper][1].values())))
    _, groups = await case.session.judge_all("check_model", kind="suspicious", experiment_id=experiment_id,
                                             error=f"^{error}$", limit=15)
    states, expected, found = reference.states(), set(), []
    seen, left = {states[reference.initial]}, [states[reference.initial]]
    while left:
        state = left.pop()
        for name, (following, output) in reference.table[state].items():
            following = states[following]
            again, second = reference.table[following][name]
            if output == error and following != state:
                expected.add(("error_changes_state", state, name))
            elif output != error and second != error and states[again] != following:
                expected.add(("repeat_differs", state, name))
            if following not in seen:
                seen.add(following)
                left.append(following)
    for group in groups:
        for place in group["places"]:
            steps = 1 if group["rule"] == "error_changes_state" else 2
            found.append((group["rule"], states[reference.after(place["word"][:-steps])], group["input"]))
            for before, outputs in (("word", "outputs_after_word"), ("compare_with", "outputs_after_compare_with")):
                assert reference.outputs(place[before] + place["then"])[-len(place["then"]):] == place[outputs]
    assert len(found) == len(set(found)) and set(found) == expected


def monitor(rule, armed, step):
    """Take one step of a safety property.

    :param rule: The property as check_model takes it.
    :param armed: Whether its target is forbidden at this step.
    :param step: The step as "input / output".
    :return: Whether the step breaks the property, and whether its target is forbidden at the next one.
    """
    def matches(name):
        return name in rule and re.search(rule[name], step) is not None

    broken = armed and matches("target")
    if rule["kind"] == "requires":  # a step that is both satisfies the rule
        armed = not matches("requires") and (armed or matches("reset"))
    elif rule["kind"] == "absent_after":  # a step that is both releases
        armed = not matches("release") and (armed or matches("trigger"))
    return broken, armed


def violations(reference, rule):
    """Every place where the reference breaks a safety property, found with a monitor.

    :param reference: The machine.
    :param rule: The property as check_model takes it.
    :return: State, whether the target is forbidden there, and input of each, with the length of a shortest word.
    """
    states = reference.states()
    start = (states[reference.initial], rule["kind"] != "absent_after")
    level, seen, length, found = [start], {start}, 1, {}
    while level:
        following = []
        for state, armed in level:
            for name, (next_state, output) in reference.table[state].items():
                broken, after = monitor(rule, armed, f"{name} / {output}")
                if broken:
                    found.setdefault((state, armed, name), length)
                if (states[next_state], after) not in seen:
                    seen.add((states[next_state], after))
                    following.append((states[next_state], after))
        level, length = following, length + 1
    return found


def broken_place(rule, reference, word):
    """Where the last step of a word breaks a rule on the reference.

    :param rule: The property as check_model takes it.
    :param reference: The machine.
    :param word: Inputs of the machine.
    :return: State, whether the target is forbidden there, and input; None when the last step does not break the rule.
    """
    broken, armed, before = False, rule["kind"] != "absent_after", None
    for name, output in zip(word, reference.outputs(word), strict=True):
        before = armed
        broken, armed = monitor(rule, armed, f"{name} / {output}")
    return (reference.states()[reference.after(word[:-1])], before, word[-1]) if broken else None


def judge_property(holds, places, rule, reference, judged=()):
    """Compare what check_model found with the reference: each place has a shortest word that the reference answers so
    and whose last step breaks the rule, and together they are all places where the reference breaks it.

    :param holds: Its verdict.
    :param places: The places it listed, over all calls.
    :param rule: The property it was asked for.
    :param reference: The machine.
    :param judged: Words judged before the first call: a place with one of them is counted and not listed.
    :return: How many places are not listed because their word was judged before.
    """
    expected, found = violations(reference, rule), {}
    assert holds == (not expected), rule
    for place in places:
        word = place["word"]
        assert place["outputs"] == reference.outputs(word)
        where = broken_place(rule, reference, word)
        assert where, f"{word} answered by {place['outputs']} does not break {rule}"
        assert where not in found, f"{word} is listed twice for {rule}"
        found[where] = len(word)
    assert found.items() <= expected.items(), f"longer words than needed for {rule}"
    known = {(broken_place(rule, reference, word), len(word)) for word in judged}
    missing = expected.items() - found.items()
    assert missing <= known, f"places of {rule} are missing"
    return len(missing)


async def check_properties(case, experiment_id, reference):
    """Check a random property of each kind, a few places per call, and judge each violation."""
    session, rng = case.session, case.rng
    names = sorted(reference.table[reference.initial])
    outputs = sorted(set(OUTPUT_MAPPERS[case.output_mapper][1].values()))

    def event():
        name, output = re.escape(rng.choice(names)), rng.choice(outputs)
        return rng.choice([f"^{name} / ", f" / {output}$", f"^{name} / {output}$"])

    for kind, needed in (("never", ()), ("requires", ("requires", "reset")), ("absent_after", ("trigger", "release"))):
        rule = {"kind": kind, "target": event(), **{name: event() for name in needed}}
        inputs = reference.table[reference.initial].keys()
        saved = (await session.get("project_summary", section="suspected_bugs", limit=10_000))["suspected_bugs"]
        judged = [bug["queries"][0]["word"] for bug in saved
                  if len(bug["queries"]) == 1 and inputs >= set(bug["queries"][0]["word"])]
        result, groups = await session.judge_all("check_model", experiment_id=experiment_id, limit=4, **rule)
        places = [place for group in groups for place in group["places"]]
        left_out = judge_property(result["holds"], places, rule, reference, judged)
        assert left_out == sum(result.get("judged", {}).values())
        if places:
            place = rng.choice(places)
            again = await session.get("query_sul", suspected_bug=place["suspected_bug"])
            assert again["matches"] and [query["observed"] for query in again["queries"]] == [place["outputs"]]


def differences(one, other, start=None, other_start=None):
    """Every input that two machines answer differently, in every pair of states they reach by one word.

    :param one: First machine.
    :param other: Second machine, over the same inputs.
    :param start: State the first starts from, or None for its initial one.
    :param other_start: State the second starts from, or None for its initial one.
    :return: Both states and the input of each, and those of them that a word reaches without an earlier difference.
    """
    states, other_states = one.states(), other.states()
    level = [((states[start or one.initial], other_states[other_start or other.initial]), True)]
    seen, every, first = set(level), set(), set()
    while level:
        (a, b), alike = level.pop()
        for letter, (next_a, output) in one.table[a].items():
            next_b, other_output = other.table[b][letter]
            if output != other_output:
                every.add((a, b, letter))
                if alike:
                    first.add((a, b, letter))
            following = ((states[next_a], other_states[next_b]), alike and output == other_output)
            if following not in seen:
                seen.add(following)
                level.append(following)
    return every, first


def judge_comparison(result, groups, reference, other):
    """Compare a comparison of two models with the reference machines: the inputs they share, the verdict, and the
    differences, each with a word that the references answer as it says, the first differences in front. Every first
    difference is listed. The later ones that are not are counted, and show only answers that listed ones show.

    :param result: What compare_models returned for the two models.
    :param groups: The groups it listed, over all calls.
    :param reference: The machine of the first.
    :param other: The machine of the second.
    """
    shared = sorted(reference.table[reference.initial].keys() & other.table[other.initial].keys())
    assert result["shared_inputs"] == shared
    reference, other = reference.only(shared), other.only(shared)
    every, first = differences(reference, other)
    assert result["equivalent"] == (not every)
    one_id, other_id = result["implementations"]
    states, other_states = reference.states(), other.states()
    found, found_first = [], []
    for group in groups:
        for place in group["places"]:
            word = place["word"]
            outputs = reference.outputs(word), other.outputs(word)
            assert outputs[0][-1] != outputs[1][-1]
            assert group["answers"] == {outputs[0][-1]: [one_id], outputs[1][-1]: [other_id]}
            where = states[reference.after(word[:-1])], other_states[other.after(word[:-1])], word[-1]
            found.append(where)
            if "after_a_difference" not in place:
                assert outputs[0][:-1] == outputs[1][:-1]
                found_first.append(where)
    assert len(found) == len(set(found)) and set(found) <= every, "every difference once"
    assert set(found_first) == first
    left_out = every - set(found)
    assert result.get("only_repeat_answers", 0) == len(left_out), "a difference is not counted"
    shown = {(a, letter) for a, _, letter in found}, {(b, letter) for _, b, letter in found}
    assert all((a, letter) in shown[0] and (b, letter) in shown[1] for a, b, letter in left_out)


async def check_comparison(case, experiment_id, reference, file):
    """Learn a second input mapper and compare the two models as the reference machines compare: one that serves the
    other
    machine, or one that serves the same machine with an input more or less. Judge every difference on the way."""
    session = case.session
    second = case.rng.choice(["other.py", "other.py", "wider.py" if file == "base.py" else "base.py"])
    await session.get("set_input_mapper", path=case.path(second))
    other_id, _, other = await case.learn(second)
    result, groups = await session.judge_all("compare_models", experiment_ids=[experiment_id, other_id], limit=15)
    judge_comparison(result, groups, reference, other)
    assert result["equivalent"] or second == "other.py"
    batch = await session.get("start_learning", verify=[experiment_id, other_id], oracle={"walks_per_state": 2})
    assert batch["status"] == "done" and {row["verify"] for row in batch["experiments"]} == {experiment_id, other_id}
    assert all(row["status"] in ("verified", "not_tested") for row in batch["experiments"]), batch
    places = [place for group in groups for place in group["places"]]
    if places:  # the machines do differ, so every difference is confirmed on both
        place = case.rng.choice(places)
        again = await session.get("query_sul", suspected_bug=place["suspected_bug"])
        assert [query["observed"] for query in again["queries"]] == [
            reference.outputs(place["word"]), other.outputs(place["word"])]


async def scenario(seed, folder):
    """Set up a random target and abstraction, disturb the session, learn, and check every kind of answer.

    :param seed: Seed of every choice.
    :param folder: Existing directory.
    """
    case = Case(seed, folder)
    async with case.session as session:
        file = case.rng.choice(["base.py", "wider.py"])
        await session.get("set_input_mapper", path=case.path(file), validate=case.rng.random() < 0.5)
        await session.get("set_output_mapper", path=case.path(case.output_mapper))
        await case.split()
        for _ in range(case.rng.randint(0, 3)):
            await case.disturb(file)
        experiment_id, model, reference = await case.learn(file)
        await check_queries(case, experiment_id, model, reference)
        await check_histories(case, experiment_id, reference)
        await check_suspicious(case, experiment_id, reference)
        await check_properties(case, experiment_id, reference)
        await check_verification(case, experiment_id)
        await check_comparison(case, experiment_id, reference, file)
        await session.restart()
        assert learned(await session.get("get_hypothesis", experiment_id=experiment_id, format="json")) == model


def test_random_machines_are_learned_and_every_answer_matches_them(seeds):
    # Learn a generated machine per seed after a random history, and compare the model, the queries on it, the
    # properties, their replays and the comparison with a second machine to the generated ones.
    run_seeds(scenario, seeds)


def machine(**outputs):
    """:return: A machine with one state that answers each input with the given output."""
    return Machine("s", {"s": {name: ("s", output) for name, output in outputs.items()}})


PLACE = {"word": ["x"]}
GROUP = {"answers": {"low": ["a"], "high": ["b"]}, "places": [PLACE]}
REPLY = {"equivalent": False, "implementations": {"a": "", "b": ""}, "shared_inputs": ["x"]}


@pytest.mark.parametrize(("wrong", "groups"), [
    pytest.param({"equivalent": True, "shared_inputs": []}, [], id="leaves-out-the-differing-input"),
    pytest.param({"equivalent": True}, [], id="misses-the-difference"),
    pytest.param({}, [], id="no-word"),
    pytest.param({}, [GROUP, GROUP], id="twice"),
    pytest.param({"only_repeat_answers": 1}, [GROUP], id="counts-one-too-many"),
    pytest.param({}, [GROUP | {"places": [PLACE | {"after_a_difference": True}]}], id="not-marked-as-first"),
    pytest.param({}, [GROUP | {"answers": {"low": ["b"], "high": ["a"]}}], id="wrong-output"),
])
def test_a_wrong_comparison_is_noticed(wrong, groups):
    # Judge made-up comparisons of two machines that answer x differently: the right one passes, each wrong one fails.
    judge_comparison(REPLY, [GROUP], machine(x="low"), machine(x="high"))
    with pytest.raises(AssertionError):
        judge_comparison(REPLY | wrong, groups, machine(x="low"), machine(x="high"))


@pytest.mark.parametrize(("rule", "right", "wrong"), [
    ({"kind": "never", "target": " / high$"}, ["y"], ["x"]),
    ({"kind": "requires", "target": "^y / ", "requires": "^x / "}, ["y"], ["x"]),
    ({"kind": "absent_after", "target": "^y / ", "trigger": "^x / "}, ["x", "y"], ["y", "x"]),
])
def test_a_wrong_list_of_violations_is_noticed(rule, right, wrong):
    # Judge the one violation of a rule, a word with true outputs that does not break it, and an empty list.
    reference = machine(x="low", y="high")

    def places(word):
        return [{"word": word, "outputs": reference.outputs(word)}]

    judge_property(False, places(right), rule, reference)
    with pytest.raises(AssertionError, match="does not break"):
        judge_property(False, places(wrong), rule, reference)
    with pytest.raises(AssertionError, match="are missing"):
        judge_property(False, [], rule, reference)
