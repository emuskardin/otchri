"""Random sequences of MCP calls, switches on the target and restarts, with what Otchri promises checked after each."""

import random
import re

from live_session import CHANGES, LiveSession, changed
from random_target import OUTPUT_MAPPERS, Target
from seeds import run_seeds

TIMEOUT = 5  # seconds a worker may take to answer
LENGTH = 40  # calls in a session, after its setup
INPUT_MAPPERS = ("base.py", "same.py", "other.py", "wider.py", "narrow.py")
CATEGORIES = ("bug", "underspecification", "intended", "abstraction_error", "unclear")
BUDGET = {"max_queries": "queries", "max_steps": "steps", "max_wall_s": "wall_s"}


class Session:
    """A session and the notes a careful user would keep: enough to say what each answer and state must be."""

    def __init__(self, seed, folder):
        """:param seed: Seed of the target.
        :param folder: Directory to create for the files and the project."""
        folder.mkdir()
        self.target = Target(random.Random(seed), folder, max_states=4)
        self.live = LiveSession(folder / "project", timeout=TIMEOUT)
        self.output_mappers: dict[str, str] = {}  # output mapper ID -> file name
        self.groups: dict[str, dict] = {}  # input mapper ID -> its groups when it was last current
        self.judged: dict[str, tuple[str, str]] = {}  # suspected bug ID -> its category and reason
        self.same_as: dict[str, str] = {}  # suspected bug ID -> the one whose judgment it follows
        self.checked: set[str] = set()  # suspected bugs known to be what the machine does
        self.faults: set[str] = set()  # `input_mapper` and `output_mapper` while they fail

    def path(self, file):
        """:return: The path of a target file, as a tool takes it."""
        return str(self.target.folder / file)

    async def play(self, steps):
        """Make every call and check the rules after each.

        :param steps: Operations by name, each with the seed of its own choices.
        """
        async with self.live:
            self.now, self.used = await self.live.state(), self.live.used
            for name, seed in steps:
                tool, arguments = OPERATIONS[name][1](self, random.Random(seed))
                if tool == "switch":
                    self.live.calls.append(f"switch {arguments}")
                    self.target.switch(*arguments)
                    (self.faults.add if len(arguments) > 1 else self.faults.discard)(arguments[0])
                elif tool == "restart":
                    evidence = None if "output_mapper" in self.faults else await self.live.evidence()
                    await self.live.restart()
                    moved = changed(self.now, await self.live.state())
                    assert not moved, moved
                    assert self.live.used == self.used, (self.used, self.live.used)
                    again = evidence and await self.live.evidence()
                    assert again == evidence, (evidence, again)
                else:
                    reply = await self.live.call(tool, **arguments)
                    before, self.now = self.now, await self.live.state()
                    used, self.used = self.used, self.live.used
                    self.check(tool, arguments, reply, before, used)

    # -- what must hold after a call ---------------------------------------------------------------------------
    def check(self, tool, arguments, reply, before, used):
        """Check a reply and the state after it.

        :param tool: Tool called.
        :param arguments: Its arguments.
        :param reply: What it answered.
        :param before: State before the call.
        :param used: Budget used before the call.
        """
        now = self.now
        # a call changes only what it is for, and nothing at all when it ends in an error
        moved = changed(before, now)
        assert moved.keys() <= (CHANGES.get(tool, set()) if reply.ok else set()), (moved, reply.text[:400])
        for limit, unit in BUDGET.items():  # the budget is never exceeded, except by what was used before it was set
            if limit in now["limits"] and unit != "wall_s":
                assert self.used[unit] <= max(now["limits"][limit], used[unit])
        follow = getattr(self, f"after_{tool}", None)
        if follow is not None:
            follow(arguments, reply, before, used)
        if now["input_mapper"]:
            self.groups[now["input_mapper"]] = now["groups"]
        self.check_suspected_bugs()

    def check_suspected_bugs(self):
        """The machine does what a suspected bug says, and only a judgment gives it a category."""
        for bug in self.now["suspected_bugs"]:
            bug_id = bug["id"]
            if bug_id not in self.checked:
                for query in self.live.project.suspected_bugs.get(bug_id)["queries"]:
                    given = [step or {} for step in query.get("values") or [None] * len(query["steps"])]
                    steps = [
                        (action, combo | value) for (action, combo), value in zip(query["steps"], given, strict=True)
                    ]
                    possible = self.possible(
                        query["input_mapper_id"], query["output_mapper_id"], steps, len(query["outputs"])
                    )
                    assert query["outputs"] in possible, f"the machine never does {query}"
                self.checked.add(bug_id)
            original = bug_id
            while original in self.same_as:
                original = self.same_as[original]
            assert (bug["category"], bug.get("reason")) == self.judged.get(original, (None, None)), bug
            assert bug.get("same_as") == self.same_as.get(bug_id)

    def possible(self, input_mapper_id, output_mapper_id, steps, length):
        """What an input mapper version can answer to concrete steps, with the target changed and not.

        :param input_mapper_id: Input mapper version.
        :param output_mapper_id: Output mapper version.
        :param steps: Action and class or value by parameter, per step.
        :param length: Steps that were answered.
        :return: The mapped outputs of both machines.
        """
        classes, mapping = self.target.classes, OUTPUT_MAPPERS[self.output_mappers[output_mapper_id]][1]
        letters = [classes.get(given["kind"], classes["a"]) if action == "send" else action for action, given in steps]
        return [[mapping.get(output) for output in machine.outputs(letters[:length])]
                for machine in self.target.machines]

    def after_check_model(self, arguments, reply, before, used):
        """A verdict says what the system showed of the violations in the model."""
        if not reply.ok:
            return
        places = self.check_places(arguments, reply)
        if arguments["kind"] == "never":
            saved = sum("suspected_bug" in place for place in places) + sum(reply.data.get("judged", {}).values())
            outdated = reply.data.get("not_seen_last_time", [])  # the system did not do these when they were last sent
            marked = {bug["id"] for bug in self.now["suspected_bugs"] if bug.get("not_seen_last_time")}
            assert set(outdated) <= marked
            assert not marked & {place.get("suspected_bug") for place in places} - set(outdated)
            shown = saved > len(outdated)
            assert reply.data["holds"] == (True if "found" not in reply.data else False if shown else None)

    def after_compare_models(self, arguments, reply, before, used):
        """Models are equivalent when no difference is to judge or judged."""
        if reply.ok:
            self.check_places(arguments, reply)
            assert reply.data["equivalent"] == (not reply.data["to_judge"] and "judged" not in reply.data)
            assert all(len(group["answers"]) > 1 for group in reply.data["found"])

    def check_places(self, arguments, reply):
        """What a check lists is to judge, listed once, and counted.

        :param arguments: The arguments of the call.
        :param reply: The reply.
        :return: The listed places.
        """
        places = [place for group in reply.data.get("found", []) for place in group["places"]]
        if "to_judge" in reply.data:
            assert len(places) == min(reply.data["to_judge"], arguments["limit"])
        categories = {bug["id"]: bug["category"] for bug in self.now["suspected_bugs"]}
        listed = [place["suspected_bug"] for place in places if "suspected_bug" in place]
        assert len(set(listed)) == len(listed) and all(categories[bug_id] is None for bug_id in listed)
        self.check_outcomes(places)
        return places

    def check_outcomes(self, outcomes):
        """What a check found is a suspected bug, an error of the model, or could not be sent for a reason."""
        experiments = {experiment["experiment_id"]: experiment for experiment in self.now["experiments"]}
        for outcome in outcomes:
            (kind,) = {"suspected_bug", "model_error", "not_confirmed"} & outcome.keys()
            if kind == "model_error":  # the machine gives the observed outputs, and not the predicted ones
                error = outcome["model_error"]
                experiment = experiments[error["experiment_id"]]
                steps = [
                    (action, {"kind": given.removeprefix("kind=").rstrip(")")})
                    for action, _, given in (step.partition("(") for step in error["sent"])
                ]
                possible = self.possible(
                    experiment["input_mapper_id"], experiment["output_mapper_id"], steps, len(steps)
                )
                assert error["observed"] in possible and error["observed"] != error["predicted"]
            elif kind == "not_confirmed" and not self.faults and not self.now["limits"]:
                assert re.search("same input mapper version|same raw observations", outcome["not_confirmed"]), outcome

    def after_set_budget(self, arguments, reply, before, used):
        """Only a limit that was given changes: null removes it, and a negative one is refused."""
        assert reply.ok == all(value is None or value >= 0 for value in arguments.values()), reply.text
        if reply.ok:
            wanted = before["limits"] | arguments
            assert self.now["limits"] == {name: value for name, value in wanted.items() if value is not None}

    def after_set_input_mapper(self, arguments, reply, before, used):
        """A file that loads is current afterwards, whatever else fails, with the groups it had before."""
        file = arguments["path"].rsplit("/", 1)[-1]
        parent = arguments.get("same_as")
        fine = file in INPUT_MAPPERS and (parent is None or (parent in before["versions"] and arguments["sample"] > 0))
        assert reply.ok == fine, reply.text
        if reply.ok:
            aid = reply.data["input_mapper_id"]
            assert self.now["input_mapper"] == aid and self.live.files[aid] == file
            assert self.now["groups"] == self.groups.get(aid, self.now["groups"])  # none noted: loaded by a batch

    def after_set_output_mapper(self, arguments, reply, before, used):
        """An output mapper file that loads is current afterwards, even when it fails on stored observations."""
        file = arguments["path"].rsplit("/", 1)[-1]
        assert reply.ok == (file in OUTPUT_MAPPERS), reply.text
        if reply.ok:
            self.output_mappers[reply.data["output_mapper_id"]] = file
            assert self.now["output_mapper"] == reply.data["output_mapper_id"]

    def after_input_partitioning(self, arguments, reply, before, used):
        """The reply lists the inputs that are current afterwards."""
        if reply.ok:
            assert self.now["inputs"] == sorted(reply.data["inputs"])

    def after_query_sul(self, arguments, reply, before, used):
        """A word gives the outputs of the machine."""
        if "suspected_bug" in arguments:
            if reply.ok:
                self.after_sending_again(arguments["suspected_bug"], reply, before)
            return
        word, limits = arguments["inputs"], before["limits"]
        if "unknown" in word or not before["input_mapper"]:
            assert not reply.ok
            return
        fits = (used["queries"] + 1 <= limits.get("max_queries", used["queries"] + 1)
                and used["steps"] + len(word) <= limits.get("max_steps", used["steps"] + len(word))
                and limits.get("max_wall_s") != 0)
        assert reply.ok == fits, reply.text
        if reply.ok:
            assert reply.data["status"] == "complete" or "input_mapper" in self.faults, reply.text
            steps = reply.data["steps"]
            letters = [self.target.letter(step["input"].split("[")[0], step.get("params")) for step in steps]
            outputs = self.target.machine(self.live.files[before["input_mapper"]]).outputs(letters)
            mapping = OUTPUT_MAPPERS[self.output_mappers[before["output_mapper"]]][1] if before["output_mapper"] else {}
            for step, output in zip(steps, outputs, strict=True):
                if "output" in step:
                    assert step["output"] == mapping[output]
                else:  # no output mapper, or one that fails on this query
                    assert step["raw"]["output"] == output

    def after_sending_again(self, bug_id, reply, before):
        """Sending a suspected bug again counts whether the system did it, and keeps the category."""
        bug = next(bug for bug in before["suspected_bugs"] if bug["id"] == bug_id)
        # a suspected bug from fuzzing can expect its query to fail
        matches = all(query["observed"] == query["expected"] and ("error" in query) == bool(expected.get("error"))
                      for query, expected in zip(reply.data["queries"], bug["queries"], strict=True))
        if reply.data["matches"] is None:  # a query failed before it could show it: nothing is counted
            assert any("error" in query and len(query["observed"]) < len(query["expected"])
                       for query in reply.data["queries"]), reply.text
            assert reply.data["seen"] == bug["seen"]
            return
        assert reply.data["matches"] == matches, reply.text
        assert reply.data["category"] == bug["category"]
        shown, sent = (int(word) for word in bug["seen"].split() if word.isdigit())
        assert reply.data["seen"] == f"{shown + matches} of {sent + 1} times"

    def after_judge_suspected_bug(self, arguments, reply, before, used):
        """A judgment that makes sense is saved for every suspected bug it names, and says what is left."""
        ids, same_as, category = arguments.get("suspected_bug"), arguments.get("same_as"), arguments.get("category")
        if ids is not None:
            ids = [ids] if isinstance(ids, str) else ids
            assert reply.ok == self.makes_sense(ids, category, same_as, before), reply.text
        if not reply.ok:
            return
        ids = ids or reply.data["judged"]
        for bug_id in ids:
            if same_as is not None:
                self.same_as[bug_id] = same_as
            else:
                self.judged[bug_id] = category, arguments["reason"]
                self.same_as.pop(bug_id, None)
        assert reply.data["to_judge"] == sum(bug["category"] is None for bug in self.now["suspected_bugs"])

    def makes_sense(self, ids, category, same_as, before):
        """:return: Whether suspected bugs can get a category, or the judgment of another one."""
        categories = {bug["id"]: bug["category"] for bug in before["suspected_bugs"]}
        if not set(ids) <= categories.keys():
            return False
        if same_as is None:
            return category in CATEGORIES
        followed = [same_as]
        while followed[-1] in self.same_as:
            followed.append(self.same_as[followed[-1]])
        return category is None and categories.get(same_as) is not None and not set(followed) & set(ids)

    def after_start_learning(self, arguments, reply, before, used):
        """Only an experiment that asked the system verifies a model, on the input mapper version the model is from."""
        if "verify" not in arguments or not reply.ok:
            return
        versions = {row["experiment_id"]: row["input_mapper_id"] for row in self.now["experiments"]}
        if isinstance(arguments["verify"], str):
            if reply.data["status"] in ("verified", "not_tested"):
                assert (reply.data["status"] == "verified") == (reply.data["system_queries"] > 0), reply.text
            assert versions[reply.data["experiment_id"]] == versions[arguments["verify"]] == self.now["input_mapper"]
            return
        assert ("input_mapper_loaded" in reply.data) == (self.now["input_mapper"] != before["input_mapper"]), reply.text
        assert {row["verify"] for row in reply.data["experiments"]} == set(arguments["verify"])
        ran = [row for row in reply.data["experiments"] if "experiment_id" in row]
        assert all(versions[row["experiment_id"]] == versions[row["verify"]] for row in ran), reply.text
        assert "error" in reply.data or len(ran) == len(reply.data["experiments"])


