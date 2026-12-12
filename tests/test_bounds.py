"""Bounds in the core (inputs not taken past a depth) and partial trace reuse (Adapter.reusable_prefix)."""

from __future__ import annotations

import textwrap

import pytest
from conftest import load_counter
from conftest import wait_job as _wait

from otchri.analysis import model as analysis
from otchri.learning.heuristics.bounds import BOUNDED, Bounds
from otchri.learning.jobs import Jobs

PUSH_POP = [{"up": ["inc"], "down": ["dec"], "max": 3}]


def test_mask_and_merge():
    b = Bounds(PUSH_POP)
    word = ["inc", "inc", "inc", "inc", "dec", "inc", "inc"]
    assert b.mask(word) == [False, False, False, True, False, False, True]
    real, mask = b.split(word)
    assert real == ("inc", "inc", "inc", "dec", "inc") and mask == b.mask(word)
    assert b.merge(mask, ["a", "b", "c", "d", "e"]) == ["a", "b", "c", BOUNDED, "d", "e", BOUNDED]
    assert b.merge(mask, ["a", "b"]) == ["a", "b"]  # a prefix of the real outputs gives a prefix
    # after a terminal output, an input that is not taken answers it (nothing follows a terminal output)
    assert b.merge(mask, ["a", "b", "X", "X", "X"], terminal={"X"}) == ["a", "b", "X", "X", "X", "X", "X"]
    assert Bounds([{"up": ["inc"], "max": 1}]).mask(["dec", "inc", "dec", "inc"]) == [False, False, False, True]


@pytest.mark.parametrize("spec, message", [
    ({"max": 2}, "'up'"), ({"up": ["inc"], "max": 0}, "positive"), ({"up": ["inc"], "down": ["inc"], "max": 1},
                                                                    "both"),
    ({"up": ["nope"], "max": 1}, "outside the alphabet"), ({"up": ["inc"], "max": 1, "min": 0}, "keys"),
])
def test_bad_bounds_are_rejected(spec, message):
    with pytest.raises(ValueError, match=message):
        Bounds([spec], ["inc", "dec"])


@pytest.fixture
def counter(project, tmp_path):
    return load_counter(project, tmp_path)


def test_bounded_counter_converges_and_reuses_unbounded_traces(counter):
    jobs = Jobs(counter)
    first = _wait(jobs.start(max_states=5, walks_per_state=20, walk_len=12))
    assert first["refinement_report"]["cause"] == "unbounded_state"
    st = _wait(jobs.start(max_states=10, walks_per_state=20, walk_len=12, bounds=PUSH_POP))
    assert st["status"] == "done", st
    assert st["hypothesis_states"] == 4  # depth 0..3
    assert st["reused_from_store"] > 0  # the unbounded job's runs answer bounded queries
    job = jobs.get(st["job_id"])
    assert job.brief()["bounds"] == ["['inc'] taken at most 3 deep (['dec'] take one back)"]
    model = job.latest_model
    assert analysis.run(model, ["inc"] * 4)["steps"][-1]["output"] == BOUNDED
    assert analysis.run(model, ["inc"] * 4 + ["dec", "inc"])["steps"][-1]["output"] == "ok"
    # the system never saw a 4th net inc from the bounded job
    for t in counter.store.traces(counter.adapter_id, mapper=counter.mapper_id):
        if counter.store.run(t.run_id).get("job_id") == st["job_id"]:
            depth = 0
            for a in t.actions:
                depth = depth + 1 if a == "inc" else max(0, depth - 1)
                assert depth <= 3


def test_bounds_are_validated_before_the_job_starts(counter):
    with pytest.raises(ValueError, match="outside the alphabet"):
        Jobs(counter).start(bounds=[{"up": ["push"], "max": 2}])


VISIBLE_COUNTER = textwrap.dedent("""
    from otchri.adapter import Adapter, action

    class Counter(Adapter):
        def reset(self):
            self.n = 0

        @action()
        def inc(self):
            self.n += 1
            return {"ok": True, "n": self.n}

        @action()
        def dec(self):
            ok = self.n > 0
            self.n -= ok
            return {"ok": ok, "n": self.n}
""")

