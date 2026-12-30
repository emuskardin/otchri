"""Growth diagnosis on controlled models and the learning experiment's early-stop path."""

from __future__ import annotations

from collections import deque

import pytest
from aalpy.automata import MealyMachine, MealyState
from conftest import load_counter, wait_experiment

from otchri.analysis.model import model_to_dict
from otchri.learning.experiments.registry import ExperimentRegistry
from otchri.learning.growth import counter_check, growth
from otchri.learning.growth.counting_fields import counting_fields
from otchri.learning.growth.word_runner import project_runner
from otchri.learning.system.sul import RecordingSUL


def snapshot(step, initial, alphabet):
    """Build the reachable fixture states and serialize them like a learned hypothesis."""
    states = {initial: MealyState("fixture0")}
    pending = deque([initial])
    while pending:
        source = pending.popleft()
        for letter in alphabet:
            output, target = step(source, letter)
            if target not in states:
                states[target] = MealyState(f"fixture{len(states)}")
                pending.append(target)
            states[source].transitions[letter] = states[target]
            states[source].output_fun[letter] = output
    return model_to_dict(MealyMachine(states[initial], list(states.values())))


def word_runner(step, initial, observation):
    """Return a reset-and-run function with one output and raw observation per input."""
    def run(word):
        state = initial
        outputs, observations = [], []
        for letter in word:
            output, state = step(state, letter)
            outputs.append(output)
            observations.append(observation(state))
        return outputs, observations

    return run


def push_pop_counter(limit=None):
    """Keep increments silent and reveal an empty counter through decrement failures."""
    def step(count, letter):
        if letter == "inc":
            if limit is None or count < limit:
                count += 1
            return "ok", count
        return ("ok", count - 1) if count > 0 else ("no", 0)

    return step


def draining_counter(limit=None):
    """Switch irreversibly from accumulating increments to draining one item per tick."""
    def step(state, letter):
        count, draining = state
        if letter == "inc":
            if draining:
                return "no", state
            if limit is None or count < limit:
                count += 1
            return "ok", (count, False)
        if letter == "drain":
            return "ok", (count, True)
        if not draining:
            return "no", state
        return ("more", (count - 1, True)) if count > 0 else ("zero", state)

    return step


def test_hidden_counter_is_found_confirmed_and_named():
    # A longer drain suffix distinguishes depths whose increment outputs are identical.
    model = snapshot(draining_counter(limit=6), (0, False), ["inc", "drain", "tick"])
    candidate = growth.pumps(model)[0]
    assert candidate["segment"] == ["inc"]
    assert candidate["tail"] == 6
    assert candidate["segment_outputs"] == "steady"
    assert candidate["undone_by"] is None

    run = word_runner(draining_counter(), (0, False), lambda state: {"n": state[0]})
    report = counter_check.diagnose(model, run)

    assert report["cause"] == "counter"
    assert report["distinct_on_system"] > candidate["length"]
    assert report["suffix_growth"]["block"] == ["tick"]
    assert report["counting"]["fields"][0]["field"] == "n"
    assert report["counting"]["symbols"] == "hidden"
    assert 'start_learning(checks={\'bounds\': [{"up": ["inc"]' in report["next"]
    assert "bounded in the input mapper" in report["next"]


def test_counter_without_a_visible_field_is_still_confirmed():
    # Use separating outputs to classify growth even when raw observations hide the count.
    model = snapshot(draining_counter(limit=6), (0, False), ["inc", "drain", "tick"])
    run = word_runner(draining_counter(), (0, False), lambda state: {"ok": True})

    report = counter_check.diagnose(model, run)

    assert report["cause"] == "counter"
    assert report["counting"]["fields"] == []


def test_push_pop_is_reported_as_nesting():
    # Repeated decrements undo a chain of increments at every sampled depth.
    model = snapshot(push_pop_counter(limit=6), 0, ["inc", "dec"])
    candidate = growth.pumps(model)[0]
    assert candidate["segment"] == ["inc"]
    assert candidate["undone_by"] == ["dec"]

    report = counter_check.diagnose(model, word_runner(push_pop_counter(), 0, lambda count: {"n": count}))

    assert report["cause"] == "nesting"
    assert report["balanced"]["balanced"]
    assert report["balanced"]["tried"] >= 5
    assert '"down": ["dec"]' in report["next"]


