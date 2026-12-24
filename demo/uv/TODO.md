# uv learning: next steps

Done so far: `add`, `remove`, `lock`, `lock --check`, `sync` and a hand edit that declares the dependency
(job_b0a3bbe0, 9 states, uv 0.11.2, no bug seen).

- [x] 1. Remove the dependency by hand, then try `lock`, `sync` and `check`. (job_aaf666d1, 14 states, no bug seen)
- [x] 2. Add `--frozen`, `--locked` and `--no-sync` variants, which deliberately let pyproject.toml, lockfile and
      environment get out of step.
- [x] 3. Add a second version of the wheel and change the version constraint. (uv 0.14.0, job_29390aa6, 28 states, verified by job_b4742a5f, no bug seen)
- [x] 4. Add an optional dependency or a dependency group, with `sync --extra` or `--group`. (uv 0.14.0, job_5abf5386, 16 states, verified by job_03e6ef84, no bug seen)
- [x] 5. Two packages with conflicting dependencies. (uv 0.14.0, job_f28a2c62, 32 states, verified by job_e8f8ce71, no bug
      seen)
- [x] 6. A workspace with two members that need different versions. (uv 0.14.0, job_94b3aaeb, 19 states, verified by
      job_965ac1d9, no bug seen; c100 retracted, the property was too strict)
- [x] 7. A different package in each workspace member. (uv 0.14.0, job_76b7bad2, 11 states, verified by job_d82e69a8)
      `remove --package` uninstalls the other member's package, `add --package` keeps it.
- [x] 8. Path and editable dependencies on a local package that changes. (uv 0.14.0, no bug seen; dependency changes:
      job_aa6ff385, 30 states, verified by job_1185b529; version and code changes: job_1f91eeae, 68 states, verified
      by job_fe8790bd; a first 67-state model, job_7c39a304, was refuted). `sync` keeps old code of a non-editable
      dependency, as documented (concepts/cache).

Reminder: check every finding candidate against the uv documentation before calling it a bug.
Checked: `lock --check` exits 2 without a lockfile and 1 with an outdated one in 0.11.2; 0.14.0 exits 1 for both.

## Results

- Item 2 (job_f7ddcdd2, 32 states, verified by job_fd3f2293): finding f1. In uv 0.11.2 a failed
  `uv remove --locked` leaves pyproject.toml modified. Fixed upstream in 0.12.18 (astral-sh/uv issue 21854,
  PR 21856). Retested on 0.14.0: fixed.
- uv 0.11.2 against 0.14.0 (job_2b923d0e, job_3998fdd7, mapper uv_cmp_mapper.py ignores exit codes): 33 states each.
  Behaviour differs only in `remove --locked` (f1 is fixed) and `sync --frozen` without a lockfile (0.14.0 no longer
  creates `.venv`). Failures of `--locked`, `--frozen` and `lock --check` exit 1 in 0.14.0, 2 before in some cases.
- Items 4, 6 and 7: `uv remove` uninstalls packages that other extras, groups or workspace members still declare,
  because it ends with a plain `sync` of its target. Also in 0.11.2 for members. Known upstream: astral-sh/uv issue 9012,
  open (reported for groups; a maintainer says there that it should be fixed). `--no-sync` avoids it.
