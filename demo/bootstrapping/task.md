# Bootstrap Otchri

Use the provided Otchri MCP server to learn another instance of this checkout. Start with `playbook`.
Write the outer adapter and mapper and the inner fixture from scratch in `{WORK}`, using absolute paths.

The outer adapter should start the inner server with
`{PYTHON} -m otchri.server.app --project <fresh-directory>` and call its MCP tools over stdio. Initialize
one MCP session per query and reuse it across the word. Each reset closes the old server and creates a new
project in a temporary directory under `{WORK}`. Keep worker projects separate and clean them up in teardown.

Give the inner server a one-state fixture. Its `ping` action returns a fixed raw reply and its mapper turns
that reply into `pong`. Reuse the same fixture paths and configuration on every load.

| Input | Call on the inner Otchri instance |
|---|---|
| `load` | `load_adapter` with the fixture |
| `mapper` | `set_mapper` with the fixture mapper |
| `explore` | `run_word(["ping"])` |
| `observe` | `observations` |
| `learn` | `start_learning` on the fixture with a small walk budget, then wait for the outcome |
| `model` | `get_hypothesis(format="json")` for the latest job |

Store the inner MCP replies as raw observations. Map them to stable symbols for missing prerequisites,
successful setup, raw or mapped exploration, empty or nonempty evidence, a completed job, and an available
model. Keep job IDs, timing, and exact trace counts out of the symbols. Treat an expected tool error as an
observation the learner can distinguish.

Propose scenarios that explore before the mapper is installed, try learning with each prerequisite missing,
and fetch the model before and after a nested job. Learn the six-input lifecycle, then replay each modeled
transition from its shortest access word and try longer words. Check whether a raw trace becomes usable
after mapper installation and whether a nested job can complete before both prerequisites are installed.
Report the learned model and any confirmed mismatch with its input word and both output sequences.
