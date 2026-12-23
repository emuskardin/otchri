"""Learn randomly generated Mealy machines through the MCP tools and compare every answer with the machine."""

import random
import re

import pytest
from live_session import LiveSession
from random_target import MAPPERS, Machine, Target, difference, learned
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
        self.mapper = self.rng.choice(["plain.py", "upper.py", "merged.py"])

    def path(self, file):
        """:return: The path of a target file, as a tool takes it."""
        return str(self.target.folder / file)

    async def reference(self, file):
        """The machine an adapter file serves, under the current input groups and the case's mapper.

        :param file: Adapter file name.
        :return: The machine over the abstract inputs, every one of which sends one letter.
        """
        listed = await self.session.get("input_partitioning")
        inputs = {name: name for name in listed["inputs"]}
        for group, combos in listed["groups"].get("send", {}).items():
            inputs[f"send[{group}]"] = self.target.letter("send", combos[0])
        if "send" in inputs:
            inputs["send"] = self.target.letter("send", {"kind": "a"})
        return self.target.machine(file).seen_as(inputs, MAPPERS[self.mapper][1])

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
            run = await self.session.get("run_word", inputs=word)
            assert [step["output"] for step in run["steps"]] == reference.outputs(word)

    def word(self, reference):
        """:return: A random word over the machine's inputs."""
        return self.rng.choices(list(reference.table[reference.initial]), k=self.rng.randint(1, 8))

    async def learn(self, file):
        """Learn the current adapter with tests that tell its machine from every other of its size.

        :param file: Adapter file name.
        :return: The job ID, the learned machine and the reference.
        """
        reference = await self.reference(file)
        words = self.target.tests(reference, list(reference.table[reference.initial]))
        await self.session.get("propose_scenarios", scenarios=[{"inputs": word} for word in words])
        kind = self.rng.choice(["scenarios", "combined"])
        done = await self.session.get(
            "start_learning", algorithm=self.rng.choice(["kv", "lsharp"]),
            oracle={"kind": kind, "seed": self.rng.randint(0, 999), "walks_per_state": 2, "walks_per_scenario": 0,
                    "workers": self.rng.choice([1, 1, 1, 2])})
        assert done["status"] == "done", done
        model = learned(await self.session.get("get_hypothesis", job_id=done["job_id"], format="json"))
        assert difference(model, reference) is None
        assert len(model.table) <= len(reference.table)
        return done["job_id"], model, reference

    async def disturb(self, file):
        """Do something before learning that must not change what is learned."""
        session, reference = self.session, await self.reference(file)
        match self.rng.choice(["explore", "restart", "budget", "mapper", "revision"]):
            case "explore":
                await self.explore(reference)
            case "restart":
                await session.restart()
            case "budget":  # a job that runs out of queries leaves its evidence to the next
                used = (await session.get("project_summary", section="budget"))["budget"]["used"]["queries"]
                await session.get("set_budget", max_queries=used + self.rng.randint(0, 30))
                await session.get("start_learning", oracle={"kind": "random_w", "walks_per_state": 5})
                used = (await session.get("project_summary", section="budget"))["budget"]
                assert used["used"]["queries"] <= used["limits"]["max_queries"]
                await session.get("set_budget", max_queries=None)
            case "mapper":  # another level of outputs, and back
                await session.get("set_output_mapper", path=self.path(self.rng.choice(list(MAPPERS))))
                await session.get("set_output_mapper", path=self.path(self.mapper))
            case "revision" if file == "base.py":
                old = (await session.get("project_summary"))["current_adapter"]
                loaded = await session.get("set_input_adapter", path=self.path("same.py"), same_as=old,
                                           validate=self.rng.random() < 0.5)
                assert loaded["same_as"]["ok"], loaded["same_as"]


async def check_verification(case, job_id):
    """Verify a right model: with the tests of its own job, which are all stored, and with the default ones, which are
    new. Only a job that asked the system says ``verified``."""
    stored = await case.session.get("start_learning", verify=job_id, oracle={"kind": "scenarios"})
    assert stored["status"] == "not_tested" and stored["system_queries"] == 0, stored
    tested = await case.session.get("start_learning", verify=job_id, oracle={"kind": "random_w", "walks_per_state": 2})
    assert tested["status"] == ("verified" if tested["system_queries"] else "not_tested"), tested


