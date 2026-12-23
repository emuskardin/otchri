"""Random sequences of MCP calls, switches on the target and restarts, with what Otchri promises checked after each."""

import random

from live_session import CHANGES, LiveSession, changed
from random_target import MAPPERS, Target
from seeds import run_seeds

TIMEOUT = 5  # seconds a worker may take to answer
LENGTH = 40  # calls in a session, after its setup
ADAPTERS = ("base.py", "same.py", "other.py", "wider.py", "narrow.py")
BUDGET = {"max_queries": "queries", "max_steps": "steps", "max_wall_s": "wall_s"}


class Session:
    """A session and the notes a careful user would keep: enough to say what each answer and state must be."""

    def __init__(self, seed, folder):
        """:param seed: Seed of the target.
        :param folder: Directory to create for the files and the project."""
        folder.mkdir()
        self.target = Target(random.Random(seed), folder, max_states=4)
        self.live = LiveSession(folder / "project", timeout=TIMEOUT)
        self.mappers: dict[str, str] = {}  # mapper ID -> file name
        self.groups: dict[str, dict] = {}  # adapter ID -> its groups when it was last current
        self.links: dict[str, set[str]] = {}  # entry ID -> candidates it was recorded from
        self.shown: set[str] = set()  # candidates that a run has shown
        self.faults: set[str] = set()  # `adapter` and `mapper` while they fail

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
                    evidence = None if "mapper" in self.faults else await self.live.evidence()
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
        if now["adapter"]:
            self.groups[now["adapter"]] = now["groups"]
        self.check_decisions()

    def check_decisions(self):
        """Findings rest on runs, and the status of a candidate follows the entries recorded from it."""
        kinds = {entry["id"]: entry["kind"] for entry in self.now["findings"]}
        for entry, candidates in self.links.items():
            assert kinds[entry] != "finding" or not candidates or candidates & self.shown, f"no run has shown {entry}"
        for candidate in self.now["candidates"]:
            cid, status = candidate["id"], candidate["status"]
            entries = [entry for entry, linked in self.links.items() if cid in linked]
            standing = [entry for entry in entries if kinds[entry] != "retracted"]
            assert (status == "recorded") == bool(standing), f"{cid} is {status}, its standing entries: {standing}"
            if standing:
                assert candidate["finding"] in standing
            elif entries:
                assert status == "dismissed", f"{cid} is {status}, and every entry from it is retracted"
            assert status != "reproduced" or cid in self.shown
            assert status not in ("open", "not_reproduced") or cid not in self.shown

    def after_set_budget(self, arguments, reply, before, used):
        """Only a limit that was given changes: null removes it, and a negative one is refused."""
        assert reply.ok == all(value is None or value >= 0 for value in arguments.values()), reply.text
        if reply.ok:
            wanted = before["limits"] | arguments
            assert self.now["limits"] == {name: value for name, value in wanted.items() if value is not None}

    def after_set_input_adapter(self, arguments, reply, before, used):
        """A file that loads is current afterwards, whatever else fails, with the groups it had before."""
        file = arguments["path"].rsplit("/", 1)[-1]
        parent = arguments.get("same_as")
        fine = file in ADAPTERS and (parent is None or (parent in before["versions"] and arguments["sample"] > 0))
        assert reply.ok == fine, reply.text
        if reply.ok:
            aid = reply.data["adapter_id"]
            assert self.now["adapter"] == aid and self.live.files[aid] == file
            assert self.now["groups"] == self.groups.get(aid, self.now["groups"])  # none noted: loaded by a batch

    def after_set_output_mapper(self, arguments, reply, before, used):
        """A mapper file that loads is current afterwards, even when it fails on stored observations."""
        file = arguments["path"].rsplit("/", 1)[-1]
        assert reply.ok == (file in MAPPERS), reply.text
        if reply.ok:
            self.mappers[reply.data["mapper_id"]] = file
            assert self.now["mapper"] == reply.data["mapper_id"]

    def after_input_partitioning(self, arguments, reply, before, used):
        """The reply lists the inputs that are current afterwards."""
        if reply.ok:
            assert self.now["inputs"] == sorted(reply.data["inputs"])

    def after_run_word(self, arguments, reply, before, used):
        """A word gives the outputs of the machine, and a replay says whether this run showed the candidate."""
        if "candidate" in arguments:
            if reply.ok:
                self.after_replay(arguments["candidate"], reply, before)
            return
        word, limits = arguments["inputs"], before["limits"]
        if "unknown" in word or not before["adapter"]:
            assert not reply.ok
            return
        fits = (used["queries"] + 1 <= limits.get("max_queries", used["queries"] + 1)
                and used["steps"] + len(word) <= limits.get("max_steps", used["steps"] + len(word))
                and limits.get("max_wall_s") != 0)
        assert reply.ok == fits, reply.text
        if reply.ok:
            assert reply.data["status"] == "complete" or "adapter" in self.faults, reply.text
            steps = reply.data["steps"]
            letters = [self.target.letter(step["input"].split("[")[0], step.get("params")) for step in steps]
            outputs = self.target.machine(self.live.files[before["adapter"]]).outputs(letters)
            mapping = MAPPERS[self.mappers[before["mapper"]]][1] if before["mapper"] else {}
            for step, output in zip(steps, outputs, strict=True):
                if "output" in step:
                    assert step["output"] == mapping[output]
                else:  # no mapper, or one that fails on this run
                    assert step["raw"]["output"] == output

    def after_replay(self, cid, reply, before):
        """A replay reports this run, keeps a decision, and moves an undecided candidate by what it saw."""
        candidate = next(c for c in before["candidates"] if c["id"] == cid)
        # a candidate from fuzzing can expect its run to fail
        matched = all(run["observed"] == run["expected"] and ("error" in run) == bool(expected.get("error"))
                      for run, expected in zip(reply.data["runs"], candidate["expect"], strict=True))
        if matched:
            self.shown.add(cid)
        assert reply.data.get("matches", matched) == matched, reply.text
        assert matched or "The system shows it" not in reply.data.get("next", ""), reply.text
        old = candidate["status"]
        undecided = old in ("open", "not_reproduced")
        assert reply.data["status"] == (("reproduced" if matched else "not_reproduced") if undecided else old)

    def after_record_finding(self, arguments, reply, before, used):
        """A candidate becomes a finding exactly when a run has shown it; an update keeps what it does not give."""
        given, eid = arguments.get("candidate_id"), arguments.get("id")
        known = {c["id"] for c in before["candidates"]}
        old = next((entry for entry in before["findings"] if entry["id"] == eid), None)
        if isinstance(given, str) and given in known and eid is None and arguments.get("kind") in (None, "finding"):
            assert reply.ok == (given in self.shown), reply.text
        if not reply.ok:
            return
        if "dismissed" in reply.data:
            wanted = [given] if isinstance(given, str) else given
            after = {entry["id"]: entry["kind"] for entry in self.now["findings"]}
            retracted = [entry["id"] for entry in before["findings"]
                         if entry["kind"] != "retracted" and after[entry["id"]] == "retracted"]
            assert sorted(reply.data.get("retracted_findings", [])) == sorted(retracted)
            statuses = {c["id"]: c["status"] for c in self.now["candidates"]}
            assert set(wanted) <= set(reply.data["dismissed"])
            assert all(statuses[cid] == "dismissed" for cid in reply.data["dismissed"])
            return
        entry = next(entry for entry in self.now["findings"] if entry["id"] == reply.data["id"])
        self.links.setdefault(entry["id"], set())
        if given is not None:
            self.links[entry["id"]].add(given)
        if old is not None:
            for field in {"title", "detail", "inputs", "jobs", "runs"} - set(arguments):
                if given is None:
                    assert entry.get(field) == old.get(field), f"{field} was not given"
                elif field in ("jobs", "runs"):
                    assert set(old.get(field, ())) <= set(entry.get(field, ())), f"{field} lost evidence"

    def after_start_learning(self, arguments, reply, before, used):
        """A job that finds evidence for a candidate has shown it. Only a job that asked the system verifies a model."""
        if "verify" in arguments and reply.ok and reply.data["status"] in ("verified", "not_tested"):
            assert (reply.data["status"] == "verified") == (reply.data["system_queries"] > 0), reply.text
        old = {c["id"]: c["run_ids"] for c in before["candidates"]}
        self.shown |= {c["id"] for c in self.now["candidates"] if len(c["run_ids"]) > len(old.get(c["id"], ()))}

    def after_fuzz_values(self, arguments, reply, before, used):
        """A deviation that was sent again and came back has been shown."""
        groups = [g for name in ("deviations", "errors", "other_class") for g in (reply.data or {}).get(name, ())]
        self.shown |= {g["candidate"] for g in groups if "candidate" in g and g["example"].get("reproduced")}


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