BOUNDED_COUNTER = VISIBLE_COUNTER.replace('''    def inc(self):
        self.n += 1
''', '''    def inc(self):
        if self.n >= 2:
            return {"ok": True, "n": self.n, "taken": False}
        self.n += 1
''')
assert BOUNDED_COUNTER != VISIBLE_COUNTER

REUSABLE = BOUNDED_COUNTER + textwrap.indent(textwrap.dedent('''
    def reusable_prefix(self, raws):
        for i, raw in enumerate(raws):
            if raw["n"] >= 2:
                return i + 1  # from here on, an inc is not taken
        return len(raws)
'''), "    ")

TAKEN_MAPPER = "def abstract(raw):\n    return '-' if raw.get('taken') is False else ('ok' if raw['ok'] else 'no')\n"


def _visible_v1(project, tmp_path):
    """Load VISIBLE_COUNTER with TAKEN_MAPPER; returns its adapter id."""
    (tmp_path / "v1.py").write_text(VISIBLE_COUNTER)
    (tmp_path / "mapper.py").write_text(TAKEN_MAPPER)
    v1 = project.load_adapter(tmp_path / "v1.py")["adapter_id"]
    project.set_mapper(tmp_path / "mapper.py")
    return v1


def test_reusable_prefix_keeps_traces_up_to_the_bound(project, tmp_path):
    v1 = _visible_v1(project, tmp_path)
    jobs = Jobs(project)
    _wait(jobs.start(max_states=5, walks_per_state=20, walk_len=12))
    old = project.store.traces(v1, mapper=project.mapper_id)
    assert any(t.raws[-1]["n"] > 2 for t in old)

    (tmp_path / "v2.py").write_text(BOUNDED_COUNTER)  # bounded, but without reusable_prefix
    plain = project.load_adapter(tmp_path / "v2.py", same_as=v1)["same_as"]
    assert not plain["ok"] and plain["inherited_traces"] == 0

    (tmp_path / "v3.py").write_text(REUSABLE)
    loaded = project.load_adapter(tmp_path / "v3.py", same_as=v1)
    reuse = loaded["same_as"]
    assert reuse["ok"] and reuse["cut_by_reusable_prefix"] > 0, reuse
    inherited = {t.run_id: t for t in project.store.traces(loaded["adapter_id"], mapper=project.mapper_id)}
    old_ids = {t.run_id for t in old}
    assert len(old_ids & set(inherited)) == reuse["inherited_traces"]  # the rest: the replayed sample, its own
    for t in old:
        if t.run_id in inherited:
            cut = inherited[t.run_id]
            assert len(cut.actions) <= len(t.actions) and cut.actions == t.actions[:len(cut.actions)]
            assert all(raw["n"] < 2 for raw in cut.raws[:-1])  # nothing kept past the bound

    st = _wait(jobs.start(max_states=10, walks_per_state=20, walk_len=12))
    assert st["status"] == "done" and st["hypothesis_states"] == 3, st  # n = 0, 1, 2
    assert st["reused_from_store"] > 0


def test_bounds_hold_for_lsharp_adaptive_queries(counter):
    st = _wait(Jobs(counter).start(algorithm="lsharp", max_states=10, walks_per_state=20, walk_len=12,
                                   bounds=PUSH_POP))
    assert st["status"] == "done" and st["hypothesis_states"] == 4, st


def test_a_cut_is_passed_down_to_later_versions(project, tmp_path):
    v1 = _visible_v1(project, tmp_path)
    _wait(Jobs(project).start(max_states=5, walks_per_state=20, walk_len=12))
    (tmp_path / "v2.py").write_text(REUSABLE)
    v2 = project.load_adapter(tmp_path / "v2.py", same_as=v1)["adapter_id"]
    (tmp_path / "v3.py").write_text(BOUNDED_COUNTER + "\n# a refactor of v2, without reusable_prefix\n")
    v3 = project.load_adapter(tmp_path / "v3.py", same_as=v2)
    assert v3["same_as"]["ok"], v3
    cut = {t.run_id: len(t.actions) for t in project.store.traces(v2, mapper=project.mapper_id)}
    for t in project.store.traces(v3["adapter_id"], mapper=project.mapper_id):
        if t.run_id in cut:
            assert len(t.actions) <= cut[t.run_id]  # never the steps past the bound again
