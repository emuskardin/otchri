import pytest

from otchri.core.obstree import ObservationTree
from otchri.core.store import COMPLETE, ERROR, TraceStore, adapter_id


def test_obstree_lookup_and_conflict():
    # Insert a trace and a conflicting extension, then check prefix answers, counts, and both witness run IDs.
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
    # Verify that identical adapter inputs produce the same ID and either source or config changes it.
    assert adapter_id("src", {"u": 1}) == adapter_id("src", {"u": 1})
    assert adapter_id("src", {"u": 1}) != adapter_id("src", {"u": 2})
    assert adapter_id("src", {}) != adapter_id("src2", {})


def test_store_roundtrip(tmp_path):
    # Write complete and failed runs, verify their filtering and totals, then check that the totals survive reopening.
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


def test_obstree_rejects_mismatched_lengths_and_answers_the_empty_word():
    # Reject a trace missing an output and verify that the empty query returns an empty answer.
    t = ObservationTree()
    with pytest.raises(ValueError, match="same length"):
        t.insert(["a"], [])
    assert t.lookup([]) == []


def test_terminal_violations_shortest_first():
    # Seed two terminal violations and verify shortest-first ordering and the first witness's run IDs.
    t = ObservationTree()
    t.insert(["a", "x", "x", "y"], ["END", "END", "END", "late"], run_id=1)
    t.insert(["b", "y"], ["END", "early"], run_id=2)
    t.insert(["c", "y"], ["ok", "fine"], run_id=3)
    found = t.terminal_violations(frozenset({"END"}))
    assert [v["inputs"] for v in found] == [["b", "y"], ["a", "x", "x", "y"]]
    assert found[0] == {"inputs": ["b", "y"], "terminal": "END", "observed": "early", "terminal_run": 2,
                             "observed_run": 2}


def test_traces_follow_the_lineage_and_start_after_a_run(tmp_path):
    # Exercise inherited reads and counts across mapper scopes, run-ID cutoffs, cycles, and failed statuses.
    s = TraceStore(tmp_path / "s.sqlite")
    old = s.add_adapter("v1", {}, "/v1.py", {"a": ""})
    new = s.add_adapter("v2", {}, "/v2.py", {"a": ""})
    r1 = s.add_run(old, ["a"], [1])
    r2 = s.add_run(new, ["a", "a"], [1, 2], params=[{"p": "x"}, {}])
    s.add_run(new, ["a"], [], status=ERROR, error="reset failed")  # failed at reset: no steps at all
    assert [t.run_id for t in s.traces(new)] == [r2]
    s.set_inherits(new, old)
    assert s.lineage(new) == [new, old]
    traces = s.traces(new)
    assert [t.run_id for t in traces] == [r1, r2]
    assert traces[1].params == ({"p": "x"}, {}) and traces[1].raws == (1, 2)
    assert [t.run_id for t in s.traces(new, after=r1)] == [r2]
    assert s.traces(new, include_failed=True)[-1].actions == ()
    mapper = s.add_mapper("mapper", "/mapper.py")
    s.set_inherits(old, new, mapper=mapper)  # the snapshot includes r1, which old also owns
    assert s.lineage(new) == [new, old]
    assert [t.run_id for t in s.traces(old, mapper=mapper)] == [r1, r2]
    assert [t.run_id for t in s.traces(old)] == [r1]
    assert s.trace_count(old, mapper) == 2
    assert s.trace_count(old, None) == 1
    s.set_status([r2], ERROR)
    inherited = s.traces(old, mapper=mapper, after=r1, include_failed=True)
    assert [(t.run_id, t.status) for t in inherited] == [(r2, ERROR)]
    assert s.trace_count(old, mapper) == 1
    s.close()


def test_add_run_checks_lengths_and_keeps_counts_current(tmp_path):
    # Reject mismatched run data, then verify that accepted runs update usage totals and sort newest first.
    s = TraceStore(tmp_path / "s.sqlite")
    aid = s.add_adapter("src", {}, "/x.py", {"a": ""})
    with pytest.raises(ValueError, match="more observations"):
        s.add_run(aid, ["a"], [1, 2])
    assert s.counts() == {"queries": 0, "steps": 0, "wall_s": 0}
    s.add_run(aid, ["a", "a"], [1, 2], wall_s=0.25)
    s.add_run(aid, ["a"], [1], wall_s=0.25)
    assert s.counts() == {"queries": 2, "steps": 3, "wall_s": 0.5}
    assert [r["inputs"] for r in s.list_runs(aid, limit=1)] == [["a"]]  # newest first
    s.close()


def test_an_old_store_is_migrated(tmp_path):
    # A store from before parameter classes and adapter lineage gets the new columns on open.
    import json
    import sqlite3

    db = sqlite3.connect(tmp_path / "s.sqlite")
    db.executescript("""
        CREATE TABLE adapters (id TEXT PRIMARY KEY, source TEXT NOT NULL, config TEXT NOT NULL,
                               origin TEXT NOT NULL, inputs TEXT NOT NULL, created REAL NOT NULL);
        CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, adapter_id TEXT NOT NULL, inputs TEXT NOT NULL,
                           status TEXT NOT NULL, error TEXT, purpose TEXT NOT NULL, created REAL NOT NULL,
                           wall_s REAL NOT NULL DEFAULT 0);
        CREATE TABLE steps (run_id INTEGER NOT NULL, idx INTEGER NOT NULL, input TEXT NOT NULL, raw TEXT NOT NULL,
                            PRIMARY KEY (run_id, idx));
    """)
    db.execute("INSERT INTO adapters VALUES ('ad_1', 'src', '{}', '/x.py', ?, 0)", (json.dumps({"a": ""}),))
    db.execute("INSERT INTO runs VALUES (1, 'ad_1', '[\"a\"]', 'complete', NULL, 'explore', 0, 0)")
    db.execute("INSERT INTO steps VALUES (1, 0, 'a', '{\"v\": 1}')")
    db.commit()
    db.close()
    s = TraceStore(tmp_path / "s.sqlite")
    (t,) = s.traces("ad_1")
    assert (t.actions, t.raws, t.params) == (("a",), ({"v": 1},), ({},))
    assert s.adapter("ad_1")["params"] == {} and s.adapter("ad_1")["inherits"] is None
    s.close()