def test_query_budget_can_leave_growth_diagnosis_inconclusive():
    # Growth beyond the hypothesis alone cannot compensate for an unfinished probe.
    model = snapshot(push_pop_counter(limit=5), 0, ["inc", "dec"])
    run = word_runner(push_pop_counter(), 0, lambda count: {"n": count})
    requested_words = []
    query_limit = 20

    def track_query(word):
        requested_words.append(word)
        return run(word)

    report = counter_check.diagnose(model, track_query, max_queries=query_limit)

    assert report["distinct_on_system"] > report["model_chain"]
    assert report["cause"] == "inconclusive"
    assert report["queries"] == len(requested_words) == query_limit


def stack(limit=None):
    """Push either symbol and return the most recent one on pop."""
    def step(contents, letter):
        if letter == "pop":
            return (contents[-1], contents[:-1]) if contents else ("empty", contents)
        if limit is None or len(contents) < limit:
            contents += (letter.removeprefix("push_"),)
        return "ok", contents

    return step


def test_stack_is_reported_as_nesting():
    # Recognize push/pop nesting when pop also exposes the top symbol.
    model = snapshot(stack(limit=4), (), ["push_a", "push_b", "pop"])
    report = counter_check.diagnose(model, word_runner(stack(), (), lambda contents: {"depth": len(contents)}))
    assert report["cause"] == "nesting"
    assert report["undone_by"] == ["pop"]


def sequence_counter(limit=None):
    """Earn one count per completed abcde sequence and spend one on f."""
    sequence = "abcde"

    def step(state, letter):
        phase, count = state
        if letter == "f":
            return ("pos", (phase, count - 1)) if count > 0 else ("zero", state)
        if letter != sequence[phase]:
            return "ok", state
        phase = (phase + 1) % len(sequence)
        if phase == 0 and (limit is None or count < limit):
            count += 1
        return "ok", (phase, count)

    return step


def test_long_interleaved_segment_is_found():
    # Detect growth after a whole sequence and avoid suggesting a bound per individual input.
    model = snapshot(sequence_counter(limit=5), (0, 0), list("abcdef"))
    candidate = growth.pumps(model)[0]
    assert candidate["segment"] == list("abcde")
    assert candidate["tail"] >= 5

    report = counter_check.diagnose(model, word_runner(sequence_counter(), (0, 0), lambda state: {"n": state[1]}))

    assert report["cause"] == "nesting"
    assert report["undone_by"] == ["f"]
    assert "start_learning(checks={'bounds'" not in report["next"]


def test_repeated_access_suffix_longer_than_the_short_segment_limit():
    alphabet = [f"step{i}" for i in range(growth.MAX_SEGMENT + 1)]
    measured = []
    for cap in range(1, 10):
        def step(state, letter, cap=cap):
            count, phase = state
            if letter != alphabet[phase]:
                return "reset", (0, 0)
            if phase == len(alphabet) - 1:
                return str(count), (min(count + 1, cap), 0)
            return "ok", (count, phase + 1)

        model = snapshot(step, (0, 0), alphabet)
        chains = growth.pumps(model)
        measured.append((len(model["states"]), chains[0]["tail"]))

    assert chains[0]["segment"] == alphabet
    assert chains[0]["tail"] == growth.pumps(model, segments=[alphabet])[0]["tail"]
    history = [{tuple(alphabet): tail} for _, tail in measured]
    assert growth.counting(history, 3) == [(tuple(alphabet), [tail for _, tail in measured[-3:]])]


