"""Input bounds, output accounting, and trace reuse across input mapper versions."""

from __future__ import annotations

import pytest
from conftest import COUNTER_INPUT_MAPPER, FIXTURES, OUTPUT_MAPPER, load_counter, wait_experiment

from otchri.analysis import model as analysis
from otchri.core.bounds import BOUNDED, Bounds
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.learning.system.sul import RecordingSUL

PUSH_POP = [{"up": ["inc"], "down": ["dec"], "max": 3}]
SINGLE_INCREMENT = [{"up": ["inc"], "max": 1}]
REUSABLE_COUNTER_INPUT_MAPPER = FIXTURES / "reusable_counter_input_mapper.py"
CAPPED_COUNTER_CONFIG = {"limit": 2, "expose_count": True}
TAKEN_OUTPUT_MAPPER = """\
def abstract(raw):
    if raw.get("taken") is False:
        return "-"
    return "ok" if raw["ok"] else "no"
"""


def test_mask_and_merge():
    # A decrement makes room for one increment, and merging restores skipped outputs in place.
    bounds = Bounds(PUSH_POP)
    word = ["inc", "inc", "inc", "inc", "dec", "inc", "inc"]

    real_word, mask = bounds.split(word)

    assert real_word == ("inc", "inc", "inc", "dec", "inc")
    assert mask == [False, False, False, True, False, False, True]
    assert bounds.mask(word) == mask
    assert bounds.merge(mask, ["a", "b", "c", "d", "e"]) == ["a", "b", "c", BOUNDED, "d", "e", BOUNDED]
    assert bounds.merge(mask, ["a", "b"]) == ["a", "b"]


def test_merge_keeps_an_absorbing_output_at_a_blocked_step():
    # A skipped input after a terminal response repeats the terminal output.
    mask = [False, False, True, False]
    assert Bounds.merge(mask, ["ok", "closed", "closed"], terminal={"closed"}) == ["ok", "closed", "closed", "closed"]


def test_bound_without_down_inputs_keeps_counting():
    # Only listed down inputs can make room under a bound.
    assert Bounds(SINGLE_INCREMENT).mask(["dec", "inc", "dec", "inc"]) == [False, False, False, True]


@pytest.mark.parametrize(("spec", "message"), [
    pytest.param({"max": 2}, "'up'", id="missing-up"),
    pytest.param({"up": ["inc"], "max": 0}, "positive", id="zero-limit"),
    pytest.param({"up": ["inc"], "down": ["inc"], "max": 1}, "both", id="overlapping-inputs"),
    pytest.param({"up": ["nope"], "max": 1}, "outside the alphabet", id="unknown-input"),
    pytest.param({"up": ["inc"], "max": 1, "min": 0}, "keys", id="unknown-key"),
    pytest.param({"up": "inc", "max": 2}, "list of input names", id="string-instead-of-list"),
    pytest.param({"up": ["inc", "inc"], "max": 2}, "duplicate inputs", id="duplicate-input"),
])
def test_bad_bounds_are_rejected(spec, message):
    # Report the specific configuration error before constructing a tracker.
    with pytest.raises(ValueError, match=message):
        Bounds([spec], ["inc", "dec"])


@pytest.fixture
def counter(project, tmp_path):
    """Expose the real counter depth in traces while keeping the learner's ok/no alphabet."""
    return load_counter(project, tmp_path, expose_count=True)


