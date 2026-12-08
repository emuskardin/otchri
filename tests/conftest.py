import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
SHOP_ADAPTER = ROOT / "demo" / "shop" / "adapter.py"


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


def wait_job(job, timeout: float = 300):
    """Poll a learning job until it leaves 'running'; return its status."""
    deadline = time.time() + timeout
    while job.status == "running" and time.time() < deadline:
        time.sleep(0.05)
    assert job.status != "running", "job did not finish"
    return job.status_dict()
