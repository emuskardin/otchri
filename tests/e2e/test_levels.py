"""DocFlow end-to-end coverage for abstraction refinement, input mapper versions and value fuzzing over MCP."""

import textwrap

import anyio
from conftest import call_tools
from fixtures.docflow.driver import run_levels
from fixtures.docflow.levels import INPUT_MAPPER, TARGET

LEVELS = ["coarse", "middle", "fine", "revisions", "coauthors"]
STATES = {"coarse": 5, "middle": 6, "fine": 9, "revisions": 15, "coauthors": 36}  # the minimal models
BUGS = {"coarse": ["B1"], "middle": ["B1", "B2"], "fine": ["B1", "B2", "B3"], "revisions": ["B1", "B2", "B3", "B4"],
        "coauthors": ["B1", "B2", "B3", "B4", "B5", "B6"]}
# the one refinement each level needs, by the start of its description; coauthors needs none
REFINED = {"coarse": "input conflict on edit:", "middle": "nondeterministic, lean modelling",
           "fine": "input conflict on edit[short_long]:", "revisions": "too many outputs, output_budget"}


def test_levels_refine_and_find_more_bugs_as_they_get_finer(project):
    # Learn the five levels in order on one fresh project. Each of the first four stops once on a problem caused by
    # its abstraction and is refined as the report says. The first three run the service without revisions; revisions
    # loads the input mapper again with them on, a new input mapper, and coauthors a later version of that one that
    # inherits
    # its stored traces. Every level learns a verified model and confirms its bugs on the system; coauthors also fuzzes.
    summaries = {s["level"]: s for s in anyio.run(run_levels, project, lambda *_: None)}

    assert list(summaries) == LEVELS
    assert {level: s["states"] for level, s in summaries.items()} == STATES
    assert {level: s["bugs"] for level, s in summaries.items()} == BUGS
    for level, s in summaries.items():
        if level in REFINED:
            assert len(s["refinements"]) == 1 and s["refinements"][0].startswith(REFINED[level]), s["refinements"]
            # the experiment that stopped for refinement, then the one that converged
            assert len(s["experiments"]) == 2, s
        else:
            assert s["refinements"] == [] and len(s["experiments"]) == 1, s
    assert summaries["coarse"]["outputs"] == ["error", "ok"]
    assert "500 internal" in summaries["middle"]["outputs"]
    assert "ok published long truncated" in summaries["fine"]["outputs"]
    assert "edit[long]" in summaries["fine"]["inputs"] and "approve_alice" in summaries["fine"]["inputs"]
    assert "ok in_review long stale_review" in summaries["revisions"]["outputs"]
    first = {summaries[level]["input_mapper_id"] for level in LEVELS[:3]}
    assert len(first) == 1 and summaries["revisions"]["input_mapper_id"] not in first
    (first,) = first
    docs = [raw["body"]["doc"] for trace in project.store.traces(first, include_failed=True) for raw in trace.raws
            if "doc" in raw["body"]]
    assert docs and not any({"rev", "review_rev"} & set(doc) for doc in docs)  # the first three never see a revision
    assert all(not action.endswith("carol") for trace in project.store.traces(first) for action in trace.actions)
    coauthors = summaries["coauthors"]
    assert (
        coauthors["inherited_traces"] > 0 and coauthors["input_mapper_id"] != summaries["revisions"]["input_mapper_id"]
    )
    assert {"edit_carol", "read_carol"} <= set(coauthors["inputs"]) and "409 stale_rev" in coauthors["outputs"]
    assert coauthors["fuzzed"] == ["B6"]
    found = [set(summaries[level]["bugs"]) for level in LEVELS]
    assert all(a < b for a, b in zip(found, found[1:], strict=False))  # each finer level finds strictly more
    bugs = [bug for bug in project.suspected_bugs.all() if bug["category"] == "bug" and "same_as" not in bug]
    assert sorted(bug["title"][:2] for bug in bugs) == ["B1", "B2", "B3", "B4", "B5", "B6"]  # once each


def test_fuzzing_finds_truncation_with_a_37_character_long_class(project, tmp_path):
    input_mapper = tmp_path / "docflow_37.py"
    input_mapper.write_text(INPUT_MAPPER.read_text().replace('"long": LONG', '"long": "x" * 37'))
    output_mapper = tmp_path / "published_size.py"
    output_mapper.write_text(textwrap.dedent("""
        def abstract(raw):
            doc = raw['body'].get('doc', {})
            if 'published_size' in doc:
                return 'published shorter' if doc['published_size'] < doc['size'] else 'published equal'
            return str(raw['status'])
    """))
    alphabet = ["edit[short]", "edit[long]", "submit", "approve_bob", "publish"]
    suffix = ["submit", "approve_bob", "publish"]
    loaded, _, _, _, learned, predicted, path, fuzzed = call_tools(project, [
        ("set_input_mapper", {"path": str(input_mapper), "config": {"target": str(TARGET)}}),
        ("input_partitioning", {"split": "edit"}),
        ("set_output_mapper", {"path": str(output_mapper)}),
        ("start_learning", {"alphabet": alphabet, "oracle": {"walks_per_state": 12}}),
        ("experiment_status", {"wait_s": 30}),
        ("query_model", {"kind": "predict", "inputs": ["edit[long]", *suffix]}),
        ("query_model", {"kind": "path", "output": "published shorter"}),
        ("fuzz_values", {"inputs": ["edit[long]"], "states": ["s0"], "mutations": ["long"], "suffix": [suffix]}),
    ])
    validation = loaded.structured_content["validation"]
    (long_edit,) = [g for g in validation["observed"] if "edit(text=long)" in g["queries"]]
    assert validation["all_ok"] and long_edit["raw"]["body"]["doc"]["size"] == 37
    assert learned.structured_content["status"] == "done"
    assert predicted.structured_content["steps"][-1]["output"] == "published equal"
    assert path.structured_content["word"] is None
    assert not fuzzed.is_error, fuzzed.content
    assert fuzzed.structured_content["counts"]["deviation"] == 1
    (deviation,) = fuzzed.structured_content["deviations"]
    assert deviation["example"]["input_at_divergence"] == "publish"
    assert deviation["example"]["output_at_divergence"] == "published shorter"
    assert deviation["example"]["reproduced"] is True
    (bug_id,) = deviation["suspected_bugs"]["to_judge"]
    bug = project.suspected_bugs.get(bug_id)
    assert (bug["times_shown"], bug["times_sent"]) == (2, 2) and bug["category"] is None
