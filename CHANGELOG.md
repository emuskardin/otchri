# Changelog

Newest first. One entry per bug found, fix, or feature added, changed or removed: what and why, and the affected tool
or module. Bugs that are still open are in [AGENTS.md](AGENTS.md#open-bugs).

## 2026-12-30

- change: use input mapper and output mapper throughout Otchri. The MCP tool is now `set_input_mapper`, the guide
  topics are `input_mapper` and `output_mapper`, and tool arguments and results use names such as
  `input_mappers`, `input_mapper_id` and `output_mapper_id`. New Python sources subclass
  `otchri.input_mapper.InputMapper`. Existing projects keep their version IDs and can still load their saved sources.
- fix: `test_tools_end_to_end` looked for `Input mapper` in the `input_mapper` guide topic, which never has it. The
  rename had turned its check for the class name `Adapter` into prose; it checks for `InputMapper` again
  (`tests/server/test_tools.py`).

## 2026-12-27

- add: `demo/conda`, input and output mappers for conda 25.5.1 and 26.11.1 with a report: pins, update flags, environment
  files, revisions and channel priority, all against local channels, with the learned models.

## 2026-12-24

- add: `demo/uv`, input and output mappers for uv 0.11.2 and 0.14.0 with a report: project commands and their flags, extras
  and groups, conflicting packages, workspaces and path dependencies, all offline, with the learned models. Findings
  are in `FINDINGS.md`.
- change: `start_learning(verify=...)` loads the adapter version the model was learned with, from its saved source. It was
  refused while another version was loaded: in the transactions demo, 15 of 15 calls. That version stays current. If the
  verification cannot start, the adapter from before is current again, also when its target is down. `adapter_loaded` in
  the result says which version is loaded now, when it is another one than before (`learning/experiments/registry.py`).
- add: `start_learning(verify=[...])` verifies several models in one batch, those of one adapter version together. A
  refuted model does not stop the others. When one of them cannot be verified, for example because `oracle.kind` needs
  scenarios and none fits its inputs, nothing starts (`learning/experiments/batch.py`).
- change: `compare_models` lists a difference that comes after an earlier one only when it shows an answer (one
  implementation, in one state, to one input) that no listed place shows, and counts the others in
  `only_repeat_answers`. In the transactions demo, five comparisons of four targets had 5,994 places to judge, 5,432 of
  them after an earlier difference; now 1,072 are listed, with all 562 first differences (`analysis/comparison.py`).
- fix: `next_tools` of a refuted model said to learn again without saying to load the adapter version of that model when
  another one is current.
- fix: the call that an error or hint gives to load an adapter version again loaded another version when the file had
  been edited since. It now names the copy of that version in the project (`core/project/project.py`).
- add: `deciding_class` in the report of a conflict between parameter classes. The two queries of a long conflict can
  differ in the classes of many steps, and an agent split inputs by guess. Once both queries repeat their outputs, a few
  more queries find one step whose class alone changes the outputs, and `next` says to split that input and how to probe
  it (`learning/refinement/deciding_class.py`).
- fix: a concrete input whose value contains a line break was refused as an unknown input. The error now says that the
  parameter has no such class (`core/inputs.py`).
- add: Otchri 0.2.0 learned with Otchri (`demo/bootstrapping`): the adapter, mapper, random walks and a reproduction of
  each of eight findings, fixed below. The demo's findings and models are in one folder per version, `v0.0.1` and
  `v0.2.0`.
- fix: `probe(kind='params')` took the error of a failed query for behaviour. With the target down, all classes "behaved
  identically" and were proposed as one group; one dropped connection proposed a split. It names those inputs in
  `not_compared` and suggests no groups (`learning/refinement/probes.py`).
- fix: `probe` answered with the error alone when the budget ended or the mapper failed partway. It returns the answers it
  got.
- fix: `query_sul(suspected_bug=...)` counted a query that failed before it could show anything, for example with the
  target down, as one where the system did not do it. `matches` is null and nothing is counted
  (`analysis/confirming/sending.py`).
- fix: `compare_models` saved suspected bugs for models of two adapters that differ only in the names their mappers use.
  When the raw observations are the same, the place is `not_confirmed`. `different_mappers` names the mappers.
- fix: after a server restart `experiment_status` had no `merge_candidates`, and no `fuzz_values` in `next_tools`.
- fix: `start_learning(verify=...)` went back to the default `max_outputs` and `max_states`. A model learned with a higher
  limit ended `needs_refinement` before the first query. It uses the limits of the model's experiment.
- fix: `check_model` said "The system does this" for a suspected bug that the system did not do when it was last sent.
  `not_seen_last_time` names those, and `holds` is null when nothing else breaks the property.
- add: `stored_evidence_only` in `experiment_status` for a finished experiment that stored traces answered completely. Its
  model and violations can be older than a change of the target.
- change: a demo folder holds its task, results, learned models as `.dot`, adapter and mapper, and small scripts. The
  text models, reference models identical to a learned one, issue drafts and one-off scripts are removed.
  `demo/export_models.py` writes `.dot` only. The demos study behaviour from the outside: explanations taken from a
  target's source are removed, and the tasks no longer let an agent read it. `demo/ftp` has the bugs of both FTP
  experiments, and the files of the second.
- change: `demo/transactions` was run again with Otchri 0.2.0: the same models and findings, no new bug.
- remove: `demo/docflow_rq`, the comparison of an agent with and without Otchri on DocFlow.
- remove: `demo/drive.py`, whose call files are gone, `demo/bootstrapping/record.sh` and the superseded `shop.dot`.
- change: the demo READMEs are shorter and name the licence of each target. Explanations that did not come from observed
  behaviour are removed.
- change: the check of the stored traces before learning is named the abstraction check, not preflight. It says what is
  checked: whether the stored traces fit the adapter, mapper and input groups. `experiment_status` shows it as the phase
  `abstraction_check`, also for stored experiments with the old name.
- change: code that was hard to read is split into smaller functions and modules. Queries, stored projects and tool
  results are the same, except that a counter check no longer sends the second word of a pair after the first one
  failed. New modules: `analysis/checks.py`, `core/fields.py`.
- change: large modules are split, and modules that belong together are packages. Behaviour, tools and stored projects
  are the same.
  - `core/project.py` is `core/project/`, with one module each for the target lock, budget, worker processes, queries,
    views, evidence, input groups, `same_as` and scenarios. `Project` keeps what the other layers call, and reaches
    the rest through its parts: `project.budget.set(...)`, `project.target.claim(...)`, `project.new_query(...)`.
  - `learning/experiments/experiment.py` keeps the learning run. `record.py` has the saved events and their restoring,
    `workers.py` the parallel workers, `stop_reports.py` the reports of an early end.
  - `learning/heuristics/` is `learning/growth/` and `learning/refinement/`; `bounds.py` is in `core/`, since analysis
    uses it too. `analysis/fuzzing/` has value fuzzing, and `analysis/confirming/` what turns a place in a model into
    a suspected bug.
- change: the tests no longer import from `demo/`, which holds results. DocFlow is in `tests/fixtures/docflow/`; run it
  with `PYTHONPATH=tests python -m fixtures.docflow.run --project DIR`, where `--project` is now required. The shop
  tests use their own copy of the web shop, `tests/fixtures/shop/app.py`. The check of `demo/export_models.py` in
  `tests/server/test_tools.py` is removed.
- fix: `tests/e2e/test_forced_failures.py --exhaustive` failed for `verify`. It expected the repeated call to end as
  `verified` also when all its tests were stored already; `not_tested` is right then. Otchri itself was correct.
- change: the overview in docs/learning-workflow.md follows one feature through the three stages, with who does what,
  and a table says where each experiment status leads.

## 2026-12-23

- change: the version is 0.2.0 (`pyproject.toml`, `otchri/__init__.py`, `server.json`), since the two renamed tools
  below break clients of 0.1.0. Not uploaded yet.
- change: the tool `load_adapter` is named `set_input_adapter`, and `set_mapper` is named `set_output_mapper`. The two
  do the same job on the two sides of the abstraction, and the names now say which side. The `Project` methods, error
  messages, `next` hints, guide, tests and demos follow. Arguments, results and stored projects are unchanged; there is
  no alias for the old names. `demo/replay.py` still reads recordings with either name. Entries below use the old names.
- change: a job is named an experiment, a run a query, and a finding candidate a suspected bug. "Job" did not say what
  it covers: one attempt to learn a model with exactly one abstraction, with as many learning rounds as AALpy needs.
  "Run" had several meanings; a word on the system is a query, as in AALpy, and its inputs are steps. "Candidate" did
  not say for what. docs/learning-workflow.md defines the terms at the top.
  - Tools: `job_status` is `experiment_status`, `stop_job` is `stop_experiment`, `run_word` is `query_sul`, and `runs` is
    `queries`. Arguments: `job_id` is `experiment_id`, `job_ids` is `experiment_ids`, `run_id` is
    `query_id`, `run_ids` is `query_ids`, and `max_runs` of `fuzz_values` is `max_queries`. `candidate` of `query_sul`
    is `suspected_bug`.
  - Results use the same names: `system_queries_by_purpose`, `learning_round`, `states_per_learning_round`,
    `checks_per_learning_round`, `suspected_bug`, `suspected_bugs`. New IDs start with `experiment_` and `b`; earlier
    IDs (`job_...`, `c5`) stay valid.
  - Code: `learning/jobs/` is `learning/experiments/`, `LearningJob` is `Experiment`, `Run` is `Query`,
    `core/candidates.py` is `core/suspected_bugs.py`.
  - Stored projects can still be read: tables, columns and saved fields keep their names, and `core/store.py`
    translates them. There is no alias for the old tool names. Entries below use the old names.
- change: the stage after learning is find, confirm, judge. Its goal is to find bugs, so it is complete, and slower.
  - Before, `check_model` and the comparison saved what the model predicts, with one example per property or group. The
    agent had to replay each with `query_sul`, record it with `record_finding`, and keep two lists. Most saved entries
    of the recorded projects were never replayed.
  - Confirm: `check_model` and `compare_models` send each word they find right away, with the adapter version, mapper
    and groups of the model. If the system answers as predicted, it is saved as a suspected bug; `seen` says when it
    does so only sometimes. Otherwise the result is a `model_error`, or `not_confirmed` with the reason
    (`analysis/confirm.py`).
  - Find: every place is found, each with its own word: all violations of a property, also while learning (one before);
    all states in which an input is suspicious; everything that differs after two histories (`same_state`, one example
    before); every difference between any two of the compared models, also behind
    earlier differences (`after_a_difference`); every fuzzed word that deviates, also of groups that `limit` leaves
    out, and with every suffix, where a test used to stop at the first that deviated. `limit` only pages, and
    `to_judge` counts what is left. `query_model(kind='distinguish')` says how many `more` words there are.
  - Judge: the new tool `judge_suspected_bug` replaces `record_finding`. The categories are `bug`,
    `underspecification`, `intended`, `abstraction_error` and `unclear`; `same_as` follows the judgment of another,
    and `query_id` adds a bug found by hand. There is one list. A judgment holds only for the IDs it names;
    `judged_alike` points at similar ones.
  - The new tool `compare_models(experiment_ids=[...])` replaces `check_model(kind='equivalent', other_experiment=...)`
    and takes any number of implementations.
  - Results: `check_model` has `found` with `places` instead of `witness`, `experiment_status` counts the suspected
    bugs per category, and `project_summary(section='suspected_bugs')` takes `category` and `limit` and replaces the
    sections for candidates and findings.
  - Projects of earlier versions: the two lists are read once, when the project is opened, and stay in the store
    (`core/earlier_findings.py`).
  - Measured on DocFlow: B1 to B6 as before, with 47 suspected bugs instead of one per property, in 22 s.
  - `test_random_models.py` compares every place with the generated machines, and `test_comparison.py` with a
    brute-force search.
- fix: only a failed fuzz query kept the input it failed at (`failed_step`). Every failed query keeps it now, so that a
  crash found by hand can be sent again up to the input that crashed (`core/store.py`).
- fix: a judgment that was refused, for example without a reason, had already saved its `query_id` as evidence. Found by
  the random sessions before it was committed; the judgment is now checked first.
- fix: `check_model(kind='suspicious')` could hide a place. An input that changes the state twice in a row gives two
  places with the same two words (`a a b` against `a b`), which were one suspected bug, so judging one counted the
  other as judged without listing it. Each is its own now (`suspicious_step` in `core/suspected_bugs.py`).
- fix: seven bugs of the find, confirm, judge change, found in review before it was committed:
  - `judge_suspected_bug(same_as=...)` accepted a circle of three: b2 the same as b1, b3 the same as b2, then b2 the same
    as b3. Reading the list never ended after that, also after a restart. Only the last one of the chain was checked; now
    every one is (`core/suspected_bugs.py`). The random sessions had the same gap in what they expect.
  - `compare_models` with the experiments in another order, or `same_state` with the histories swapped, saved the same
    behaviour again as a new suspected bug without its category. The order no longer matters (`core/suspected_bugs.py`).
  - `fuzz_values` lost a deviation or an error when the project budget ran out at a later suffix of the same test. It is
    saved now, and `next_start` is that test, so that it runs again with every suffix (`analysis/fuzz.py`).
  - `tests` in a group of `fuzz_values` counted a test once per suffix that showed the effect, so it could be larger than
    the number of tests that ran. A test counts once (`analysis/fuzz.py`).
  - A place that the system showed only sometimes was `not_confirmed`, and not saved, when the budget ran out or the
    adapter failed before the 6 tries were done, also when one of them had matched. One match is enough now
    (`analysis/confirm.py`).
  - The description of `propose_scenarios` still promised walks from the end of each scenario
    (`server/tools/abstraction.py`).
  - The description of `experiment_status` still named `seen_before`, and said that `suspected_bugs` has only those left
    to judge. It counts them per category, with `to_judge` for those without one (`server/tools/learning.py`).
- change: "Before learning" in docs/learning-workflow.md has one path: set the adapter, set the mapper, try words, fix
  what shows, choose the options, start. A table says where each sign shows and what fixes it, and a stopping condition
  says when to start learning. The diagram ends at `start_learning`; the way back from a job is in the overview only.
  The old diagram had a branch for raw observations, which is no choice: learning needs a mapper, and setting the
  adapter already shows the raw outputs.
  - `guide('workflow')` gives the same signs and stopping condition.
  - `tests/server/test_before_learning.py` produces each sign through the tools and checks the reply the table names.
  - Found by running it: a `reset` that leaves state behind can pass `probe(kind='volatility')`, since every repeat
    starts from the same leftover state. The table says to look for a conflict after a run that changed the state.
- change: AALpy learns and tests, and Otchri checks the model it returns. Before, Otchri had its own versions of parts
  that belong to AALpy, and checked every hypothesis inside AALpy's equivalence query.
  - Otchri's random-W, scenario and combined oracles, its batches of parallel tests and its own query loops are gone. A
    job uses AALpy's `RandomWMethodEqOracle`, `ProvidedSequencesOracleWrapper` and the new `ParallelOracleWrapper`
    (`learning/system/oracles.py`). `RecordingSUL` implements `pre`, `step` and `post`, and AALpy's `SUL.query` and
    `SUL.adaptive_query` do the live runs (`learning/system/sul.py`).
  - While AALpy learns, Otchri only stops a job: a conflict, a terminal violation, too many outputs or states, or
    unbounded growth. The stored traces, the scenarios and the properties are checked on the model AALpy returns, in
    that order (`learning/checks/final_model.py`, which replaces `checks/equivalence.py`). A word the model gets wrong
    starts AALpy again, which tests it and the earlier counterexamples first. A property violation is therefore
    reported at the end of learning, and no longer after the first hypothesis that shows it.
  - The isolation check of the workers is AALpy's `ParallelOracleWrapper.verify_parallelization`. It also runs a word on
    one worker while another runs in between. It makes `2 * workers + 2` queries for each of five words, 90 with 8
    workers (39 before). When it fails, all of its runs are discarded, and `independence` has the `error` with the
    word and both outputs instead of `differences`.
  - Measured on six random 20-state machines, 4 ms per step, 30 walks per state. Every finished job had the right
    model, before and after. Where both versions finished, the queries went from 671 to 667 on one worker and from 712
    to 732 on eight, and the time from 25.6 to 29.2 s and from 9.7 to 12.2 s: AALpy's tests are about 10% longer, and
    the isolation check has more queries. A repeated job needs 7 to 15 new queries, against 19 to 52.
  - Requires AALpy 2.1.0 (`pyproject.toml`).
  - `ProjectSUL` is named `RecordingSUL`: it runs words on the system, records every run, and answers from the
    recordings when they hold the word.
- fix: four bugs of this change, found in review before it was committed:
  - With several workers, a conflict was lost when another worker of the same batch failed or reached a limit first.
    When the project budget ran out, the job then took the contradicted parallel runs as evidence without replaying
    them. The conflict now goes first (`learning/system/oracles.py`).
  - When the isolation check ended while one worker ran in the middle of another's word, the interrupted run stayed
    open. It was never recorded, and it counted against the project budget, its time included, until the project was
    closed. It is now recorded with an error (`learning/system/parallel.py`).
  - A scenario that names parameter classes was skipped when its word was a counterexample already, which may have drawn
    other classes. It now always runs (`learning/jobs/job.py`).
  - A scenario that names parameter classes was cut at a terminal output. It is now sent to the end, as before
    (`learning/jobs/job.py`).
- fix: a finite system with a long cycle was reported as an unbounded counter (`unbounded_state`, cause `counter`), which
  stopped the job. The growth check compared each repetition of a segment only with the next one, and those differ in a
  cycle too. It recognised a cycle only when it saw it twice within the repetitions it tried
  (`learning/heuristics/growth.py`).
  - It now also compares the last repetition with every earlier one. If they all differ from the last, they all differ
    from each other: were two the same state, the last would be the same as an earlier one. When the suffixes that tell
    consecutive repetitions apart do not tell two counts apart, it takes suffixes from states of the hypothesis that
    are as many repetitions apart, since an output that alternates hides a count from the first kind.
  - A word the check asks for again costs no query, and `raw_period_refuted` is gone from the diagnosis: raw
    observations no longer decide whether something is a cycle.
  - Measured on 240 random Mealy machines of 10 to 50 states: 45 false alarms before, none now. Of seven kinds of real
    counters, 20 jobs each, six are stopped as often as before. The seventh, a counter whose outputs also alternate, is
    stopped in 17 jobs instead of 20. The other three finish with a finite, so wrong, model: the check did not reach
    the input that counts, and the old one had stopped them for a segment that only alternates.
  - A cycle of more repetitions than the check tries (24 to 40) can still look like a counter.
- remove: `start_learning(oracle={walks_per_scenario})`. Those walks started at the end of each scenario, which AALpy has
  no oracle for. Propose a longer scenario instead.
- fix: a verify job whose isolation check failed, and whose tests were all answered by stored traces, ends
  `not_tested`. The queries of that check would have made it `verified`, although its runs are discarded
  (`learning/jobs/job.py`).
- change: "During a job" in docs/learning-workflow.md says who does what: what AALpy gets from Otchri, the checks before
  it starts, its loop, the checks of the finished model and verification have a part each. The old diagram drew AALpy's
  loop as if Otchri ran it, with several steps in a box. `membership` and the other phases that `job_status` shows are
  explained where they happen.
- fix: `set_output_mapper` and `input_partitioning` say in `next` that a stored trace goes on after a terminal output.
  They did so only for conflicts, although both stop a job before its first query.
- remove: the `calls/` folders of `demo/cat`, `demo/emacs`, `demo/gimp` and `demo/redis`, with the call files, their
  outputs and the predictions written before the Redis runs. The READMEs say how to read them from the git history and
  how to run the demos with your own call file.
- add: four demos from interactive Claude Code sessions with a shell, each with a README, a `task.md`, the adapter and
  mapper, call files with their outputs and the learned models: `demo/cat` (GNU cat 9.4 as a filter, 13 models),
  `demo/emacs` (Emacs 29.4: the `C-x` prefix and incremental search), `demo/gimp` (the selection of one image in GIMP
  2.10.38, against a reference) and `demo/redis` (Redis 7.4.12 transactions in a container that the adapter owns, eight
  alphabets, seven compared with a reference). They are not `record.sh` recordings: the sessions were directed in chat
  and an agent with a shell wrote the adapters. Each `task.md` was written afterwards from the adapter, the mappers and
  the call files; no agent was given it, and it has not been run.
  - One finding across the four, `gimp-selection-sharpen` cutting at 55 instead of 127. It is known upstream and is in
    `FINDINGS.md`.
  - The adapters are the ones the runs used, with long lines rewrapped, `open(...).read()` replaced by
    `Path.read_text()` and `contextlib.suppress`, so that `ruff check .` passes.
- add: `demo/drive.py` runs a JSON file of tool calls against a project in one in-process session. In the arguments,
  `$DEMO` is the demo directory and `$JOB` the last job or batch started, so a call file names its adapter without an
  absolute path, and `_wait` also waits for a batch.
  - Found by running the demos again from `demo/`: the first driver of these runs followed only `job_id`, so a call file
    that starts a batch (`demo/cat/calls/c6.json`) ended its session at once and stopped the jobs.
  - `demo/cat/calls/c6.json` now names its alphabet. The recorded call took it from the adapter's default, which had six
    inputs before `drop_reader` was added; with seven the batch learns larger models.
  - Call files that check, replay or retract name jobs and candidates of the original projects, which are not committed.

## 2026-12-19

- change: the bootstrapping demo describes the runs that found bugs (`demo/bootstrapping`). Its README led with the
  six-input lifecycle of 2026-12-11, which found none, and its task could only reproduce that run.
  - `task.md` asks for the seven features of 2026-12-17 (candidates, evidence, versions, groups, budget, jobs, context),
    with a fixture that can be repaired, the documentation as the specification, and `restart` as an input.
  - Bug: the task told the agent to start with `playbook`, a tool that does not exist; it is `guide`.
  - `FINDINGS.md` adds the second round's four bugs (12 to 15), and the README gives both rounds' models and counts.
- add: a blind comparison of an agent with and without Otchri on DocFlow (`demo/docflow_rq`). DocFlow runs behind HTTP
  on loopback, since its source names the planted bugs; both conditions get the same specification and task. In three
  Sonnet 5.5 runs each, every Otchri run found B1, B2, B4 and B5, and the plain runs one or two planted bugs each; none
  found B3 or B6 (`RESULTS.md`).
  - Bug in the DocFlow target, not planted: `review` accepts any verdict and puts it into `state`. Only the plain runs
    found it, by sending invalid values.

## 2026-12-18

- add: database transactions demo (`demo/dbtx`): PostgreSQL and Valkey, both under permissive licenses, looking for
  lost writes, writes kept after a rollback, disconnect or crash, and privileges that outlive a revoke or rollback.
  `build.sh` fetches and builds the servers without root or containers. The agent's adapters start one server per
  worker and speak the wire protocols with the standard library, with no client library installed. `record.sh` runs
  otchri without network, in a nested user namespace that maps the user back to itself, since PostgreSQL refuses to
  run as root.
- change: the README is ready for the PyPI release 0.1.0 and the MCP registry (`README.md`).
  - It carries the marker `mcp-name: io.github.emuskardin/otchri` in a hidden comment, which the MCP registry looks for
    in the package description on PyPI to confirm ownership.
  - Its images and links are absolute GitHub URLs, since PyPI cannot resolve the relative ones.
  - The quick start and the client configurations run the PyPI package with `uvx otchri`; a checkout is the
    alternative.
  - Bug: the quick start told the agent to start with "the playbook tool", which does not exist; it is `guide`.
- feature: `server.json` describes Otchri for the MCP registry as `io.github.emuskardin/otchri`: the PyPI package run
  with `uvx`, over stdio, with the required `--project` directory. Its two `version` fields follow `pyproject.toml` on
  every release, since the registry accepts each version once.
- release: 0.1.0 is on PyPI as `otchri` and in the MCP registry as `io.github.emuskardin/otchri`, both uploaded by hand.
  The quick start adds the registry entry with one command and asks about the reader's own system instead of the demo's
  `localhost:8080`; other clients and a checkout are folded below it. The README shows badges for the PyPI version, the
  registry version, the wheel, monthly downloads, CI, open issues and pull requests, and the last commit (`README.md`).
  The registry badge reads the version from the registry's `versions/latest` endpoint; the static `MCP server` badge is
  gone.

## 2026-12-17

- change: AALpy comes from its release 2.0.1 on PyPI instead of its master branch, since the release has the fixes Otchri
  needs (`pyproject.toml`, `README.md`). Its code is the same as that of the master build used until now.
- fix: two problems found in a review of `fa5d8fb`, both confirmed by running them.
  - Bug: a question from a project that an older version wrote could become a finding although no run had shown its
    candidate, also when its replay had missed, and another miss then saved it as reproduced. Candidates saved before
    the field `reproduced` existed took it from their status, which is `recorded` for questions too. They take it from
    the event log now, once, when the project is opened (`core/candidates.py`). A question that a replay showed only
    after it was recorded has no such entry and needs one more replay.
  - Tests: `test_random_models.py` accepted some wrong replies: a comparison that left out the differing input or gave
    no witness, and a property witness that does not break the rule. It computes the shared inputs itself, requires a
    shortest witness, and runs the rule on it. Its second machine was always a different one; some cases compare two
    equal ones now, one with an input more.
- fix: four problems found by learning the current Otchri with Otchri again. The first two appear when the target changes
  while its adapter version stays the same, for example when a bug in it is fixed.
  - Bug: `start_learning(verify=...)` could say `verified` for a model that no longer held. Its default seed repeated the
    learning job's tests, which stored traces answered: 4 of 10 changed targets passed, with at most one new test each.
    A verification without a seed now takes one that no job has used (`learning/jobs/registry.py`).
  - Changed: a verification that passes without a live query ends `not_tested` instead of `verified`, and `next_tools`
    says how to test. Its model stays usable (`learning/jobs/job.py`, `progress.py`).
  - Bug: after such a change the reports only said to learn again, but a job sets aside one outdated run at a time: 113
    jobs until a model was finished. The `refuted` hint, `not_reproduced` for a run older than the job,
    `inherited_evidence_mismatch`, and a replay that contradicts a model now say to load the adapter as a new version
    without `same_as`, which takes one job (`TARGET_CHANGED` in `core/project.py`).
  - Bug: a bound on an action that was split since was refused as outside the alphabet, without naming its groups. The
    message names them and the alphabet, as for `alphabet` (`learning/heuristics/bounds.py`, `core/inputs.py`).
  - Bug: the model of a job that the end of its server interrupted could not be labelled. Only a running job refuses
    labels now (`learning/jobs/job.py`).
- feature: random end-to-end tests against Mealy machines that AALpy generates, with `--exhaustive` and `--seed N`
  (`tests/e2e/test_random_models.py`, `test_random_sessions.py`, `test_forced_failures.py`). The suite had 92% coverage
  and missed the bugs of the next entry, because it did not combine calls or fail inside them. On the commit before
  those fixes, 400 random sessions meet all eight that a session can reach.
  - Bug: `set_mapper` and `input_partitioning` answered with an error when the mapper timed out on a stored
    observation, although the mapper, split or merge was in effect. The result has the timeout in `error` or `view`
    now, as for a mapper that raises (`core/project.py`).
  - Bug: when the target failed at a reset during `fuzz_values`, a candidate without inputs was kept. It could not be
    replayed, and recording it crashed the tool with an `IndexError`. No candidate is made now (`analysis/replay.py`).
  - The `check_model` description says which pattern wins when a step matches two: `requires` over `reset`, and
    `release` over `trigger`. The behaviour is unchanged.
- fix: bugs found by learning Otchri with Otchri (`demo/bootstrapping`): one adapter each for candidates and their
  findings, the evidence behind a finding, versions and groups, the budget, running jobs, and a saved model whose
  mapper, groups or adapter change. All but the time limit were replayed on a live server. Details and models:
  [demo/bootstrapping/v0.0.1/FINDINGS.md](demo/bootstrapping/v0.0.1/FINDINGS.md).
  - Bug: an unreproduced candidate became a `finding` when it was recorded as a question first, also after a replay
    that failed. `reproduced` is now a field of the candidate, next to its status, and a finding needs it
    (`core/candidates.py`, `core/project.py`).
  - Bug: dismissing a candidate that was recorded twice retracted only the last finding, and retracting a finding by
    `id` left its candidate `recorded as f1`. An entry now lists its `candidates` (this replaces `candidate` in the
    result of `record_finding`), and their status follows it (`Candidates.follow_entries`).
  - Bug: a dismissed candidate was refused with "replay it first", and the replay did not help. It can be recorded once
    a run has shown it.
  - Bug: a replay that missed answered `status: reproduced` and "The system shows it". A replay now has `matches`, and
    `next` says that this run did not show it (`analysis/replay.py`).
  - Bug: `set_budget` removed every limit it was not given, so setting one dropped the others and a call without
    arguments dropped all. A limit left out stays; null removes it; a negative one is refused
    (`server/tools/evidence.py`).
  - Bug: `load_adapter` answered with an error although the adapter was already switched, for `sample=0`, for a used-up
    budget, and for `same_as` under a mapper that fails. A bad `sample` is refused before loading. The others return the
    loaded adapter, with the reason in `same_as` or in `validation.not_run`, and keep evidence reused before.
  - Bug: `input_partitioning` answered with an error although it had split or merged, when the mapper failed on a stored
    observation. It returns the new inputs, with the mapper's error in `view`, as `set_mapper` does.
  - Bug: `time_limit_s` ran on while the machine slept, since it used the wall clock (`learning/system/sul.py`).
  - Bug: after a restart, `job_status(batch_...)` said only "no batch". It names the call that lists the batch's jobs.
    Batches are still not restored.
  - The `check_model` description says that a step matching both `target` and `release` violates `absent_after`.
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

## 2026-12-16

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
  the current mapper and groups; the job still starts and stops at the abstraction check. The view the job checks is read once,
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
  on-run checks as it is made. The job no longer rebuilds the view and runs the abstraction check a second time after the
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

## 2026-12-15

- add: DocFlow demo as an end-to-end test. Finding candidates deduplicated across jobs and checks.
- change: package split into adapter, core, learning, analysis and server; similar tools merged; `jobs.py` split
  into six modules.
- add: properties checked during learning; hypotheses refuted with stored traces; `same_state` history check.
- change: AALpy's cache always on; growth judged by pump chains (the state-window heuristics were removed).

## 2026-12-14

- add: docs/learning-workflow.md.
- fix: fuzz confirmation, paging, budget handling, traces of failed steps.

## 2026-12-13

- add: value fuzzing after learning (`fuzz_values`). Added FINDINGS.md.

## 2026-12-12

- add: conflict replay that tells the system's nondeterminism from adapter failure (`heuristics/determinism.py`).
- add: growth diagnosis, depth bounds, breadth reporting.
- change: faster learning with cached adaptive queries, batch cutoffs that respect the budget, and leaner SQLite
  reads.

## 2026-12-11

- add: single project ownership; labels bound to model snapshots; parallel conflict evidence kept; bootstrapping
  demo.
- change: AALpy functionality no longer reimplemented.

## 2026-12-09

- fix: partition, job lifecycle and volatility bugs. Test suite cut from 9 min to 1 min.
- change: leaner tool results.
- add: Obsidian demo.

## 2026-12-08

- add: first version, with MCP tools over AALpy, the web shop demo, adapter versioning, time limits and CI.