async def check_queries(case, job_id, model, reference):
    """Compare what the model tools answer with what the reference machine does."""
    session, rng = case.session, case.rng
    word = case.word(reference)
    predicted = await session.get("query_model", kind="predict", job_id=job_id, inputs=word)
    assert [step["output"] for step in predicted["steps"]] == reference.outputs(word)

    output = rng.choice(sorted(set(MAPPERS[case.mapper][1].values())))
    nearest = reference.shortest(lambda symbol: symbol == output)
    path = await session.get("query_model", kind="path", job_id=job_id, output=f"^{output}$", regex=True)
    assert (path["word"] and len(path["word"])) == nearest
    assert not nearest or reference.outputs(path["word"])[-1] == output

    if len(model.table) > 1:
        a, b = rng.sample(sorted(model.table), k=2)
        for found in (await session.get("query_model", kind="distinguish", job_id=job_id, state_a=a,
                                        state_b=b))["differences"]:
            assert model.outputs(found["word"], a) == found["outputs_a"] != found["outputs_b"]
            assert model.outputs(found["word"], b) == found["outputs_b"]

    histories = [case.word(reference)[:3] for _ in range(2)]
    ends = []
    for history in histories:
        state = reference.initial
        for letter in history:
            state = reference.table[state][letter][0]
        ends.append(state)
    met = await session.get("check_model", kind="same_state", job_id=job_id, history_a=histories[0],
                            history_b=histories[1])
    assert met["same_state"] == (difference(reference, reference, start=ends[0], other_start=ends[1]) is None)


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


def violation(reference, rule):
    """The length of the shortest word that breaks a safety property, found on the reference with a monitor.

    :param reference: The machine.
    :param rule: The property as check_model takes it.
    :return: The length, or None when the property holds.
    """
    start = (reference.initial, rule["kind"] != "absent_after")
    level, seen, length = [start], {start}, 1
    while level:
        following = []
        for state, armed in level:
            for name, (next_state, output) in reference.table[state].items():
                broken, after = monitor(rule, armed, f"{name} / {output}")
                if broken:
                    return length
                if (next_state, after) not in seen:
                    seen.add((next_state, after))
                    following.append((next_state, after))
        level, length = following, length + 1
    return None


def judge_property(result, rule, reference):
    """Compare a property's verdict and witness with the reference: the witness is a shortest word that the reference
    answers as the witness says, and its last step breaks the rule.

    :param result: What check_model returned.
    :param rule: The property it was asked for.
    :param reference: The machine.
    """
    shortest = violation(reference, rule)
    assert result["holds"] == (shortest is None), rule
    if shortest is None:
        return
    word, outputs = result["witness"]["word"], [step["output"] for step in result["witness"]["steps"]]
    assert len(word) == shortest and outputs == reference.outputs(word)
    broken, armed = False, rule["kind"] != "absent_after"
    for name, output in zip(word, outputs, strict=True):
        broken, armed = monitor(rule, armed, f"{name} / {output}")
    assert broken, f"{word} answered by {outputs} does not break {rule}"


async def check_properties(case, job_id, reference):
    """Check a random property of each kind, and follow each violation to a finding."""
    session, rng = case.session, case.rng
    names = sorted(reference.table[reference.initial])
    outputs = sorted(set(MAPPERS[case.mapper][1].values()))

    def event():
        name, output = re.escape(rng.choice(names)), rng.choice(outputs)
        return rng.choice([f"^{name} / ", f" / {output}$", f"^{name} / {output}$"])

    for kind, needed in (("never", ()), ("requires", ("requires", "reset")), ("absent_after", ("trigger", "release"))):
        rule = {"kind": kind, "target": event(), **{name: event() for name in needed}}
        result = await session.get("check_model", job_id=job_id, **rule)
        judge_property(result, rule, reference)
        if result["holds"]:
            continue
        witness = result["witness"]
        outputs_seen = [step["output"] for step in witness["steps"]]
        replayed = await session.get("run_word", candidate=witness["candidate"])
        assert [run["observed"] for run in replayed["runs"]] == [outputs_seen]
        if "decision" not in witness:
            assert replayed["status"] == "reproduced"
            assert (await session.get("record_finding", candidate_id=witness["candidate"]))["kind"] == "finding"


def judge_comparison(result, reference, other):
    """Compare a comparison of two models with the reference machines: the inputs they share, the verdict, and, when
    they differ, words that the references answer differently, a shortest one first.

    :param result: What check_model returned for the two models.
    :param reference: The machine of the first.
    :param other: The machine of the second.
    :return: Each differing word with the entry that reports it.
    """
    shared = sorted(reference.table[reference.initial].keys() & other.table[other.initial].keys())
    assert sorted(result["shared_inputs"]) == shared
    shortest = difference(reference.only(shared), other.only(shared))
    assert result["equivalent"] == (shortest is None)
    words = [([*context["word"], entry["input"]], entry) for context in result["contexts"]
             for entry in context["differ"]]
    assert [len(word) for word, _ in words[:1]] == ([len(shortest)] if shortest else [])
    for word, entry in words:
        outputs = reference.outputs(word)[-1], other.outputs(word)[-1]
        assert (entry["output_a"], entry["output_b"]) == outputs and outputs[0] != outputs[1]
    return words


