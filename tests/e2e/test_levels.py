"""End to end: DocFlow learned at three levels of abstraction over MCP (demo/docflow), each level refined once on
evidence before it converges."""

import anyio

from demo.docflow.driver import run_levels

STATES = {"coarse": 5, "middle": 6, "fine": 9}
BUGS = {"coarse": ["B1"], "middle": ["B1", "B2"], "fine": ["B1", "B2", "B3"]}
# the one refinement each level needs, by the start of its description
REFINED = {"coarse": "input conflict on edit:", "middle": "nondeterministic, lean modelling",
           "fine": "input conflict on edit[short_long]:"}


def test_three_levels_refine_and_find_more_bugs_as_they_get_finer(project):
    # Learn coarse, middle and fine in order on one fresh project; each level stops once on a conflict caused by the
    # abstraction, is refined as the report says, learns a verified model and confirms its bugs on the system.
    summaries = {s["level"]: s for s in anyio.run(run_levels, project, lambda *_: None)}

    assert list(summaries) == ["coarse", "middle", "fine"]
    assert {level: s["states"] for level, s in summaries.items()} == STATES
    assert {level: s["bugs"] for level, s in summaries.items()} == BUGS
    for level, s in summaries.items():
        assert len(s["refinements"]) == 1 and s["refinements"][0].startswith(REFINED[level]), s["refinements"]
        assert len(s["jobs"]) == 2, s  # the job that stopped for refinement, then the one that converged
    assert summaries["coarse"]["outputs"] == ["error", "ok"]
    assert "500 internal" in summaries["middle"]["outputs"]
    assert "ok published long truncated" in summaries["fine"]["outputs"]
    assert "edit[long]" in summaries["fine"]["inputs"] and "approve_alice" in summaries["fine"]["inputs"]
    found = [set(summaries[level]["bugs"]) for level in ("coarse", "middle", "fine")]
    assert found[0] < found[1] < found[2]  # each finer level finds strictly more
    assert sorted(f["title"][:2] for f in project.findings()) == ["B1", "B2", "B3"]  # each recorded once
