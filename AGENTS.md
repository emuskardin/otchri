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
| Abstraction | `load_adapter` (versioned, validates every input; `same_as` reuses evidence), `set_mapper`, `input_partitioning` (split or merge parameter classes), `probe`, `propose_scenarios` |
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
  - `tests/e2e/test_mcp_workflows.py` chains fixed refinement, verification, and replay workflows through MCP.
  - `tests/e2e/test_seeded_mcp.py` runs seeded tool sequences and uses AALpy to generate small Mealy targets for
    KV and L#. An independent comparison walks reachable pairs of reference and learned states. Pytest case IDs
    include the seeds, and failures include the MCP requests. Both suites use real adapter workers.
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
- bug: the `output_variety` cause guess calls a budget overrun `outputs_too_fine` on a small sample. The test
  `singletons >= max(2, distinct // 5)` fires when 3 of 13 symbols were seen once after 47 queries, although the
  outputs repeat. `test_state_budget` pins `seed=2` around it (`learning/heuristics/refinement.py`).

**2026-12-17**
- fix: a conflict whose replays are cut short says that its cause is not proven, also when the job was stopped or ran
  out of time. A code review of the replay changes below found these four bugs:
  - Bug: when the runs drew different classes and the finished replays already disagreed, the report still gave
    `cause: input` and left those replays out. It shows them now, with `cause: output_or_reset` and no advice to split.
  - Bug: a job stopped or timed out during the replays attached the report from before them, which blamed the classes
    as proven. `determinism.check` now turns the stop into `replays_stopped`, and the job ends with that report.
  - Bug: with no budget for replays, the report no longer said how to split, which needs no query. `next` says both.
  - Bug: a conflicting run made next to other workers could become evidence without a replay, when the other run
    already decided the diagnosis. Such runs are replayed first now. When one is still left out (`not_replayed`), the
    job's parallel runs stay out of the evidence (`learning/heuristics/determinism.py`, `learning/jobs/job.py`).
- change: one set of replays diagnoses every conflict. `parallel.confirm`, which first replayed a parallel run twice to
  look for interference, is gone: when the six replays, made alone, all agree against a run made next to other workers,
  the report is `interference`.
  - A conflict with a parallel run that is not interference costs at least two queries less, and interference up to
    ten more. Two parallel runs that are both wrong are recognised now, and a system that answers at random is no
    longer taken for interference when two replays happen to agree.
  - When the replays cannot finish, the job's parallel runs stay out of the evidence, as before. The report says so in
    `determinism_check` instead of `interference_check`, and a job that was stopped or ran out of time during the
    replays ends with that status instead of `needs_refinement`
    (`learning/heuristics/determinism.py`, `learning/system/parallel.py`, `learning/jobs/job.py`).
- change: the job section of docs/learning-workflow.md has three small diagrams (the loop, answering a word, why a job
  stops) instead of one, and lists the kinds of refinement report.
- fix: a conflict whose runs drew different parameter classes is replayed too, each run six times with its own
  classes. `cause: input` is given only when both runs repeat their outputs; the first run that does not is diagnosed
  as nondeterminism, modelling or not reproduced, with a candidate when it is the system's.
  - Bug: such a conflict was blamed on the classes without a replay, so the system's own nondeterminism was reported
    as a partition to split, without evidence or a candidate, and a restart gave the same report. On a target that
    answers at random, 8 of 17 conflicts were reported this way.
  - An `input` conflict now costs up to 12 live queries. When they cannot finish, the report keeps `input` and says
    nondeterminism is not ruled out.
  - Runs that sent the same inputs are replayed six times too, before five (`REPLAYS`).
  - The query counts in the DocFlow README are from a new run. Its learning counts still dated from before the
    stored traces were compared first (2026-12-16).
  - `probe(kind='params')` says in its note that each combination ran once per context
    (`learning/heuristics/determinism.py`, `learning/jobs/job.py`, `learning/heuristics/refinement.py`).