@pytest.mark.parametrize(("algorithm", "workers"), [
    pytest.param("kv", 1, id="kv"),
    pytest.param("kv", 2, id="kv-parallel"),
    pytest.param("lsharp", 1, id="lsharp"),
])
def test_bounded_learning_reuses_safe_prefix_and_limits_all_live_queries(counter, algorithm, workers, monkeypatch):
    # Check the learned bound and every concrete experiment run, including worker isolation probes.
    seed = counter.query_sul(["inc"] * 4)
    assert seed["steps"][-1]["raw"]["n"] == 4

    adaptive_outputs = []
    adaptive_query = RecordingSUL.adaptive_query

    def record_adaptive_outputs(sul, word, ads):
        inputs, outputs = adaptive_query(sul, word, ads)
        adaptive_outputs.append(outputs)
        return inputs, outputs

    monkeypatch.setattr(RecordingSUL, "adaptive_query", record_adaptive_outputs)
    experiment = ExperimentRegistry(counter).start(algorithm=algorithm, workers=workers, bounds=PUSH_POP,
                              max_states=10, walks_per_state=20, walk_len=12)
    status = wait_experiment(experiment)

    assert status["status"] == "done", status
    assert status["hypothesis_states"] == 4
    started = next(event for event in experiment.events if event["type"] == "started")
    first_hypothesis = next(event for event in experiment.events if event["type"] == "hypothesis")
    assert first_hypothesis["reused"] > 0
    assert experiment.workers == workers
    assert experiment.brief()["bounds"] == ["['inc'] taken at most 3 deep (['dec'] take one back)"]
    assert analysis.run(experiment.latest_model, ["inc"] * 4)["steps"][-1]["output"] == BOUNDED
    assert analysis.run(experiment.latest_model, ["inc"] * 4 + ["dec", "inc"])["steps"][-1]["output"] == "ok"
    if algorithm == "lsharp":
        assert any(BOUNDED in outputs for outputs in adaptive_outputs)

    queries = counter.store.list_queries(limit=int(counter.store.counts()["queries"]))
    experiment_queries = [query for query in queries if query.get("experiment_id") == experiment.id]
    assert experiment_queries
    probes = [query for query in experiment_queries if query["purpose"] == "independence"]
    assert started["seeded_traces"] == 1  # stored before the experiment, without the isolation queries
    if workers > 1:
        assert {query["worker"] for query in probes if "worker" in query} == {0, 1}
    for query in experiment_queries:
        steps = counter.store.query(query["query_id"])["steps"]
        assert all(step["raw"]["n"] <= 3 for step in steps), query


def test_bounds_are_validated_before_the_experiment_starts(counter):
    # An input outside the alphabet fails synchronously without registering an experiment.
    experiments = ExperimentRegistry(counter)
    with pytest.raises(ValueError, match="outside the alphabet"):
        experiments.start(bounds=[{"up": ["push"], "max": 2}])
    assert not experiments.experiments


def test_evidence_beyond_the_bound_does_not_count_toward_the_output_budget(project, tmp_path):
    # An older query exposes ten counts, while the bounded model needs only 0–2 and the skip output.
    count_output_mapper = "def abstract(raw):\n    return str(raw['n'])\n"
    load_counter(project, tmp_path, expose_count=True, output_mapper=count_output_mapper)
    old_query = project.query_sul(["inc"] * 10)
    bounds = [{"up": ["inc"], "down": ["dec"], "max": 2}]

    status = wait_experiment(ExperimentRegistry(project).start(max_outputs=4, bounds=bounds))

    assert status["status"] == "done", status
    assert status["hypothesis_states"] == 3
    assert project.store.query(old_query["query_id"])["steps"] == old_query["steps"]


@pytest.fixture
def counter_traces(project, tmp_path):
    """Seed one trace that crosses the future cap and one that stays below it."""
    load_counter(project, tmp_path, expose_count=True, output_mapper=TAKEN_OUTPUT_MAPPER)
    deep_query = project.query_sul(["inc"] * 4)
    shallow_query = project.query_sul(["inc", "dec"])
    return deep_query["query_id"], shallow_query["query_id"]


