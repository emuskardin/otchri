# AGENTS.md

Otchri is an MCP server for active automata learning of black-box systems (web APIs, protocols, CLIs) with AALpy.
The agent writes the abstraction: an input mapper for inputs and an output mapper for outputs. Otchri learns a Mealy machine (KV
or L#), shows with concrete queries where the abstraction breaks, checks the model for bugs, and confirms each on the
system. This file covers how Otchri is built, the rules for changing it, and the open bugs. Every change is in
[CHANGELOG.md](CHANGELOG.md).

## Before any change

1. **Before fixing a bug, read [docs/learning-workflow.md](docs/learning-workflow.md).** Find the stage the bug is in:
   setup, abstraction check, worker isolation, membership, on query, hypothesis and growth, equivalence, stored traces,
   scenarios, properties, conflict diagnosis, or finding, confirming and judging suspected bugs. Check the fix against
   what the document says. If the fix changes the workflow (a stage, its order, a status, a counter, what counts as
   evidence), update the document in the same change. If the document was wrong, correct it.
2. Keep the text agents read in step with the code:
   - `otchri/server/playbook.md`, `input_mapper.md` and `output_mapper.md`, which the `guide` tool serves;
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
- **AALpy:** does the learning and the testing of hypotheses; do not reimplement any of it. What is missing there is
  added to AALpy, not here. Its cache stays on (`cache_and_non_det_check=True`). `RecordingSUL` gives it `pre`, `step`
  and `post`, and answers what the stored traces know.
- **Checks:** during learning Otchri only stops an experiment (a conflict, a limit, unbounded growth). Whether the model
  is right is checked on the model AALpy returns: stored traces, scenarios, properties. A wrong word goes back to AALpy.
- **Equivalence:** AALpy's random-W, agent-proposed scenarios, or both. No mutation-based test selection.
- **Otchri is the core:**
  - What it owns: the learning loop, the trace store, abstraction refinement, model analysis and confirming what it
    finds.
  - What belongs in the agent's input mapper: anything that depends on a kind of target, such as Docker or VM reset,
    protocol framing, timeouts or sandboxes. Otchri at most makes that code easier to write and check.
  - No target-specific text or examples in core code or guidance.
- **Finite state:** the abstraction must be finite-state (regular), so counters, nesting and growing data are
  bounded or abstracted away. Say so wherever the agent learns to abstract.
- **Time:** the input mapper abstracts it away (fixed waits, virtual time). No wait inputs, no timers, no timed models.
- **Constants:**
  - Each abstract input sends the same concrete constant every time.
  - Several entities of one kind each get their own constants and inputs (`login_client_1`, `login_client_2`).
  - Fresh values come only from parameter-class callables.
- **Scope of an experiment:** one feature at a time, about 4–8 inputs. Experiments are independent, each from reset.
- **Growth:** judged by pump chains that grow every learning round (counting), never by the change in state count
  between hypotheses.
- **Nondeterminism:** when the same concrete inputs give different outputs, treat it first as a suspected bug
  (the system's own behaviour), not only as an output mapper problem.
- **After learning, bugs go before speed:** the models are there to find bugs.
  - A suspected bug is something the system did, never only what a model predicts.
  - A check is complete on the model: it finds every place (a state and an input), sends each with its own word, and
    counts what it does not list. No sampling, no one example for several places, no cap that is not counted.
  - One exception, decided on 2026-12-24: of the differences that come after an earlier one, `compare_models` lists
    only those with an answer (one implementation, in one state, to one input) that no listed place shows. It counts the
    others in `only_repeat_answers`. First differences are all listed.
  - One place is one suspected bug. Grouping is for reading, and a judgment holds only for the IDs it names. Similar
    earlier ones are shown as a hint.
  - The specification decides, not a majority of implementations. The agent judges; Otchri never does.
- **Fuzzing (`fuzz_values`):**
  - Optional, and only after learning.
  - Fuzz queries are never learning evidence.
  - One mutated value is used for the whole episode, access word included.
- **Demos:** the agent writes and refines the input mapper and output mapper through the tools. Hand-written ones are only test
  fixtures (DocFlow) or scripted demos.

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
  - No conflict, probe, split and second experiment, and none of the up to 12 replays of such a conflict.
  - It fits the rule that each abstract input sends the same constant every time.
- **For not split:**
  - Fewer inputs. Two parameters with four classes each make 16 inputs when fully split; an experiment should have 4–8.
  - Fewer queries when many classes behave alike: with 16 equivalent texts and `empty`, 227 against 312. With only
    `short`, `long` and `empty` the two cost the same (374 and 371).
- **No longer an argument:** nondeterminism blamed on the classes. Both queries of a conflict are replayed first.
- **Leaning:** fully split when an action has few class combinations, not split when it has many.
- **Before deciding:** measure an action with two or three parameters, and find out why 4 of 20 fully split runs with 30
  walks per state ended with 7 states instead of 9 (they still found B1 to B3).

Measured on DocFlow on 2026-12-17 with a script outside the repository, before conflicts between classes were replayed;
the "not split" counts now rise by up to 12 queries per such conflict.

### Should `start_learning(verify=...)` be replaced by learning again?

A verify experiment loads a finished model and tests it. A new learning experiment with a larger test budget does nearly
the same, since stored queries answer most of its membership queries.

Example: `start_learning(verify=experiment_id, oracle={walks_per_state: 100})` against
`start_learning(alphabet=[...], oracle={walks_per_state: 100})`.

- **For replacing:** one experiment mode, and no `verified` or `refuted` status. A counterexample continues learning
  instead of ending the experiment.
- **For keeping:** `refuted` says plainly that the model analysed before was wrong. The agent does not repeat the
  alphabet, bounds and properties.
- **Measured 2026-12-17:** on DocFlow's middle and fine levels, 12 pairs with KV and L#, learning again gave the same
  number of states for about 3–7% more queries.
- **Before deciding:** measure a larger model, and a target with several workers.

### Should `checks.bounds` be dropped in favour of bounds in the input mapper?

Example: at most two uploads, as `checks={bounds: [{up: ["upload"], max: 2}]}`, or as an input mapper that counts uploads on
itself and returns "not taken" past two, with `reusable_prefix`.

- **For dropping:** a blocked input gets an output without a query, which needs a special case in at least 14 modules,
  and the guidance explains two ways to do one thing. None of 35 recorded experiments used it (transactions,
  bootstrapping, DocFlow).
- **For keeping:** a bound can change without a new input mapper version, and stored queries stay usable.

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
  - Use temporary projects and real input mapper worker processes; no network beyond loopback.

## Architecture

| layer | what it does |
|---|---|
| `otchri/input_mapper` | The input mapper contract; one worker process per input mapper, and a host that talks to it with timeouts |
| `otchri/core` | Project, trace store, input abstraction, depth bounds, observation tree, suspected bugs |
| `otchri/analysis` | Questions on learned models: differences, properties, structure, fuzzing; confirming what they find |
| `otchri/learning` | Experiments, the system under learning, the check pipeline, growth, refinement |
| `otchri/server` | The MCP server: tools, the playbook and the contracts |

Each layer imports only from the layers above it.

| module | role |
|---|---|
| `input_mapper/__init__.py` | The input mapper contract the agent implements: `setup`, `reset`, `teardown`, `@action` inputs with parameter classes, `reusable_prefix` |
| `input_mapper/worker.py`, `host.py` | The worker process hosting one input mapper; the server side that starts it, talks to it and kills it when it hangs |
| `core/project/` | One target. `project` (`Project`, what the other layers use), `current` (the versions in use), `target` (the directory lock, and who may use the target), `budget`, `hosts` (the input mapper and output mapper workers), `query` (one query, always recorded), `view` (traces as an observation tree), `evidence` (which traces count, and their output symbols), `input_groups`, `same_as` (whether a new input mapper version answers like an earlier one, and may reuse its traces), `scenarios` |
| `core/store.py` | SQLite store: input mappers, output mappers, queries, steps, inherited queries, and the event log that sessions are restored from |
| `core/inputs.py` | Abstract inputs `action[group]` and the concrete parameter classes they stand for; `unknown_inputs` messages |
| `core/bounds.py` | Depth bounds: inputs not taken past a depth, shared by analysis and learning |
| `core/obstree.py` | Abstract observation tree per output mapper version, with conflicts |
| `core/suspected_bugs.py` | The one list of suspected bugs: one per behaviour (word, outputs, input mapper version, output mapper, groups), its category and reason |
| `core/fields.py` | Leaves optional fields out of a record instead of writing null |
| `core/earlier_findings.py` | Reads the two lists of projects from before 0.2.0 once |
| `learning/experiments/` | `registry` (start and restore experiments), `experiment` (one KV or L# run), `record` (its events, models and costs, saved and restored), `progress` (status and notes), `workers` (start the workers, use them only when independent), `stop_reports` (why it ended early), `batch` (one feature on several input mappers, or several models verified) |
| `learning/system/` | `sul` (AALpy's `SUL` on the project: queries answered from the tree or by live queries; counterexamples replayed with other classes), `oracles` (AALpy's oracles, configured for an experiment), `parallel` (AALpy's check that the workers are independent) |
| `learning/checks/` | `pipeline` (which check runs when), `evidence` (abstraction check, on query), `hypothesis` (state budget, pump chains), `final_model` (stored traces, properties), `verdicts` (final status) |
| `learning/growth/` | Is the model counting: `growth` (pump chains in a hypothesis), `counter_check` (confirm on the system that one counts), `counting_fields` (which raw fields count), `word_runner` (words from stored traces or the system) |
| `learning/refinement/` | The evidence the agent sees when the abstraction breaks: `reports` (conflict, terminal violation, growth, too many outputs), `determinism` (replay a conflict), `deciding_class` (which class of a long conflict matters), `raw_diff` (which raw differences the output mapper sees), `probes` (the tool `probe`) |
| `analysis/model.py` | Model snapshots, predictions, paths, renderings, differences between models and between states |
| `analysis/properties.py` | Safety properties (`never`, `requires`, `absent_after`) checked on the model times a monitor, with a vacuity check |
| `analysis/structure.py` | `suspicious` (errors that change the state) and `same_state` (do two histories meet) |
| `analysis/fuzzing/` | Value fuzzing from every learned state: `fuzz` (one call of `fuzz_values`), `plan` (lists the tests), `run` (sends them), `report` (groups and saves what they show) |
| `analysis/comparison.py` | Every difference between any number of models, first ones before those that follow a difference, and which of the later ones show a new answer |
| `analysis/checks.py` | Runs a check of `check_model`, and says which queries show each place it finds |
| `analysis/confirming/` | From a place in a model to a suspected bug: `predictor` (turns a word into the query that shows whether a model is right about it), `confirm` (sends the words that the checks found, saves those the system answers as predicted, and pages them), `sending` (sends the queries of a suspected bug, also a saved one again), `observed` (saves what queries showed already: property violations while learning, nondeterminism, fuzz results) |
| `server/app.py`, `context.py` | The server (it refuses unknown arguments), shared tool context, call logging, ownership of the target |

**A project directory:**
- `otchri.sqlite`: the traces and the event log;
- `input_mappers/` and `output_mappers/`: versioned sources, named by content hash;
- `logs/`;
- `.otchri.lock`: one server per project.

Experiments of earlier sessions are restored from the event log.

**How an experiment runs** (the full flow is in [docs/learning-workflow.md](docs/learning-workflow.md)):
1. The abstraction check: do the stored traces fit the input mapper, output mapper and input groups? With several workers, also
   whether they are independent.
2. AALpy (`run_KV` or `run_Lsharp`) learns a model and tests each hypothesis with its random-W oracle. In its
   `on_hypothesis` callback, Otchri checks each hypothesis against the state budget and for growing pump chains.
3. A conflict, a counter or a terminal violation ends the experiment with a refinement report.
4. Otchri compares the model AALpy returns with the stored traces, the scenarios and the configured properties. If it
   gets a word wrong, AALpy learns again and tests that word first.

**What a suspected bug goes through:**
1. `check_model` or `compare_models` finds every place in the models and sends its word. If the system answers as
   predicted, it is saved; otherwise the model is wrong. Property violations while learning, nondeterminism and fuzz
   results come from queries and are saved directly.
2. `judge_suspected_bug` gives it a category and a reason: bug, underspecification, intended, abstraction_error or
   unclear. The bugs of a project are those with category `bug`.
3. `query_sul(suspected_bug=...)` sends it again, for example after a fix.

## Tools

| group | tools |
|---|---|
| Guide | `guide` (`workflow`, `input_mapper`, `output_mapper`); prompt `otchri_learn` |
| Abstraction | `set_input_mapper` (versioned, validates every input; `same_as` reuses evidence), `set_output_mapper`, `input_partitioning` (split or merge parameter classes), `probe`, `propose_scenarios` |
| Evidence and project | `query_sul` (also sends a suspected bug again), `queries`, `observations`, `set_budget`, `judge_suspected_bug`, `project_summary` |
| Learning | `start_learning` (KV or L#, one input mapper or a batch over `input_mappers`, verify mode for one model or several), `experiment_status`, `stop_experiment`, `diagnose_growth` |
| Models | `get_hypothesis`, `query_model` (predict, path, distinguish), `check_model` (never, requires, absent_after, suspicious, same_state), `compare_models`, `fuzz_values` |

These query the system: `query_sul`, `probe`, `set_input_mapper`, learning experiments, live `diagnose_growth`,
`check_model`, `compare_models` and `fuzz_values`. The others answer without it.

## Testing and evaluation

- **Commands:** `uv run pytest -q` and `uv run ruff check .`. Locally: `.venv/bin/python -m pytest -q -p no:cacheprovider`.
- **Layout:** `tests/` mirrors the packages.
  - `tests/server` covers the MCP surface through the in-process client.
  - `tests/e2e/test_levels.py` runs DocFlow end to end.
  - `tests/e2e/test_mcp_workflows.py` chains fixed refinement, verification and judging workflows through MCP.
  - `tests/e2e/test_seeded_mcp.py` runs seeded tool sequences and uses AALpy to generate small Mealy targets for
    KV and L#. An independent comparison walks reachable pairs of reference and learned states. Pytest case IDs
    include the seeds, and failures include the MCP requests. Both suites use real input mapper workers.
- **Random tests** (`tests/e2e`): every answer has a known right value, since the target is a Mealy machine that AALpy
  generated (`tests/random_target.py`). They go through MCP and real workers, spread over all cores.

  | test | what one case does | default | `--exhaustive` |
  |---|---|---|---|
  | `test_random_models.py` | learns a machine after a random history; compares the model, the queries, and that every violation of a property and every difference from a second machine, equal or not, is found and confirmed, or counted when it only repeats answers | 50 seeds | 2,000 |
  | `test_random_sessions.py` | 40 random calls, faults and restarts; checks after each one what Otchri promises | 50 seeds | 2,000 |
  | `test_forced_failures.py` | breaks the input mapper, output mapper or budget inside one call: an error must have changed nothing, any other reply must name the failure, and the call must work afterwards | 3 steps per call | every step |

  - The seeds are always the same. `--seed N` runs one alone.
  - Forced failures at every step take much longer than the default; run them when you change what a tool does after
    a failure.
  - A failed session is shortened to the calls it needs. Turn these into a small regression test next to the fix.
  - A new tool, argument or state goes into them in the same change: `OPERATIONS` and an `after_<tool>` rule in
    `test_random_sessions.py`, `CHANGES` in `tests/live_session.py`, and `CALLS` in `test_forced_failures.py` when the
    call takes several steps. What they do not draw, they do not test.
  - Not covered: calls while an experiment runs, bounds, and time limits.
- **DocFlow** (`tests/fixtures/docflow`): one system at five abstraction levels with six planted bugs, scripted and
  deterministic, about 25 s. Run it with `PYTHONPATH=tests .venv/bin/python -m fixtures.docflow.run --project DIR`.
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
  - `demo/ftp`, `demo/ssh` (untracked)

  Bugs found in targets go in [FINDINGS.md](FINDINGS.md).
- **What a demo folder holds:** `task.md`, a README with the results, `learned_models/` with `.dot` files only, the
  input mapper and output mapper, and small scripts of our own. Not recorded runs, builds, downloaded packages or issue drafts.
- **A demo studies behaviour only.** The target is an unmodified release, used through its public interface. Never copy,
  quote, patch or rebuild its code, and do not explain a finding by its source.

## Open bugs

Bugs and friction not fixed yet. When one is fixed, move it to [CHANGELOG.md](CHANGELOG.md).

- bug: the `output_variety` cause guess calls a budget overrun `outputs_too_fine` on a small sample. The test
  `singletons >= max(2, distinct // 5)` fires when 3 of 13 symbols were seen once after 47 queries, although the
  outputs repeat. `test_state_budget` pins `seed=2` around it (`learning/refinement/reports.py`).
- bug: `demo/replay.py` shows property checks only from recordings that used the tool `check_property`. It draws nothing
  for `check_model`, `compare_models` or `judge_suspected_bug`, so a new recording has no bugs in its video.
- friction from the blind DocFlow run of 2026-12-17 (Sonnet 2, commit `075a595`, all six bugs found in 80 calls, 4 minutes
  and 6 experiments). Most costly first:
  - The input mapper guide does not say to send a class value as it is; only step 7 of the workflow does, under fuzzing. An
    input mapper that looked values up by label passed learning, then failed 13 of 27 fuzz tests with a `KeyError`, and was
    rewritten and learned again.
  - `fuzz_values` cannot leave out a parameter. `rev` had the classes `none`, `current` and `old`, which are names for
    the input mapper and not values the system receives: 24 of the 37 groups in one result (48,000 characters) were about
    them. The group that shows B6 was in there too.
  - `query_sul` sends no value outside the declared classes, and the error does not name the way that does:
    `fuzz_values(values=..., mutations=[])`. The agent tried five times.
  - `probe(kind='params')` with two prefixes, two suffixes and nine combinations returned 11,500 characters, which the
    agent did not read.