def set_input_adapter(session, rng):
    arguments = {"path": session.path(some(rng, ADAPTERS, "broken_adapter.py")), "validate": rng.random() < 0.5}
    if rng.random() < 0.5:
        arguments |= {"same_as": some(rng, list(session.now["versions"]), "ad_unknown"),
                      "sample": rng.choice([0, 1, 2, 20])}
    return "set_input_adapter", arguments


def set_output_mapper(session, rng):
    return "set_output_mapper", {"path": session.path(some(rng, list(MAPPERS), "broken_mapper.py"))}


def input_partitioning(session, rng):
    groups = [name for name in session.now["inputs"] if name.startswith("send[")]
    if rng.random() < 0.5 and len(groups) > 1:
        arguments = {"merge": rng.sample(groups, k=rng.randint(2, len(groups)))}
        return "input_partitioning", arguments | maybe(rng, 0.3, name="joined")
    arguments = {"split": some(rng, ["send", *groups], "left")}
    if rng.random() < 0.5:
        arguments["groups"] = {"one": [{"kind": "a"}], "two": [{"kind": "b"}, {"kind": rng.choice("cb")}]}
    return "input_partitioning", arguments


def run_word(session, rng):
    return "run_word", {"inputs": word_of(session, rng, 5)}


def replay(session, rng):
    return "run_word", {"candidate": some(rng, [c["id"] for c in session.now["candidates"]], "c99")}


