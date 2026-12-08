import textwrap

import pytest

from otchri.adapter.host import AdapterError, AdapterHost, AdapterTimeout

COUNTER = textwrap.dedent("""
    import time
    from otchri.adapter import Adapter, action

    class Counter(Adapter):
        def reset(self):
            self.n = 0
            print("noise on stdout must not break the protocol")

        @action(doc="increment")
        def inc(self):
            self.n += 1
            return {"n": self.n, "start": self.config.get("start")}

        @action()
        def boom(self):
            raise RuntimeError("adapter bug")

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
    h = AdapterHost(path, {"start": 7}, tmp_path / "log.txt", step_timeout=1.0, reset_timeout=5.0)
    yield h
    h.close()


def test_lifecycle_and_state(host):
    info = host.start()
    assert info["adapter"] == "Counter"
    assert set(info["inputs"]) == {"inc", "boom", "hang", "not_json"}
    assert info["inputs"]["inc"] == "increment"
    host.reset()
    assert host.step("inc") == {"n": 1, "start": 7}
    assert host.step("inc") == {"n": 2, "start": 7}
    host.reset()
    assert host.step("inc")["n"] == 1


def test_adapter_errors_are_reported_not_fatal(host):
    host.start()
    host.reset()
    with pytest.raises(AdapterError, match="adapter bug") as exc:
        host.step("boom")
    assert "RuntimeError" in exc.value.traceback
    with pytest.raises(AdapterError, match="TypeError"):
        host.step("not_json")
    with pytest.raises(AdapterError, match="unknown input"):
        host.step("nope")
    assert host.step("inc")["n"] == 1  # worker survived


def test_timeout_kills_worker_and_requires_reset(host):
    host.start()
    host.reset()
    with pytest.raises(AdapterTimeout):
        host.step("hang")
    with pytest.raises(AdapterError, match="must restart from reset"):
        host.step("inc")
    host.reset()  # restarts the worker
    assert host.step("inc")["n"] == 1


def test_bad_adapter_file(tmp_path):
    path = tmp_path / "bad.py"
    path.write_text("from otchri.adapter import Adapter\nclass A(Adapter):\n    pass\n")
    h = AdapterHost(path, {}, tmp_path / "log.txt")
    with pytest.raises(AdapterError, match="no @action"):
        h.start()
    h.close()
