import json
import socket
import textwrap
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
SHOP_FIXTURES = FIXTURES / "shop"
SHOP_INPUT_MAPPER = SHOP_FIXTURES / "input_mapper.py"
SHOP_OUTPUT_MAPPER = SHOP_FIXTURES / "output_mapper.py"
# B2, the shop's deep bug: a payment outlives its cancelled order and confirms the next one
EXPLOIT = ["login", "add_item", "checkout", "pay", "cancel", "add_item", "checkout", "confirm"]
SHOP_SCENARIOS = [{"inputs": EXPLOIT, "rationale": "does a payment outlive its cancelled order?"},
                  {"inputs": ["login", "logout", "orders"], "rationale": "is the session gone after logout?"}]
SHOP_STATES = 11  # the shop's true model under the fixture output mapper

# A connection: hello greets, data is answered once greeted, bye closes it. After a close nothing answers, unless
# REOPENS, in which case hello opens it again (so "closed" is not terminal).
CONN = textwrap.dedent("""
    from otchri.input_mapper import InputMapper, action

    REOPENS = {reopens}

    class Conn(InputMapper):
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

CONN_OUTPUT_MAPPER = "def abstract(raw):\n    return 'NO_CONN' if raw.get('no_conn') else raw['msg']\n"


def load_conn(project, tmp_path, *, reopens=False, terminal=True):
    """Load the connection input mapper and its output mapper (with NO_CONN terminal unless ``terminal=False``);
    returns the
    set_output_mapper summary."""
    (tmp_path / "conn.py").write_text(CONN.format(reopens=reopens))
    project.set_input_mapper(tmp_path / "conn.py")
    output_mapper = CONN_OUTPUT_MAPPER + ("TERMINAL = {'NO_CONN'}\n" if terminal else "")
    (tmp_path / "output_mapper.py").write_text(output_mapper)
    return project.set_output_mapper(tmp_path / "output_mapper.py")


OUTPUT_MAPPER = "def abstract(raw):\n    return 'ok' if raw['ok'] else 'no'\n"

COUNTER_INPUT_MAPPER = FIXTURES / "counter_input_mapper.py"


def load_counter(project, tmp_path, *, limit=None, expose_count=False, output_mapper=OUTPUT_MAPPER):
    """Load the counter with an optional cap, optional raw count, and an output mapper that defaults to ok/no."""
    project.set_input_mapper(COUNTER_INPUT_MAPPER, {"limit": limit, "expose_count": expose_count})
    output_mapper_path = tmp_path / "counter_output_mapper.py"
    output_mapper_path.write_text(output_mapper)
    project.set_output_mapper(output_mapper_path)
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


SEEDS, MANY_SEEDS = 50, 2000  # random scenarios per test, and with --exhaustive


def pytest_addoption(parser):
    """Add the options of the randomized end-to-end tests."""
    parser.addoption("--exhaustive", action="store_true", help=f"run {MANY_SEEDS} random scenarios per test instead "
                     f"of {SEEDS}, and force failures at every step")
    parser.addoption("--seed", type=int, help="run only the random scenario with this seed")


@pytest.fixture
def exhaustive(request):
    """:return: Whether the randomized tests should take their time."""
    return request.config.getoption("--exhaustive")


@pytest.fixture
def seeds(request, exhaustive):
    """:return: The seeds of a random scenario test: the same ones on every run."""
    seed = request.config.getoption("--seed")
    return [seed] if seed is not None else range(MANY_SEEDS if exhaustive else SEEDS)


@pytest.fixture(scope="session")
def shop_url():
    from fixtures.shop.app import app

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
    from otchri.core.project.project import Project

    p = Project(tmp_path / "proj", step_timeout=2.0, reset_timeout=5.0)
    yield p
    p.close()


@pytest.fixture
def shop_project(project, shop_url):
    project.set_input_mapper(SHOP_INPUT_MAPPER, {"base_url": shop_url})
    return project


@pytest.fixture(scope="session")
def shop_experiment(tmp_path_factory, shop_url):
    """The shop learned once per session with the fixture output mapper and both bug scenarios (the combined oracle): a
    finished Experiment. Learning the shop is the slowest thing the suite does; tests that only read the model
    share it."""
    from otchri.core.project.project import Project
    from otchri.learning.experiments.registry import ExperimentRegistry

    p = Project(tmp_path_factory.mktemp("shop") / "proj", step_timeout=5.0, reset_timeout=5.0)
    p.set_input_mapper(SHOP_INPUT_MAPPER, {"base_url": shop_url})
    p.set_output_mapper(SHOP_OUTPUT_MAPPER)
    p.add_scenarios(SHOP_SCENARIOS)
    experiment = ExperimentRegistry(p).start(walks_per_state=20, walk_len=10)
    wait_experiment(experiment)
    yield experiment
    p.close()


# A vault: open with the right code (two spellings of it behave alike) opens it; a wrong code does not.
# take works only while open; close closes it.
VAULT = textwrap.dedent("""
    from otchri.input_mapper import InputMapper, action

    class Vault(InputMapper):
        def reset(self):
            self.open_ = False

        @action(params={"code": {"right": "1234", "right_spaced": " 1234 ", "wrong": "0000"}})
        def open(self, code):
            self.open_ = self.open_ or code.strip() == "1234"
            return {"ok": code.strip() == "1234"}

        @action()
        def take(self):
            return {"ok": self.open_}

        @action()
        def close(self):
            self.open_ = False
            return {"ok": True}
""")


@pytest.fixture
def vault(project, tmp_path):
    (tmp_path / "vault.py").write_text(VAULT)
    (tmp_path / "output_mapper.py").write_text(OUTPUT_MAPPER)
    project.set_input_mapper(tmp_path / "vault.py")
    project.set_output_mapper(tmp_path / "output_mapper.py")
    return project


def call_tools(project, calls):
    """Run ordered tool calls in a fresh MCP session attached to the project; returns their results."""
    from mcp import Client

    from otchri.server.app import build_server

    async def go():
        async with Client(build_server(project)) as client:
            return [await client.call_tool(name, args) for name, args in calls]

    return anyio.run(go)


class WorkflowCalls:
    """Run MCP calls and retain the requests for failure diagnostics."""

    def __init__(self, client):
        self.client = client
        self.requests = []

    async def __call__(self, tool, /, *, error=None, **arguments):
        """Check a tool response and decode its JSON content.

        :param tool: MCP tool name.
        :param error: Expected error message substring, if any.
        :param arguments: Tool arguments.
        :return: JSON response from a successful call, or None for an expected error.
        """
        self.requests.append((tool, arguments))
        result = await self.client.call_tool(tool, arguments)
        if error is not None:
            assert result.is_error, (tool, arguments, result)
            assert error in result.content[0].text
            return None
        assert not result.is_error, (tool, arguments, result.content)
        if result.structured_content is not None:
            return result.structured_content
        (content,) = result.content
        assert content.type == "text", result.content
        return json.loads(content.text)

    async def wait(self, experiment_id):
        """Poll until the experiment finishes, including calls that return on an intermediate report.

        :param experiment_id: Experiment to poll.
        :return: Detailed MCP status of the finished experiment.
        """
        with anyio.fail_after(15):
            while True:
                status = await self("experiment_status", experiment_id=experiment_id, wait_s=0.05, verbose=True)
                if status["status"] != "running":
                    return status


@asynccontextmanager
async def mcp_workflow(project, case):
    """Open one MCP session and attach the call sequence to failures.

    :param project: Project served by the MCP session.
    :param case: Workflow name and seed, when applicable.
    :return: Context yielding the workflow's tool caller.
    """
    from mcp import Client

    from otchri.server.app import build_server

    async with Client(build_server(project)) as client:
        calls = WorkflowCalls(client)
        try:
            yield calls
        except Exception as exc:
            transcript = "\n".join(f"{i}. {tool} {args!r}" for i, (tool, args) in enumerate(calls.requests, 1))
            exc.add_note(f"MCP case {case}\n{transcript}")
            raise


def wait_experiment(experiment, timeout: float = 300):
    """Wait for a started experiment and its worker cleanup before inspecting the final status."""
    experiment.thread.join(timeout)
    assert not experiment.thread.is_alive(), f"experiment {experiment.id} did not finish within {timeout:g}s"
    return experiment.status_dict()