def set_budget(session, rng):
    used = session.used
    return "set_budget", maybe(rng, 0.5, max_queries=rng.choice([None, None, used["queries"] + rng.randint(0, 9), -1]),
                               max_steps=rng.choice([None, None, used["steps"] + rng.randint(0, 30)]),
                               max_wall_s=rng.choice([None, None, 0, 1000]))


def record_finding(session, rng):
    candidates = [c["id"] for c in session.now["candidates"]]
    kind = rng.choice(["finding", "finding", "note", "question", "retracted", "retracted", "rumour"])
    arguments = maybe(rng, 0.5, kind=kind, id=some(rng, [f["id"] for f in session.now["findings"]], "f99"))
    arguments |= maybe(rng, 0.3, title=f"title {rng.randint(0, 9)}", detail=f"detail {rng.randint(0, 9)}")
    if rng.random() < 0.7:
        arguments["candidate_id"] = some(rng, candidates, "c99")
        if kind == "retracted" and rng.random() < 0.3 and candidates:
            arguments["candidate_id"] = rng.sample(candidates, k=rng.randint(1, len(candidates)))
    return "record_finding", arguments


def propose_scenarios(session, rng):
    words = [word_of(session, rng, 5) for _ in range(rng.randint(1, 2))]
    return "propose_scenarios", {"scenarios": [{"inputs": word} for word in words]}


def job_of(session, rng):
    """A job, the latest by default."""
    return maybe(rng, 0.6, job_id=some(rng, [job["job_id"] for job in session.now["jobs"]], "job_unknown"))


