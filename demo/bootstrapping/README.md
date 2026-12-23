# Bootstrapping: Otchri tests Otchri

One Otchri instance learns models of a second one and looks for bugs in it. Each query starts the inner server on a
fresh project and calls its MCP tools over stdio, as an agent would. The inner server's own documentation, its tool
descriptions and its `guide`, is the specification: every rule it states can be written as a property and checked on
the learned models.

This was the most productive test of Otchri during its development. Two rounds on 2026-12-17 found **fifteen issues,
fourteen of them bugs**, in the parts that decide what counts as evidence: when a candidate may become a finding, what
a replay or a verification says after the target changed, and which limits and versions survive a call that fails.
Thirteen bugs are fixed; for one only the error message changed. Each fix is in the
[changelog](../../CHANGELOG.md#2026-12-17).

[Findings](FINDINGS.md) · [Models](learned_models) · [Task](task.md)

## What it learned

Seven features, one adapter each, on fixtures of one or two states. A model learned before the fixes and one learned
after them can be compared state by state.

| feature | behaviour | states before | states after |
|---|---|---|---|
| `candidates` | A candidate and the entries recorded from it | 16 | 13 |
| `evidence` | Whether a finding needs a run that showed it, on a target that can be repaired | 38 | 48 |
| `versions` | Adapter versions and trace reuse with `same_as` | 19 | 7 |
| `groups` | Input groups across adapter versions | 19 | 11 |
| `budget` | Limits and the runs that spend them | 15 | 20 |
| `jobs` | Jobs that finish, are stopped or killed | 14 | not learned again |
| `context` | A saved model while its mapper, groups and adapter change | 24 | 24 |

The models before the fixes took 4,215 live queries, those after them 4,007. Each file in
[learned_models](learned_models) names its commit, size, query counts and how to read its labels.

## What it found

The first round found eleven issues (FINDINGS.md, 1 to 11), among them:

- a candidate that no run had shown became a finding when it was recorded as a question first;
- a replay that did not show the candidate answered `reproduced`;
- dismissing a candidate retracted only the last of its findings;
- `set_budget` removed every limit it was not given;
- `set_input_adapter` and `input_partitioning` reported an error for a change they had already made.

The second round learned the fixed Otchri again, with a target that changes while its adapter version stays the same,
and found four more (12 to 15). The worst: a verification repeated the learning job's tests, which stored traces
answered, so 4 of 10 changed targets were reported `verified`.

## An earlier run: the lifecycle

The first version of this demo, on 2026-12-11, learned the six-input setup lifecycle (`load`, `mapper`, `explore`,
`observe`, `learn`, `model`): 7 states and 42 transitions. Its first job reached the time limit after 83 equivalence
tests; a follow-up reused 303 cached answers and sent 41 new queries. All 42 transitions and ten longer words matched a
live replay, and it found no bug. Its files are in the history of this folder, up to commit `075a595`. The lifecycle is
too coarse to show the bugs above: they need the decisions, versions and limits that the seven features exercise.

## Reproduce

Run from the repository root with Claude Code installed.

```bash
uv sync
demo/bootstrapping/record.sh
```

The recorder gives the agent [task.md](task.md) and the outer Otchri MCP server, with no shell. The agent writes the
adapters, mappers and fixtures in the recording's `agent/` directory and drives both Otchri instances through MCP. Each
recording gets a new ignored directory under `demo/bootstrapping/project/` for the generated code, traces and transcript.

The adapters of the 2026-12-17 rounds were not kept. `task.md` describes those rounds; a new recording from it has not
been made yet.
