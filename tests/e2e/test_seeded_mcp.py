"""Reproducible MCP request sequences and generated Mealy machines."""

import random
from collections import deque

import anyio
import pytest
from aalpy import WMethodEqOracle, generate_random_mealy_machine, generate_test_cases
from conftest import FIXTURES, VAULT, mcp_workflow

VAULT_TABLE = {
    "closed": {"open[good]": ("open", True), "open[bad]": ("closed", False),
               "take": ("closed", False), "close": ("closed", True)},
    "open": {"open[good]": ("open", True), "open[bad]": ("open", False),
             "take": ("open", True), "close": ("closed", True)},
}
CLASSES = {"right": "open[good]", "right_spaced": "open[good]", "wrong": "open[bad]"}
CONCRETE = {f"open(code={name})": symbol for name, symbol in CLASSES.items()} | {"take": "take", "close": "close"}


def _assert_equivalent(initial, table, learned):
    """Compare every reachable product pair using the reference table and the MCP JSON response.

    :param initial: Reference initial state.
    :param table: Reference transitions keyed by state and input, with destination then output.
    :param learned: Serialized learned model from get_hypothesis.
    :return: None. An assertion reports the shortest differing word if one exists.
    """
    alphabet = sorted(table[initial])
    assert sorted(learned["inputs"]) == alphabet
    actual = {(edge["src"], edge["input"]): (edge["dst"], edge["output"]) for edge in learned["transitions"]}
    assert len(actual) == len(learned["transitions"]), "duplicate learned transitions"
    first = (initial, learned["initial"])
    queue = deque([(first, ())])
    seen = {first}
    while queue:
        (reference, hypothesis), prefix = queue.popleft()
        for letter in alphabet:
            word = (*prefix, letter)
            expected_next, expected_output = table[reference][letter]
            assert (hypothesis, letter) in actual, f"missing learned transition for {word!r}"
            actual_next, actual_output = actual[hypothesis, letter]
            assert actual_output == expected_output, (
                f"shortest differing word {word!r}: expected {expected_output!r}, got {actual_output!r}"
            )
            next_pair = (expected_next, actual_next)
            if next_pair not in seen:
                seen.add(next_pair)
                queue.append((next_pair, word))


def _generated_case(seed, states):
    """Generate a model and a bounded W suite to supply as MCP scenarios.

    :param seed: Seed for AALpy's generator.
    :param states: Number of reference states.
    :return: JSON input mapper configuration and a deterministically ordered list of scenario words.
    """
    alphabet = ["left", "right", "read"]
    previous = random.getstate()
    try:
        random.seed(seed)
        machine = generate_random_mealy_machine(states, alphabet, ["low", "mid", "high"])
        cases = generate_test_cases(machine, WMethodEqOracle(alphabet, None, machine.size))
    finally:
        random.setstate(previous)
    table = {
        state.state_id: {letter: (state.transitions[letter].state_id, state.output_fun[letter]) for letter in alphabet}
        for state in machine.states
    }
    words = sorted({word for word, _ in cases if word}, key=lambda word: (len(word), word))
    return {"initial": machine.initial_state.state_id, "table": table}, words


@pytest.mark.parametrize("algorithm", ["kv", "lsharp"])
@pytest.mark.parametrize(("seed", "states"), [(11, 2), (29, 3), (47, 5)])
def test_seeded_mealy_learns_the_reference(project, tmp_path, algorithm, seed, states):
    # Serve a seeded machine through a worker and compare the learned JSON to its transition table.
    config, words = _generated_case(seed, states)
    output_mapper = tmp_path / "output_mapper.py"
    output_mapper.write_text('def abstract(raw): return raw["output"]\n')

    async def run():
        async with mcp_workflow(project, f"generated Mealy, {algorithm=}, {seed=}, {states=}") as tool:
            await tool("set_input_mapper", path=str(FIXTURES / "mealy_input_mapper.py"), config=config)
            await tool("set_output_mapper", path=str(output_mapper))
            await tool("propose_scenarios", scenarios=[{"inputs": list(word)} for word in words])
            experiment = await tool("start_learning", algorithm=algorithm, limits={"max_states": states},
                                    oracle={"kind": "combined", "seed": seed, "walks_per_state": 3,
                                            "walk_len": 5})
            status = await tool.wait(experiment["experiment_id"])
            assert status["status"] == "done", status
            learned = await tool("get_hypothesis", experiment_id=experiment["experiment_id"], format="json")
            _assert_equivalent(config["initial"], config["table"], learned)

    anyio.run(run)


