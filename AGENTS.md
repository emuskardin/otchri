# AGENTS.md

Otchri is an MCP server for active automata learning of black-box systems (web APIs, protocols, CLIs) with AALpy.
The agent writes the abstraction: an adapter for inputs and a mapper for outputs. Otchri learns a Mealy machine (KV
or L#), shows with concrete runs where the abstraction breaks, and checks the model for bugs that the agent replays
on the system. This file covers how Otchri is built, the rules for changing it, and a log of every change.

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
3. Add an entry to the [Log](#log) for every bug found and every fix, and for every feature added, changed or
   removed.
4. Run `uv run ruff check .` and `uv run pytest -q`. CI runs both; the tests take about a minute.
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
| Abstraction | `load_adapter` (versioned, validates every input; `same_as` reuses evidence), `set_mapper`, `input_groups` (split or merge parameter classes), `probe`, `propose_scenarios` |
| Evidence and project | `run_word` (also replays candidates), `runs`, `observations`, `set_budget`, `record_finding` (finding, note, question, retracted), `project_summary` |
| Learning | `start_learning` (KV or L#, one adapter or a batch over `adapters`, verify mode), `job_status`, `stop_job`, `diagnose_growth` |
| Models | `get_hypothesis`, `query_model` (predict, path, distinguish), `check_model` (never, requires, absent_after, suspicious, same_state, equivalent), `fuzz_values` |

Every tool except `run_word`, `probe`, `load_adapter`, learning jobs, live `diagnose_growth` and `fuzz_values`
answers without querying the system.

## Testing and evaluation

- **Commands:** `uv run pytest -q` and `uv run ruff check .`. Locally: `.venv/bin/python -m pytest -q -p no:cacheprovider`.
- **Layout:** `tests/` mirrors the packages.
  - `tests/server` covers the MCP surface through the in-process client.
  - `tests/e2e/test_levels.py` runs the DocFlow demo end to end.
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

## Log

Newest first. One entry per bug found, fix, or feature added, changed or removed: date, kind, what and why, and
the affected tool or module. Move an open bug to the dated list when it is fixed.

**Open**
- bug, `check_model(kind='equivalent')`, found 2026-12-16 in the blind transactions run:
  - **What it missed:** DuckDB's cursor bug (`begin, cur_insert_b` commits at once) was hidden, because first
    differences are grouped by input and output text, and the bug fell into the same group as autocommit-at-start.
  - **Why:** the search also stops at the first difference. When one system refuses `begin`, nothing behind it is
    compared.
  - **Status:** fix built and tested in a copy (one context per pair of states with every differing input, plus
    `known` to pass explained differences), not yet in the repo.

**2026-12-16**
- add: counterexamples are replayed with other parameter classes (`sul._replay_other_classes`), so mixed groups are
  split on evidence.
- change: `check_model(kind='equivalent')` gives `contexts` and `also` per group (superseded by the open fix).
- change: `load_adapter` validation shows each distinct raw observation once, with the inputs that returned it.
- change: `fuzz_values` other_class groups are per mutation, each with a candidate; `counts` are tests and `groups`
  are groups.
- fix: a finished job's duration stops at its end (`ended_at`), instead of growing with the time it is read.
- add: errors name the groups of an action split into groups; say to escape brackets in property patterns; say a
  fuzzed value is not a class; refuse an unknown `same_as` before loading anything; and give a note when no output
  matches `suspicious`'s error pattern.
- add: unknown tool arguments are refused. Omitted fields on finding updates are kept. Vacuous properties are
  flagged.
- fix: planned test counts and job partitions.
- add: DocFlow levels 4 and 5 (revisions, coauthors) with bugs B4–B6.
- fix: learning startup evidence; candidate replay pinned to each run's adapter, mapper, groups and values; job
  status and workflow docs aligned with execution.
- fix: fuzzing guidance and tool feedback; DocFlow truncation regression test.

**2026-12-15**
- add: DocFlow demo as an end-to-end test. Finding candidates deduplicated across jobs and checks.
- change: package split into adapter, core, learning, analysis and server; similar tools merged; `jobs.py` split
  into six modules.
- add: properties checked during learning; hypotheses refuted with stored traces; `same_state` history check.
- change: AALpy's cache always on; growth judged by pump chains (the state-window heuristics were removed).

**2026-12-14**
- add: docs/learning-workflow.md.
- fix: fuzz confirmation, paging, budget handling, traces of failed steps.

**2026-12-13**
- add: value fuzzing after learning (`fuzz_values`). Added FINDINGS.md.

**2026-12-12**
- add: conflict replay that tells the system's nondeterminism from adapter failure (`heuristics/determinism.py`).
- add: growth diagnosis, depth bounds, breadth reporting.
- change: faster learning with cached adaptive queries, batch cutoffs that respect the budget, and leaner SQLite
  reads.

**2026-12-11**
- add: single project ownership; labels bound to model snapshots; parallel conflict evidence kept; bootstrapping
  demo.
- change: AALpy functionality no longer reimplemented.

**2026-12-09**
- fix: partition, job lifecycle and volatility bugs. Test suite cut from 9 min to 1 min.
- change: leaner tool results.
- add: Obsidian demo.

**2026-12-08**
- add: first version, with MCP tools over AALpy, the web shop demo, adapter versioning, time limits and CI.
