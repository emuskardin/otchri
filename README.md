<p align="center">
  <img src="docs/demo.gif" alt="Claude Code learning the state machine of a web shop API with Otchri and finding two state bugs" width="100%">
</p>

# Otchri

**Let an AI agent reverse engineer the state machine of any stateful system, with AALpy.**

An MCP server for learning the state machine of a black-box system, such as a web API, a protocol or a CLI, with
active automata learning ([AALpy](https://github.com/DES-Lab/AALpy)).

The agent writes the adapter (abstract inputs to real requests) and the mapper (responses to abstract outputs).
Otchri runs the queries, stores every concrete trace, learns a Mealy machine, and stops with the concrete evidence
when the abstraction is too coarse or too fine, on either side: the agent then refines the mapper or splits an
input whose parameter values behave differently, and the stored traces are re-abstracted without new queries.
Then the agent checks properties on the model; each violation comes with an input sequence to replay on the real
system.

The GIF replays an unedited session. Claude Code was given only the OpenAPI description of a small shop, a test
account and this server. It found both bugs planted in the shop: a session that survives logout, and an order that
is confirmed without payment.

## Connect

```bash
git clone <this repo> otchri && cd otchri && uv sync
```

Claude Code:

```bash
claude mcp add otchri -- uv run --project /path/to/otchri otchri --project ./otchri-project
```

Any other MCP client:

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

`--project` is a directory where Otchri keeps traces, adapter and mapper versions, and the event log. Then ask the
agent something like: *learn the state machine of http://localhost:8080 with otchri and look for behavior that
looks wrong; start with the playbook tool.*

Only point it at systems you are allowed to test.

## Demos

Each demo is a task for an agent that only has the otchri MCP server. Its README describes the setup and what the
agent found, `record.sh` reproduces the session headlessly with Claude Code, and `learned_models/` holds the models.

- [Web shop](demo/shop): the session in the GIF. Two planted state bugs, a session that survives logout and an
  order confirmed without payment.
- [Git](demo/git_learning): the git command line against GitPython, learned per feature. Three behavioural
  differences, each replayed on both.
- [SSH](demo/ssh): two SSH server implementations, AsyncSSH and Paramiko, at the level of SSH messages.

To try the shop yourself, start it and connect the server as above:

```bash
uv sync --all-extras
uv run --extra demo uvicorn demo.shop.app:app --port 8765
```

Then give the agent `http://127.0.0.1:8765/openapi.json`. To render a session as a GIF:

```bash
uv run python demo/replay.py --project ./otchri-project --out demo.gif
```

## Tests

```bash
uv run --extra demo pytest -q
```
