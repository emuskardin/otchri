import socket
import textwrap
import threading
import time
from pathlib import Path

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
SHOP_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "shop"
SHOP_ADAPTER = SHOP_FIXTURES / "adapter.py"
SHOP_MAPPER = SHOP_FIXTURES / "mapper.py"
# B2, the shop's deep bug: a payment outlives its cancelled order and confirms the next one
EXPLOIT = ["login", "add_item", "checkout", "pay", "cancel", "add_item", "checkout", "confirm"]
SHOP_SCENARIOS = [{"inputs": EXPLOIT, "rationale": "does a payment outlive its cancelled order?"},
                  {"inputs": ["login", "logout", "orders"], "rationale": "is the session gone after logout?"}]
SHOP_STATES = 11  # the shop's true model under the demo mapper

# A connection: hello greets, data is answered once greeted, bye closes it. After a close nothing answers, unless
# REOPENS, in which case hello opens it again (so "closed" is not terminal).
CONN = textwrap.dedent("""
    from otchri.adapter import Adapter, action

    REOPENS = {reopens}

    class Conn(Adapter):
        def reset(self):
            self.greeted, self.closed = False, False

        def _closed(self):
            return {{"no_conn": True}}

        @action()
        def hello(self):
            if self.closed and not REOPENS:
                return self._closed()
            self.closed, self.greeted = False, True
            return {{"msg": "HELLO"}}

        @action()
        def data(self):
            if self.closed:
                return self._closed()
            return {{"msg": "DATA" if self.greeted else "ERR"}}

        @action()
        def bye(self):
            if self.closed:
                return self._closed()
            self.closed = True
            return {{"msg": "BYE"}}
""")

CONN_MAPPER = "def abstract(raw):\n    return 'NO_CONN' if raw.get('no_conn') else raw['msg']\n"


def load_conn(project, tmp_path, *, reopens=False, terminal=True):
    """Load the connection adapter and its mapper (with NO_CONN terminal unless ``terminal=False``); returns the
    set_mapper summary."""
    (tmp_path / "conn.py").write_text(CONN.format(reopens=reopens))
    project.load_adapter(tmp_path / "conn.py")
    mapper = CONN_MAPPER + ("TERMINAL = {'NO_CONN'}\n" if terminal else "")
    (tmp_path / "mapper.py").write_text(mapper)
    return project.set_mapper(tmp_path / "mapper.py")


MAPPER = "def abstract(raw):\n    return 'ok' if raw['ok'] else 'no'\n"

COUNTER = textwrap.dedent("""
    from otchri.adapter import Adapter, action

    class Counter(Adapter):
        def reset(self):
            self.n = 0

        @action()
        def inc(self):
            self.n += 1
            return {"ok": True}

        @action()
        def dec(self):
            ok = self.n > 0
            self.n -= ok
            return {"ok": ok}
""")


def load_counter(project, tmp_path, adapter=COUNTER):
    """Load a counter adapter (inc, dec; COUNTER unless given) and the ok/no MAPPER; returns the project."""
    (tmp_path / "counter.py").write_text(adapter)
    (tmp_path / "mapper.py").write_text(MAPPER)
    project.load_adapter(tmp_path / "counter.py")
    project.set_mapper(tmp_path / "mapper.py")
    return project


def mealy(initial, rows):
    """A serialized Mealy machine (as model_to_dict makes) from rows (src, input, output, dst)."""
    states = sorted({r[0] for r in rows} | {r[3] for r in rows})
    return {"initial": initial, "inputs": sorted({r[1] for r in rows}),
            "states": [{"id": s, "access": []} for s in states],
            "transitions": [{"src": s, "input": a, "output": o, "dst": d} for s, a, o, d in rows]}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def shop_url():
    from demo.shop.app import app

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("shop did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def project(tmp_path):
    from otchri.core.project import Project

    p = Project(tmp_path / "proj", step_timeout=2.0, reset_timeout=5.0)
    yield p
    p.close()


@pytest.fixture
def shop_project(project, shop_url):
    project.load_adapter(SHOP_ADAPTER, {"base_url": shop_url})
    return project


@pytest.fixture(scope="session")
def shop_job(tmp_path_factory, shop_url):
    """The shop learned once per session with the demo mapper and both bug scenarios (the combined oracle): a
    finished Job. Learning the shop is the slowest thing the suite does; tests that only read the model share it."""
    from otchri.core.project import Project
    from otchri.learning.jobs import Jobs

    p = Project(tmp_path_factory.mktemp("shop") / "proj", step_timeout=5.0, reset_timeout=5.0)
    p.load_adapter(SHOP_ADAPTER, {"base_url": shop_url})
    p.set_mapper(SHOP_MAPPER)
    p.add_scenarios(SHOP_SCENARIOS)
    job = Jobs(p).start(walks_per_state=20, walk_len=10)
    wait_job(job)
    yield job
    p.close()


def wait_job(job, timeout: float = 300):
    """Poll a learning job until it leaves 'running'; return its status."""
    deadline = time.time() + timeout
    while job.status == "running" and time.time() < deadline:
        time.sleep(0.05)
    assert job.status != "running", "job did not finish"
    return job.status_dict()