# -- the operations: each draws a tool and its arguments from what the session has now -----------------------------
def some(rng, known, other):
    """Mostly something that exists, sometimes something that does not."""
    return rng.choice(known) if known and rng.random() < 0.9 else other


def maybe(rng, chance, **values):
    """Each argument with the same chance of being given."""
    return {name: value for name, value in values.items() if rng.random() < chance}


def word_of(session, rng, longest):
    """A random word over the current inputs, now and then with one that does not exist."""
    inputs = session.now["inputs"] or ["left"]
    word = rng.choices(inputs, k=rng.randint(1, longest))
    return [*word, "unknown"] if rng.random() < 0.05 else word


def set_input_mapper(session, rng):
    arguments = {
        "path": session.path(some(rng, INPUT_MAPPERS, "broken_input_mapper.py")),
        "validate": rng.random() < 0.5,
    }
    if rng.random() < 0.5:
        arguments |= {"same_as": some(rng, list(session.now["versions"]), "ad_unknown"),
                      "sample": rng.choice([0, 1, 2, 20])}
    return "set_input_mapper", arguments


def set_output_mapper(session, rng):
    return "set_output_mapper", {"path": session.path(some(rng, list(OUTPUT_MAPPERS), "broken_output_mapper.py"))}


def input_partitioning(session, rng):
    groups = [name for name in session.now["inputs"] if name.startswith("send[")]
    if rng.random() < 0.5 and len(groups) > 1:
        arguments = {"merge": rng.sample(groups, k=rng.randint(2, len(groups)))}
        return "input_partitioning", arguments | maybe(rng, 0.3, name="joined")
    arguments = {"split": some(rng, ["send", *groups], "left")}
    if rng.random() < 0.5:
        arguments["groups"] = {"one": [{"kind": "a"}], "two": [{"kind": "b"}, {"kind": rng.choice("cb")}]}
    return "input_partitioning", arguments


