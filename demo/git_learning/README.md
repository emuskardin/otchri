# Git: the command line against GitPython

Inspired by [Learning a model of Git using AALpy](https://github.com/taburg/git-learning). An agent learns a Mealy
machine of Git through two interfaces, the `git` executable and the GitPython library, and finds where they
behave differently.

## Setup

The agent gets [task.md](task.md) and the otchri MCP server, nothing else: no shell, so every query goes through
otchri. It writes one adapter per interface (same input names, same raw result format) and one mapper, `ok` or
`fail` per step. Every reset creates a fresh bare repository (`origin`) and a fresh clone in a new temporary
directory. The adapters never read or change your git configuration.

It learns two features separately, as in the original:

| feature | inputs |
|---|---|
| remotes | create_f0, change_f0, delete_f0, add_f0, commit, push, pull |
| branches | create_f0, change_f0, delete_f0, add_f0, commit, create_branch, checkout_branch, checkout_master |

To reproduce (needs Claude Code; takes about 50 minutes):

```bash
uv sync --all-extras
demo/git_learning/record.sh
```

The recorder prints a new directory under `demo/git_learning/project/` for the trace store, the agent's adapters
and report, and the transcript.

## What is in this folder

The task, the script that runs it, this README and the learned models. The session itself is not committed: the
agent's adapter and mapper, otchri's trace store and the transcript are what your own run of `record.sh` produces,
in `project/run-*/` (ignored by git). Your agent writes its own code, so the adapters, query counts and even model
sizes can differ; the findings below are what to compare against.

## Findings

| feature | git CLI | GitPython |
|---|---|---|
| remotes | 31 states | 6 states |
| branches | 86 states | 88 states |

Learning the branches feature on the CLI first stopped at the state budget (80 states); the agent raised it and
learned 86. The 31-state remotes model did not change with a larger equivalence budget (150 walks per state of
length 20).

The agent compared the models (`compare_models`) and replayed every difference on both interfaces:

1. **GitPython commits with nothing staged.** On a fresh clone, `commit`: the CLI fails ("nothing to commit"),
   GitPython succeeds. `index.commit` never checks for staged changes, so it creates empty and duplicate commits.
   One consequence: `commit, push` succeeds only in GitPython. Both features show it.
2. **GitPython cannot stage a deletion.** `create_f0, add_f0, delete_f0, add_f0`: the CLI gives
   `ok ok ok ok` (`git add` stages the deletion), GitPython gives `ok ok ok fail` (`index.add` raises
   FileNotFoundError on a missing path). Both features show it.
3. **GitPython allows a duplicate branch.** `create_f0, add_f0, commit, create_branch, create_branch`: the CLI
   fails on the second `create_branch` ("a branch named 'other' already exists"), GitPython succeeds.
   `create_head` without `force` fails only when the existing branch points at a different commit: after another
   commit, the second `create_branch` fails with OSError.

The session took 69 turns and about 44,000 queries.

## Learned models

[learned_models/](learned_models) has each model as text (per state: how it is reached, its moves and its
self-loops) and as Graphviz `.dot`.