- change: the tool `input_groups` is named `input_partitioning`, after equivalence partitioning and the partition the
  code already stores. So is the `load_adapter` result field that lists groups added or dropped. Arguments, groups and
  stored projects are unchanged; there is no alias for the old name. Entries below use the old name
  (`server/tools/abstraction.py`, `core/project.py`).

**2026-12-16**
- fix: an exception Python raises on a line of the adapter file, not a `raise` or `assert` the adapter wrote, is
  named "the adapter's own code raised ..." (worker flag `adapter_code`), and `fuzz_values` gives it no candidate.
  - Bug found in the blind DocFlow run (Haiku 9): an adapter that added a revision offset to the last revision
    failed on fuzzed strings (`TypeError: int + str`), and the two errors became candidates the agent dismissed by
    hand (`adapter/worker.py`, `adapter/host.py`, `analysis/replay.py`, `analysis/fuzz.py`).
- fix: the `input_groups` coverage error says which combinations no group has, leaves out an empty "not among
  them" list, and explains that a combination in a list takes the first class of each parameter it leaves out,
  with the object form to use instead.
  - Bug found in the blind DocFlow run (Haiku 9): the message ended "not part of it []", and the agent wrote out
    every class by hand (`core/inputs.py`).
- fix: the `run_word` description gives the concrete spelling `edit(text=short, rev=old)` and says an abstract
  input draws a class at random on each call. An unknown `edit[short]` before a split names the concrete spelling
  with that class.
  - Bug found in the blind DocFlow run (Haiku 9): the spelling appeared only in validation output, and two
    identical calls gave different revisions (`server/tools/evidence.py`, `core/inputs.py`).
- fix: a refused argument names the argument it resembles (`raw` → `raw_limit`), and the `runs` description says
  a run always comes with its raw observations and error message.
  - Bug found in the blind DocFlow run (Haiku 9): `runs(run_id, raw=true)` was refused and the agent fell back on
    `run_word(raw=true)` (`server/app.py`, `server/tools/evidence.py`).
- change: the stored traces are compared with each hypothesis first, before properties and equivalence tests
  (stage `STORED`, replacing `POST_EQUIVALENCE`), so no test is spent on a model the store already contradicts. The
  time-limit report keeps its own stored check, since parallel tests cut off by the limit are stored but never
  compared. DocFlow learning queries fell from 3297 to 3102 over the five levels, with the same states and all six
  bugs (`learning/checks/pipeline.py`, `checks/equivalence.py`, `jobs/job.py`).
- fix: random-W gives the same tests to the same hypothesis whatever path learning took. It reaches each state by
  its shortest access word, computes the characterization set with the states in that order, and seeds each walk
  by access word and walk number. Before, the learner's access words and state order decided the tests, so after
  the stage change a repeated job ran 41 live queries instead of reusing the store; it now runs 1
  (`learning/system/oracles.py`).
- add: `start_learning` returns `stored_conflicts` (count and `next`) when the stored traces already conflict under
  the current mapper and groups; the job still starts and stops at preflight. The view the job checks is read once,
  at start (`server/tools/learning.py`, `jobs/registry.py`, `jobs/job.py`).
- change: the fixed thresholds of a job are parameters with defaults, saved in the job's params:
  `checks.counter_rounds` (3), `checks.counter_queries` (300, before 150 in a job and 300 in `diagnose_growth`; now
  one default, `growth.DEFAULT_MAX_QUERIES`), `checks.terminal_audit_every` (20), `limits.likely_final_factor` (2)
  and `limits.likely_final_min_tests` (20) (`checks/hypothesis.py`, `system/sul.py`, `jobs/progress.py`).
- add: docs/learning-workflow.md covers batches, `stop_job`, the project budget, `input_groups(merge=...)` and
  dismissing a candidate.
