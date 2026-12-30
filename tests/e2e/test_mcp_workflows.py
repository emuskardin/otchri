"""Fixed workflows that hand state and evidence from one MCP tool to the next."""

from contextlib import closing

import anyio
from conftest import OUTPUT_MAPPER, VAULT, mcp_workflow

from otchri.core.project.project import Project

GOOD_BAD = {"good": {"code": ["right", "right_spaced"]}, "bad": {"code": ["wrong"]}}


def _vault_files(tmp_path):
    """Write the vault fixture for the MCP setup calls.

    :param tmp_path: Fixture directory.
    :return: Input mapper and output mapper paths.
    """
    input_mapper = tmp_path / "vault.py"
    input_mapper.write_text(VAULT)
    output_mapper = tmp_path / "output_mapper.py"
    output_mapper.write_text(OUTPUT_MAPPER)
    return str(input_mapper), str(output_mapper)


def test_refine_stored_evidence_and_learn(project, tmp_path):
    # Follow the conflict in the stored traces through its replays, probing, splitting, remapping and prediction.
    input_mapper, output_mapper = _vault_files(tmp_path)
    updated = tmp_path / "new_output_mapper.py"
    updated.write_text("def abstract(raw): return 'accepted' if raw['ok'] else 'denied'\n")

    async def run():
        async with mcp_workflow(project, "stored conflict to learned model") as tool:
            await tool("set_input_mapper", path=input_mapper)
            await tool("set_output_mapper", path=output_mapper)
            initial = await tool("start_learning")
            stopped = await tool.wait(initial["experiment_id"])
            assert stopped["status"] == "needs_refinement"
            assert stopped["refinement_report"]["cause"] == "input"
            # no learning: only the two conflicting queries, replayed six times each
            assert stopped["system_queries"] == stopped["system_queries_by_purpose"]["determinism"]["queries"] == 12

            probe = await tool("probe", kind="params", input="open", suffixes=[["take"]])
            before = await tool("project_summary", section="budget")
            groups = probe["suggested_groups"]
            split = await tool("input_partitioning", split="open", groups=groups)
            opened = next(f"open[{name}]" for name, combos in groups.items() if {"code": "right"} in combos)
            assert opened in split["inputs"] and split["view"]["conflicts"] == 0
            remapped = await tool("set_output_mapper", path=str(updated))
            assert set(remapped["outputs"]) == {"accepted", "denied"}
            assert await tool("project_summary", section="budget") == before

            word = [opened, "take", "close", "take"]
            await tool("propose_scenarios", scenarios=[{"inputs": word}])
            learned = await tool("start_learning", oracle={"kind": "scenarios"})
            assert (await tool.wait(learned["experiment_id"]))["status"] == "done"
            predicted = await tool("query_model", experiment_id=learned["experiment_id"], kind="predict", inputs=word)
            assert [step["output"] for step in predicted["steps"]] == ["accepted", "accepted", "accepted", "denied"]

            budget = await tool("project_summary", section="budget")
            await tool("set_budget", max_queries=budget["budget"]["used"]["queries"])
            verifying = await tool("start_learning", verify=learned["experiment_id"], oracle={"kind": "scenarios"})
            checked = await tool.wait(verifying["experiment_id"])
            assert checked["status"] == "not_tested" and checked["system_queries"] == 0
            assert checked["verification"]["stored_evidence_only"]

    anyio.run(run)


def test_verify_refutes_from_store_with_no_live_budget(project, tmp_path):
    # Store a counterexample after learning, exhaust the live budget, and refute the saved model from that evidence.
    input_mapper, output_mapper = _vault_files(tmp_path)

    async def run():
        async with mcp_workflow(project, "cached counterexample under exhausted budget") as tool:
            await tool("set_input_mapper", path=input_mapper)
            await tool("set_output_mapper", path=output_mapper)
            await tool("input_partitioning", split="open", groups=GOOD_BAD)
            alphabet = ["open[good]", "take"]
            oracle = {"kind": "random_w", "walks_per_state": 0}
            learned = await tool("start_learning", alphabet=alphabet, oracle=oracle)
            assert (await tool.wait(learned["experiment_id"]))["status"] == "done"
            predicted = await tool("query_model", experiment_id=learned["experiment_id"], kind="predict",
                                   inputs=alphabet)
            observed = await tool("query_sul", inputs=alphabet)
            assert predicted["steps"][-1]["output"] == "no" and observed["steps"][-1]["output"] == "ok"

            budget = await tool("project_summary", section="budget")
            await tool("set_budget", max_queries=budget["budget"]["used"]["queries"])
            verifying = await tool("start_learning", verify=learned["experiment_id"], oracle=oracle)
            checked = await tool.wait(verifying["experiment_id"])
            assert checked["status"] == "refuted" and checked["system_queries"] == 0
            assert checked["last_counterexample"] == alphabet
            assert not checked["model_status"]["checks_completed"]

    anyio.run(run)


def test_a_suspected_bug_keeps_its_context_after_reopening(project, tmp_path):
    # Confirm a violation, replace the active abstraction and reopen the project before sending it again and judging it.
    input_mapper, output_mapper = _vault_files(tmp_path)
    revised = tmp_path / "revised.py"
    revised.write_text(VAULT.replace('return {"ok": self.open_}', 'return {"ok": False}'))
    updated = tmp_path / "new_output_mapper.py"
    updated.write_text("def abstract(raw): return 'accepted' if raw['ok'] else 'denied'\n")

    async def run():
        async with mcp_workflow(project, "confirm a violation and replace the active abstraction") as tool:
            original = await tool("set_input_mapper", path=input_mapper)
            mapping = await tool("set_output_mapper", path=output_mapper)
            await tool("input_partitioning", split="open", groups=GOOD_BAD)
            word = ["open[good]", "take"]
            await tool("propose_scenarios", scenarios=[{"inputs": word}])
            learned = await tool("start_learning", alphabet=word, oracle={"kind": "scenarios"})
            assert (await tool.wait(learned["experiment_id"]))["status"] == "done"
            violation = await tool("check_model", experiment_id=learned["experiment_id"], kind="never",
                                   target=r"^take / ok$")
            suspected_bug = violation["found"][0]["places"][0]["suspected_bug"]

            active = await tool("set_input_mapper", path=str(revised))
            active_output_mapper = await tool("set_output_mapper", path=str(updated))
            await tool("input_partitioning", merge=["open[good]", "open[bad]"])

        project.close()
        with closing(Project(project.root, step_timeout=2, reset_timeout=5)) as reopened:
            async with mcp_workflow(reopened, "send the suspected bug again and judge it after reopening") as tool:
                again = await tool("query_sul", suspected_bug=suspected_bug)
                assert again["matches"] and again["seen"] == "2 of 2 times"
                (query,) = again["queries"]
                assert query["input_mapper_id"] == original["input_mapper_id"] and query["observed"] == ["ok", "ok"]
                saved = reopened.suspected_bugs.get(suspected_bug)
                assert saved["queries"][0]["output_mapper_id"] == mapping["output_mapper_id"]
                judged = await tool("judge_suspected_bug", suspected_bug=suspected_bug, category="bug", reason="closed")
                assert judged["to_judge"] == violation["to_judge"] - 1

                current = await tool("project_summary")
                assert current["current_input_mapper"] == active["input_mapper_id"]
                assert (
                    current["output_mapper"]["id"] == active_output_mapper["output_mapper_id"]
                    and "open" in current["inputs"]
                )
                assert current["bugs"] == [f"{suspected_bug}: {saved['title']}"]

    anyio.run(run)
