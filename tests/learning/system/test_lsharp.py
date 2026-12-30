"""L# runs on otchri's SUL (its adaptive queries included) and learns what KV learns."""

import json
import random

import pytest
from aalpy.learning_algs.deterministic.ADS import Ads, AdsNode
from conftest import CONN, load_counter, wait_experiment
from conftest import load_conn as _conn

from otchri.core.bounds import BOUNDED, Bounds
from otchri.learning.checks.pipeline import Stop
from otchri.learning.experiments.experiment import Experiment
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.learning.system.sul import RecordingSUL


def _ads(root: AdsNode) -> Ads:
    ads = Ads.__new__(Ads)
    ads.initial_node = root
    ads.reset_to_root()
    return ads


def _sul(project, *, bounds=None, max_outputs=10):
    experiment = Experiment(project, {})
    return RecordingSUL(project, project.view(), experiment.stop_event, max_outputs, random.Random(0),
                        experiment.counts,
                      project.terminal_outputs(), bounds=bounds)


@pytest.mark.parametrize("terminal", [False, True])
def test_lsharp_learns_the_same_model_as_kv(project, tmp_path, terminal, monkeypatch):
    # Verify L# exercises adaptive queries and learns the same transitions as KV with either terminal setting.
    adaptive = []
    original = RecordingSUL.adaptive_query
    monkeypatch.setattr(RecordingSUL, "adaptive_query",
                        lambda self, word, ads: adaptive.append(1) or original(self, word, ads))
    _conn(project, tmp_path, terminal=terminal)
    models = {}
    for algorithm in ("kv", "lsharp"):
        experiment = ExperimentRegistry(project).start(algorithm=algorithm, walks_per_state=20, seed=3)
        st = wait_experiment(experiment)
        assert st["status"] == "done", st
        assert experiment._sul is None
        models[algorithm] = experiment.model
    assert adaptive, "L# made no adaptive query"  # its default separation rule (ADS) uses them
    assert len(models["kv"]["states"]) == len(models["lsharp"]["states"])
    assert sorted(json.dumps(t, sort_keys=True) for t in models["kv"]["transitions"]) == sorted(
        json.dumps(t, sort_keys=True) for t in models["lsharp"]["transitions"])


def test_adaptive_cache_miss_restarts_from_the_root_then_reuses_the_recorded_path(project, tmp_path):
    # Force a partial cache miss, verify replay from the root, and check the next adaptive query reuses it.
    _conn(project, tmp_path, terminal=False)
    project.query_sul(["hello", "data"])
    sul = _sul(project)
    root = AdsNode("data", {"DATA": AdsNode("bye")})
    expected = (["hello", "data", "bye"], ["HELLO", "DATA", "BYE"])

    assert sul.adaptive_query(["hello"], _ads(root)) == expected
    assert sul.adaptive_query(["hello"], _ads(root)) == expected
    assert sul.counts["queries"] == sul.counts["reused"] == 1
    assert project.store.traces(project.input_mapper_id)[-1].actions == tuple(expected[0])


@pytest.mark.parametrize(("inherit", "changed"), [(False, True), (True, True), (True, False)])
def test_adaptive_query_uses_only_evidence_eligible_for_the_active_input_mapper(project, tmp_path, inherit, changed):
    # Check adaptive answers after loading a revision with accepted, rejected, or absent inheritance.
    _conn(project, tmp_path, terminal=False)
    old = project.input_mapper_id
    parent = project.query_sul(["hello", "data"])["query_id"]
    root = AdsNode("data")
    assert _sul(project).adaptive_query(["hello"], _ads(root))[1] == ["HELLO", "DATA"]

    source = CONN.format(reopens=False) + "\n# new version\n"
    if changed:
        source = source.replace('"DATA" if self.greeted', '"DATA2" if self.greeted')
    revised = tmp_path / "revised.py"
    revised.write_text(source)
    result = project.set_input_mapper(revised, same_as=old if inherit else None)
    if inherit:
        assert result["same_as"]["ok"] is (not changed)
    assert (parent in {r.trace.query_id for r in project.view().queries}) is (inherit and not changed)

    sul = _sul(project)
    assert sul.adaptive_query(["hello"], _ads(root))[1] == ["HELLO", "DATA2" if changed else "DATA"]
    assert sul.counts["queries"] == int(not inherit)
    assert sul.counts["reused"] == int(inherit)


def test_adaptive_cache_tracks_bounded_outputs(project, tmp_path):
    # Follow a cached adaptive branch through a blocked input and verify its synthetic output counts toward the limit.
    load_counter(project, tmp_path)
    project.query_sul(["inc", "dec"])
    bounds = Bounds([{"up": ["inc"], "max": 1}])
    root = AdsNode("inc", {BOUNDED: AdsNode("dec")})
    sul = _sul(project, bounds=bounds)

    assert sul.adaptive_query(["inc"], _ads(root)) == (["inc", "inc", "dec"], ["ok", BOUNDED, "ok"])
    assert sul.counts["queries"] == 0 and sul.counts["reused"] == 1

    limited = _sul(project, bounds=bounds, max_outputs=1)
    with pytest.raises(Stop) as stop:
        limited.adaptive_query(["inc"], _ads(root))
    assert stop.value.kind == "output_variety" and stop.value.detail["bounded_output"] == BOUNDED
    assert limited.counts["queries"] == 0


def test_adaptive_cache_keeps_verification_past_a_terminal_output_live(project, tmp_path):
    # Follow a cached prefix to a terminal output and verify a live continuation reports the contradiction.
    _conn(project, tmp_path, reopens=True)
    project.query_sul(["bye", "data"])
    sul = _sul(project)
    root = AdsNode("data", {"NO_CONN": AdsNode("hello")})

    with pytest.raises(Stop) as stop:
        sul.adaptive_query(["bye"], _ads(root))
    assert stop.value.kind == "terminal_violation"
    assert stop.value.detail["inputs"] == ["bye", "data", "hello"]
    assert sul.counts["queries"] == 1