- change: every counterexample is sent again with other parameter classes in one place, the pipeline's
  `recheck` hook (`ProjectSUL.recheck`), before the learner sees it.
  - Before, `check_batch` (live and cached tests) and `StoredTraces` each did it, and property counterexamples
    skipped it.
  - A cached answer whose word has a step the bounds block is rechecked now, matching the stored run on the steps
    sent. The replay runs past a terminal output.
  - Stored-trace checks no longer query, as their stage says
    (`learning/checks/pipeline.py`, `checks/equivalence.py`, `system/sul.py`).
- change: worker isolation hands each run made one at a time to `ProjectSUL.admit`, so the run goes through the
  on-run checks as it is made. The job no longer rebuilds the view and runs preflight a second time after the
  isolation probes.
  - A conflict with stored evidence now stops the job before the concurrent rounds, and no longer claims the
    conflict was already in the stored traces (`before_first_query`).
  - `seeded_traces` counts only the traces stored before the job (`system/parallel.py`, `jobs/job.py`).
- change: the time-limit report compares the latest hypothesis with the stored traces through the pipeline's
  STORED stage (`CheckPipeline.stored_cex`), instead of calling `ProjectSUL.refute` itself and switching
  the job to a `stored_traces` phase while it builds the report (`jobs/progress.py`).
- add: fixed MCP workflow tests and seeded tool sequences for KV and L#. Generated Mealy targets exercise both
  learners and are checked against their reference tables independently of Otchri's model analysis
  (`tests/e2e/test_mcp_workflows.py`, `tests/e2e/test_seeded_mcp.py`).
- fix: bare `@action` registers a method with its name and docstring, just like `@action()`. The blind DocFlow
  Luna run loaded an adapter that silently omitted two bare-decorated methods (`adapter/__init__.py`).
- fix: `input_groups` advertises an object keyed by group name and explains malformed group values. Two calls in
  the blind DocFlow Sol run returned generic errors. An MCP regression also passes a probe's grouping straight
  to the split tool (`server/tools/abstraction.py`, `core/inputs.py`).
- fix: the MCP progress regression accepts the singular live-query count. The first update could show one query,
  which made the test fail depending on when the update arrived (`tests/learning/heuristics/test_refinement.py`).
- fix: `check_model(kind='equivalent')` saves comparison candidates only when the bounds permit the same witness
  steps on both versions, including the differing input. Replay and finding recording reject older candidates
  whose projected runs cannot demonstrate a difference (`analysis/replay.py`, `core/candidates.py`).
- fix: `start_learning(verify=...)` keeps the source model's bounds and rejects changes that could refute the
  model with synthetic outputs (`learning/jobs/registry.py`).
- fix: a class replay that exhausts the project budget preserves the known counterexample for learning and
  verification (`learning/system/sul.py`).
- fix: reloading a known adapter with no per-version partition restores its legacy groups after switching
  adapters (`core/project.py`).
- fix: `fuzz_values` dispatches and compares only steps permitted by the learned bounds.
  `bounded_tests_skipped` counts capped fuzz inputs (`analysis/fuzz.py`).
- fix: `fuzz_values` keeps mapper errors and raw run IDs in the report. Candidate creation skips those errors
  and preserves the report when mapping an adapter failure's observed prefix fails (`analysis/replay.py`).
- fix: a refused `load_adapter(same_as=...)` says in `same_as.next` that the adapter is loaded and current, without
  the earlier traces. The reason for new parameters no longer ends "Load it without same_as and learn again"
  (`core/project.py`).
  - Bug found in the blind DocFlow runs (Haiku 8, Sonnet 1): both agents could not tell whether it had loaded.
- fix: each adapter version keeps its own input groups (meta `partition:<adapter_id>`). Loading one again restores
  them; a version loaded for the first time starts from the groups of `same_as`, or of the adapter it replaces,
  fitted to its classes. Projects from before keep their one set (`partition`) as the fallback. `InputAbstraction`
  ignores groups of actions the adapter does not have, so they are not listed in `coarse_again`.
  - Bug found in the blind DocFlow run (Haiku 8): loading an earlier adapter again restored only some of its groups
    (`edit_carol` lost), so `fuzz_values`, `probe` and verify refused until the agent split again by hand.
