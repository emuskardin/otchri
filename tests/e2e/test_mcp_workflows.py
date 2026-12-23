"""Fixed workflows that hand state and evidence from one MCP tool to the next."""

from contextlib import closing

import anyio
from conftest import MAPPER, VAULT, mcp_workflow

from otchri.core.project import Project

GOOD_BAD = {"good": {"code": ["right", "right_spaced"]}, "bad": {"code": ["wrong"]}}


def _vault_files(tmp_path):
    """Write the vault fixture for the MCP setup calls.

    :param tmp_path: Fixture directory.
    :return: Adapter and mapper paths.
    """
    adapter = tmp_path / "vault.py"
    adapter.write_text(VAULT)
    mapper = tmp_path / "mapper.py"
    mapper.write_text(MAPPER)
    return str(adapter), str(mapper)


def test_refine_stored_evidence_and_learn(project, tmp_path):
    # Follow the preflight conflict through its replays, probing, splitting, remapping and prediction.
    adapter, mapper = _vault_files(tmp_path)
    updated = tmp_path / "new_mapper.py"
    updated.write_text("def abstract(raw): return 'accepted' if raw['ok'] else 'denied'\n")

    async def run():
        async with mcp_workflow(project, "stored conflict to learned model") as tool:
            await tool("set_input_adapter", path=adapter)
            await tool("set_output_mapper", path=mapper)
            initial = await tool("start_learning")
            stopped = await tool.wait(initial["job_id"])
            assert stopped["status"] == "needs_refinement"
            assert stopped["refinement_report"]["cause"] == "input"
            # no learning: only the two conflicting runs, replayed six times each
            assert stopped["system_queries"] == stopped["system_runs_by_purpose"]["determinism"]["queries"] == 12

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
            assert (await tool.wait(learned["job_id"]))["status"] == "done"
            predicted = await tool("query_model", job_id=learned["job_id"], kind="predict", inputs=word)
            assert [step["output"] for step in predicted["steps"]] == ["accepted", "accepted", "accepted", "denied"]

            budget = await tool("project_summary", section="budget")
            await tool("set_budget", max_queries=budget["budget"]["used"]["queries"])
            verifying = await tool("start_learning", verify=learned["job_id"], oracle={"kind": "scenarios"})
            checked = await tool.wait(verifying["job_id"])
            assert checked["status"] == "not_tested" and checked["system_queries"] == 0
            assert checked["verification"]["stored_evidence_only"]

    anyio.run(run)


def test_verify_refutes_from_store_with_no_live_budget(project, tmp_path):
    # Store a counterexample after learning, exhaust the live budget, and refute the saved model from that evidence.
    adapter, mapper = _vault_files(tmp_path)

    async def run():
        async with mcp_workflow(project, "cached counterexample under exhausted budget") as tool:
            await tool("set_input_adapter", path=adapter)
            await tool("set_output_mapper", path=mapper)
            await tool("input_partitioning", split="open", groups=GOOD_BAD)
            alphabet = ["open[good]", "take"]
            oracle = {"kind": "random_w", "walks_per_state": 0}
            learned = await tool("start_learning", alphabet=alphabet, oracle=oracle)
            assert (await tool.wait(learned["job_id"]))["status"] == "done"
            predicted = await tool("query_model", job_id=learned["job_id"], kind="predict", inputs=alphabet)
            observed = await tool("run_word", inputs=alphabet)
            assert predicted["steps"][-1]["output"] == "no" and observed["steps"][-1]["output"] == "ok"

            budget = await tool("project_summary", section="budget")
            await tool("set_budget", max_queries=budget["budget"]["used"]["queries"])
            verifying = await tool("start_learning", verify=learned["job_id"], oracle=oracle)
            checked = await tool.wait(verifying["job_id"])
            assert checked["status"] == "refuted" and checked["system_queries"] == 0
            assert checked["last_counterexample"] == alphabet
            assert not checked["model_status"]["checks_completed"]

    anyio.run(run)


def test_replay_keeps_its_context_after_reopening(project, tmp_path):
    # Save a witness, replace the active abstraction and reopen the project before replaying and recording it.
    adapter, mapper = _vault_files(tmp_path)
    revised = tmp_path / "revised.py"
    revised.write_text(VAULT.replace('return {"ok": self.open_}', 'return {"ok": False}'))
    updated = tmp_path / "new_mapper.py"
    updated.write_text("def abstract(raw): return 'accepted' if raw['ok'] else 'denied'\n")

    async def run():
        async with mcp_workflow(project, "save a model witness and replace the active abstraction") as tool:
            original = await tool("set_input_adapter", path=adapter)
            mapping = await tool("set_output_mapper", path=mapper)
            await tool("input_partitioning", split="open", groups=GOOD_BAD)
            word = ["open[good]", "take"]
            await tool("propose_scenarios", scenarios=[{"inputs": word}])
            learned = await tool("start_learning", alphabet=word, oracle={"kind": "scenarios"})
            assert (await tool.wait(learned["job_id"]))["status"] == "done"
            violation = await tool("check_model", job_id=learned["job_id"], kind="never", target=r"^take / ok$")
            candidate = violation["witness"]["candidate"]

            active = await tool("set_input_adapter", path=str(revised))
            active_mapper = await tool("set_output_mapper", path=str(updated))
            await tool("input_partitioning", merge=["open[good]", "open[bad]"])

        project.close()
        with closing(Project(project.root, step_timeout=2, reset_timeout=5)) as reopened:
            async with mcp_workflow(reopened, "replay and record the saved witness after reopening") as tool:
                replayed = await tool("run_word", candidate=candidate)
                assert replayed["status"] == "reproduced"
                (replay,) = replayed["runs"]
                assert replay["adapter_id"] == original["adapter_id"] and replay["mapper_id"] == mapping["mapper_id"]
                assert replay["observed"] == ["ok", "ok"]
                finding = await tool("record_finding", candidate_id=candidate)
                assert finding["runs"] == [replay["run_id"]]

                current = await tool("project_summary")
                assert current["current_adapter"] == active["adapter_id"]
                assert current["mapper"]["id"] == active_mapper["mapper_id"] and "open" in current["inputs"]
                assert current["findings"][0]["id"] == finding["id"]

    anyio.run(run)
