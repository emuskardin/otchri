"""The observation tree: lookups, conflicts, and terminal violations."""

import pytest

from otchri.core.obstree import ObservationTree


def test_obstree_lookup_and_conflict():
    # Insert a trace and a conflicting extension, then check prefix answers, counts, and both witness query IDs.
    t = ObservationTree()
    assert t.insert(["a", "b"], ["x", "y"], query_id=1) == []
    assert t.lookup(["a", "b"]) == ["x", "y"]
    assert t.lookup(["a"]) == ["x"]
    assert t.lookup(["b"]) is None
    conflicts = t.insert(["a", "b", "c"], ["x", "z", "w"], query_id=2)
    assert len(conflicts) == 1
    c = conflicts[0]
    assert (c.inputs, c.known, c.observed, c.known_query, c.observed_query) == (("a", "b"), "y", "z", 1, 2)
    assert t.lookup(["a", "b", "c"]) is None  # nothing past a conflict is recorded
    assert t.outputs() == {"x": 2, "y": 1}


def test_obstree_rejects_mismatched_lengths_and_answers_the_empty_word():
    # Reject a trace missing an output and verify that the empty query returns an empty answer.
    t = ObservationTree()
    with pytest.raises(ValueError, match="same length"):
        t.insert(["a"], [])
    assert t.lookup([]) == []


def test_terminal_violations_shortest_first():
    # Seed two terminal violations and verify shortest-first ordering and the first witness's query IDs.
    t = ObservationTree()
    t.insert(["a", "x", "x", "y"], ["END", "END", "END", "late"], query_id=1)
    t.insert(["b", "y"], ["END", "early"], query_id=2)
    t.insert(["c", "y"], ["ok", "fine"], query_id=3)
    found = t.terminal_violations(frozenset({"END"}))
    assert [v["inputs"] for v in found] == [["b", "y"], ["a", "x", "x", "y"]]
    assert found[0] == {"inputs": ["b", "y"], "terminal": "END", "observed": "early", "terminal_query": 2,
                             "observed_query": 2}