@pytest.mark.parametrize(("seed", "algorithm"), [(13, "kv"), (41, "lsharp")])
def test_seeded_tool_sequence_preserves_groups_and_evidence(project, tmp_path, seed, algorithm):
    # Mix valid edits to the abstraction with rejected calls, then learn the fixture under the resulting output mapper.
    rng = random.Random(seed)
    input_mapper = tmp_path / "vault.py"
    input_mapper.write_text(VAULT)
    output_mappers = [tmp_path / f"output_mapper_{i}.py" for i in range(2)]
    symbols = [{True: "ok", False: "no"}, {True: "yes", False: "denied"}]
    for path, outputs in zip(output_mappers, symbols, strict=True):
        path.write_text(f'def abstract(raw): return {outputs!r}[raw["ok"]]\n')
    operations = [
        "split",
        "split",
        "merge",
        "input_mapper",
        "input_mapper",
        "input_mapper",
        "output_mapper",
        "output_mapper",
        "run",
        "run",
        "run",
        "invalid_group",
        "invalid_word",
        "invalid_experiment",
    ]
    rng.shuffle(operations)

    async def run():
        active = output_mapper = 0
        partitions = [{}, {}]
        async with mcp_workflow(project, f"seeded request sequence, {algorithm=}, {seed=}") as tool:
            for version in (1, 0):
                await tool("set_input_mapper", path=str(input_mapper), config={"version": version}, validate=False)
            await tool("set_output_mapper", path=str(output_mappers[output_mapper]))
            before = (await tool("project_summary", section="budget"))["budget"]["used"]

            for operation in operations:
                match operation:
                    case "split":
                        classes = rng.sample(sorted(CLASSES), k=len(CLASSES))
                        groups = {"first": [{"code": classes[0]}], "rest": [{"code": code} for code in classes[1:]]}
                        await tool("input_partitioning", split="open", groups=groups)
                        partitions[active] = {"open": groups}
                    case "merge":
                        await tool("input_partitioning", merge=["open"])
                        partitions[active] = {}
                    case "input_mapper":
                        active = 1 - active
                        await tool(
                            "set_input_mapper", path=str(input_mapper), config={"version": active}, validate=False
                        )
                    case "output_mapper":
                        output_mapper = 1 - output_mapper
                        await tool("set_output_mapper", path=str(output_mappers[output_mapper]))
                    case "run":
                        word = rng.choices(sorted(CONCRETE), k=rng.randint(2, 5))
                        state, outputs = "closed", []
                        for letter in word:
                            state, ok = VAULT_TABLE[state][CONCRETE[letter]]
                            outputs.append(symbols[output_mapper][ok])
                        observed = await tool("query_sul", inputs=word)
                        assert [step["output"] for step in observed["steps"]] == outputs
                        stored = await tool("queries", query_id=observed["query_id"])
                        choices = [{"code": letter.removeprefix("open(code=").removesuffix(")")}
                                   if letter.startswith("open(code=") else {} for letter in word]
                        assert [step.get("params", {}) for step in stored["steps"]] == choices
                        before["queries"] += 1
                        before["steps"] += len(word)
                    case "invalid_group":
                        malformed = {rng.choice(["valid", "other"]): [rng.choice(sorted(CLASSES))]}
                        await tool("input_partitioning", split="open", groups=malformed,
                                   error="each combination must be an object")
                    case "invalid_word":
                        await tool("query_sul", inputs=["open(code=right)", f"missing_{seed}"], error="unknown input")
                    case "invalid_experiment":
                        await tool("start_learning", alphabet=[f"missing_{seed}"], algorithm=algorithm,
                                   error="unknown inputs")
                        assert (await tool("project_summary", section="experiments"))["experiments"] == []

                assert (await tool("input_partitioning"))["groups"] == partitions[active]
                used = (await tool("project_summary", section="budget"))["budget"]["used"]
                assert (used["queries"], used["steps"]) == (before["queries"], before["steps"])

            await tool("input_partitioning", split="open", groups={
                "good": {"code": ["right", "right_spaced"]}, "bad": {"code": ["wrong"]},
            })
            await tool("propose_scenarios", scenarios=[{"inputs": ["open[good]", "take", "close", "take"]}])
            experiment = await tool("start_learning", algorithm=algorithm,
                                    oracle={"kind": "scenarios", "seed": seed})
            status = await tool.wait(experiment["experiment_id"])
            assert status["status"] == "done", status
            learned = await tool("get_hypothesis", experiment_id=experiment["experiment_id"], format="json")
            table = {state: {letter: (dest, symbols[output_mapper][ok]) for letter, (dest, ok) in row.items()}
                     for state, row in VAULT_TABLE.items()}
            _assert_equivalent("closed", table, learned)

    anyio.run(run)