def query_sul(session, rng):
    return "query_sul", {"inputs": word_of(session, rng, 5)}


def send_again(session, rng):
    return "query_sul", {"suspected_bug": some(rng, [c["id"] for c in session.now["suspected_bugs"]], "b99")}


def set_budget(session, rng):
    used = session.used
    return "set_budget", maybe(rng, 0.5, max_queries=rng.choice([None, None, used["queries"] + rng.randint(0, 9), -1]),
                               max_steps=rng.choice([None, None, used["steps"] + rng.randint(0, 30)]),
                               max_wall_s=rng.choice([None, None, 0, 1000]))


def judge_suspected_bug(session, rng):
    known = [bug["id"] for bug in session.now["suspected_bugs"]]
    arguments = {"reason": f"reason {rng.randint(0, 9)}"} | maybe(rng, 0.3, title=f"title {rng.randint(0, 9)}")
    if rng.random() < 0.1:
        arguments["query_id"] = rng.randint(1, 60)
    elif known and rng.random() < 0.3:
        arguments["suspected_bug"] = rng.sample(known, k=rng.randint(1, len(known)))
    else:
        arguments["suspected_bug"] = some(rng, known, "b99")
    if rng.random() < 0.3:
        arguments["same_as"] = some(rng, known, "b99")
    if "same_as" not in arguments or rng.random() < 0.1:
        arguments["category"] = some(rng, CATEGORIES, "rumour")
    return "judge_suspected_bug", arguments