def start_learning(session, rng):
    inputs = session.now["inputs"] or ["left"]
    arguments = {"algorithm": rng.choice(["kv", "lsharp"]), "oracle": {"walks_per_state": rng.randint(0, 2)}}
    match rng.randint(0, 5):
        case 0:
            arguments |= {"verify": job_of(session, random.Random(0)).get("job_id", "job_unknown")}
        case 1:
            arguments |= {"adapters": [{"path": session.path(rng.choice(ADAPTERS))} for _ in range(2)]}
        case 2:
            arguments |= {"alphabet": rng.sample(inputs, k=rng.randint(1, len(inputs)))}
        case _:
            arguments |= {"checks": {"properties": [{"kind": "never", "target": event(session, rng)}]}}
    return "start_learning", arguments


def event(session, rng):
    """A pattern for check_model: few of them, so that checks find the same candidates again."""
    return rng.choice(["^left / ", "^right / ", " / (low|LOW)$", " / (high|HIGH|other)$"])


def check_model(session, rng):
    match rng.randint(0, 3):
        case 0:
            return "check_model", {"kind": "suspicious", "error": "high|HIGH|other"} | job_of(session, rng)
        case 1:
            jobs = [job["job_id"] for job in session.now["jobs"]]
            return "check_model", {"kind": "equivalent", "other_job": some(rng, jobs, "job_unknown"),
                                   "limit": 2} | job_of(session, rng)
        case _:
            return "check_model", {"kind": "never", "target": event(session, rng)} | job_of(session, rng)


def probe(session, rng):
    if rng.random() < 0.5:
        return "probe", {"kind": "volatility", "inputs": word_of(session, rng, 3), "repeats": 2}
    return "probe", {"kind": "params", "input": some(rng, ["send"], "left"), "suffixes": [word_of(session, rng, 2)]}


def fuzz_values(session, rng):
    return "fuzz_values", {"mutations": ["empty"], "values": {"kind": ["a", "z"]}, "max_runs": 6} | job_of(session, rng)


def read(session, rng):
    """A tool that only reads: it must change nothing."""
    job = job_of(session, rng)
    return rng.choice([("observations", {}), ("runs", {}), ("runs", {"run_id": rng.randint(1, 60)}),
                       ("job_status", job | {"verbose": True}), ("get_hypothesis", job),
                       ("query_model", job | {"kind": "predict", "inputs": word_of(session, rng, 4)}),
                       ("diagnose_growth", job | {"confirm": False}), ("diagnose_growth", job), ("stop_job", job)])


def switch(session, rng):
    """Break the target or the mapper, let the target behave like the other machine, or undo one of them."""
    name = rng.choice(["adapter", "mapper", "changed", "changed"])
    if (session.target.switches / name).exists():
        return "switch", (name,)
    return "switch", (name, f"{rng.choice(['raises', 'exits'])} {rng.randint(0, 5)}")


OPERATIONS = {  # how often each is drawn, and how
    "set_input_adapter": (4, set_input_adapter), "set_output_mapper": (3, set_output_mapper),
    "input_partitioning": (3, input_partitioning),
    "run_word": (4, run_word), "replay": (8, replay), "set_budget": (4, set_budget),
    "record_finding": (16, record_finding), "propose_scenarios": (1, propose_scenarios),
    "start_learning": (4, start_learning), "check_model": (6, check_model), "probe": (1, probe),
    "fuzz_values": (1, fuzz_values), "read": (4, read), "switch": (5, switch),
    "restart": (2, lambda session, rng: ("restart", {})),
    # the setup of most sessions, so that they start with a model and its candidates
    "load base": (0, lambda session, rng: ("set_input_adapter", {"path": session.path("base.py")})),
    "map plain": (0, lambda session, rng: ("set_output_mapper", {"path": session.path("plain.py")})),
    "split send": (0, lambda session, rng: ("input_partitioning", {"split": "send"})),
    "learn all": (0, lambda session, rng: ("start_learning", {"oracle": {"walks_per_state": 2}})),
    "check low": (0, lambda session, rng: ("check_model", {"kind": "never", "target": " / low$"})),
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
