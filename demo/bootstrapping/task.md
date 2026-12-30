# Bootstrap Otchri: test Otchri with Otchri

Use the provided Otchri MCP server (the outer one) to learn models of another instance of this checkout (the inner
one) and to find bugs in it. Start with `guide`. Write the outer input mappers and output mappers and the inner fixtures from
scratch in `{WORK}`, using absolute paths. The inner server's rules are its tool descriptions and the text its `guide`
tool serves; a model that breaks one of them is a suspected bug.

## The outer input mapper

Start the inner server with `{PYTHON} -m otchri.server.app --project <directory>` and call its MCP tools over stdio.
Each reset closes the old server and starts a new one on a fresh project in a temporary directory under `{WORK}`, so
every query starts from an empty project. Keep the projects of different workers apart and remove them in teardown.
An input `restart` stops the inner server and starts it again on the same project: anything that changes across a
restart is a bug.

Give the inner server small fixtures of one or two states, for example a `ping` action with a fixed reply, and a
second fixture that has a bug a `check_model` property finds. Make that fixture switchable between buggy and repaired
through a file the input mapper writes, so that a feature can repair the target and break it again. Reuse the same fixture
paths and configurations on every load, so that the same input loads the same input mapper version.

## The output mapper

Store the inner replies as raw observations. Map each step to `reply | state`: a short name for what the call answered
(`judged:b1`, `refused:no-reason`, `loaded:reused`, an expected tool error) and then what the inner project says
afterwards, read with read-only tools such as `project_summary`, `experiment_status` or `queries`. Keep ids, timing and
exact counts out of the symbols; a count becomes `none`, `some` or `left`/`spent`/`over`. Bound what grows in the
input mapper, for example two entries or three runs, and answer `(bounded)` past it, so that every feature stays
finite-state.

## Features

Learn one feature at a time. These are the ones that found bugs before; add others the documentation suggests.

| feature | inputs (each one call on the inner server, after the setup it needs) |
|---|---|
| `judging` | `check` (a `check_model` property that saves a suspected bug), `check_other` (one that saves another), `bug`, `intended`, `unclear` (`judge_suspected_bug` with that category), `join` (`same_as` the other one), `by_hand` (judge a `query_id`), `restart` |
| `evidence` | `check`, `again` (`query_sul(suspected_bug=...)`), `bug`, `intended`, `repair`, `relapse` (break the fixture again), `learn` (after a `model_error`), `restart` |
| `versions` | `load_a`, `load_a2` (`same_as` a, compatible), `load_b` (`same_as` a, behaves differently), `load_zero` (`same_as` with `sample=0`), `run`, `restart` |
| `groups` | `load_a`, `load_a2`, `load_zero`, `split`, `merge`, `restart` |
| `budget` | `limit_queries`, `limit_steps`, `lift_queries`, `look` (`set_budget` without arguments), `run`, `restart` |
| `jobs` | `start`, `finish`, `stop`, `kill` (end the inner server during an experiment), `batch`, `run`, `load_b`, `restart` |
| `context` | `load_a`, `load_b`, `output_mapper_old`, `output_mapper_new`, `output_mapper_bad` (an output mapper that fails), `merge`, `replay`, `verify`, `restart` |

For each feature, write the documented rules as `checks={properties: [...]}` before you learn, check the rest with
`check_model` afterwards, and judge every suspected bug with `judge_suspected_bug`: the rule it breaks, or why it breaks
none. A target that changes while its input mapper version stays the same (`repair`, `relapse`) is part of the test:
check what `verify`, replays and stored evidence say about it.

## Report

Write `{WORK}/REPORT.md`: for each feature its inputs, model size, experiment status and query counts; for each
confirmed bug the input word, the outputs it gave, the outputs the documentation promises, and the replay runs; and what
held.
