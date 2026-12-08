from otchri.core.obstree import ObservationTree
from otchri.core.store import COMPLETE, ERROR, TraceStore, adapter_id


def test_obstree_lookup_and_conflict():
    t = ObservationTree()
    assert t.insert(["a", "b"], ["x", "y"], run_id=1) == []
    assert t.lookup(["a", "b"]) == ["x", "y"]
    assert t.lookup(["a"]) == ["x"]
    assert t.lookup(["b"]) is None
    conflicts = t.insert(["a", "b", "c"], ["x", "z", "w"], run_id=2)
    assert len(conflicts) == 1
    c = conflicts[0]
    assert (c.inputs, c.known, c.observed, c.known_run, c.observed_run) == (("a", "b"), "y", "z", 1, 2)
    assert t.lookup(["a", "b", "c"]) is None  # nothing past a conflict is recorded
    assert t.outputs() == {"x": 2, "y": 1}


def test_adapter_id_depends_on_source_and_config():
    assert adapter_id("src", {"u": 1}) == adapter_id("src", {"u": 1})
    assert adapter_id("src", {"u": 1}) != adapter_id("src", {"u": 2})
    assert adapter_id("src", {}) != adapter_id("src2", {})


def test_store_roundtrip(tmp_path):
    s = TraceStore(tmp_path / "s.sqlite")
    aid = s.add_adapter("src", {}, "/x.py", {"a": "doc"})
    assert s.add_adapter("src", {}, "/x.py", {"a": "doc"}) == aid  # idempotent
    r1 = s.add_run(aid, ["a", "a"], [{"v": 1}, {"v": 2}], wall_s=0.5)
    s.add_run(aid, ["a", "a"], [{"v": 1}], status=ERROR, error="boom")
    assert s.run(r1)["steps"] == [{"input": "a", "raw": {"v": 1}}, {"input": "a", "raw": {"v": 2}}]
    assert [t.run_id for t in s.traces(aid)] == [r1]
    failed = s.traces(aid, include_failed=True)[1]
    assert (failed.actions, failed.raws, failed.status) == (("a",), ({"v": 1},), ERROR)
    assert s.counts() == {"queries": 2, "steps": 3, "wall_s": 0.5}
    assert s.traces(aid)[0].status == COMPLETE
    s.set_meta("k", {"x": [1]})
    assert s.get_meta("k") == {"x": [1]}
    s.close()
    # persisted
    s2 = TraceStore(tmp_path / "s.sqlite")
    assert s2.counts()["queries"] == 2
    s2.close()