def propose_scenarios(session, rng):
    words = [word_of(session, rng, 5) for _ in range(rng.randint(1, 2))]
    return "propose_scenarios", {"scenarios": [{"inputs": word} for word in words]}


def experiment_of(session, rng):
    """An experiment, the latest by default."""
    return maybe(rng, 0.6,
                 experiment_id=some(rng, [experiment["experiment_id"] for experiment in session.now["experiments"]],
                                    "experiment_unknown"))


def start_learning(session, rng):
    inputs = session.now["inputs"] or ["left"]
    arguments = {"algorithm": rng.choice(["kv", "lsharp"]), "oracle": {"walks_per_state": rng.randint(0, 2)}}
    match rng.randint(0, 6):
        case 0:
            arguments |= {"verify": experiment_of(session, random.Random(0)).get("experiment_id", "experiment_unknown")}
        case 6:
            known = [experiment["experiment_id"] for experiment in session.now["experiments"]]
            arguments |= {"verify": [some(rng, known, "experiment_unknown") for _ in range(rng.randint(1, 3))]}
        case 1:
            arguments |= {"input_mappers": [{"path": session.path(rng.choice(INPUT_MAPPERS))} for _ in range(2)]}
        case 2:
            arguments |= {"alphabet": rng.sample(inputs, k=rng.randint(1, len(inputs)))}
        case _:
            arguments |= {"checks": {"properties": [{"kind": "never", "target": event(session, rng)}]}}
    return "start_learning", arguments


