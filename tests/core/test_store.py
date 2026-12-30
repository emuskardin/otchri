"""The trace store: queries, input mapper lineage, counts, and migration."""

import json
import sqlite3

import pytest

from otchri.core.store import COMPLETE, ERROR, TraceStore, input_mapper_id


def test_input_mapper_id_depends_on_source_and_config():
    # Verify that identical input mapper inputs produce the same ID and either source or config changes it.
    assert input_mapper_id("src", {"u": 1}) == input_mapper_id("src", {"u": 1})
    assert input_mapper_id("src", {"u": 1}) != input_mapper_id("src", {"u": 2})
    assert input_mapper_id("src", {}) != input_mapper_id("src2", {})


def test_store_roundtrip(tmp_path):
    # Write complete and failed queries, verify their filtering and totals, then check that the totals survive
    # reopening.
    s = TraceStore(tmp_path / "s.sqlite")
    aid = s.add_input_mapper("src", {}, "/x.py", {"a": "doc"})
    assert s.add_input_mapper("src", {}, "/x.py", {"a": "doc"}) == aid  # idempotent
    r1 = s.add_query(aid, ["a", "a"], [{"v": 1}, {"v": 2}], wall_s=0.5)
    s.add_query(aid, ["a", "a"], [{"v": 1}], status=ERROR, error="boom")
    assert s.query(r1)["steps"] == [{"input": "a", "raw": {"v": 1}}, {"input": "a", "raw": {"v": 2}}]
    assert [t.query_id for t in s.traces(aid)] == [r1]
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


def test_traces_follow_the_lineage_and_start_after_a_query(tmp_path):
    # Exercise inherited reads and counts across output mapper scopes, run-ID cutoffs, cycles, and failed statuses.
    s = TraceStore(tmp_path / "s.sqlite")
    old = s.add_input_mapper("v1", {}, "/v1.py", {"a": ""})
    new = s.add_input_mapper("v2", {}, "/v2.py", {"a": ""})
    r1 = s.add_query(old, ["a"], [1])
    r2 = s.add_query(new, ["a", "a"], [1, 2], params=[{"p": "x"}, {}])
    s.add_query(new, ["a"], [], status=ERROR, error="reset failed")  # failed at reset: no steps at all
    assert [t.query_id for t in s.traces(new)] == [r2]
    s.set_inherits(new, old)
    assert s.lineage(new) == [new, old]
    traces = s.traces(new)
    assert [t.query_id for t in traces] == [r1, r2]
    assert traces[1].params == ({"p": "x"}, {}) and traces[1].raws == (1, 2)
    assert [t.query_id for t in s.traces(new, after=r1)] == [r2]
    assert s.traces(new, include_failed=True)[-1].actions == ()
    output_mapper = s.add_output_mapper("output_mapper", "/output_mapper.py")
    s.set_inherits(old, new, output_mapper=output_mapper)  # the snapshot includes r1, which old also owns
    assert s.lineage(new) == [new, old]
    assert [t.query_id for t in s.traces(old, output_mapper=output_mapper)] == [r1, r2]
    assert [t.query_id for t in s.traces(old)] == [r1]
    assert s.trace_count(old, output_mapper) == 2
    assert s.trace_count(old, None) == 1
    s.set_status([r2], ERROR)
    inherited = s.traces(old, output_mapper=output_mapper, after=r1, include_failed=True)
    assert [(t.query_id, t.status) for t in inherited] == [(r2, ERROR)]
    assert s.trace_count(old, output_mapper) == 1
    s.close()


def test_add_run_checks_lengths_and_keeps_counts_current(tmp_path):
    # Reject mismatched query data, then verify that accepted queries update usage totals and sort newest first.
    s = TraceStore(tmp_path / "s.sqlite")
    aid = s.add_input_mapper("src", {}, "/x.py", {"a": ""})
    with pytest.raises(ValueError, match="more observations"):
        s.add_query(aid, ["a"], [1, 2])
    assert s.counts() == {"queries": 0, "steps": 0, "wall_s": 0}
    s.add_query(aid, ["a", "a"], [1, 2], wall_s=0.25)
    s.add_query(aid, ["a"], [1], wall_s=0.25)
    assert s.counts() == {"queries": 2, "steps": 3, "wall_s": 0.5}
    assert [r["inputs"] for r in s.list_queries(aid, limit=1)] == [["a"]]  # newest first
    s.close()