def test_large_finite_system_has_no_counter_candidate():
    # Three modulo-seven counters make 343 states but each input follows a cycle.
    axes = "xyz"

    def step(state, letter):
        if letter.startswith("q"):
            axis = axes.index(letter.removeprefix("q"))
            return ("zero" if state[axis] == 0 else "positive"), state
        axis = axes.index(letter)
        counts = list(state)
        counts[axis] = (counts[axis] + 1) % 7
        return "ok", tuple(counts)

    model = snapshot(step, (0, 0, 0), ["x", "y", "z", "qx", "qy", "qz"])

    assert len(model["states"]) == 343
    assert all(candidate["tail"] < growth.SUSPECT for candidate in growth.pumps(model))


@pytest.mark.parametrize("period", [2, 9, 20])
@pytest.mark.parametrize("show_count", [True, False], ids=["visible-count", "hidden-count"])
def test_modular_counter_is_reported_periodic(show_count, period):
    # A count that wraps around is a cycle, also when the check sees it only once (24 repetitions, period 20).
    # Consecutive repetitions always differ in it, so the last one has to be compared with the earlier ones.
    def step(count, letter):
        if letter == "inc":
            return "ok", (count + 1) % period
        return ("ok", count - 1) if count > 0 else ("no", 0)

    model = snapshot(push_pop_counter(limit=4), 0, ["inc", "dec"])
    run = word_runner(step, 0, lambda count: {"n": count} if show_count else {})
    report = counter_check.diagnose(model, run, segment=["inc"])

    assert report["cause"] == "periodic"
    assert report["period"] == period


def test_difference_of_two_fields_is_reported():
    # Identify a steadily widening gap when both numeric fields fluctuate individually.
    observations = [
        {"node": 5, "peer": 5},
        {"node": 3, "peer": 2},
        {"node": 8, "peer": 6},
        {"node": 4, "peer": 1},
    ]

    report = counting_fields(observations, ["ok"] * len(observations))

    assert report["fields"] == [{"field": "node - peer", "values": [0, 1, 2, 3]}]


def test_budget_report_names_the_pump_for_manual_diagnosis(project, tmp_path):
    # Opt out of automatic probing to exercise state-budget evidence and manual confirmation.
    load_counter(project, tmp_path)
    experiment = ExperimentRegistry(project).start(max_states=8, walks_per_state=20, walk_len=12, stop_on_counter=False)
    status = wait_experiment(experiment)

    assert status["status"] == "needs_refinement", status
    report = status["refinement_report"]
    assert report["kind"] == "state_budget"
    assert report["cause"] == "unbounded_state"
    assert report["pumps"][0]["segment"] == ["inc"]
    assert "diagnose_growth" in report["next"]

    diagnosis = counter_check.diagnose(experiment.latest_model, project_runner(project), max_queries=120)
    assert diagnosis["cause"] == "nesting", diagnosis
    assert diagnosis["queries"] <= 120


def test_learning_stops_early_on_a_growing_counter(project, tmp_path):
    # Stop well before the state cap, account for cached and live probes, and persist the report.
    load_counter(project, tmp_path)
    state_budget = 30
    experiment = ExperimentRegistry(project).start(max_states=state_budget)
    status = wait_experiment(experiment)

    assert status["status"] == "needs_refinement", status
    report = status["refinement_report"]
    assert report["kind"] == "unbounded_state"
    assert report["cause"] == "nesting"
    assert report["states"] == status["hypothesis_states"]
    assert report["states"] < state_budget // 2
    assert "start_learning(checks={'bounds'" in report["next"]
    assert "input_mapper" in report["next"]
    diagnosis = report["diagnosis"]
    assert diagnosis["segment"] == ["inc"]
    assert diagnosis["undone_by"] == ["dec"]
    assert diagnosis["balanced"]["balanced"]
    assert diagnosis["distinct_on_system"] > diagnosis["model_chain"]

    checks = [event for event in experiment.events if event["type"] == "growth_check"]
    assert len(checks) == 1, checks
    check = checks[0]
    hypothesis = next(event for event in experiment.events
                      if event["type"] == "hypothesis" and event["round"] == check["round"])
    cached_queries = check["reused"] - hypothesis["reused"]
    live_queries = check["queries"] - hypothesis["queries"]
    assert cached_queries > 0
    assert live_queries > 0
    assert diagnosis["queries"] == check["diagnostic_queries"] == live_queries + cached_queries
    assert diagnosis["queries"] <= counter_check.DEFAULT_MAX_QUERIES
    queries = project.store.list_queries(limit=int(project.store.counts()["queries"]))
    diagnostic_queries = [run for run in queries if run.get("experiment_id") == experiment.id
                          and run["purpose"] == "diagnose"]
    assert len(diagnostic_queries) == live_queries
    assert ExperimentRegistry(project).get(experiment.id).status_dict()["refinement_report"] == report


