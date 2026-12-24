<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/emuskardin/otchri/master/docs/cover_dark.png">
  <img width="100%" alt="Otchri: learns the state machine your system never documented" src="https://raw.githubusercontent.com/emuskardin/otchri/master/docs/cover_light.png">
</picture>

<br>
<br>

[![PyPI](https://img.shields.io/pypi/v/otchri)](https://pypi.org/project/otchri/)
[![MCP registry](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fregistry.modelcontextprotocol.io%2Fv0.1%2Fservers%2Fio.github.emuskardin%252Fotchri%2Fversions%2Flatest&query=%24.server.version&label=MCP%20registry&color=8A2BE2)](https://registry.modelcontextprotocol.io/v0.1/servers?search=io.github.emuskardin/otchri)
[![PyPI - Wheel](https://img.shields.io/pypi/wheel/otchri)](https://pypi.org/project/otchri/#files)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/otchri)](https://pypistats.org/packages/otchri)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/emuskardin/otchri/blob/master/LICENCE.txt)

[![CI](https://github.com/emuskardin/otchri/actions/workflows/ci.yml/badge.svg)](https://github.com/emuskardin/otchri/actions/workflows/ci.yml)
[![GitHub issues](https://img.shields.io/github/issues/emuskardin/otchri)](https://github.com/emuskardin/otchri/issues)
[![GitHub pull requests](https://img.shields.io/github/issues-pr/emuskardin/otchri)](https://github.com/emuskardin/otchri/pulls)
[![Last commit](https://img.shields.io/github/last-commit/emuskardin/otchri)](https://github.com/emuskardin/otchri/commits/master)
[![Built on AALpy](https://img.shields.io/badge/built%20on-AALpy-orange)](https://github.com/DES-Lab/AALpy)

</div>
<hr />

<!-- mcp-name: io.github.emuskardin/otchri -->

**Otchri: let the AI agent learn the state machine of any stateful system.**

Otchri is an MCP server for active automata learning ([AALpy](https://github.com/DES-Lab/AALpy)) of black-box
systems: web APIs, network protocols, CLIs. The agent writes the abstraction, Otchri learns the Mealy machine and
tells the agent, with concrete evidence, where the abstraction breaks. In the GIF, Claude Code gets only a shop's
OpenAPI description, a test account and Otchri, and finds both planted bugs plus two nobody planted.

A list of some bugs found with Otchri can be found in
[FINDINGS.md](https://github.com/emuskardin/otchri/blob/master/FINDINGS.md).

<div align="center">

| **Feature** | **What it does** |
|---|---|
| Agent-written abstraction | An adapter (abstract inputs → real requests) and a mapper (responses → output symbols), run in worker processes |
| Refinement from evidence | Stops with the concrete queries when the abstraction is too coarse or too fine; stored traces are re-abstracted, not re-queried |
| Learning | KV and L# from AALpy, Mealy machines, random-W and agent-proposed scenario tests |
| Fast on slow systems | Repeated queries answered from the store, dead suffixes cut at terminal outputs, tests on parallel workers checked for independence |
| Analysis | Safety properties checked while learning, errors that change the state, histories that should end in the same state, shortest paths, optional value fuzzing from every learned state. Every place a check finds is sent to the real system and saved as a suspected bug |
| Differential testing | Learn each implementation's model under a shared abstraction, find every input they answer differently, and confirm each difference on all of them |
| Judging | The agent compares each suspected bug with the specification: bug, underspecification, intended, abstraction error or unclear |
| Playbook | Guides the agent: one feature at a time, keep it finite-state, start coarse and refine on evidence |

</div>

<br>
<br>
<img src="https://raw.githubusercontent.com/emuskardin/otchri/master/docs/demo.gif" alt="Claude Code learning the state machine of a web shop API with Otchri and finding its state bugs" width="100%">


## Quick start

Otchri is in the [MCP registry](https://registry.modelcontextprotocol.io/v0.1/servers?search=io.github.emuskardin/otchri)
as `io.github.emuskardin/otchri`. To add it to Claude Code, run this in the directory of your project:

```bash
claude mcp add otchri -- uvx otchri --project "$PWD/otchri-project"
```

Then ask Claude Code to use it on your system: *learn the state machine of `<your service, protocol or CLI>` with
otchri and look for behavior that looks wrong; start with the guide tool.* Only point it at systems you are allowed
to test.

`uvx` installs Otchri from PyPI with its dependencies; it needs Python 3.12+. `--project` is where Otchri keeps its
traces, adapter and mapper versions, and event log.

<details>
<summary>Codex, VS Code, Gemini CLI, Cursor, Claude Desktop, or a checkout</summary>

Codex: `codex mcp add otchri -- uvx otchri --project /path/to/otchri-project`, or in `~/.codex/config.toml`:

```toml
[mcp_servers.otchri]
command = "uvx"
args = ["otchri", "--project", "/path/to/otchri-project"]
```

VS Code (`.vscode/mcp.json`):

```json
{"servers": {"otchri": {"type": "stdio", "command": "uvx",
  "args": ["otchri", "--project", "/path/to/otchri-project"]}}}
```

Gemini CLI, Cursor, Claude Desktop and most others (`~/.gemini/settings.json`, `.cursor/mcp.json`,
`claude_desktop_config.json`):

```json
{"mcpServers": {"otchri": {"command": "uvx",
  "args": ["otchri", "--project", "/path/to/otchri-project"]}}}
```

From a checkout:

```bash
git clone https://github.com/emuskardin/otchri.git && cd otchri
uv sync
claude mcp add otchri -- uv run --project "$PWD" otchri --project ./otchri-project
```

Other clients take `uv` with `"args": ["run", "--project", "/path/to/otchri", "otchri", "--project", ...]`.
Use absolute paths: clients may start the server from another directory.
Use a separate project directory for each running Otchri server. A stopped server's project can be reopened.

</details>

## Demos

<div align="center">

| **Demo** | **Result** |
|---|---|
| [Web shop](https://github.com/emuskardin/otchri/tree/master/demo/shop) (the GIF) | A session that survives logout; an order confirmed without payment; negative and zero quantities accepted |
| [Git](https://github.com/emuskardin/otchri/tree/master/demo/git_learning): CLI against GitPython | GitPython commits with nothing staged, cannot stage a deletion, allows a duplicate branch |
| [Transactions](https://github.com/emuskardin/otchri/tree/master/demo/transactions): three sqlite3 modes and DuckDB | DuckDB reports a successful commit after an error lost the writes; with `autocommit=True`, `rollback()` does nothing; with `autocommit=False`, one SQL COMMIT switches to autocommit |
| [Obsidian](https://github.com/emuskardin/otchri/tree/master/demo/obsidian): three MCP servers for note vaults | A rename makes links silently open another note with the same name; mcp-server-obsidian never rewrites frontmatter links and writes into `.obsidian/`; MCPVault reports writing an absolute path while it writes inside the vault |
| [Bootstrapping](https://github.com/emuskardin/otchri/tree/master/demo/bootstrapping): Otchri learns Otchri | Models of Otchri's own behaviour, with [fifteen issues in version 0.0.1](https://github.com/emuskardin/otchri/blob/master/demo/bootstrapping/v0.0.1/FINDINGS.md) and [eight in 0.2.0](https://github.com/emuskardin/otchri/blob/master/demo/bootstrapping/v0.2.0/FINDINGS.md) |

</div>

Each demo includes its task, results, learned models, and an adapter and mapper. The first four in the table have a
`record.sh` entry point for Claude Code. The demos study behaviour only: the targets are unmodified, and none of their code is here.
The agent writes its own adapter and mapper during a recording. Each recorder prints a new directory under the demo's
ignored `project/` for generated code, traces, and the transcript. Render a session as a GIF with
`uv run python demo/replay.py --project <project> --out demo.gif`.

## Testing

```bash
uv sync --all-extras && uv run pytest -q
```

Three tests run random scenarios against generated Mealy machines. Add `--exhaustive` to run thousands of them instead
of a hundred, and `--seed N` to repeat one; [AGENTS.md](https://github.com/emuskardin/otchri/blob/master/AGENTS.md#testing-and-evaluation) describes them.

The suite uses temporary projects and real adapter worker processes. The shop integration tests start a
local HTTP server and require loopback sockets. To check growth diagnosis, input bounds, and trace reuse
without that server, run `uv run pytest -q tests/learning/growth/test_growth.py tests/core/test_bounds.py`.

The growth tests use small Mealy fixtures to isolate diagnosis and an adapter-backed counter to check the
learning experiment. The bounds tests seed specific input words and check stored query IDs and valid prefixes.
MCP tests use the in-process client to cover tool results and restored sessions.

## Contributing

Pull requests are welcome. For a significant change, please open an issue first. For questions and bugs, open an
issue.

## License

Otchri is provided for research and for testing systems you are authorized to test. The [MIT license](https://github.com/emuskardin/otchri/blob/master/LICENCE.txt)
covers only the code and documents in this repository. What you use Otchri for, and on which systems, is your
responsibility and outside its scope: Otchri grants no rights in the software you analyze, and observing a target,
and building or distributing anything from what you observed, remain subject to that target's terms and the law
that applies to you.

## Cite

Otchri is built on AALpy. If you use it in research, please cite AALpy:
[extended version (preferred)](https://www.researchgate.net/publication/359517046_AALpy_an_active_automata_learning_library/citation/download),
[tool paper](https://dblp.org/rec/conf/atva/MuskardinAPPT21.html?view=bibtex).
