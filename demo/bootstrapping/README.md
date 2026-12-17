# Bootstrapping: Otchri learns Otchri

One Otchri instance learns a Mealy machine of a second instance over stdio MCP. Each query starts the target
with a fresh project. The target can then run its own learner against a one-state ping fixture.

| Input | Target operation |
|---|---|
| `load` | Install the ping adapter |
| `mapper` | Install the ping mapper |
| `explore` | Run one ping through `run_word` |
| `observe` | Inspect recorded evidence |
| `learn` | Start a nested learning job and wait for its result |
| `model` | Fetch the latest hypothesis |

## Findings and models

A later run, on 2026-12-17, learned seven other behaviours: candidates and their findings, evidence, adapter versions, input
groups, the budget, running jobs, and a saved model whose setup changes. It found eleven issues.
[Findings](FINDINGS.md) · [Models](learned_models)

## The lifecycle run

The recorded run learned **7 states and 42 transitions**. The first job reached its time limit after 83
equivalence tests on the seven-state hypothesis. A follow-up finished with an equivalent model, reusing 303
cached answers and sending 41 new queries.

All 42 transitions matched a live replay from the source state's shortest access word. Ten longer sequences
also matched. These checks found no behavioral bug in the six-action lifecycle.

The model distinguishes traces from learned models. A project with only an adapter can record a raw ping.
Installing a mapper makes that trace visible in `observations`. A successful nested learning job creates evidence
and makes a model available.

Its model files are in the history of this folder, up to commit `075a595`.

## Reproduce

Run from the repository root with Claude Code installed.

```bash
uv sync
demo/bootstrapping/record.sh
```

The recorder gives the agent the task and the outer Otchri MCP server. The agent writes the adapters, mappers,
and fixture in the recording's `agent/` directory and drives both Otchri instances through MCP. Each recording
gets a new ignored directory under `demo/bootstrapping/project/` for the generated code, traces, and transcript.
[Task](task.md)