def event(session, rng):
    """A pattern for check_model: few of them, so that checks find the same suspected bugs again."""
    return rng.choice(["^left / ", "^right / ", " / (low|LOW)$", " / (high|HIGH|other)$"])


def check_model(session, rng):
    arguments = {"limit": 2} | experiment_of(session, rng)
    if rng.random() < 0.3:
        return "check_model", {"kind": "suspicious", "error": "high|HIGH|other"} | arguments
    return "check_model", {"kind": "never", "target": event(session, rng)} | arguments


def compare_models(session, rng):
    experiments = [experiment["experiment_id"] for experiment in session.now["experiments"]]
    chosen = [some(rng, experiments, "experiment_unknown") for _ in range(rng.randint(2, 3))]
    return "compare_models", {"experiment_ids": chosen, "limit": 2}


def probe(session, rng):
    if rng.random() < 0.5:
        return "probe", {"kind": "volatility", "inputs": word_of(session, rng, 3), "repeats": 2}
    return "probe", {"kind": "params", "input": some(rng, ["send"], "left"), "suffixes": [word_of(session, rng, 2)]}


def fuzz_values(session, rng):
    return "fuzz_values", {"mutations": ["empty"], "values": {"kind": ["a", "z"]},
                           "max_queries": 6} | experiment_of(session, rng)


