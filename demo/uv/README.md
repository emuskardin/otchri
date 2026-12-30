# uv: project commands against lockfile and environment

Mealy machines of `uv` used as a command-line tool, learned on 2026-12-23 and 2026-12-24. Each input mapper creates a
small project in a temporary directory and runs offline with hand-built wheels. An output mapper reduces
`pyproject.toml`, `uv.lock` and `.venv` after each command to one output symbol.

**Target:** the unmodified `uv` releases (MIT OR Apache-2.0), used through their command line. The demo contains no part
of them; the packages are written by the input mappers.

## Result

One bug, already fixed upstream, and one known issue that is still open. Everything else behaved as documented or as
expected.

- **Fixed upstream:** in 0.11.2 a failed `uv remove --locked` leaves `pyproject.toml` modified
  ([astral-sh/uv#21854](https://github.com/astral-sh/uv/issues/21854), fixed in 0.12.18; not seen in 0.14.0).
- **Open upstream:** `uv remove` also uninstalls packages that another extra, group or
  workspace member still declares ([astral-sh/uv#9012](https://github.com/astral-sh/uv/issues/9012), reported there for
  groups). `uv add` keeps them. In a workspace, seen on 0.11.2 and 0.14.0:

  ```
  uv add --package m1 ota
  uv add --package m2 otb
  uv remove --package m1 ota   # uninstalls ota and otb
  ```

Expected, but easy to trip over:

- `uv add ota` writes a lower bound, so the order of two `add` commands can decide whether a conflict has a solution.
- `uv sync` keeps the old code of a non-editable path dependency after a source edit
  ([caching](https://docs.astral.sh/uv/concepts/cache/)).
- `sync --extra` or `--group` with an undefined name fails, but still creates `uv.lock` and `.venv`.

## Experiments

| Experiment | Files (`*_input_mapper.py`, `*_output_mapper.py`) | uv | States | Learning job | Verify job |
|---|---|---|---|---|---|
| Basic commands | `uv_` | 0.11.2 | 9 | `job_b0a3bbe0` | none |
| Dependency removed by hand | `uv_` | 0.11.2 | 14 | `job_aaf666d1` | none |
| `--frozen`, `--locked`, `--no-sync` | `uv_flags_` | 0.11.2 | 32 | `job_f7ddcdd2` | `job_fd3f2293` |
| The same, two releases compared | `uv_flags_input_mapper`, `uv_cmp_output_mapper` | 0.11.2, 0.14.0 | 33, 33 | `job_2b923d0e`, `job_3998fdd7` | none |
| Two versions of a package | `uv_versions_` | 0.14.0 | 28 | `job_29390aa6` | `job_b4742a5f` |
| Extra and dependency group | `uv_extras_` | 0.14.0 | 16 | `job_5abf5386` | `job_03e6ef84` |
| Two conflicting packages | `uv_conflict_` | 0.14.0 | 32 | `job_f28a2c62` | `job_e8f8ce71` |
| Workspace, members need different versions | `uv_workspace_` | 0.14.0 | 19 | `job_94b3aaeb` | `job_965ac1d9` |
| Workspace, a package per member | `uv_members_` | 0.14.0 | 11 | `job_76b7bad2` | `job_d82e69a8` |
| Path dependency, its dependencies change | `uv_path_` | 0.14.0 | 30 | `job_aa6ff385` | `job_1185b529` |
| Path dependency, its version and code change | `uv_path_` | 0.14.0 | 68 | `job_1f91eeae` | `job_fe8790bd` |

A model without a verify job passed only the tests of its learning job. That has been too little before: the first
models of two experiments were refuted (`job_a3617327`, `job_7c39a304`) and learned again.

## Running

The files are in [mappers/](mappers/). Load an input mapper with `config={"uv": "/path/to/uv"}` (default: the `uv` on
`PATH`) and set the output mapper of the same name. `uv_path_input_mapper.py` needs uv 0.14, whose bundled build backend
it uses. The first two experiments ran on an earlier and the current version of `uv_input_mapper.py`.

The job ids name jobs in the local Otchri project, which is not committed. The model of each learning job is in
[learned_models/](learned_models/): `basic`, `removed_by_hand`, `flags`, `flags_0_11_2`, `flags_0_14_0`, `versions`,
`extras`, `conflict`, `workspace`, `members`, `path_dependencies` and `path_version`, in the order of the table.

## Not tested

`uv run`, the `uv pip` commands mixed with project commands, Git dependencies, and more than two workspace members.
