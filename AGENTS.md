# AGENTS.md

Otchri is an MCP server for active automata learning of black-box systems (web APIs, protocols, CLIs) with AALpy.
The agent writes the abstraction: an adapter for inputs and a mapper for outputs. Otchri learns a Mealy machine (KV
or L#), shows with concrete runs where the abstraction breaks, and checks the model for bugs that the agent replays
on the system. This file covers how Otchri is built, the rules for changing it, and the open bugs. Every change is in
[CHANGELOG.md](CHANGELOG.md).

## Before any change

1. **Before fixing a bug, read [docs/learning-workflow.md](docs/learning-workflow.md).** Find the stage the bug is
   in: setup, preflight, worker isolation, membership, on run, hypothesis and growth, properties, equivalence,
   stored traces, conflict diagnosis, analysis or replay. Check the fix against what the document says. If the fix
   changes the workflow (a stage, its order, a status, a counter, what counts as evidence), update the document in
   the same change. If the document was wrong, correct it.
2. Keep the text agents read in step with the code:
   - `otchri/server/playbook.md`, `adapter.md` and `mapper.md`, which the `guide` tool serves;
   - the tool descriptions and docstrings in `otchri/server/tools/`;
   - `next` hints and error messages.
3. Add an entry to [CHANGELOG.md](CHANGELOG.md) for every bug found and every fix, and for every feature added,
   changed or removed. A bug that stays open goes under [Open bugs](#open-bugs) instead, until it is fixed.
4. Run `uv run ruff check .` and `uv run pytest -q`. CI runs both; the tests take about three minutes.
   Before a commit that touches `otchri/`, also run the random tests exhaustively on your machine, since CI does not
   (about 12 minutes on 20 cores):
   `uv run pytest -q tests/e2e/test_random_models.py tests/e2e/test_random_sessions.py --exhaustive`
5. Commit, push, or open issues and pull requests only when the maintainer asks, each time.

## Design rules

These are settled. Do not reopen them without the maintainer.

- **Models:** Mealy machines only, never DFA or Moore, even for true/false outputs, because Mealy needs fewer
  states. Deterministic only.
- **AALpy:** does the learning; do not reimplement any of it. Its cache stays on (`cache_and_non_det_check=True`),
  and `ProjectSUL` answers whole queries behind it.
- **Equivalence:** random-W, agent-proposed scenarios, or both. No mutation-based test selection.
- **Otchri is the core:**
  - What it owns: the learning loop, the trace store, abstraction refinement, model analysis and replay.
  - What belongs in the agent's adapter: anything that depends on a kind of target, such as Docker or VM reset,
    protocol framing, timeouts or sandboxes. Otchri at most makes that code easier to write and check.
  - No target-specific text or examples in core code or guidance.
- **Finite state:** the abstraction must be finite-state (regular), so counters, nesting and growing data are
  bounded or abstracted away. Say so wherever the agent learns to abstract.
- **Time:** the adapter abstracts it away (fixed waits, virtual time). No wait inputs, no timers, no timed models.
- **Constants:**
  - Each abstract input sends the same concrete constant every time.
  - Several entities of one kind each get their own constants and inputs (`login_client_1`, `login_client_2`).
  - Fresh values come only from parameter-class callables.
- **Scope of a run:** one feature at a time, about 4–8 inputs. Experiments are independent, each from reset.
- **Growth:** judged by pump chains that grow every round (counting), never by the change in state count between
  hypotheses.
- **Nondeterminism:** when the same concrete inputs give different outputs, treat it first as a finding candidate
  (the system's own behaviour), not only as a mapper problem.
- **Fuzzing (`fuzz_values`):**
  - Optional, and only after learning.
  - Fuzz runs are never learning evidence.
  - One mutated value is used for the whole episode, access word included.
- **Demos:** the agent writes and refines the adapter and mapper through the tools. Hand-written ones are only test
  fixtures or scripted demos (DocFlow).

## Open design decisions

Not settled. Do not change the behaviour without the maintainer; add evidence here.

### Should an action with parameter classes start fully split?

Example: `edit` declares the text classes `short`, `long` and `empty`.

| start | inputs | what happens |
|---|---|---|
| not split (now) | `edit`, a random class at each step | a conflict shows that classes behave differently; the agent probes, splits and learns again |
| fully split | `edit[short]`, `edit[long]`, `edit[empty]` | each input always sends the same class; the agent merges those that behaved alike (`merge_candidates`) |

- **For fully split:**
  - A class that differs only later in the word is not missed by chance. With the text size left out of the outputs and
    3 walks per state, fully split found DocFlow's B3 in 12 of 20 runs, and a group with 1 odd class in 16 in 5 of 20.
    With 30 walks per state both found it.
  - No conflict, probe, split and second job, and none of the up to 12 replays of such a conflict.
  - It fits the rule that each abstract input sends the same constant every time.
- **For not split:**
  - Fewer inputs. Two parameters with four classes each make 16 inputs when fully split; a run should have 4–8.
  - Fewer queries when many classes behave alike: with 16 equivalent texts and `empty`, 227 against 312. With only
    `short`, `long` and `empty` the two cost the same (374 and 371).
- **No longer an argument:** nondeterminism blamed on the classes. Both runs of a conflict are replayed first.
- **Leaning:** fully split when an action has few class combinations, not split when it has many.
- **Before deciding:** measure an action with two or three parameters, and find out why 4 of 20 fully split runs with 30
  walks per state ended with 7 states instead of 9 (they still found B1 to B3).

Measured on DocFlow on 2026-12-17 with a script outside the repository, before conflicts between classes were replayed;
the "not split" counts now rise by up to 12 queries per such conflict.

### Should `start_learning(verify=...)` be replaced by learning again?

A verify job loads a finished model and tests it. A new learning job with a larger test budget does nearly the same,
since stored runs answer most of its membership queries.

Example: `start_learning(verify=job_id, oracle={walks_per_state: 100})` against
`start_learning(alphabet=[...], oracle={walks_per_state: 100})`.

- **For replacing:** one job mode, and no `verified` or `refuted` status. A counterexample continues learning instead of
  ending the job.
- **For keeping:** `refuted` says plainly that the model analysed before was wrong. The agent does not repeat the
  alphabet, bounds and properties.
- **Measured 2026-12-17:** on DocFlow's middle and fine levels, 12 pairs with KV and L#, learning again gave the same
  number of states for about 3–7% more queries.
- **Before deciding:** measure a larger model, and a target with several workers.

### Should `checks.bounds` be dropped in favour of bounds in the adapter?

Example: at most two uploads, as `checks={bounds: [{up: ["upload"], max: 2}]}`, or as an adapter that counts uploads on
itself and returns "not taken" past two, with `reusable_prefix`.

- **For dropping:** a blocked input gets an output without a run, which needs a special case in at least 14 modules, and
  the guidance explains two ways to do one thing. None of 35 recorded jobs used it (transactions, bootstrapping,
  DocFlow).
- **For keeping:** a bound can change without a new adapter version, and stored runs stay usable.
- **Before deciding:** check the FTP, SSH and Raft runs, which are not in the repository.

## Code rules

- **Imports:**
  - No `if TYPE_CHECKING:` imports. Break a cycle by layering, or by passing callables and plain data.
  - Import a name from the module that defines it; no re-exports for convenience.
- **Module size:** short, with one purpose each. Split a module that grows past a few hundred lines.
- **Limits:** no magic-number caps or thresholds as constants. Bound output by a parameter the caller controls (a
  tool's `limit`) or by the data. If a new bound is needed, make it an argument.
- **Style:** docstrings with `:param:` and `:return:`. Line length 120; ruff rules E, F, I, UP, B, SIM.
- **Tool results:** agents read them, often small models.
  - Short and concrete, nothing repeated.
  - Every number named by its field.
  - Plain claims, not marketing or AI-sounding copy.
  - An error says what was wrong and what to pass instead.
- **Tests:**
  - One behaviour per test, starting with a comment that says what it does and what it checks.
  - Use temporary projects and real adapter worker processes; no network beyond loopback.

## Architecture

| layer | what it does |
|---|---|
| `otchri/adapter` | The adapter contract; one worker process per adapter, and a host that talks to it with timeouts |
| `otchri/core` | Project, trace store, input abstraction, observation tree, finding candidates |
| `otchri/learning/heuristics/bounds.py` | Depth bounds, shared by learning and analysis |
| `otchri/analysis` | Questions on learned models: differences, properties, structure, fuzzing, replay |
| `otchri/learning` | Jobs, the system under learning, the check pipeline, heuristics |
| `otchri/server` | The MCP server: tools, the playbook and the contracts |

Each layer imports only from the layers above it.

| module | role |
|---|---|
| `adapter/__init__.py` | The adapter contract the agent implements: `setup`, `reset`, `teardown`, `@action` inputs with parameter classes, `reusable_prefix` |
| `adapter/worker.py`, `host.py` | The worker process hosting one adapter; the server side that starts it, talks to it and kills it when it hangs |
| `core/project.py` | One target: adapter and mapper versions, budgets, partition, validation, `same_as` reuse, the project lock |
| `core/store.py` | SQLite store: adapters, mappers, runs, steps, inherited runs, and the event log that sessions and replays are restored from |
| `core/inputs.py` | Abstract inputs `action[group]` and the concrete parameter classes they stand for; `unknown_inputs` messages |
| `core/obstree.py` | Abstract observation tree per mapper version, with conflicts |
| `core/candidates.py` | Finding candidates: deduplicated by word, outputs and adapter version, and their decisions |
| `learning/jobs/` | `registry` (start and restore jobs), `job` (one KV or L# run), `batch` (one feature on several adapters), `progress` (status and notes) |
| `learning/system/` | `sul` (queries answered from the tree or by live runs; counterexamples replayed with other classes), `oracles` (random-W, scenarios), `parallel` (workers and their independence) |
| `learning/checks/` | `pipeline` (which check runs when), `evidence` (preflight, on run), `hypothesis` (state budget, pump chains), `equivalence` (properties, tests, stored traces), `verdicts` (final status) |
| `learning/heuristics/` | `bounds` (depth bounds), `growth` (what counts), `determinism` (replay a conflict), `refinement` (the evidence the agent sees when the abstraction breaks) |
| `analysis/model.py` | Model snapshots, runs, paths, renderings, differences between models and between states |
| `analysis/properties.py` | Safety properties (`never`, `requires`, `absent_after`) checked on the model times a monitor, with a vacuity check |
| `analysis/structure.py` | `suspicious` (errors that change the state) and `same_state` (do two histories meet) |
| `analysis/fuzz.py` | Value fuzzing from every learned state |
| `analysis/replay.py` | The expected runs behind a candidate, and replaying them on each adapter version |
| `server/app.py`, `context.py` | The server (it refuses unknown arguments), shared tool context, call logging, ownership of the target |

**A project directory:**
- `otchri.sqlite`: the traces and the event log;
- `adapters/` and `mappers/`: versioned sources, named by content hash;
- `logs/`;
- `.otchri.lock`: one server per project.

Jobs of earlier sessions are restored from the event log.

**How a job runs** (the full flow is in [docs/learning-workflow.md](docs/learning-workflow.md)):
1. Preflight checks the stored evidence and, with several workers, their isolation.
2. AALpy builds a hypothesis from membership queries.
3. Each hypothesis is checked against the state budget and for growing pump chains.
4. Then come the configured properties, the equivalence tests, and the stored traces.
5. A counterexample starts another round. A conflict, a counter or a terminal violation ends the job with a
   refinement report.

**What a finding goes through:**
1. A check, a property, a nondeterminism replay or the fuzzer produces a candidate.
2. `run_word(candidate=...)` replays it on every adapter version it names.
3. `record_finding` records it.

## Tools

| group | tools |
|---|---|
| Guide | `guide` (workflow, adapter, mapper); prompt `otchri_learn` |
| Abstraction | `set_input_adapter` (versioned, validates every input; `same_as` reuses evidence), `set_output_mapper`, `input_partitioning` (split or merge parameter classes), `probe`, `propose_scenarios` |
| Evidence and project | `run_word` (also replays candidates), `runs`, `observations`, `set_budget`, `record_finding` (finding, note, question, retracted), `project_summary` |
| Learning | `start_learning` (KV or L#, one adapter or a batch over `adapters`, verify mode), `job_status`, `stop_job`, `diagnose_growth` |
| Models | `get_hypothesis`, `query_model` (predict, path, distinguish), `check_model` (never, requires, absent_after, suspicious, same_state, equivalent), `fuzz_values` |

Every tool except `run_word`, `probe`, `set_input_adapter`, learning jobs, live `diagnose_growth` and `fuzz_values`
answers without querying the system.

## Testing and evaluation

- **Commands:** `uv run pytest -q` and `uv run ruff check .`. Locally: `.venv/bin/python -m pytest -q -p no:cacheprovider`.
- **Layout:** `tests/` mirrors the packages.
  - `tests/server` covers the MCP surface through the in-process client.
  - `tests/e2e/test_levels.py` runs the DocFlow demo end to end.
  - `tests/e2e/test_mcp_workflows.py` chains fixed refinement, verification, and replay workflows through MCP.
  - `tests/e2e/test_seeded_mcp.py` runs seeded tool sequences and uses AALpy to generate small Mealy targets for
    KV and L#. An independent comparison walks reachable pairs of reference and learned states. Pytest case IDs
    include the seeds, and failures include the MCP requests. Both suites use real adapter workers.
- **Random tests** (`tests/e2e`): every answer has a known right value, since the target is a Mealy machine that AALpy
  generated (`tests/random_target.py`). They go through MCP and real workers, spread over all cores.

  | test | what one case does | default | `--exhaustive` |
  |---|---|---|---|
  | `test_random_models.py` | learns a machine after a random history; compares the model, the queries, properties, replays and the comparison with a second machine, equal or not | 50 seeds | 2,000 |
  | `test_random_sessions.py` | 40 random calls, faults and restarts; checks after each one what Otchri promises | 50 seeds | 2,000 |
  | `test_forced_failures.py` | breaks the adapter, mapper or budget inside one call: an error must have changed nothing, any other reply must name the failure, and the call must work afterwards | 3 steps per call | every step |

  - The seeds are the same on every run. `--seed N` runs one alone.
  - Forced failures at every step take much longer than the default; run them when you change what a tool does after
    a failure.
  - A failed session is shortened to the calls it needs. Turn these into a small regression test next to the fix.
  - A new tool, argument or state goes into them in the same change: `OPERATIONS` and an `after_<tool>` rule in
    `test_random_sessions.py`, `CHANGES` in `tests/live_session.py`, and `CALLS` in `test_forced_failures.py` when the
    call takes several steps. What they do not draw, they do not test.
  - Not covered: calls while a job runs, bounds, and time limits.
- **DocFlow** (`demo/docflow`): one system at five abstraction levels with six planted bugs, scripted and
  deterministic, about 25 s. Run it with `.venv/bin/python -m demo.docflow.run --project DIR`.
- **Blind runs:** a fresh agent with no context gets a demo task and reaches Otchri through an MCP client, working
  in a scratch workspace and kept away from earlier results. Its report gives findings, a timeline and Otchri
  friction. Each tool call imports Otchri from the working tree, so do not change `otchri/` while a blind run is
  going.
- **Demos with recorded agent runs:**
  - `demo/shop`
  - `demo/git_learning`
  - `demo/transactions`
  - `demo/obsidian`
  - `demo/bootstrapping`
  - `demo/ftp`, `demo/ssh`, `demo/raft` (untracked)

  Each has a `task.md` and a `record.sh`. Bugs found in targets go in [FINDINGS.md](FINDINGS.md).

## Open bugs

Bugs and friction not fixed yet. When one is fixed, move it to [CHANGELOG.md](CHANGELOG.md).

- bug: the `output_variety` cause guess calls a budget overrun `outputs_too_fine` on a small sample. The test
  `singletons >= max(2, distinct // 5)` fires when 3 of 13 symbols were seen once after 47 queries, although the
  outputs repeat. `test_state_budget` pins `seed=2` around it (`learning/heuristics/refinement.py`).
- bug: a concrete input whose value contains a line break is refused as `unknown input ...; the alphabet is [...]`. The
  pattern `_CONCRETE` does not match across lines, so the plain answer, "'text' has no class ...", is never reached
  (`core/inputs.py`).
- friction, with the bug above from the blind DocFlow run of 2026-12-17 (Sonnet 2, commit `075a595`, all six bugs
  found in 80 calls, 4 minutes and 6 jobs). Most costly first:
  - A long conflict does not say which class matters. The report of a 22-step word listed 8 steps in
    `parameter_classes_differ`; the agent split two groups by guess, and one of the splits was not needed
    (`merge_candidates` undid it). Only the size in `raw_diff` pointed at the text.
  - The adapter guide does not say to send a class value as it is; only step 7 of the workflow does, under fuzzing. An
    adapter that looked values up by label passed learning, then failed 13 of 27 fuzz tests with a `KeyError`, and was
    rewritten and learned again.
  - `fuzz_values` cannot leave out a parameter. `rev` had the classes `none`, `current` and `old`, which are names for
    the adapter and not values the system receives: 24 of the 37 groups in one result (48,000 characters) were about
    them. The group that shows B6 was in there too.
  - `run_word` sends no value outside the declared classes, and the error does not name the way that does:
    `fuzz_values(values=..., mutations=[])`. The agent tried five times.
  - `probe(kind='params')` with two prefixes, two suffixes and nine combinations returned 11,500 characters, which the
    agent did not read.
