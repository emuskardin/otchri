from otchri.analysis.model import differences


def mealy(initial, rows):
    """rows: (src, input, output, dst)"""
    states = sorted({r[0] for r in rows} | {r[3] for r in rows})
    return {"initial": initial, "inputs": sorted({r[1] for r in rows}),
            "states": [{"id": s} for s in states],
            "transitions": [{"src": s, "input": a, "output": o, "dst": d} for s, a, o, d in rows]}


# a two-state toggle, and a variant whose second "on" fails
A = mealy("s0", [("s0", "on", "ok", "s1"), ("s0", "off", "fail", "s0"),
                 ("s1", "on", "ok", "s1"), ("s1", "off", "ok", "s0")])
B = mealy("s0", [("s0", "on", "ok", "s1"), ("s0", "off", "fail", "s0"),
                 ("s1", "on", "fail", "s1"), ("s1", "off", "ok", "s0")])


def test_identical_models_are_equivalent():
    assert differences(A, A)["equivalent"]


def test_shortest_difference_per_kind():
    res = differences(A, B)
    assert not res["equivalent"] and res["difference_kinds"] == 1
    d = res["differences"][0]
    assert d["word"] == ["on", "on"] and (d["output_a"], d["output_b"]) == ("ok", "fail")
    assert d["outputs_a"] == ["ok", "ok"] and d["outputs_b"] == ["ok", "fail"]


def test_distinguishing_states_of_one_model():
    res = differences(A, A, start_a="s0", start_b="s1")
    assert res["differences"][0]["word"] == ["off"]


def test_only_shared_inputs_are_compared():
    C = mealy("s0", [("s0", "on", "ok", "s0"), ("s0", "reset", "ok", "s0")])
    res = differences(A, C)
    assert res["shared_inputs"] == ["on"] and res["only_in_a"] == ["off"] and res["only_in_b"] == ["reset"]
