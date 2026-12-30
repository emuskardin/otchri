import textwrap

import pytest

from otchri.input_mapper.host import InputMapperHost, OutputMapperHost, WorkerError, WorkerTimeout

COUNTER = textwrap.dedent("""
    import time
    from otchri.input_mapper import InputMapper, action

    class Counter(InputMapper):
        def reset(self):
            self.n = 0
            print("noise on stdout must not break the protocol")

        @action(doc="increment")
        def inc(self):
            self.n += 1
            return {"n": self.n, "start": self.config.get("start")}

        @action()
        def boom(self):
            raise RuntimeError("input mapper bug")

        @action()
        def hang(self):
            time.sleep(30)

        @action()
        def not_json(self):
            return object()
""")


@pytest.fixture
def host(tmp_path):
    path = tmp_path / "counter.py"
    path.write_text(COUNTER)
    h = InputMapperHost(path, {"start": 7}, tmp_path / "log.txt", step_timeout=1.0, reset_timeout=5.0)
    yield h
    h.close()


def test_lifecycle_and_state(host):
    # Start the worker, verify action metadata and configured responses, and confirm reset clears the counter.
    info = host.start()
    assert info["input_mapper"] == "Counter"
    assert set(info["inputs"]) == {"inc", "boom", "hang", "not_json"}
    assert info["inputs"]["inc"] == "increment"
    host.reset()
    assert host.step("inc") == {"n": 1, "start": 7}
    assert host.step("inc") == {"n": 2, "start": 7}
    host.reset()
    assert host.step("inc")["n"] == 1


def test_input_mapper_errors_are_reported_not_fatal(host):
    # Trigger execution, serialization, and unknown-input errors, then verify the same worker still responds.
    host.start()
    host.reset()
    with pytest.raises(WorkerError, match="input mapper bug") as exc:
        host.step("boom")
    assert "RuntimeError" in exc.value.traceback
    with pytest.raises(WorkerError, match="TypeError"):
        host.step("not_json")
    with pytest.raises(WorkerError, match="unknown input"):
        host.step("nope")
    assert host.step("inc")["n"] == 1  # worker survived


def test_timeout_kills_worker_and_requires_reset(host, monkeypatch):
    # Time out a step and verify that only reset can restart the worker and make steps succeed again.
    host.start()
    host.reset()
    with monkeypatch.context() as patch:
        patch.setattr(host, "step_timeout", 0.1)
        with pytest.raises(WorkerTimeout):
            host.step("hang")
    with pytest.raises(WorkerError, match="must restart from reset"):
        host.step("inc")
    host.reset()  # restarts the worker
    assert host.step("inc")["n"] == 1


def test_bad_input_mapper_file(tmp_path):
    # Start an input mapper with no actions and check that the worker reports the missing declarations.
    path = tmp_path / "bad.py"
    path.write_text("from otchri.input_mapper import InputMapper\nclass A(InputMapper):\n    pass\n")
    h = InputMapperHost(path, {}, tmp_path / "log.txt")
    with pytest.raises(WorkerError, match="no @action"):
        h.start()
    h.close()


def test_action_declarations_are_checked():
    # Reject an empty parameter class map and class names with invalid identifier syntax.
    from otchri.input_mapper import action

    with pytest.raises(ValueError, match="non-empty dict"):
        action(params={"qty": {}})
    with pytest.raises(ValueError, match="must be identifiers"):
        action(params={"qty": {"one item": 1}})


def test_collect_actions_names_and_duplicates():
    # Check how action names and documentation are collected and reject duplicate public names.
    from otchri.input_mapper import InputMapper, action, collect_actions

    class Two(InputMapper):
        @action("go", doc="move")
        def walk(self):
            """ignored: doc= wins"""

        @action()
        def stop(self):
            """Halt."""

    assert collect_actions(Two) == {"go": {"method": "walk", "doc": "move", "params": {}},
                                    "stop": {"method": "stop", "doc": "Halt.", "params": {}}}

    class Clash(InputMapper):
        @action("go")
        def a(self):
            pass

        @action("go")
        def b(self):
            pass

    with pytest.raises(ValueError, match="duplicate action name 'go'"):
        collect_actions(Clash)


def test_concrete_values_call_fresh_value_factories():
    # Resolve literal and generated values and check that missing or unknown classes raise errors.
    from itertools import count

    from otchri.input_mapper import concrete_values

    fresh = count()
    params = {"qty": {"one": 1, "fresh": lambda: next(fresh)}}
    assert concrete_values(params, {"qty": "one"}) == {"qty": 1}
    assert [concrete_values(params, {"qty": "fresh"})["qty"] for _ in range(2)] == [0, 1]
    with pytest.raises(KeyError, match="expected a class for each"):
        concrete_values(params, {})
    with pytest.raises(KeyError, match="unknown class 'two'"):
        concrete_values(params, {"qty": "two"})


DIES = textwrap.dedent("""
    import os
    from otchri.input_mapper import InputMapper, action

    class Dies(InputMapper):
        def reset(self):
            pass

        @action()
        def die(self):
            os._exit(3)

        @action()
        def ok(self):
            return 1
""")


