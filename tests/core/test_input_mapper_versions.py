"""Input mapper versions: a new version inherits an earlier one's traces only if it answers a sample of them the
same."""

import pytest
from conftest import CONN, CONN_OUTPUT_MAPPER, call_tools, wait_experiment
from conftest import load_conn as _conn

from otchri.learning.experiments.registry import ExperimentRegistry


def _version(project, tmp_path, name, source, **kw):
    (tmp_path / name).write_text(source)
    return project.set_input_mapper(tmp_path / name, **kw)


def _learn(project):
    return wait_experiment(ExperimentRegistry(project).start(walks_per_state=20, seed=3))


def test_a_refactor_inherits_the_traces_and_learning_reuses_them(project, tmp_path):
    # Refactor the input mapper without changing outputs and verify inherited traces reduce live learning queries.
    _conn(project, tmp_path, terminal=False)
    old = project.input_mapper_id
    first = _learn(project)
    source = CONN.format(reopens=False).replace("class Conn(InputMapper):", "class Conn(InputMapper):  # refactored")
    res = _version(project, tmp_path, "conn2.py", source, same_as=old)
    assert res["input_mapper_id"] != old
    assert res["same_as"]["ok"] and res["same_as"]["compared"] == "outputs"
    assert res["same_as"]["inherited_traces"] >= first["system_queries"]
    again = _learn(project)
    assert again["status"] == "done" and again["hypothesis_states"] == first["hypothesis_states"]
    assert again["system_queries"] < first["system_queries"] / 2  # answered from the inherited traces
    assert f"{again['reused_from_store']} answered by stored traces" in again["progress"]["summary"]
    versions = {a["id"]: a for a in project.input_mappers()}
    assert versions[res["input_mapper_id"]]["inherits"] == old and versions[res["input_mapper_id"]]["current"]
    assert versions[res["input_mapper_id"]]["traces"] > versions[res["input_mapper_id"]]["own_traces"]


def test_a_behaviour_change_inherits_nothing(project, tmp_path):
    # Change a mapped output and verify inheritance reports the differing step and keeps only the replay.
    _conn(project, tmp_path, terminal=False)
    old = project.input_mapper_id
    project.query_sul(["hello", "data"])
    source = CONN.format(reopens=False).replace('"DATA" if self.greeted', '"DATA2" if self.greeted')
    res = _version(project, tmp_path, "conn2.py", source, same_as=old)["same_as"]
    assert not res["ok"] and res["inherited_traces"] == 0
    assert res["inputs"] == ["hello", "data"] and res["step"] == 1
    assert (res["old"], res["new"]) == ("DATA", "DATA2")
    assert len(project.view().queries) == 1  # only the check's own replay


def test_inputs_may_be_added_but_not_removed(project, tmp_path):
    # Add and remove input mapper actions in separate revisions and verify that only the addition allows inheritance.
    _conn(project, tmp_path, terminal=False)
    old = project.input_mapper_id
    project.query_sul(["hello", "bye"])
    added = CONN.format(reopens=False) + (
        "\n    @action()\n    def ping(self):\n        return {'msg': 'PONG'}\n")
    res = _version(project, tmp_path, "conn2.py", added, same_as=old)
    assert res["same_as"]["ok"] and "ping" in res["inputs"]
    removed = CONN.format(reopens=False).replace("    @action()\n    def bye(self):", "    def bye(self):")
    res = _version(project, tmp_path, "conn3.py", removed, same_as=old)["same_as"]
    assert not res["ok"] and "bye" in res["reason"]
    # a parameter added to an existing action: earlier traces sent no value for it
    param = CONN.format(reopens=False).replace(
        "    @action()\n    def data(self):",
        "    @action(params={'text': {'short': 'a', 'long': 'a' * 99}})\n    def data(self, text):")
    assert "def data(self, text)" in param
    res = _version(project, tmp_path, "conn4.py", param, same_as=old)["same_as"]
    assert not res["ok"] and "'data' has new parameters ['text']" in res["reason"]


def test_a_refused_same_as_still_loads_the_input_mapper(project, tmp_path):
    # Add a parameter to an action, which refuses the earlier traces, and verify the result says the new version is
    # loaded and current.
    _conn(project, tmp_path, terminal=False)
    old = project.input_mapper_id
    param = CONN.format(reopens=False).replace(
        "    @action()\n    def data(self):",
        "    @action(params={'text': {'short': 'a', 'long': 'a' * 99}})\n    def data(self, text):")
    res = _version(project, tmp_path, "conn2.py", param, same_as=old)
    assert not res["same_as"]["ok"] and project.input_mapper_id == res["input_mapper_id"] != old
    assert res["same_as"]["next"].startswith(
        f"{res['input_mapper_id']} is loaded and current, without the traces of {old}"
    )


def test_reloading_a_legacy_input_mapper_recovers_its_original_groups(vault, tmp_path):
    # Simulate the legacy store, switch to an input mapper without the grouped action, then recover the split on reload.
    aid = vault.input_mapper_id
    partition = vault.input_abstraction().split("open", None)
    vault.store.set_meta("partition", partition)
    vault.store.set_meta(f"partition:{aid}", None)
    before = vault.inputs()
    _version(vault, tmp_path, "conn.py", CONN.format(reopens=False))
    result = vault.set_input_mapper(tmp_path / "vault.py")

    assert "open[right]" in before and result["inputs"] == before
    assert vault.store.get_meta(f"partition:{aid}") == partition


