<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/emuskardin/otchri/master/docs/cover_dark.png">
  <img width="100%" alt="Otchri: learns the state machine your system never documented. A small learned model of a login: after alice logs in and the user is switched to bob, reading a file still returns alice's file until bob's password is given." src="https://raw.githubusercontent.com/emuskardin/otchri/master/docs/cover_light.png">
</picture>

<br>
<br>

[![PyPI](https://img.shields.io/pypi/v/otchri)](https://pypi.org/project/otchri/)
[![MCP registry](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fregistry.modelcontextprotocol.io%2Fv0.1%2Fservers%2Fio.github.emuskardin%252Fotchri%2Fversions%2Flatest&query=%24.server.version&label=MCP%20registry&color=8A2BE2)](https://registry.modelcontextprotocol.io/v0.1/servers?search=io.github.emuskardin/otchri)
[![PyPI - Wheel](https://img.shields.io/pypi/wheel/otchri)](https://pypi.org/project/otchri/#files)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/otchri)](https://pypistats.org/packages/otchri)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/emuskardin/otchri/blob/master/LICENCE.txt)

</div>
<hr />

<!-- mcp-name: io.github.emuskardin/otchri -->

**Otchri lets an AI agent learn the state machine of a system it can only use from outside, and find the bugs in it.**

Some bugs show only after a certain sequence of steps: log in, start a transfer, log in again. Otchri is an MCP server
that looks for them in web APIs, network protocols and CLIs. The agent writes the code that talks to the system, Otchri
learns a model of every state it finds (a Mealy machine, using [AALpy](https://github.com/DES-Lab/AALpy)), and each
suspected bug is confirmed on the real system.

Otchri has found bugs in databases, file servers and MCP servers. Those reported upstream are listed in
[FINDINGS.md](https://github.com/emuskardin/otchri/blob/master/FINDINGS.md), with what was not reported and the targets
where no bug was found.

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
traces, input mapper and output mapper versions, and event log.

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

## How it works

1. The agent reads the specification and writes an input mapper that turns abstract inputs into real requests and an
   output mapper that turns responses into output symbols.
2. Otchri learns a model with AALpy. When the abstraction is too coarse or too fine, it stops and shows the agent the
   queries that prove it.
3. The agent checks the model against the specification, or compares it with the models of other implementations. Otchri
   sends what it finds to the real system.
4. The agent judges what the system confirmed: a bug, intended, or left open by the specification.

[How learning works](https://github.com/emuskardin/otchri/blob/master/docs/learning-workflow.md) describes every stage.

<details>
<summary>All features</summary>

| **Feature** | **What it does** |
|---|---|
| Agent-written abstraction | An input mapper (abstract inputs → real requests) and an output mapper (responses → output symbols), run in worker processes |
| Refinement from evidence | Stops with the concrete queries when the abstraction is too coarse or too fine; stored traces are re-abstracted, not re-queried |
| Learning | KV and L# from AALpy, Mealy machines, random-W and agent-proposed scenario tests |
| Fast on slow systems | Repeated queries answered from the store, dead suffixes cut at terminal outputs, tests on parallel workers checked for independence |
| Analysis | Safety properties checked while learning, errors that change the state, histories that should end in the same state, shortest paths, optional value fuzzing from every learned state. Every place a check finds is sent to the real system and saved as a suspected bug |
| Differential testing | Learn each implementation's model under a shared abstraction, find every input they answer differently, and confirm each difference on all of them |
| Judging | The agent compares each suspected bug with the specification: bug, underspecification, intended, abstraction error or unclear |
| Playbook | Guides the agent: one feature at a time, keep it finite-state, start coarse and refine on evidence |

</details>

## Demos

<div align="center">

| **Demo** | **Result** |
|---|---|
| [Web shop](https://github.com/emuskardin/otchri/tree/master/demo/shop) ([recording](https://github.com/emuskardin/otchri/blob/master/docs/demo.gif)) | A session that survives logout; an order confirmed without payment; negative and zero quantities accepted |
| [Git](https://github.com/emuskardin/otchri/tree/master/demo/git_learning): CLI against GitPython | GitPython commits with nothing staged, cannot stage a deletion, allows a duplicate branch |
| [FTP](https://github.com/emuskardin/otchri/tree/master/demo/ftp): pyftpdlib, Twisted and ftpserverlib | Files emptied by a refused or incomplete upload; a previous login that keeps working after a new USER; an ABOR that leaves the upload queued |
| [Transactions](https://github.com/emuskardin/otchri/tree/master/demo/transactions): three sqlite3 modes and DuckDB | DuckDB reports a successful commit after an error lost the writes; with `autocommit=True`, `rollback()` does nothing; with `autocommit=False`, one SQL COMMIT switches to autocommit |
| [Obsidian](https://github.com/emuskardin/otchri/tree/master/demo/obsidian): three MCP servers for note vaults | A rename makes links silently open another note with the same name; mcp-server-obsidian never rewrites frontmatter links and writes into `.obsidian/`; MCPVault reports writing an absolute path while it writes inside the vault |
| [Bootstrapping](https://github.com/emuskardin/otchri/tree/master/demo/bootstrapping): Otchri learns Otchri | Models of Otchri's own behaviour, with [fifteen issues in version 0.0.1](https://github.com/emuskardin/otchri/blob/master/demo/bootstrapping/v0.0.1/FINDINGS.md) and [eight in 0.2.0](https://github.com/emuskardin/otchri/blob/master/demo/bootstrapping/v0.2.0/FINDINGS.md) |

</div>

There are also demos for [SSH](https://github.com/emuskardin/otchri/tree/master/demo/ssh), [Redis](https://github.com/emuskardin/otchri/tree/master/demo/redis),
[GIMP](https://github.com/emuskardin/otchri/tree/master/demo/gimp), [Emacs](https://github.com/emuskardin/otchri/tree/master/demo/emacs) and [cat](https://github.com/emuskardin/otchri/tree/master/demo/cat).

Each demo includes its task, results, learned models, and an input mapper and output mapper. Shop, Git, Transactions and Obsidian have
a `record.sh` entry point for Claude Code. The demos study behaviour only: the targets are unmodified, and none of their code is here.
The agent writes its own input mapper and output mapper during a recording. Each recorder prints a new directory under the demo's
ignored `project/` for generated code, traces, and the transcript. Render a session as a GIF with
`uv run python demo/replay.py --project <project> --out demo.gif`.

## Testing

```bash
uv sync --all-extras && uv run pytest -q
```

Three tests run random scenarios against generated Mealy machines. Add `--exhaustive` to run thousands of them instead
of a hundred, and `--seed N` to repeat one; [AGENTS.md](https://github.com/emuskardin/otchri/blob/master/AGENTS.md#testing-and-evaluation) describes them.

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
