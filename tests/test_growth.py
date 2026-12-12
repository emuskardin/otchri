"""Growth diagnosis: pump chains in a hypothesis, confirmation on the system, counting fields."""

from __future__ import annotations

from collections import deque

from conftest import load_counter
from conftest import wait_job as _wait

from otchri.learning.heuristics import growth
from otchri.learning.jobs import Jobs


def build(step, init, inputs):
    """Serialize a finite system the way model_to_dict does (breadth-first ids, shortest access words)."""
    access, order, queue = {init: []}, [init], deque([init])
    while queue:
        s = queue.popleft()
        for a in inputs:
            t = step(s, a)[1]
            if t not in access:
                access[t] = access[s] + [a]
                order.append(t)
                queue.append(t)
    name = {s: f"s{i}" for i, s in enumerate(order)}
    return {"initial": "s0", "inputs": sorted(inputs),
            "states": [{"id": name[s], "access": access[s]} for s in order],
            "transitions": [{"src": name[s], "input": a, "output": step(s, a)[0], "dst": name[step(s, a)[1]]}
                            for s in order for a in inputs]}


def runner(step, init, raw):
    """Run abstract words on a system given as a step function."""
    def run(word):
        s, outs, raws = init, [], []
        for a in word:
            o, s = step(s, a)
            outs.append(o)
            raws.append(raw(s))
        return outs, raws
    return run


def counter(bound):
    """inc/dec counter whose outputs only say whether dec succeeded (inc's output never changes): push and pop."""
    def step(n, a):
        if a == "inc":
            return "ok", min(n + 1, bound)
        return ("ok", n - 1) if n > 0 else ("no", 0)
    return step


def drain(bound):
    """A count with no way back: inc counts up; after drain, each tick counts down and says when it is empty."""
    def step(s, a):
        n, draining = s
        if a == "inc":
            return ("no", s) if draining else ("ok", (min(n + 1, bound), False))
        if a == "drain":
            return "ok", (n, True)
        if not draining:
            return "no", s
        return ("more", (n - 1, True)) if n > 0 else ("zero", s)
    return step


def test_hidden_counter_is_found_confirmed_and_named():
    model = build(drain(6), (0, False), ["inc", "drain", "tick"])
    top = growth.pumps(model)[0]
    assert top["segment"] == ["inc"] and top["tail"] == 6 and top["segment_outputs"] == "steady"
    assert top["undone_by"] is None
    real = runner(drain(10**9), (0, False), lambda s: {"n": s[0], "status": "up"})
    report = growth.diagnose(model, real)
    assert report["cause"] == "counter" and report["distinct_on_system"] > top["length"]
    assert report["suffix_growth"]["block"] == ["tick"]  # drain·tick^k separates k from k+1: the suffix is extended
    assert report["counting"]["fields"][0]["field"] == "n" and report["counting"]["symbols"] == "hidden"
    assert "bounded in the adapter" in report["next"] and "['inc']" in report["next"]
    assert 'start_learning(bounds=[{"up": ["inc"]' in report["next"]


def test_counter_without_a_visible_field_is_still_confirmed():
    model = build(drain(6), (0, False), ["inc", "drain", "tick"])
    report = growth.diagnose(model, runner(drain(10**9), (0, False), lambda s: {"ok": True}))
    assert report["cause"] == "counter" and report["counting"]["fields"] == []
    assert "raw observations do not show" in report["explanation"]


def test_push_pop_is_reported_as_nesting():
    model = build(counter(6), 0, ["inc", "dec"])
    top = growth.pumps(model)[0]
    assert top["segment"] == ["inc"] and top["undone_by"] == ["dec"]
    report = growth.diagnose(model, runner(counter(10**9), 0, lambda n: {"n": n}))
    assert report["cause"] == "nesting" and report["balanced"]["balanced"] and report["balanced"]["tried"] >= 5
    assert "depth" in report["next"] and "['dec']" in report["next"]


