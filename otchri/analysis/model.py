"""AALpy Mealy machines with stable snapshots and grouped difference reports."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable
from typing import Any

from aalpy.automata import Dfa, DfaState, MealyMachine, MealyState
from aalpy.utils import bisimilar


def model_to_dict(mealy: MealyMachine) -> dict[str, Any]:
    """Snapshot a hypothesis with stable breadth-first state IDs.

    :param mealy: Learned machine with a transition for every input at each reachable state.
    :return: JSON-ready model with reachable states, shortest access words, and transitions.
    """
    alphabet = sorted(mealy.get_input_alphabet())
    access = {mealy.initial_state: []}
    queue = deque([mealy.initial_state])
    while queue:
        state = queue.popleft()
        for letter in alphabet:
            successor = state.transitions[letter]
            if successor not in access:
                access[successor] = access[state] + [letter]
                queue.append(successor)
    name = {state: f"s{i}" for i, state in enumerate(access)}
    return {
        "initial": "s0",
        "inputs": alphabet,
        "states": [{"id": name[state], "access": word} for state, word in access.items()],
        "transitions": [{"src": name[state], "input": letter, "output": state.output_fun[letter],
                         "dst": name[state.transitions[letter]]} for state in access for letter in alphabet],
    }


def model_from_dict(model: dict[str, Any]) -> MealyMachine:
    """Restore a fresh machine for one analysis call.

    :param model: Persisted model snapshot.
    :return: AALpy Mealy machine with the persisted state IDs and initial state.
    """
    setup = {model["initial"]: {}}
    setup.update((s["id"], {}) for s in model["states"])
    for t in sorted(model["transitions"], key=lambda transition: transition["input"]):
        setup[t["src"]][t["input"]] = t["output"], t["dst"]
    return MealyMachine.from_state_setup(setup)


def _backtrack(prev: dict, node) -> list[str]:
    """Recover a witness word from breadth-first search parents.

    :param prev: Map from each visited node to its predecessor and incoming input.
    :param node: Node to reach.
    :return: Input word from the root to the node.
    """
    word = []
    while prev[node] is not None:
        node, a = prev[node]
        word.append(a)
    return word[::-1]


def _state(model: MealyMachine, state: str | None) -> MealyState:
    """Resolve and validate a state reference.

    :param model: Machine to search.
    :param state: State ID, or None for the initial state.
    :return: Selected AALpy state.
    """
    if state is None:
        return model.initial_state
    found = model.get_state_by_id(state)
    if found is None:
        raise ValueError(f"no state {state!r} in the model; states: {[s.state_id for s in model.states]}")
    return found


def run(model: dict[str, Any], word: list[str], start: str | None = None) -> dict[str, Any]:
    """Predict outputs and visited states for an input word.

    :param model: Persisted model snapshot.
    :param word: Inputs to execute in order.
    :param start: Starting state ID, or None for the initial state.
    :return: Starting state and per-step inputs, outputs, and successor state IDs.
    """
    machine = model_from_dict(model)
    return _run(machine, word, _state(machine, start))


def _run(machine: MealyMachine, word: list[str], start: MealyState) -> dict[str, Any]:
    """Run a word and leave the machine at its final state.

    :param machine: AALpy machine to execute.
    :param word: Inputs to execute in order.
    :param start: State at which to begin.
    :return: Starting state ID and execution steps.
    """
    machine.current_state = start
    steps = []
    for a in word:
        if a not in machine.current_state.transitions:
            raise ValueError(f"input {a!r} is not in the model's alphabet {sorted(machine.get_input_alphabet())}")
        output = machine.step(a)
        steps.append({"input": a, "output": output, "state": machine.current_state.state_id})
    return {"start": start.state_id, "steps": steps}


def shortest_path(model: dict[str, Any], output: str, *, regex: bool = False,
                  start: str | None = None) -> dict[str, Any] | None:
    """Find a shortest word whose final output matches.

    :param model: Persisted model snapshot.
    :param output: Output substring or regular expression to match.
    :param regex: Whether to interpret the output pattern as a regular expression.
    :param start: Starting state ID, or None for the initial state.
    :return: A shortest matching word with its execution trace, or None.
    """
    match = re.compile(output).search if regex else (lambda o: output in o)
    machine = model_from_dict(model)
    origin = _state(machine, start)

    # Redirect matching transitions to one target so AALpy can search by destination.
    inputs = model["inputs"]
    target = DfaState(object(), is_accepting=True)
    target.transitions = dict.fromkeys(inputs, target)
    states = {state: DfaState(state.state_id) for state in machine.states}
    for state, node in states.items():
        node.transitions = {
            letter: target if match(state.output_fun[letter]) else states[state.transitions[letter]]
            for letter in inputs if letter in state.transitions
        }
    graph = Dfa(states[origin], [*states.values(), target])
    path = graph.get_shortest_path(graph.initial_state, target)
    if path is None:
        return None
    word = list(path)
    return {"word": word, **_run(machine, word, origin)}


def labels_for_snapshot(model: dict[str, Any], model_event: int, events: Iterable[dict[str, Any]]) -> dict[str, str]:
    """Restore labels for one snapshot, including edits made by older servers.

    :param model: Persisted model snapshot whose states can be labeled.
    :param model_event: Event ID that recorded the snapshot.
    :param events: Label events of the same job, in append order.
    :return: Labels assigned to the selected snapshot.
    """
    labels: dict[str, str] = {}
    legacy: dict[str, str] = {}
    for event in events:
        data = event["data"]
        updates = data["labels"]
        if "model_event" in data:
            if data["model_event"] == model_event:
                labels = dict(updates)
        else:
            if event["id"] > model_event:
                # Legacy events included all earlier labels, even if they came from a different hypothesis.
                labels.update((state, label) for state, label in updates.items() if legacy.get(state) != label)
            legacy = updates
    return {state["id"]: labels[state["id"]] for state in model["states"] if state["id"] in labels}


def to_text(model: dict[str, Any], labels: dict[str, str] | None = None) -> str:
    """Render a compact state listing with access words and transitions.

    :param model: Persisted model snapshot.
    :param labels: Optional display labels keyed by state ID.
    :return: Plain-text listing.
    """
    labels = labels or {}
    lines = [f"{len(model['states'])} states, inputs: {', '.join(model['inputs'])}; initial {model['initial']}"]
    by_src: dict[str, list[dict[str, Any]]] = {}
    for t in model["transitions"]:
        by_src.setdefault(t["src"], []).append(t)
    for st in model["states"]:
        sid = st["id"]
        access = " ".join(st["access"]) or "ε"
        name = f"{sid} [{labels[sid]}]" if sid in labels else sid
        lines.append(f"\n{name}  (reached by: {access})")
        for t in by_src.get(sid, []):
            if t["dst"] != sid:
                lines.append(f"  {t['input']} / {t['output']} -> {t['dst']}")
        loops = [f"{t['input']}/{t['output']}" for t in by_src.get(sid, []) if t["dst"] == sid]
        if loops:
            lines.append(f"  stays: {', '.join(loops)}")
    return "\n".join(lines)


def to_dot(model: dict[str, Any], *, self_loops: bool = True) -> str:
    """Export a Graphviz graph with grouped edge labels.

    :param model: Persisted model snapshot.
    :param self_loops: Whether to include transitions back to the same state.
    :return: DOT source.
    """
    out = ["digraph learned {", "  rankdir=LR;", '  node [shape=circle, fontname="Helvetica"];',
           '  __start [shape=point]; __start -> ' + model["initial"] + ";"]
    edges: dict[tuple[str, str], list[str]] = {}
    for t in model["transitions"]:
        if t["src"] == t["dst"] and not self_loops:
            continue
        edges.setdefault((t["src"], t["dst"]), []).append(f"{t['input']} / {t['output']}")
    for (s, d), labels in edges.items():
        label = "\\n".join(labels).replace('"', '\\"')
        out.append(f'  {s} -> {d} [label="{label}"];')
    out.append("}")
    return "\n".join(out)


def differences(a: dict[str, Any], b: dict[str, Any], *, start_a: str | None = None, start_b: str | None = None,
                limit: int = 10) -> dict[str, Any]:
    """Group first output differences on the shared alphabet.

    Each group's witness matches on every step before its final input. A group (an input and the two outputs) can
    occur in several pairs of states: ``contexts`` counts them and ``also`` gives the shortest word to the others,
    since the same outputs after other inputs can have another cause (an insert committed at once from the start,
    and also inside a transaction).

    :param a: First persisted model snapshot.
    :param b: Second persisted model snapshot.
    :param start_a: Starting state ID in the first model, or None for its initial state.
    :param start_b: Starting state ID in the second model, or None for its initial state.
    :param limit: Maximum number of witness groups to include, and of further words (``also``) per group.
    :return: Equivalence on shared inputs, alphabet differences, and shortest witnesses by group.
    """
    in_a, in_b = set(a["inputs"]), set(b["inputs"])
    inputs = [x for x in a["inputs"] if x in in_b]
    ma = model_from_dict(a)
    mb = ma if a is b else model_from_dict(b)
    origin = (_state(ma, start_a), _state(mb, start_b))
    prev = {origin: None}
    queue, found = deque([origin]), {}

    while queue:
        pair = queue.popleft()
        for x in inputs:
            sa, sb = pair
            if sa.output_fun[x] != sb.output_fun[x]:  # each pair is reached once, by a shortest word
                found.setdefault((x, sa.output_fun[x], sb.output_fun[x]), []).append(_backtrack(prev, pair) + [x])
                continue  # behaviour already differs here; what follows is not informative
            nxt = (sa.transitions[x], sb.transitions[x])
            if nxt not in prev:
                prev[nxt] = (pair, x)
                queue.append(nxt)
    groups = sorted(found.items(), key=lambda kv: (len(kv[1][0]), kv[1][0]))
    out = []
    for k, (w, *more) in groups[:limit]:
        group = {"word": w, "input": k[0], "output_a": k[1], "output_b": k[2],
                 "outputs_a": ma.compute_output_seq(origin[0], w), "outputs_b": mb.compute_output_seq(origin[1], w)}
        if more:
            group["contexts"], group["also"] = 1 + len(more), more[:limit]
        out.append(group)
    return {"equivalent": not found, "shared_inputs": inputs,
            "only_in_a": [x for x in a["inputs"] if x not in inputs],
            "only_in_b": [x for x in b["inputs"] if x not in in_a],
            "difference_kinds": len(found), "differences": out}


def distinguish(model: dict[str, Any], start_a: str, start_b: str, limit: int) -> dict[str, Any]:
    """Compare two states of a machine.

    :param model: Persisted model snapshot.
    :param start_a: First state ID.
    :param start_b: Second state ID.
    :param limit: Maximum number of witness groups to include.
    :return: Whether the states agree and any requested distinguishing witnesses.
    """
    if limit not in (0, 1):
        result = differences(model, model, start_a=start_a, start_b=start_b, limit=limit)
        return {"equivalent": result["equivalent"], "differences": result["differences"]}
    machine = model_from_dict(model)
    a, b = _state(machine, start_a), _state(machine, start_b)
    word = bisimilar(MealyMachine(a, machine.states), MealyMachine(b, machine.states), return_cex=True)
    witnesses = []
    if word is not None and limit:
        word = list(word)
        outputs_a = machine.compute_output_seq(a, word)
        outputs_b = machine.compute_output_seq(b, word)
        witnesses.append({"word": word, "input": word[-1], "output_a": outputs_a[-1], "output_b": outputs_b[-1],
                          "outputs_a": outputs_a, "outputs_b": outputs_b})
    return {"equivalent": word is None, "differences": witnesses}


def equivalent_inputs(model: dict[str, Any]) -> list[list[str]]:
    """Find inputs with identical outputs and successors in every state.

    :param model: Persisted model snapshot.
    :return: Groups of two or more interchangeable input symbols.
    """
    machine = model_from_dict(model)
    groups: dict[tuple, list[str]] = {}
    for a in model["inputs"]:
        column = tuple((state.output_fun[a], state.transitions[a]) for state in machine.states)
        groups.setdefault(column, []).append(a)
    return [g for g in groups.values() if len(g) > 1]