def test_a_worker_that_exits_mid_step(tmp_path):
    # Kill the worker during a step and verify that it rejects further steps until reset restarts it.
    path = tmp_path / "dies.py"
    path.write_text(DIES)
    h = InputMapperHost(path, {}, tmp_path / "log.txt", step_timeout=5.0)
    h.start()
    h.reset()
    with pytest.raises(WorkerError, match="exited during 'step'"):
        h.step("die")
    with pytest.raises(WorkerError, match="must restart from reset"):
        h.step("ok")
    h.reset()
    assert h.step("ok") == 1
    h.close()


@pytest.mark.parametrize(
    ("source", "match"),
    [
        ("x = 1\n", "exactly one InputMapper subclass, found 0"),
        (
            "from otchri.input_mapper import InputMapper, action\n"
            "class A(InputMapper):\n    @action()\n    def a(self):\n        pass\n"
            "class B(InputMapper):\n    @action()\n    def b(self):\n        pass\n",
            "exactly one InputMapper subclass, found 2",
        ),
        ("raise SystemError('import fails')\n", "import fails"),
        (
            "from otchri.input_mapper import InputMapper, action\n"
            "class A(InputMapper):\n"
            "    def setup(self):\n        raise RuntimeError('setup fails')\n"
            "    @action()\n    def a(self):\n        return 'ready'\n",
            "setup fails",
        ),
    ],
)
def test_bad_input_mapper_files(tmp_path, source, match):
    # Reject input mapper import, class-count, and setup errors and verify there is no usable worker afterward.
    path = tmp_path / "bad.py"
    path.write_text(source)
    h = InputMapperHost(path, {}, tmp_path / "log.txt")
    with pytest.raises(WorkerError, match=match):
        h.start()
    assert h.info == {}
    with pytest.raises(WorkerError, match="must restart from reset"):
        h.step("a")
    h.close()


def test_input_mapper_module_is_registered_during_import(tmp_path):
    # Load an input mapper containing a dataclass with postponed annotations and verify its action runs.
    path = tmp_path / "demo.py"
    path.write_text(textwrap.dedent("""
        from __future__ import annotations

        from dataclasses import dataclass
        from otchri.input_mapper import InputMapper, action

        @dataclass
        class Reply:
            value: str = "ok"

        class Demo(InputMapper):
            def reset(self):
                pass

            @action()
            def reply(self):
                return Reply().value
    """))
    h = InputMapperHost(path, {}, tmp_path / "log.txt")
    try:
        h.start()
        h.reset()
        assert h.step("reply") == "ok"
    finally:
        h.close()


@pytest.mark.parametrize(("source", "match"), [
    ("def other(raw):\n    return 'x'\n", "must define a function abstract"),
    ("def abstract(raw):\n    return 'x'\nTERMINAL = 'END'\n", "TERMINAL must be a set"),
])
def test_bad_output_mapper_files(tmp_path, source, match):
    # Reject output mapper files that lack the abstract function or declare terminal outputs as a string.
    path = tmp_path / "m.py"
    path.write_text(source)
    h = OutputMapperHost(path, tmp_path / "log.txt")
    with pytest.raises(WorkerError, match=match):
        h.start()
    h.close()


def test_output_mapper_host_checks_symbols_and_restarts_by_itself(tmp_path):
    # Verify terminal metadata and output types, then kill the output mapper and check that the next call restarts it.
    path = tmp_path / "m.py"
    path.write_text("import os\ndef abstract(raw):\n    if raw == 'die':\n        os._exit(1)\n"
                    "    return raw if isinstance(raw, str) else len(raw)\nTERMINAL = ['END']\n")
    h = OutputMapperHost(path, tmp_path / "log.txt")
    h.start()
    assert h.terminal == frozenset({"END"})
    assert h.map(["a", "b"]) == ["a", "b"]
    with pytest.raises(WorkerError, match="must return str, got int for raw #1"):
        h.map(["a", [1, 2]])
    with pytest.raises(WorkerError, match="exited"):
        h.map(["die"])
    assert h.map(["back"]) == ["back"]  # stateless: restarted without a reset
    h.close()


def test_output_mapper_preserves_terminal_symbols_from_an_iterator(tmp_path):
    # Load terminal symbols from an iterator and verify that the output mapper exposes all of them.
    path = tmp_path / "m.py"
    path.write_text("TERMINAL = iter(['END', 'CLOSED'])\ndef abstract(raw): return raw\n")
    h = OutputMapperHost(path, tmp_path / "log.txt")
    try:
        h.start()
        assert h.terminal == frozenset({"END", "CLOSED"})
    finally:
        h.close()


def test_worker_protocol_errors():
    # Send malformed and out-of-order requests and verify errors, ping, shutdown, and silence for blank lines.
    import json
    import subprocess
    import sys

    lines = ["not json", json.dumps({"op": "ping"}), json.dumps({"op": "reset"}), json.dumps({"op": "fly"}),
             json.dumps({"op": "map", "raws": [1]}), "", json.dumps({"op": "shutdown"})]
    out = subprocess.run([sys.executable, "-m", "otchri.input_mapper.worker"], input="\n".join(lines) + "\n",
                         capture_output=True, text=True, timeout=30).stdout.splitlines()
    replies = [json.loads(line) for line in out]
    assert replies[0]["kind"] == "protocol_error"
    assert replies[1] == {"ok": True, "result": "pong"}
    assert "no input mapper loaded" in replies[2]["error"]
    assert "no input mapper loaded" in replies[3]["error"]  # an input mapper op before load
    assert "no output mapper loaded" in replies[4]["error"]
    assert replies[5] == {"ok": True, "result": None} and len(replies) == 6  # the blank line is skipped