def test_an_old_store_is_migrated(tmp_path):
    # Open a store from before parameter classes and verify the renamed tables and added columns preserve its trace.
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
    assert s.input_mapper("ad_1")["params"] == {} and s.input_mapper("ad_1")["inherits"] is None
    s.close()


def test_events_and_entries_of_an_earlier_version_are_read_under_the_new_names(tmp_path):
    # Earlier versions called an experiment a job and a query a run. Their events and entries are read with the new
    # names, except for an experiment's own number of queries, which always had that name.
    store = TraceStore(tmp_path / "s.sqlite")
    with sqlite3.connect(tmp_path / "s.sqlite") as db:
        db.execute("INSERT INTO events (t, kind, data) VALUES (0, 'learning', ?)",
                   (json.dumps({"job": "job_1", "type": "started", "params": {"seed": 1}, "queries": 5}),))
        db.execute("INSERT INTO meta VALUES ('candidates', ?)", (json.dumps([{"id": "c1", "job_ids": ["job_1"],
                                                                            "run_ids": [7]}]),))
        db.execute("INSERT INTO meta VALUES ('findings', ?)", (json.dumps([{"id": "f1", "jobs": ["job_1"],
                                                                          "runs": [7], "candidates": ["c1"]}]),))
    db.close()
    (event,) = store.events(kind="learning")
    assert event["data"]["experiment"] == "job_1" and event["data"]["queries"] == 5
    assert store.learning_params("job_1") == {"seed": 1}
    assert store.get_meta("candidates") == [{"id": "c1", "experiment_ids": ["job_1"], "query_ids": [7]}]
    assert store.get_meta("findings") == [{"id": "f1", "experiments": ["job_1"], "queries": [7],
                                           "suspected_bugs": ["c1"]}]
    store.close()


def test_a_phase_saved_as_preflight_is_read_as_the_abstraction_check(tmp_path):
    # Save a phase under the name it had in earlier versions, and expect the name that the code uses now.
    store = TraceStore(tmp_path / "t.sqlite")
    store.log_event("learning", {"type": "phase", "phase": "preflight", "round": 0})
    assert store.events(kind="learning")[0]["data"]["phase"] == "abstraction_check"


def test_saved_experiments_use_current_mapper_fields(tmp_path):
    # Read a saved experiment under the new field names and preserve input names that happen to match old fields.
    store = TraceStore(tmp_path / "s.sqlite")
    old = {"adapter_id": "ad_1", "mapper_id": "mp_1", "input_partition": {"mapper_id": {"all": []}}}
    expected = {"input_mapper_id": "ad_1", "output_mapper_id": "mp_1", "input_partition": old["input_partition"]}
    store.log_event("learning", {"experiment": "e1", "type": "admitted", "params": old})
    assert store.learning_params("e1") == expected
    assert store.events(kind="learning")[0]["data"]["params"] == expected
    store.close()


def test_what_is_saved_comes_back_unchanged_and_events_keep_their_names_on_disk(tmp_path):
    # Save an event and an input partition whose inputs are called like the translated fields: both come back as they
    # were, and on disk the event has the names that earlier versions used.
    store = TraceStore(tmp_path / "s.sqlite")
    event = {"experiment": "experiment_1", "type": "checks", "queries": 3}
    partition = {"job": {"all": []}, "runs": {"all": []}, "queries": {"all": []}}
    store.log_event("learning", event)
    store.set_meta("partition:ad_1", partition)
    assert [e["data"] for e in store.events()] == [event]
    assert store.get_meta("partition:ad_1") == partition
    store.close()
    with sqlite3.connect(tmp_path / "s.sqlite") as db:
        saved = db.execute("SELECT data FROM events").fetchone()[0]
    db.close()
    assert json.loads(saved) == {"job": "experiment_1", "type": "checks", "queries": 3}


def test_a_failed_query_keeps_the_input_that_failed(tmp_path):
    # A query fails at its second input: the record has the input and its classes, which no observation shows.
    store = TraceStore(tmp_path / "s.sqlite")
    failed = store.add_query("ad_1", ["open", "send"], [1], status="error", error="hung", attempted_steps=2,
                             params=[{}, {"kind": "a"}])
    assert store.query(failed)["failed_step"] == {"index": 1, "input": "send", "params": {"kind": "a"}}
    assert "failed_step" not in store.query(store.add_query("ad_1", ["open"], [1]))
    store.close()
