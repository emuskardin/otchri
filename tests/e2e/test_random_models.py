"""Learn randomly generated Mealy machines through the MCP tools and compare every answer with the machine."""

import random
import re

from live_session import LiveSession
from random_target import MAPPERS, Target, difference, learned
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
                await session.get("set_mapper", path=self.path(self.rng.choice(list(MAPPERS))))
                await session.get("set_mapper", path=self.path(self.mapper))
            case "revision" if file == "base.py":
                old = (await session.get("project_summary"))["current_adapter"]
                loaded = await session.get("load_adapter", path=self.path("same.py"), same_as=old,
                                           validate=self.rng.random() < 0.5)
                assert loaded["same_as"]["ok"], loaded["same_as"]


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


def violation(reference, rule):
    """The length of the shortest word that breaks a safety property, found on the reference with a monitor.

    :param reference: The machine.
    :param rule: The property as check_model takes it.
    :return: The length, or None when the property holds.
    """
    def matches(name, step):
        return name in rule and re.search(rule[name], step) is not None

    start = (reference.initial, rule["kind"] != "absent_after")  # armed: the target is forbidden now
    level, seen, length = [start], {start}, 1
    while level:
        following = []
        for state, armed in level:
            for name, (next_state, output) in reference.table[state].items():
                step = f"{name} / {output}"
                if armed and matches("target", step):
                    return length
                after = armed
                if rule["kind"] == "requires":  # a step that is both satisfies the rule
                    after = not matches("requires", step) and (armed or matches("reset", step))
                elif rule["kind"] == "absent_after":  # a step that is both releases
                    after = not matches("release", step) and (armed or matches("trigger", step))
                if (next_state, after) not in seen:
                    seen.add((next_state, after))
                    following.append((next_state, after))
        level, length = following, length + 1
    return None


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
        shortest = violation(reference, rule)
        assert result["holds"] == (shortest is None), rule
        if shortest is None:
            continue
        witness = result["witness"]
        assert len(witness["word"]) == shortest
        outputs_seen = [step["output"] for step in witness["steps"]]
        assert outputs_seen == reference.outputs(witness["word"])
        replayed = await session.get("run_word", candidate=witness["candidate"])
        assert [run["observed"] for run in replayed["runs"]] == [outputs_seen]
        if "decision" not in witness:
            assert replayed["status"] == "reproduced"
            assert (await session.get("record_finding", candidate_id=witness["candidate"]))["kind"] == "finding"


async def check_comparison(case, job_id, reference):
    """Learn the other machine too, and compare the two models as the reference machines compare."""
    await case.session.get("load_adapter", path=case.path("other.py"))
    other_id, _, other = await case.learn("other.py")
    result = await case.session.get("check_model", kind="equivalent", job_id=job_id, other_job=other_id)
    shortest = difference(reference.only(result["shared_inputs"]), other.only(result["shared_inputs"]))
    assert result["equivalent"] == (shortest is None)
    words = [([*context["word"], entry["input"]], entry) for context in result["contexts"]
             for entry in context["differ"]]
    assert not words or len(words[0][0]) == len(shortest)
    for word, entry in words:
        assert (entry["output_a"], entry["output_b"]) == (reference.outputs(word)[-1], other.outputs(word)[-1])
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
        await session.get("load_adapter", path=case.path(file), validate=case.rng.random() < 0.5)
        await session.get("set_mapper", path=case.path(case.mapper))
        await case.split()
        for _ in range(case.rng.randint(0, 3)):
            await case.disturb(file)
        job_id, model, reference = await case.learn(file)
        await check_queries(case, job_id, model, reference)
        await check_properties(case, job_id, reference)
        verified = await session.get("start_learning", verify=job_id, oracle={"kind": "scenarios"})
        assert verified["status"] == "verified" and verified["system_queries"] == 0
        await check_comparison(case, job_id, reference)
        await session.restart()
        assert learned(await session.get("get_hypothesis", job_id=job_id, format="json")) == model


def test_random_machines_are_learned_and_every_answer_matches_them(seeds):
    # Learn a generated machine per seed after a random history, and compare the model, the queries on it, the
    # properties, their replays and the comparison with a second machine to the generated ones.
    run_seeds(scenario, seeds)
