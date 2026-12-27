# conda: solving, pins, environment files, revisions and channel priority

Mealy machines of `conda` used as a command-line tool, learned from 2026-12-24 to 2026-12-27. Each adapter runs `conda`
on one environment against local channels of tiny packages, in a sandbox without network. A mapper reduces each command
to its result, the installed packages and, where needed, the requested specs.

Versions: **25.5.1** (the Anaconda and Miniconda on this machine) and **26.11.1** (installed in a temporary directory).
Solvers: `libmamba`, `classic` and, on 26.11.1, `rattler` (its default).

## Result

The main problem: conda records requested specs that the user did not type or has undone, and later commands become
unsatisfiable.

| Behaviour | Where | Upstream |
|---|---|---|
| After `install ota=1`, `update ota`, the history pins `ota==2.0`; `install otb` then fails. Also breaks `pinned` with `update --all`, and spreads through exported environment files. | `libmamba` (both versions), `rattler`; not `classic` | no report found (closest: conda/conda#16361) |
| `install --revision` restores packages but not requested specs; `install otb` can then fail. | all solvers, both versions | known: conda/conda#10693, which does not mention failing installs |
| `env update --prune` with `dependencies: []` removes nothing. | all solvers, both versions | no report found |
| Under strict priority, `remove` of an unrelated package is unsatisfiable. | `classic`, both versions | no report found |

Smaller observations:

- `--freeze-installed` changes installed packages, against its help text. A code comment suggests that `libmamba`
  does this on purpose for conflicting packages. No report found.
- `rattler` removes an installed package that is not among the requested specs, although a downgrade would do. Seen
  after a rollback, or with the history file emptied by hand. Not searched upstream.
- After a rollback, 26.11.1 records exact builds as requested, including a dependency. Not searched upstream.
- `classic`: `update --all` can ignore a pin, or a requested version in favour of the higher channel; `remove` after a
  rollback keeps a dependency. Not searched upstream.

For the first row, the cause is that `post_solve` in `conda-libmamba-solver` neuters specs against the history from
before the command, also for names requested in it. For the third, `conda env update` runs the solver only if the file
requests a package. A fix for each was tried on a temporary copy of 26.11.1; conda's test suite was not run.

## Experiments

| Experiment | Inputs | States: `libmamba` 25.5.1 / `classic` 25.5.1 / `libmamba` 26.11.1 / `rattler` |
|---|---|---|
| Exploratory, Anaconda and Miniconda | create, install, remove, `update --all` | 7 and 7, equivalent |
| Solvers (Anaconda) | install, update, remove | 8 / 5 / - / - |
| Pins | `pinned` file, `update` | 10 / 8 / 10 / 10 |
| Update flags | `--freeze-installed`, `--update-deps` | 6 / 5 / 6 / 6 |
| Environment files | `env export --from-history`, recreate, `--prune` | 29 / 24 / 29 / 29 |
| Revisions | `install --revision` | 39 / 43 / 39 / 39 |
| Two channels | strict and flexible priority | 10 / 10 / 10 / 10 |

`classic` 26.11.1 ran only on two channels: 10 states, the same as 25.5.1 apart from one renamed error class.

## How much to trust this

- No model has a verify job. All passed the tests of their learning jobs.
- That has been too little before: with 8 walks per state, the first environment-file models predicted some exports
  wrongly. Later runs used 30.
- Behaviour reported above was run on the real tool, as replays or as sandboxed scripts.
- Only the tiny local packages were used, on linux-64. "No report found" means a few GitHub searches.

## Running

`conda_adapter.py` takes `config={"root": "/path/to/conda", "solver": ..., "empty_env": true}` with
`conda_mapper.py`; `conda_channels_adapter.py` takes `root` and `solver` with `conda_channels_mapper.py`. Both need
`bwrap`. The 26.11.1 installation was temporary and has to be installed again to repeat those runs.

Experiment ids and details are in [TODO.md](TODO.md). Nothing has been reported upstream.