def test_learning_continues_after_checking_a_finite_counter(project, tmp_path):
    # Finish the capped model without repeating the increment check as its chain grows to the cap.
    cap = 9
    load_counter(project, tmp_path, limit=cap)
    experiment = ExperimentRegistry(project).start(max_states=30, walks_per_state=15)
    status = wait_experiment(experiment)

    assert status["status"] == "done", status
    assert status["hypothesis_states"] == cap + 1
    checks = [event for event in experiment.events if event["type"] == "growth_check" and event["segment"] == ["inc"]]
    assert len(checks) == 1, checks
    check = checks[0]
    assert check["cause"] == "bounded"
    assert check["round"] < status["learning_round"]
    assert 0 < cap - check["tail"] < growth.SUSPECT


def test_timeout_in_growth_check_does_not_count_as_equivalence_testing(project, tmp_path, monkeypatch):
    # Expire the deadline after 30 completed probes, before equivalence testing on that hypothesis.
    load_counter(project, tmp_path)
    observe = RecordingSUL.observe
    answers = 0

    def observe_until_deadline(sul, word):
        nonlocal answers
        if answers == 30:
            sul.deadline = 0.0  # an expired deadline without a wall-clock race
        result = observe(sul, word)
        answers += 1
        return result

    monkeypatch.setattr(RecordingSUL, "observe", observe_until_deadline)
    experiment = ExperimentRegistry(project).start(max_states=30)
    status = wait_experiment(experiment)

    assert answers == 30
    assert status["status"] == "time_limit", status
    assert status["time_limit"]["phase"] == "diagnose"
    assert status["time_limit"]["likely_final"] is False
    assert experiment.model is None


def test_a_visible_toggle_does_not_hide_a_counter():
    # A raw field that alternates is no cycle: the outputs still tell every repetition apart.
    model = snapshot(push_pop_counter(limit=6), 0, ["inc", "dec"])
    run = word_runner(push_pop_counter(), 0, lambda count: {"parity": count % 2})

    report = counter_check.diagnose(model, run)

    assert report["cause"] == "nesting"


@pytest.mark.parametrize("shown", [2, 3])
def test_outputs_that_alternate_do_not_hide_a_counter(shown):
    # Increments show the count modulo a small number, which alone tells consecutive counts apart. Counts that far
    # apart look alike to those outputs, and only as many decrements as the count tell them apart.
    counter = push_pop_counter()

    def step(count, letter):
        return (f"n{count % shown}", count + 1) if letter == "inc" else counter(count, letter)

    def capped(count, letter):
        return (f"n{count % shown}", min(count + 1, 7)) if letter == "inc" else counter(count, letter)

    model = snapshot(capped, 0, ["inc", "dec"])
    report = counter_check.diagnose(model, word_runner(step, 0, lambda count: {}), segment=["inc"])
    assert report["cause"] == "nesting", report


def test_a_word_asked_again_costs_no_query():
    # The check compares each repetition with several others. Every word runs once and counts once.
    asked = []
    run = word_runner(push_pop_counter(), 0, lambda count: {"n": count})

    def track(word):
        asked.append(tuple(word))
        return run(word)

    report = counter_check.diagnose(snapshot(push_pop_counter(limit=6), 0, ["inc", "dec"]), track)
    assert report["queries"] == len(asked) == len(set(asked))
