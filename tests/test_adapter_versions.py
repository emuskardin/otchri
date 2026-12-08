"""Adapter versions: a new version inherits an earlier one's traces only if it answers a sample of them the same."""

from conftest import wait_job
from test_parallel_terminal import CONN, CONN_MAPPER, _conn

from otchri.learning.jobs import Jobs


def _version(project, tmp_path, name, source, **kw):
    (tmp_path / name).write_text(source)
    return project.load_adapter(tmp_path / name, **kw)


def _learn(project):
    return wait_job(Jobs(project).start(walks_per_state=20, seed=3))


def test_a_refactor_inherits_the_traces_and_learning_reuses_them(project, tmp_path):
    _conn(project, tmp_path, terminal=False)
    old = project.adapter_id
    first = _learn(project)
    source = CONN.format(reopens=False).replace("class Conn(Adapter):", "class Conn(Adapter):  # refactored")
    res = _version(project, tmp_path, "conn2.py", source, same_as=old)
    assert res["adapter_id"] != old
    assert res["same_as"]["ok"] and res["same_as"]["compared"] == "outputs"
    assert res["same_as"]["inherited_traces"] >= first["system_queries"]
    again = _learn(project)
    assert again["status"] == "done" and again["hypothesis_states"] == first["hypothesis_states"]
    assert again["system_queries"] < first["system_queries"] / 2  # answered from the inherited traces
    versions = {a["id"]: a for a in project.adapters()}
    assert versions[res["adapter_id"]]["inherits"] == old and versions[res["adapter_id"]]["current"]
    assert versions[res["adapter_id"]]["traces"] > versions[res["adapter_id"]]["own_traces"]


def test_a_behaviour_change_inherits_nothing(project, tmp_path):
    _conn(project, tmp_path, terminal=False)
    old = project.adapter_id
    project.run_word(["hello", "data"])
    source = CONN.format(reopens=False).replace('"DATA" if self.greeted', '"DATA2" if self.greeted')
    res = _version(project, tmp_path, "conn2.py", source, same_as=old)["same_as"]
    assert not res["ok"] and res["inherited_traces"] == 0
    assert res["inputs"] == ["hello", "data"] and res["step"] == 1
    assert (res["old"], res["new"]) == ("DATA", "DATA2")
    assert len(project.view().runs) == 1  # only the check's own replay


def test_inputs_may_be_added_but_not_removed(project, tmp_path):
    _conn(project, tmp_path, terminal=False)
    old = project.adapter_id
    project.run_word(["hello", "bye"])
    added = CONN.format(reopens=False) + (
        "\n    @action()\n    def ping(self):\n        return {'msg': 'PONG'}\n")
    res = _version(project, tmp_path, "conn2.py", added, same_as=old)
    assert res["same_as"]["ok"] and "ping" in res["inputs"]
    removed = CONN.format(reopens=False).replace("    @action()\n    def bye(self):", "    def bye(self):")
    res = _version(project, tmp_path, "conn3.py", removed, same_as=old)["same_as"]
    assert not res["ok"] and "bye" in res["reason"]


def test_without_a_mapper_raw_observations_are_compared(project, tmp_path):
    (tmp_path / "conn.py").write_text(CONN.format(reopens=False))
    old = project.load_adapter(tmp_path / "conn.py")["adapter_id"]
    project.run_word(["hello", "data"])
    res = _version(project, tmp_path, "conn2.py", CONN.format(reopens=False) + "\n# v2\n", same_as=old)
    assert res["same_as"]["ok"] and res["same_as"]["compared"] == "raw"
    (tmp_path / "mapper.py").write_text(CONN_MAPPER)
    project.set_mapper(tmp_path / "mapper.py")
    assert len(project.view().runs) == 2  # the old run and the check's replay