def test_without_a_output_mapper_raw_observations_are_compared(project, tmp_path):
    # Verify inheritance uses raw equality before an output mapper exists and both queries become visible once one is
    # set.
    (tmp_path / "conn.py").write_text(CONN.format(reopens=False))
    old = project.set_input_mapper(tmp_path / "conn.py")["input_mapper_id"]
    project.query_sul(["hello", "data"])
    res = _version(project, tmp_path, "conn2.py", CONN.format(reopens=False) + "\n# v2\n", same_as=old)
    assert res["same_as"]["ok"] and res["same_as"]["compared"] == "raw"
    (tmp_path / "output_mapper.py").write_text(CONN_OUTPUT_MAPPER)
    project.set_output_mapper(tmp_path / "output_mapper.py")
    assert len(project.view().queries) == 2  # the old query and the check's replay


def test_inherited_evidence_is_frozen_and_scoped_to_its_output_mapper(project, tmp_path):
    # Inherit under a coarse output mapper and verify later parent queries and incompatible output mapper views remain
    # separate.
    _conn(project, tmp_path, terminal=False)
    coarse = tmp_path / "coarse.py"
    coarse.write_text("def abstract(raw): return 'OK'\n")
    project.set_output_mapper(coarse)
    old = project.input_mapper_id
    word = ["hello", "data"]
    first = project.query_sul(word)["query_id"]
    source = CONN.format(reopens=False).replace('"DATA" if self.greeted', '"DATA2" if self.greeted')
    new = _version(project, tmp_path, "conn2.py", source, same_as=old)
    assert new["same_as"]["ok"]
    replay = project.store.list_queries(aid=new["input_mapper_id"])[0]["query_id"]
    project.set_input_mapper(tmp_path / "conn.py")
    project.query_sul(["hello", "data", "data"])
    project.set_input_mapper(tmp_path / "conn2.py")
    assert {r.trace.query_id for r in project.view().queries} == {first, replay}
    fine = project.set_output_mapper(tmp_path / "output_mapper.py")
    assert fine["conflicts"] == 0 and fine["traces"] == 1
    project.set_output_mapper(coarse)
    assert {r.trace.query_id for r in project.view().queries} == {first, replay}


def test_failed_recheck_revokes_prior_inherited_evidence(project, tmp_path):
    # Change the target behind the same revision and verify that a failed replay removes inherited evidence.
    _conn(project, tmp_path, terminal=False)
    old = project.input_mapper_id
    old_query = project.query_sul(["hello", "data"])["query_id"]
    source = "from pathlib import Path\n" + CONN.format(reopens=False).replace(
        '"DATA" if self.greeted',
        '("DRIFTED" if Path(self.config["marker"]).exists() else "DATA") if self.greeted',
    )
    marker = tmp_path / "drift"
    config = {"marker": str(marker)}
    assert _version(project, tmp_path, "changing.py", source, config=config, same_as=old)["same_as"]["ok"]
    marker.touch()
    result = project.set_input_mapper(tmp_path / "changing.py", config, same_as=old)
    assert not result["same_as"]["ok"]
    assert old_query not in {r.trace.query_id for r in project.view().queries}


def test_a_sample_that_is_not_positive_loads_nothing(project, tmp_path):
    # Ask for an empty comparison: the call is refused before the current input mapper changes.
    _conn(project, tmp_path, terminal=False)
    old = project.input_mapper_id
    source = CONN.format(reopens=False) + "# refactored\n"
    with pytest.raises(ValueError, match="sample must be at least 1, got 0.*nothing was loaded"):
        _version(project, tmp_path, "conn2.py", source, same_as=old, sample=0)
    assert project.input_mapper_id == old and len(project.input_mappers()) == 1


def test_a_load_the_budget_cuts_short_reports_the_loaded_input_mapper(project, tmp_path):
    # Use up the budget and load a revision: the result names the input mapper, the comparison and the inputs not run.
    _conn(project, tmp_path, terminal=False)
    old = project.input_mapper_id
    project.query_sul(["hello", "data"])
    project.budget.set(max_queries=1)
    (tmp_path / "conn2.py").write_text(CONN.format(reopens=False) + "# refactored\n")
    (loaded,) = call_tools(project, [("set_input_mapper", {"path": str(tmp_path / "conn2.py"), "same_as": old})])
    res = loaded.structured_content
    assert not loaded.is_error and res["input_mapper_id"] == project.input_mapper_id != old
    assert not res["same_as"]["ok"] and "query budget exhausted" in res["same_as"]["reason"]
    assert not res["validation"]["all_ok"] and res["validation"]["not_run"]["inputs"] == list(res["inputs"])
    assert "query budget exhausted" in res["validation"]["not_run"]["reason"]


def test_an_unfinished_recheck_keeps_the_evidence_reused_before(project, tmp_path):
    # Inherit a trace, use up the budget and load the revision again with same_as: the trace is still reused.
    _conn(project, tmp_path, terminal=False)
    old = project.input_mapper_id
    old_query = project.query_sul(["hello", "data"])["query_id"]
    source = CONN.format(reopens=False) + "# refactored\n"
    assert _version(project, tmp_path, "conn2.py", source, same_as=old)["same_as"]["ok"]
    project.budget.set(max_queries=0)
    again = project.set_input_mapper(tmp_path / "conn2.py", same_as=old)["same_as"]
    assert not again["ok"] and "did not finish" in again["reason"]
    assert old_query in {r.trace.query_id for r in project.view().queries}