- fix: `fuzz_values` plans the parameters in turns by name, tries each mutation of a parameter once before it
  repeats on another input (entities' inputs share parameter names) or class, and sends every value once, each from
  the next state, before it sends any from a second state. `values_not_sent` counts the values no state has
  received yet, and `next` says to continue while it is not zero (`analysis/fuzz.py`).
  - Bug found in the blind DocFlow run (Sonnet 1): tests went by input, then parameter by name, then mutation. With
    the default `max_runs` (100), one call ran 25 tests, all mutations of the first parameter (`rev`) plus
    `text~empty`, and never reached `text~newline`, the test that shows B6.
  - Replayed on that run's store, the same call reaches `text~newline` at test 13, but sends it from s2, whose
    episode never publishes; it shows B6 from 4 of the 11 states (s3, s5, s6, s8), reached on later pages.
- fix: `record_finding(id=..., candidate_id=...)` without `kind` on a retracted entry brings it back as a finding.
  Since an omitted `kind` keeps the entry's kind, the entry stayed retracted and the reproduced candidate was
  dismissed with it (`core/project.py`).
- fix: an `output_variety` stop whose outputs repeat (few seen once) gives `cause: output_budget`. Its `next` says
  to read the symbols with `observations(top=None)`, to map a count in a symbol to classes, or to raise
  `max_outputs` for a fixed set. `outputs_too_fine` (and `probe(kind='volatility')`) is kept for outputs mostly
  seen once.
  - The `start_learning` description states both defaults (`max_states` 200, `max_outputs` 40, now
    `DEFAULT_MAX_OUTPUTS` in `learning/jobs/job.py`).
  - Each example compares the two symbols of an input whose raw observations differ least, not the first two.
  - DocFlow's revisions level stops with `output_budget` now; its driver and README follow.
  - Bug found in the blind raft run: every `output_variety` stop said `outputs_too_fine` and pointed to
    volatility, also with stable outputs just over the default budget (41 of 40, 4 seen once).
- fix: `check_model` names each model whose job did not finish its checks (running, `time_limit`, stopped,
  `needs_refinement`) in `provisional`, with `status` and `likely_final`; its candidates may not reproduce.
  - `fuzz_values` gives the same mark (`JobProgress.provisional`) in place of its own warning, which also warned
    on verified jobs.
  - Bug found in the blind raft run: models cut short by the time limit were compared without a warning; the two
    bugs an earlier raft run found lay in parts of those models that were never learned.
- fix: refinement reports (`conflict`, `output_variety`, `state_budget`) show in `raw_diff` only the raw fields
  whose value alone changes the mapper's symbol (`symbol_diff`); `changes_mapper_ignores` counts the rest. When no
  single field decides, or the mapper fails on a changed observation, every change is shown as before.
  - Each field is tried in both observations, so a field the mapper reads only in one of them (another field
    selects it) is shown, not counted as ignored; deciding changes are cut at the report's limit too.
  - Bug found in the blind raft run: the variety report printed up to 20 changes for each of 3 examples, mostly
    fields the mapper ignores (238 lines). The raft report is now 67 lines.
- fix: `check_model(kind='equivalent')` lists one context per pair of states where the models first answer
  differently. Each context has the shortest word, both state IDs and every differing input with both outputs
  (`differ`, each a candidate).
  - `limit` counts contexts; `contexts_total` and `differences_total` count them all.
  - `known` takes words ending in an explained difference, and the search compares what lies behind it.
  - `difference_kinds`, `differences` and `also` are gone.
  - Why: grouping by output text merged different causes and split one cause; stopping at the first difference
    hid whole regions. The blind transactions run missed DuckDB's cursor bug this way.
- add: counterexamples are replayed with other parameter classes (`sul._replay_other_classes`), so mixed groups are
  split on evidence.
- change: `check_model(kind='equivalent')` gives `contexts` and `also` per group (replaced the same day by contexts per pair of states).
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