async def check_comparison(case, job_id, reference, file):
    """Learn a second adapter and compare the two models as the reference machines compare: one that serves the other
    machine, or one that serves the same machine with an input more or less."""
    second = case.rng.choice(["other.py", "other.py", "wider.py" if file == "base.py" else "base.py"])
    await case.session.get("set_input_adapter", path=case.path(second))
    other_id, _, other = await case.learn(second)
    result = await case.session.get("check_model", kind="equivalent", job_id=job_id, other_job=other_id)
    words = judge_comparison(result, reference, other)
    assert result["equivalent"] or second == "other.py"
    if words:
        word, entry = case.rng.choice(words)
        replayed = await case.session.get("run_word", candidate=entry["candidate"])
        assert [run["observed"] for run in replayed["runs"]] == [reference.outputs(word), other.outputs(word)]


async def scenario(seed, folder):
    """Set up a random target and abstraction, disturb the session, learn, and check every kind of answer.

    :param seed: Seed of every choice.
    :param folder: Existing directory.
    """
    case = Case(seed, folder)
    async with case.session as session:
        file = case.rng.choice(["base.py", "wider.py"])
        await session.get("set_input_adapter", path=case.path(file), validate=case.rng.random() < 0.5)
        await session.get("set_output_mapper", path=case.path(case.mapper))
        await case.split()
        for _ in range(case.rng.randint(0, 3)):
            await case.disturb(file)
        job_id, model, reference = await case.learn(file)
        await check_queries(case, job_id, model, reference)
        await check_properties(case, job_id, reference)
        await check_verification(case, job_id)
        await check_comparison(case, job_id, reference, file)
        await session.restart()
        assert learned(await session.get("get_hypothesis", job_id=job_id, format="json")) == model


def test_random_machines_are_learned_and_every_answer_matches_them(seeds):
    # Learn a generated machine per seed after a random history, and compare the model, the queries on it, the
    # properties, their replays and the comparison with a second machine to the generated ones.
    run_seeds(scenario, seeds)


def machine(**outputs):
    """:return: A machine with one state that answers each input with the given output."""
    return Machine("s", {"s": {name: ("s", output) for name, output in outputs.items()}})


DIFFERS = {"word": [], "differ": [{"input": "x", "output_a": "low", "output_b": "high"}]}


@pytest.mark.parametrize("reply", [
    pytest.param({"equivalent": True, "shared_inputs": [], "contexts": []}, id="leaves-out-the-differing-input"),
    pytest.param({"equivalent": True, "shared_inputs": ["x"], "contexts": []}, id="misses-the-difference"),
    pytest.param({"equivalent": False, "shared_inputs": ["x"], "contexts": []}, id="no-witness"),
    pytest.param({"equivalent": False, "shared_inputs": ["x"], "contexts": [DIFFERS | {"word": ["x"]}]},
                 id="longer-witness"),
    pytest.param({"equivalent": False, "shared_inputs": ["x"],
                  "contexts": [{"word": [], "differ": [DIFFERS["differ"][0] | {"output_b": "low"}]}]},
                 id="wrong-output"),
])
def test_a_wrong_comparison_is_noticed(reply):
    # Judge made-up comparisons of two machines that answer x differently: the right one passes, each wrong one fails.
    judge_comparison({"equivalent": False, "shared_inputs": ["x"], "contexts": [DIFFERS]}, machine(x="low"),
                     machine(x="high"))
    with pytest.raises(AssertionError):
        judge_comparison(reply, machine(x="low"), machine(x="high"))


@pytest.mark.parametrize(("rule", "right", "wrong"), [
    ({"kind": "never", "target": " / high$"}, ["y"], ["x"]),
    ({"kind": "requires", "target": "^y / ", "requires": "^x / "}, ["y"], ["x"]),
    ({"kind": "absent_after", "target": "^y / ", "trigger": "^x / "}, ["x", "y"], ["y", "x"]),
])
def test_a_witness_that_does_not_break_the_rule_is_noticed(rule, right, wrong):
    # Judge a witness that breaks the rule, and one of the same length, with true outputs, that does not.
    reference = machine(x="low", y="high")

    def reply(word):
        return {"holds": False, "witness": {"word": word, "steps": [{"output": o} for o in reference.outputs(word)]}}

    judge_property(reply(right), rule, reference)
    with pytest.raises(AssertionError, match="does not break"):
        judge_property(reply(wrong), rule, reference)
