"""Randomly generated Mealy machines as targets: the files that serve one, switches that break it, and the machine
itself as the reference for what every answer must be."""

import json
import os
import random
from collections import deque
from dataclasses import dataclass

from aalpy import WMethodEqOracle, generate_random_mealy_machine, generate_test_cases

OUTPUTS = ["low", "mid", "high"]
CLASSES = ("a", "b", "c")

# Input mapper and output mapper call trip() at every operation. The switch file of that name holds a kind of failure
# and how
# many operations still work; from then on each one fails, as on a target that broke, until the file is gone. Only
# `hangs` strikes once, since each time costs the test a timeout.
TRIP = '''
import os, time
from pathlib import Path

SWITCHES = Path(os.environ["TARGET_SWITCHES"])

def trip(name):
    plan = SWITCHES / name
    if not plan.exists():
        return
    kind, left = plan.read_text().split()
    if int(left):
        plan.write_text(f"{kind} {int(left) - 1}")
        return
    (SWITCHES / "fired").touch()
    if kind == "exits":
        os._exit(1)
    if kind == "hangs":
        plan.unlink()
        time.sleep(60)
    raise RuntimeError("tripped")
'''
# `changed` is a second behaviour, which the target shows while the switch of that name exists
INPUT_MAPPER = TRIP + '''
import uuid
from otchri.input_mapper import InputMapper, action

MACHINE = @MACHINE@
CHANGED = @CHANGED@
CLASSES = @CLASSES@

class Served(InputMapper):
    def reset(self):
        trip("input_mapper")
        self.machine = CHANGED if (SWITCHES / "changed").exists() else MACHINE
        self.state = self.machine["initial"]

    def _go(self, letter):
        trip("input_mapper")
        self.state, output = self.machine["table"][self.state][letter]
        return {"output": output, "request": uuid.uuid4().hex}

    @action
    def left(self):
        return self._go("left")

    @action
    def right(self):
        return self._go("right")

    @action(params={"kind": {"a": "a", "b": "b", "c": "c"}})
    def send(self, kind):
        return self._go(CLASSES.get(kind, CLASSES["a"]))  # a value of no class, from fuzzing, acts like a
'''
WIDER = '''
    @action
    def noop(self):
        return self._go("noop")
'''
OUTPUT_MAPPER = TRIP + '''
def abstract(raw):
    trip("output_mapper")
    return @ABSTRACT@
'''
# each output mapper's expression, and the same mapping for the reference; `partial` fails on one output
OUTPUT_MAPPERS = {
    "plain.py": ("raw['output']", {"low": "low", "mid": "mid", "high": "high"}),
    "upper.py": ("raw['output'].upper()", {"low": "LOW", "mid": "MID", "high": "HIGH"}),
    "merged.py": ("{'low': 'low'}.get(raw['output'], 'other')", {"low": "low", "mid": "other", "high": "other"}),
    "partial.py": ("{'low': 'low', 'mid': 'mid'}[raw['output']]", {"low": "low", "mid": "mid"}),
}
BROKEN = "raise RuntimeError('cannot load')\n"


@dataclass(frozen=True)
class Machine:
    """A deterministic Mealy machine over letters: ``table[state][letter]`` is the next state and the output."""

    initial: str
    table: dict

    def outputs(self, letters, start=None):
        """The outputs for a word.

        :param letters: Input letters from the start state.
        :param start: State to start from, or None for the initial one.
        :return: One output per letter.
        """
        state, out = start or self.initial, []
        for letter in letters:
            state, output = self.table[state][letter]
            out.append(output)
        return out

    def seen_as(self, inputs, mapping):
        """The machine at another level of abstraction.

        :param inputs: The letter each abstract input stands for.
        :param mapping: The output symbol of each output.
        :return: The machine over the abstract inputs and output symbols.
        """
        return Machine(self.initial, {state: {name: (row[letter][0], mapping[row[letter][1]])
                                              for name, letter in inputs.items()} for state, row in self.table.items()})

    def only(self, inputs):
        """:param inputs: Inputs to keep.
        :return: The machine over those inputs alone."""
        return Machine(self.initial, {state: {name: row[name] for name in inputs} for state, row in self.table.items()})

    def states(self):
        """:return: Each state with the first one that behaves the same: a learned model has one state for both."""
        first = {}
        for state in self.table:
            first[state] = next((other for other in first if first[other] == other
                                 and difference(self, self, start=state, other_start=other) is None), state)
        return first

    def after(self, word):
        """:param word: Input letters.
        :return: The state a word from the initial state ends in."""
        state = self.initial
        for letter in word:
            state = self.table[state][letter][0]
        return state

    def shortest(self, wanted):
        """Search the machine breadth first.

        :param wanted: Predicate on an output.
        :return: Length of the shortest word whose last output is wanted, or None.
        """
        queue, seen = deque([(self.initial, 1)]), {self.initial}
        while queue:
            state, length = queue.popleft()
            for following, output in self.table[state].values():
                if wanted(output):
                    return length
                if following not in seen:
                    seen.add(following)
                    queue.append((following, length + 1))
        return None


def learned(model):
    """Read a model as ``get_hypothesis(format='json')`` returns it.

    :param model: The serialized model.
    :return: The machine.
    """
    table = {state["id"]: {} for state in model["states"]}
    for edge in model["transitions"]:
        assert edge["input"] not in table[edge["src"]], f"two transitions for {edge['input']} in {edge['src']}"
        table[edge["src"]][edge["input"]] = (edge["dst"], edge["output"])
    return Machine(model["initial"], table)


