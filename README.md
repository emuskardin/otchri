<div align="center">

<img src="docs/demo.gif" alt="Claude Code learning the state machine of a web shop API with Otchri and finding its state bugs" width="80%">

<br>
<br>

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)](https://www.python.org/downloads/)
[![MCP server](https://img.shields.io/badge/MCP-server-8A2BE2)](https://modelcontextprotocol.io)
[![Built on AALpy](https://img.shields.io/badge/built%20on-AALpy-orange)](https://github.com/DES-Lab/AALpy)

</div>
<hr />

**Otchri: let an AI agent reverse engineer the state machine of any stateful system, with AALpy.**

Otchri is an MCP server for learning the state machine of a black-box system, such as a web API, a network
protocol or a CLI, with active automata learning ([AALpy](https://github.com/DES-Lab/AALpy)). The agent writes the
adapter (abstract inputs to real requests) and the mapper (responses to abstract outputs). Otchri runs the
queries, stores every concrete trace and learns a Mealy machine. When the abstraction is too coarse or too fine, it
stops and shows the concrete evidence. The agent refines the mapper or splits an input, and the stored traces are
re-abstracted without new queries. Finally the agent checks properties on the model. Each violation comes with an
input sequence to replay on the real system.

The GIF replays an unedited session. Claude Code was given only the OpenAPI description of a small shop, a test
account and this server. It found both bugs planted in the shop, a session that survives logout and an order that
is confirmed without payment, and two that nobody planted: the shop accepts negative and zero quantities.

<div align="center">

| **Stage** | **What Otchri does** | **MCP tools** |
|---|---|---|
| Adapter | Agent-written Python in a separate worker process, killed and restarted when it hangs <br /> Value classes per input parameter, chosen and recorded at each step | `adapter_contract` <br /> `load_adapter` <br /> `validate_adapter` <br /> `run_word` |
| Output abstraction | Agent-written mapper `abstract(raw) -> str` <br /> A probe for fields that vary between identical runs <br /> Every stored trace re-abstracted on each change, without new queries <br /> Terminal outputs (e.g. a closed connection) end a query early | `mapper_contract` <br /> `probe_volatility` <br /> `set_mapper` <br /> `observations` |
| Input abstraction | Split an input whose value classes behave differently, merge inputs that act alike <br /> Suggested merges after learning | `probe_params` <br /> `split_input` <br /> `merge_input` |
| Learning | KV and L# from AALpy, always Mealy machines <br /> Equivalence oracles: random-W, agent-proposed scenarios, or both <br /> Equivalence tests on parallel workers, after checking that the workers are independent <br /> Progress per round, with a warning when the model keeps growing | `propose_scenarios` <br /> `start_learning` <br /> `job_status` <br /> `stop_job` |
| Refinement reports | Each with the concrete runs behind it: conflict (input side or output side), too many outputs, state budget (outputs too fine or unbounded state), a violated terminal output, interfering workers | returned by `job_status` |
| Analysis | Models as text, JSON or Graphviz, with state labels <br /> Shortest paths, model queries, safety properties with witness words <br /> Model comparison with distinguishing words, e.g. of two implementations | `get_hypothesis` <br /> `label_states` <br /> `shortest_path` <br /> `model_query` <br /> `check_property` <br /> `compare_models` <br /> `distinguishing_sequence` |
| Trace store | SQLite store of every concrete query, adapter and mapper version, and event <br /> Query, step and time budgets <br /> The event log a session replay (GIF) is drawn from | `list_runs` <br /> `get_run` <br /> `list_jobs` <br /> `set_budget` <br /> `budget_status` |
| Guidance | A playbook for the agent: learn one feature at a time, keep the system finite-state, start coarse and refine only on evidence | `playbook` (also the `otchri_learn` prompt) |

</div>

## Installation

Otchri needs Python 3.12 or newer. Clone the repository and install it with [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/<owner>/otchri.git && cd otchri
uv sync
```

Until the next AALpy release, Otchri uses AALpy's master branch; uv installs it from the lock file. With pip:

```bash
pip install https://github.com/DES-Lab/AALpy/archive/master.zip
pip install -e .
```

The demos need extra packages (FastAPI, GitPython, AsyncSSH, Paramiko): `uv sync --all-extras`.

## Connect

Otchri is a stdio MCP server: the client starts `uv run --project /path/to/otchri otchri --project <dir>`, where
`<dir>` is where Otchri keeps traces, adapter and mapper versions, and the event log.

**Claude Code**

```bash
claude mcp add otchri -- uv run --project /path/to/otchri otchri --project ./otchri-project
```

**Codex** (CLI, IDE extension and desktop app share `~/.codex/config.toml`)

```bash
codex mcp add otchri -- uv run --project /path/to/otchri otchri --project ./otchri-project
```

or in `~/.codex/config.toml`:

```toml
[mcp_servers.otchri]
command = "uv"
args = ["run", "--project", "/path/to/otchri", "otchri", "--project", "/path/to/otchri-project"]
```

**VS Code** (`.vscode/mcp.json`)

```json
{
  "servers": {
    "otchri": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--project", "/path/to/otchri", "otchri", "--project", "/path/to/otchri-project"]
    }
  }
}
```

**Gemini CLI, Cursor, Claude Desktop and most other clients** use an `mcpServers` object in their settings file
(`~/.gemini/settings.json`, `.cursor/mcp.json`, `claude_desktop_config.json`, ...):

```json
{
  "mcpServers": {
    "otchri": {
      "command": "uv",
      "args": ["run", "--project", "/path/to/otchri", "otchri", "--project", "/path/to/otchri-project"]
    }
  }
}
```

Use absolute paths where the client may start the server from another directory.

## Usage

Ask the agent something like: *learn the state machine of http://localhost:8080 with otchri and look for behavior
that looks wrong; start with the playbook tool.* The playbook takes it through these steps:

- Write an adapter, load it, and check that every input works from the initial state.
- Write the coarsest mapper the volatility probe allows, and propose scenarios that look risky.
- Learn one feature at a time (about 4 to 8 inputs). On a refinement report, make the smallest change that
  explains the evidence and learn again; the stored traces are reused.
- Label the states, check properties, and replay each violation on the real system with `run_word`.

Only point it at systems you are allowed to test.

## Demos

Each demo is a task for an agent that only has the otchri MCP server. The repository holds what defines a demo and
what came out of it: the task (`task.md`), the script that runs it (`record.sh`), the README with the setup and the
findings, and the learned models (`learned_models/`). It does not hold the session itself. To reproduce a demo, run
`record.sh`: your agent (headless Claude Code) writes its own adapter and mapper and learns from scratch. The
session's output (trace store, the agent's files, transcript) goes to the demo's `project/` folder, which git
ignores. An agent writes different code each time, so expect other adapters and query counts, and the same
findings.

<div align="center">

| **Demo** | **System** | **What the agent found** |
|---|---|---|
| [Web shop](demo/shop) | A small shop API (the GIF) | A session that survives logout <br /> An order confirmed without payment <br /> Negative and zero quantities accepted |
| [Git](demo/git_learning) | The git command line against GitPython, per feature | GitPython commits with nothing staged <br /> GitPython cannot stage a deletion <br /> GitPython allows a duplicate branch |
| [SSH](demo/ssh) | Two SSH servers, AsyncSSH and Paramiko, at the level of SSH messages | in progress |

</div>

To try the shop yourself, start it, connect the server as above, and give the agent
`http://127.0.0.1:8765/openapi.json`:

```bash
uv run --extra demo uvicorn demo.shop.app:app --port 8765
```

To render a session as a GIF:

```bash
uv run python demo/replay.py --project ./otchri-project --out demo.gif
```

## Testing

```bash
uv run --extra demo pytest -q
```

## Contributing

Pull requests are welcome. For a significant change, please open an issue first to discuss it. For questions and
bugs, open an issue.

## Cite

Otchri is built on AALpy. If you use it in research, please cite AALpy:

- [Extended version (preferred)](https://www.researchgate.net/publication/359517046_AALpy_an_active_automata_learning_library/citation/download)
- [Tool paper](https://dblp.org/rec/conf/atva/MuskardinAPPT21.html?view=bibtex)
