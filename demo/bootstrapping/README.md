# Bootstrapping: Otchri tests Otchri

One Otchri instance learns models of a second one and looks for bugs in it. Each query starts the inner server on a
fresh project and calls its MCP tools over stdio, as an agent would. The inner server's own documentation, its tool
descriptions and its `guide`, is the specification: every rule it states can be written as a property and checked on
the learned models.

| Version | Run | Found | |
|---|---|---|---|
| 0.2.0 | 2026-12-24 | eight findings: five bugs, two undesired paths and one friction, all fixed | [findings](v0.2.0/FINDINGS.md) · [models](v0.2.0/learned_models) |
| 0.0.1 | 2026-12-17 | fifteen issues, fourteen of them bugs, thirteen of those fixed | [findings](v0.0.1/FINDINGS.md) · [models](v0.0.1/learned_models) |

The models of the two versions are not comparable: the tools, the names and the features changed in between.

## Version 0.2.0

What the run found, the most costly first. All of it is fixed since:

- `probe` takes failed queries for behaviour: with the target down it proposes to put all classes in one group.
- A target that is down looks like a fixed bug when a suspected bug is sent again.
- `compare_models` reports false suspected bugs when the models were learned with different output mappers.
- A server restart loses `merge_candidates`.
- After the target was fixed, `check_model` and a new learning experiment can still report the old behaviour as confirmed.

What held: no call crashed, no refused call changed what the project had decided, and every restart and kill kept the
input mappers, output mapper, groups, budget, experiments and suspected bugs.

**How it was done.** Three ways, since each finds what the others miss:

1. Learn fifteen features, each with 7 to 11 inputs ([features.py](features.py)), and verify the models with new tests. Eleven
   finished; four were too large as cut.
2. Send random calls of every kind, about 15,000, and check after each what must always hold
   ([random_walks.py](random_walks.py)). This found the lost `merge_candidates`: no feature had both a restart and a
   split.
3. Read the replies. The learned models show that a call answers something; only reading shows that the answer is wrong.

| file | what it is |
|---|---|
| [outer_input_mapper.py](outer_input_mapper.py) | One input is one call on the inner Otchri, or a switch of its target |
| [outer_output_mapper.py](outer_output_mapper.py) | `reply | state`, and a word in capitals for what should never happen |
| [inner/](inner) | The box that the inner Otchri learns, and its output mappers |
| [features.py](features.py), [learn.py](learn.py) | The inputs of each feature; learn one and verify it |
| [random_walks.py](random_walks.py) | Random calls with rules |
| [repro.py](repro.py) | What Otchri answers now in the situation of each finding, in a few seconds |

```bash
uv run python demo/bootstrapping/repro.py
uv run python demo/bootstrapping/learn.py groups
uv run python demo/bootstrapping/random_walks.py 1 30
```

## Version 0.0.1

Seven features on fixtures of one or two states, learned before and after the fixes:
[findings](v0.0.1/FINDINGS.md) and the size of each model. The worst were a suspected bug that no run had shown but that
counted as a finding, and a verification that repeated the learning experiment's tests, so that 4 of 10 changed targets were
reported `verified`.

[task.md](task.md) describes these rounds for an agent. No agent has been given it yet, and the input mappers of the rounds were
not kept.