def read(session, rng):
    """A tool that only reads: it must change nothing."""
    experiment = experiment_of(session, rng)
    return rng.choice([("observations", {}), ("queries", {}), ("queries", {"query_id": rng.randint(1, 60)}),
                       ("experiment_status", experiment | {"verbose": True}), ("get_hypothesis", experiment),
                       ("query_model", experiment | {"kind": "predict", "inputs": word_of(session, rng, 4)}),
                       ("diagnose_growth", experiment | {"confirm": False}), ("diagnose_growth", experiment),
                       ("stop_experiment", experiment)])


def switch(session, rng):
    """Break the target or the output mapper, let the target behave like the other machine, or undo one of them."""
    name = rng.choice(["input_mapper", "output_mapper", "changed", "changed"])
    if (session.target.switches / name).exists():
        return "switch", (name,)
    return "switch", (name, f"{rng.choice(['raises', 'exits'])} {rng.randint(0, 5)}")


OPERATIONS = {  # how often each is drawn, and how
    "set_input_mapper": (4, set_input_mapper), "set_output_mapper": (3, set_output_mapper),
    "input_partitioning": (3, input_partitioning),
    "query_sul": (4, query_sul), "send again": (8, send_again), "set_budget": (4, set_budget),
    "judge_suspected_bug": (12, judge_suspected_bug), "propose_scenarios": (1, propose_scenarios),
    "start_learning": (4, start_learning), "check_model": (6, check_model), "compare_models": (4, compare_models),
    "probe": (1, probe),
    "fuzz_values": (1, fuzz_values), "read": (4, read), "switch": (5, switch),
    "restart": (2, lambda session, rng: ("restart", {})),
    # the setup of most sessions, so that they start with a model and its suspected bugs
    "load base": (0, lambda session, rng: ("set_input_mapper", {"path": session.path("base.py")})),
    "map plain": (0, lambda session, rng: ("set_output_mapper", {"path": session.path("plain.py")})),
    "split send": (0, lambda session, rng: ("input_partitioning", {"split": "send"})),
    "learn all": (0, lambda session, rng: ("start_learning", {"oracle": {"walks_per_state": 2}})),
    "check low": (0, lambda session, rng: ("check_model", {"kind": "never", "target": " / low$", "limit": 2})),
}
SETUP = ["load base", "map plain", "split send", "learn all", "check low"]


async def scenario(seed, folder):
    """Play a random session. One that breaks a rule is played again with fewer calls, down to those it needs.

    :param seed: Seed of every choice.
    :param folder: Existing directory.
    """
    rng = random.Random(seed)
    names = [*(SETUP if rng.random() < 0.8 else []),
             *rng.choices(list(OPERATIONS), weights=[weight for weight, _ in OPERATIONS.values()], k=LENGTH)]
    steps = [(name, rng.random()) for name in names]
    failure = await broken_rule(seed, folder / "session", steps)
    if failure is None:
        return
    place = origin(failure)
    size = len(steps) // 2
    while size:
        for start in range(len(steps) - size, -1, -size):
            fewer = steps[:start] + steps[start + size:]
            found = await broken_rule(seed, folder / f"{len(steps)}_{size}_{start}", fewer)
            if found is not None and origin(found) == place:
                steps, failure = fewer, found
        size //= 2
    raise failure


async def broken_rule(seed, folder, steps):
    """:return: The exception that playing the steps raised, or None."""
    try:
        await Session(seed, folder).play(steps)
    except Exception as exc:
        return exc
    return None


def origin(exc):
    """:return: The kind of an exception and the line of this file it came through last."""
    lines, trace = [], exc.__traceback__
    while trace is not None:
        if trace.tb_frame.f_code.co_filename == __file__:
            lines.append(trace.tb_lineno)
        trace = trace.tb_next
    return type(exc), lines[-1]


def test_random_sessions_keep_every_promise(seeds):
    # Play a random session per seed against a generated target and check the rules of Session after every call.
    run_seeds(scenario, seeds)