def stack(bound):
    """A real stack of a and b: pop answers what was pushed last."""
    def step(s, x):
        if x == "pop":
            return (s[-1], s[:-1]) if s else ("empty", s)
        return "ok", (s + (x[-1],))[:bound] if len(s) < bound else s
    return step


def test_stack_is_reported_as_nesting():
    model = build(stack(4), (), ["push_a", "push_b", "pop"])
    report = growth.diagnose(model, runner(stack(10**9), (), lambda s: {"depth": len(s)}))
    assert report["cause"] == "nesting" and report["undone_by"] == ["pop"]


def cycle_counter(bound):
    """A count that goes up once per completed a·b·c·d·e (any other input leaves the phase); f spends one."""
    word = "abcde"

    def step(s, x):
        phase, n = s
        if x == "f":
            return ("pos", (phase, n - 1)) if n > 0 else ("zero", s)
        if x == word[phase]:
            phase = (phase + 1) % 5
            return "ok", (phase, min(n + (phase == 0), bound))
        return "ok", s
    return step


def test_long_interleaved_segment_is_found():
    model = build(cycle_counter(5), (0, 0), list("abcdef"))
    top = growth.pumps(model)[0]
    assert sorted(top["segment"]) == list("abcde") and top["tail"] >= 5
    report = growth.diagnose(model, runner(cycle_counter(10**9), (0, 0), lambda s: {"n": s[1]}))
    assert report["cause"] == "nesting" and report["undone_by"] == ["f"]  # f spends what a·b·c·d·e earned


def test_large_finite_system_has_no_counter_candidate():
    def step(s, a):  # three counters modulo 7: 343 states, every input a pure cycle
        s = list(s)
        if a in "xyz":
            s["xyz".index(a)] = (s["xyz".index(a)] + 1) % 7
            return "ok", tuple(s)
        return str(s["xyz".index(a[1])] == 0), tuple(s)
    model = build(step, (0, 0, 0), ["x", "y", "z", "qx", "qy", "qz"])
    assert len(model["states"]) == 343
    assert all(c["tail"] < growth.SUSPECT for c in growth.pumps(model))


def test_modular_counter_is_reported_periodic():
    def modular(n, a):  # inc wraps at 9: finite, though the hypothesis has only seen a few values
        if a == "inc":
            return "ok", (n + 1) % 9
        return ("ok", n - 1) if n > 0 else ("no", 0)
    model = build(counter(4), 0, ["inc", "dec"])
    report = growth.diagnose(model, runner(modular, 0, lambda n: {"n": n}), segment=["inc"])
    assert report["cause"] == "periodic" and report["period"] == 9


def test_difference_of_two_fields_is_reported():
    raws = [{"node": x, "peer": y} for x, y in [(5, 5), (3, 2), (8, 6), (4, 1)]]  # neither alone is monotone
    found = growth.counting_fields(raws, ["s"] * 4)
    assert [f["field"] for f in found["fields"]] == ["node - peer"]
    assert found["fields"][0]["values"] == [0, 1, 2, 3]


def test_budget_report_names_the_pump_and_the_tool_confirms_it(project, tmp_path):
    load_counter(project, tmp_path)
    jobs = Jobs(project)
    st = _wait(jobs.start(max_states=8, walks_per_state=20, walk_len=12, stop_on_counter=False))
    report = st["refinement_report"]
    assert report["cause"] == "unbounded_state" and report["pumps"][0]["segment"] == ["inc"]
    assert "diagnose_growth" in report["next"]
    model = jobs.get(st["job_id"]).latest_model
    diag = growth.diagnose(model, growth.project_runner(project), max_queries=120)
    assert diag["cause"] == "nesting", diag  # dec takes back what inc counted
    assert diag["queries"] <= 120


def test_a_visible_toggle_does_not_hide_a_counter():
    model = build(counter(6), 0, ["inc", "dec"])  # the raw field alternates, the count behind it does not
    report = growth.diagnose(model, runner(counter(10**9), 0, lambda n: {"parity": n % 2}))
    assert report["cause"] == "nesting" and report.get("raw_period_refuted") == 2