def test_reusable_prefix_keeps_traces_up_to_the_bound(project, counter_traces):
    # Full replay finds the changed increment; prefix replay retains exactly the valid evidence.
    deep_query_id, shallow_query_id = counter_traces
    previous_id = project.input_mapper_id
    original = {
        trace.query_id: trace for trace in project.store.traces(previous_id, output_mapper=project.output_mapper_id)
    }

    plain = project.set_input_mapper(COUNTER_INPUT_MAPPER, CAPPED_COUNTER_CONFIG, same_as=previous_id)["same_as"]
    assert plain["ok"] is False
    assert plain["old_query"] == deep_query_id
    assert plain["step"] == 2

    loaded = project.set_input_mapper(REUSABLE_COUNTER_INPUT_MAPPER, CAPPED_COUNTER_CONFIG, same_as=previous_id)
    reuse = loaded["same_as"]

    assert reuse["ok"], reuse
    assert reuse["inherited_traces"] == 2
    assert reuse["cut_by_reusable_prefix"] == 1
    traces = {
        trace.query_id: trace
        for trace in project.store.traces(loaded["input_mapper_id"], output_mapper=project.output_mapper_id)
    }
    deep = traces[deep_query_id]
    assert deep.actions == ("inc", "inc")
    assert deep.raws == original[deep_query_id].raws[:2]
    assert traces[shallow_query_id] == original[shallow_query_id]

    status = wait_experiment(ExperimentRegistry(project).start(max_states=10, walks_per_state=20, walk_len=12))
    assert status["status"] == "done", status
    assert status["hypothesis_states"] == 3


def test_cached_blocked_input_counts_as_an_extra_output(counter):
    # A synthetic bounded output exceeds the output budget even when its real prefix is cached.
    counter.query_sul(["inc"])

    status = wait_experiment(ExperimentRegistry(counter).start(alphabet=["inc"], bounds=SINGLE_INCREMENT,
                                                               max_outputs=1))

    assert status["status"] == "needs_refinement", status
    report = status["refinement_report"]
    assert report["kind"] == "output_variety"
    assert report["bounded_output"] == BOUNDED
    assert report["distinct_outputs"] == 2
    assert status["system_queries"] == 0


def test_cached_terminal_and_bounded_answers_have_separate_counters(project, tmp_path):
    load_counter(project, tmp_path, output_mapper=OUTPUT_MAPPER + "\nTERMINAL = {'ok'}\n")
    project.query_sul(["inc"])
    experiments = ExperimentRegistry(project)
    source = experiments.start(alphabet=["inc"], bounds=SINGLE_INCREMENT, walks_per_state=0)
    assert wait_experiment(source)["status"] == "done"
    project.add_scenarios([{"inputs": ["inc", "inc", "inc"]}])

    status = wait_experiment(experiments.start(verify=source.id, oracle="scenarios"))

    assert status["status"] == "not_tested"
    assert status["system_queries"] == 0 and status["reused_from_store"] == 1
    assert status["synthetic_steps"] == 2
    assert status["model_status"]["oracle_comparisons"] == {"completed": 1, "passed": 1, "planned": 1}


def test_cached_terminal_output_needs_no_budget_for_an_unseen_bounded_output(project, tmp_path):
    # A skipped input after an absorbing output does not consume another output slot.
    load_counter(project, tmp_path, output_mapper=OUTPUT_MAPPER + "\nTERMINAL = {'ok'}\n")
    project.query_sul(["inc"])

    experiment = ExperimentRegistry(project).start(alphabet=["inc"], bounds=SINGLE_INCREMENT, max_outputs=1)
    status = wait_experiment(experiment)

    assert status["status"] == "done", status
    assert status["system_queries"] == 0
    assert [step["output"] for step in analysis.run(experiment.latest_model, ["inc", "inc"])["steps"]] == ["ok", "ok"]


def test_a_cut_is_passed_down_to_later_versions(project, counter_traces):
    # A later revision inherits the same truncated run even without a prefix hook of its own.
    deep_query_id, _ = counter_traces
    bounded = project.set_input_mapper(
        REUSABLE_COUNTER_INPUT_MAPPER, CAPPED_COUNTER_CONFIG, same_as=project.input_mapper_id
    )
    assert bounded["same_as"]["cut_by_reusable_prefix"] == 1
    bounded_id = bounded["input_mapper_id"]

    later = project.set_input_mapper(COUNTER_INPUT_MAPPER, CAPPED_COUNTER_CONFIG, same_as=bounded_id)

    assert later["same_as"]["ok"], later
    traces = {
        trace.query_id: trace
        for trace in project.store.traces(later["input_mapper_id"], output_mapper=project.output_mapper_id)
    }
    assert traces[deep_query_id].actions == ("inc", "inc")
    assert [raw["n"] for raw in traces[deep_query_id].raws] == [1, 2]
