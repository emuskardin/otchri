# conda learning

## Done

- Exploratory run, 8 inputs, Anaconda (job_6e17e489) and Miniconda (job_dd6e16e8), conda 25.5.1: 7 states each,
  equivalent. Not verified.
- Note f3: after `install ota=1`, `update --all`, `install otb` is unsatisfiable with libmamba (history records
  `neutered specs: ['ota==2.0']`); the classic solver succeeds (checked by script on Anaconda, not learned).
- Alphabet 1, solvers on Anaconda, 7 inputs from an empty environment: libmamba 8 states (job_fd57e6cc), classic 5
  (job_78c3f395). One difference: after `install ota=1` and `update ota` (or `--all`), libmamba cannot install `otb`
  (c105, f3). Not verified.
- Latest release (conda 26.11.1, conda-libmamba-solver 26.12.0): the c105 sequence still fails with libmamba (by script).
- rattler, the default in 26.11.1, fails too. Cause: post_solve neuters
  against the history from before the command, also for names requested now.

## Next alphabets

1. (done) Solvers: libmamba against classic.
2. (done) Pins and update flags: `pinned` file, `update ota`, `--freeze-installed`, `--update-deps`.
3. (done) Environment files: `env export --from-history`, recreate, `env update --prune`.
4. (done) Revisions: `install --revision`.
5. (done) Two channels with priority strict and flexible.

Start from an empty environment made in reset, without `create` and `env_remove`.

## Alphabet 2 results (pins, update flags)

Miniconda libmamba and classic, latest release libmamba and rattler; from an empty environment; not verified.

- Pins: job_27ad51be (10 states), job_eec18051 (8), job_c0864c29 (10), job_c601dfe4 (10).
- Flags: job_eba183b9 (6), job_abdd2bc8 (5), job_a24a59a4 (6), job_d768dc66 (6).
- libmamba 25.5.1 and 26.11.1 and rattler behave the same (one error class renamed).
- f3 with a pin: update --all becomes unsatisfiable (c112). f4: classic update --all ignores a pin. f5:
  --freeze-installed changes installed packages.

## Alphabet 3 results (environment files)

Inputs install_a1, install_b, update_a, export, recreate, update_prune; max_outputs 100.

- job_50839d0f (miniconda libmamba), job_a2edece5 (26.11.1 libmamba), job_3d636586 (rattler): identical, 29 states.
  job_2f9b4463 (classic): 24 states. Not verified.
- The first batch with 8 walks per state (28 to 29 states) predicted some exports wrongly; replays showed it. Use
  30 walks per state here.
- f3 reaches environment files: export writes ota==2.0 / ota==1.0, which were never typed; recreate inherits it.
- f6: env update --prune with `dependencies: []` removes nothing.
- env export --from-history lists specs in varying order; the mapper sorts them and treats == like =.

## Alphabet 4 results (revisions)

Inputs install_a1, install_b, update_a, remove_a, undo, requested; 30 walks per state.

- job_f0117dad (miniconda libmamba, 39 states), job_301ace3a (classic, 43), job_828d9bfa (26.11.1 libmamba, 39),
  job_7d6e35b3 (rattler, 39). Checks passed; not verified.
- f7 (upstream conda/conda#10693): undo does not roll back requested specs. Consequences: otb unsatisfiable with
  libmamba (c143); rattler removes the restored ota on `install otb` (c138).
- f8: 26.11.1 records exact build specs as requested after undoing a remove. f9: classic remove after undo keeps otcore.

## rattler removal without rollback (by script, 2026-12-26)

`install ota`, make ota 2.0 unrequested, `install otb`.

- Clone, explicit spec file, package files and full env export all record exact specs: `install otb` is unsatisfiable
  with every solver, nothing is removed.
- With `conda-meta/history` emptied by hand: rattler removes ota (listed under REMOVED in the plan); libmamba and
  classic downgrade it. No ordinary command sequence without rollback found that leads there.


## Upstream searches for f5 and f6 (2026-12-27)

- f5 (--freeze-installed changes installed packages): no matching report found. conda-libmamba-solver does not freeze
  installed packages that conflict with the request (solver.py, around line 679); looks deliberate. classic not traced.
- f6 (env update --prune, empty list): no matching report found. main_env_update.py runs the solver only
  `if env.requested_packages`, so nothing is pruned. All solvers on 25.5.1 and 26.11.1; dropping one of two packages
  prunes fine. conda/conda#14891 and conda-libmamba-solver#671 (closed, not planned) are a different prune bug.

## Alphabet 5 results (two channels, strict and flexible priority)

Inputs strict, flexible, install_a, install_a2, install_b, remove_a, update_all; conda_channels_adapter.py,
conda_channels_mapper.py; 30 walks per state, 8 workers, peak memory about 1.1 GB.

- experiment_d3845e4d (25.5.1 libmamba), experiment_29e73391 (25.5.1 classic), experiment_ca02936b (26.11.1 libmamba),
  experiment_94ca2df9 (26.11.1 rattler): 10 states each; checks passed, not verified.
- libmamba and rattler: same behaviour (one error class renamed). No bug seen.
- classic under strict with packages installed from the second channel: remove ota, update --all and installing an
  already installed package can be unsatisfiable (b164, b155, b160); install ota downgrades to the first channel (b154).
- classic flexible: update --all after install ota=2 downgrades to ota 1.0 (b151).
- Judged underspecification (docs silent).
- experiment_2dcebc13 (26.11.1 classic, 10 states): same as 25.5.1 classic apart from the renamed error class.

## Upstream search: classic remove fails under strict priority (b164)

- Seven searches in conda/conda, conda-libmamba-solver and conda-classic-solver: no matching report. Read 15750
  (multichannels), 9862 (unsatisfiable_hints), 9415 (misleading error), 12232 (docs): all different.
- Likely cause (from code, not instrumented): resolve.py `_get_strict_channel` picks the highest-priority channel that
  has the name, so an installed otcore 2.0 from the lower channel has no allowed candidate in any solve that keeps it.