def difference(one, other, *, start=None, other_start=None):
    """Compare two machines on every word, by walking the pairs of states they reach together.

    :param one: First machine.
    :param other: Second machine, over the same inputs.
    :param start: State of the first to start from, or None for its initial one.
    :param other_start: The same for the second.
    :return: A shortest word they answer differently, or None when they are equivalent.
    """
    first = (start or one.initial, other_start or other.initial)
    queue, seen = deque([(first, ())]), {first}
    while queue:
        (a, b), word = queue.popleft()
        assert one.table[a].keys() == other.table[b].keys(), f"inputs differ after {word}"
        for letter in one.table[a]:
            (next_a, out_a), (next_b, out_b) = one.table[a][letter], other.table[b][letter]
            if out_a != out_b:
                return (*word, letter)
            if (next_a, next_b) not in seen:
                seen.add((next_a, next_b))
                queue.append(((next_a, next_b), (*word, letter)))
    return None


class Target:
    """Two random machines over the same inputs, served by input mapper files that a test loads."""

    def __init__(self, rng, folder, *, max_states):
        """Generate the machines and write the files.

        :param rng: Source of every choice.
        :param folder: Existing directory for the files.
        :param max_states: Most states of a machine.
        """
        self.folder = folder
        self.use_switches(folder / "switches")
        kinds = [f"s{i}" for i in range(rng.randint(1, len(CLASSES)))]
        # every letter gets a class; with fewer letters than classes, some classes behave alike
        letters = [*kinds, *(rng.choice(kinds) for _ in CLASSES[len(kinds):])]
        rng.shuffle(letters)
        self.classes = dict(zip(CLASSES, letters, strict=True))
        self.letters = ["left", "right", *kinds]
        self.machines = [self._machine(rng, rng.randint(2, max_states)) for _ in range(2)]
        one, other = self.machines
        base = self._input_mapper(one, other)
        files = {"base.py": base, "same.py": base + "# a revision that behaves the same\n",
                 "other.py": self._input_mapper(other, one), "wider.py": base + WIDER,
                 "narrow.py": base.replace("    @action\n    def right(self):", "    def right(self):"),
                 "broken_input_mapper.py": BROKEN, "broken_output_mapper.py": BROKEN}
        for name, (expression, _) in OUTPUT_MAPPERS.items():
            files[name] = self._fill(OUTPUT_MAPPER, ABSTRACT=expression)
        for name, source in files.items():
            (folder / name).write_text(source)

    def use_switches(self, folder):
        """Create a folder of switches and point the workers started from now on to it.

        :param folder: Directory to create.
        """
        folder.mkdir()
        self.switches = folder
        os.environ["TARGET_SWITCHES"] = str(folder)

    def machine(self, file):
        """The machine an input mapper file serves now.

        :param file: Input mapper file name.
        :return: Its machine, or the other one while the target is ``changed``.
        """
        return self.machines[(file == "other.py") != (self.switches / "changed").exists()]

    def letter(self, action, params):
        """The letter a concrete input sends.

        :param action: Input mapper action.
        :param params: Its classes.
        :return: The machine's letter.
        """
        return self.classes[params["kind"]] if action == "send" else action

    def switch(self, name, text=None):
        """Turn a switch on with its text, or off.

        :param name: Switch name.
        :param text: What its file says, or None to turn it off.
        :return: Whether a failure had happened since the last call.
        """
        fired = self.switches / "fired"
        happened = fired.exists()
        fired.unlink(missing_ok=True)
        (self.switches / name).unlink(missing_ok=True)
        if text is not None:
            (self.switches / name).write_text(text)
        return happened

    def tests(self, machine, inputs):
        """A W-method suite: words that tell the machine from every other one with as many states.

        :param machine: Reference over the abstract inputs.
        :param inputs: The abstract inputs.
        :return: The words, shortest first.
        """
        # built here from the table, since AALpy's suite needs its own machine type
        from aalpy.automata import MealyMachine

        setup = {state: {name: (output, following) for name, (following, output) in row.items() if name in inputs}
                 for state, row in machine.table.items()}
        setup = {machine.initial: setup.pop(machine.initial), **setup}  # AALpy takes the first state as initial
        automaton = MealyMachine.from_state_setup(setup)
        automaton.minimize()
        automaton.compute_prefixes()
        cases = generate_test_cases(automaton, WMethodEqOracle(sorted(inputs), None, automaton.size))
        return sorted({word for word, _ in cases if word}, key=lambda word: (len(word), word))

    def _machine(self, rng, states):
        """Generate a machine with every letter, and `noop`, which never moves it."""
        previous = random.getstate()
        try:
            random.seed(rng.random())
            made = generate_random_mealy_machine(states, self.letters, OUTPUTS)
        finally:
            random.setstate(previous)
        return Machine(made.initial_state.state_id, {
            s.state_id: {x: (s.transitions[x].state_id, s.output_fun[x]) for x in self.letters}
            | {"noop": (s.state_id, "low")} for s in made.states})

    def _input_mapper(self, machine, changed):
        data = [{"initial": m.initial, "table": m.table} for m in (machine, changed)]
        return self._fill(INPUT_MAPPER, MACHINE=data[0], CHANGED=data[1], CLASSES=self.classes)

    def _fill(self, source, **values):
        for name, value in values.items():
            source = source.replace(f"@{name}@", value if isinstance(value, str) else json.dumps(value))
        return source
