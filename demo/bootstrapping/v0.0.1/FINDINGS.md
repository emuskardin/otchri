# Findings on v0.0.1: Otchri learns Otchri

**Run:** 2026-12-17, 17:50 to 19:42 (UTC+01:00). **Before:** commit `075a595`. **After:** the same commit with the fixes
in the [changelog](../../../CHANGELOG.md#2026-12-17) of that date.

An outer Otchri learned seven models of an inner one. Every query started a real server on a fresh project and called
its MCP tools over stdio. The documented rules were checked on each model, each violation was replayed on a live
server, and after the fixes six of the seven models were learned again and compared with the old ones.

Eleven issues: ten bugs and one gap in the documentation. Ten are fixed. For the last bug (10) only the error message
changed. A [second round](#second-round-a-target-that-changes) the same day learned the fixed Otchri again and found four
more bugs (12 to 15), all fixed.

## Issues

| # | Issue | Seen in | Fixed |
|---|---|---|---|
| [1](#1-a-finding-without-a-run-that-showed-it) | A suspected bug no run had shown became a finding | `evidence` | yes |
| [2](#2-dismissing-a-suspected-bug-left-a-finding-standing) | Dismissing a suspected bug left an earlier finding standing | `candidates` | yes |
| [3](#3-a-retracted-finding-left-its-suspected-bug-recorded) | A retracted finding left its suspected bug `recorded` | `candidates` | yes |
| [4](#4-a-dismissal-could-not-be-undone-as-advised) | A dismissal could not be undone the way the error said | `evidence` | yes |
| [5](#5-a-replay-that-missed-looked-like-a-reproduction) | A replay that missed looked like a reproduction | `evidence` | yes |
| [6](#6-set_budget-removed-the-limits-it-was-not-given) | `set_budget` removed the limits it was not given | `budget` | yes |
| [7](#7-set_input_adapter-failed-after-switching-the-adapter) | `set_input_adapter` failed after switching the adapter | `versions`, `groups` | yes |
| [8](#8-a-split-or-merge-was-reported-as-failed-but-applied) | A split or merge was reported as failed, but applied | `context` | yes |
| [9](#9-a-sleeping-machine-used-up-the-time-limit) | A sleeping machine used up `time_limit_s` | the run itself | yes |
| [10](#10-a-batch-is-gone-after-a-restart) | A batch is gone after a restart | `jobs` | message only |
| [11](#11-absent_after-did-not-say-what-a-releasing-target-means) | `absent_after` did not say what a releasing target means | the run itself | documented |
| [12](#12-verify-said-verified-for-a-model-that-no-longer-held) | `verify` said `verified` for a model that no longer held | second round | yes |
| [13](#13-after-a-target-change-the-reports-said-only-to-learn-again) | After a target change the reports said only to learn again | second round | yes |
| [14](#14-a-bound-on-a-split-action-was-refused-without-naming-its-groups) | A bound on a split action was refused without naming its groups | second round | yes |
| [15](#15-an-interrupted-experiments-model-could-not-be-labelled) | An interrupted experiment's model could not be labelled | second round | yes |

In the tables below an output is `reply | state`: what the call answered, then what the project says afterwards. `c1` is
the suspected bug, with its status and the entry it names; `f1` and `f2` are the entries, with their kind.

### 1. A finding without a run that showed it

`record_finding` refuses a suspected bug that was not reproduced. Recording it as a question first opened the way, also
right after a replay that failed.

| Input | Before | After |
|---|---|---|
| `question` | `saved:f1 \| c1=recorded>f1 f1=question` | the same |
| `record` | `saved:f2 \| c1=recorded>f2 f1=question f2=finding` | `refused:replay-first \| c1=recorded>f1 f1=question` |

- **Cause:** a decision replaced the status, so `recorded` counted as reproduced.
- **Fix:** `reproduced` is a field of its own, and every way to a finding checks it, by suspected bug and by entry `id`.

### 2. Dismissing a suspected bug left a finding standing

The tool promised to retract "the findings already recorded" from a dismissed suspected bug. It retracted only the last
one.

| Input | Before | After |
|---|---|---|
| `check` `replay` `record` `record` | `saved:f2 \| c1=recorded>f2 f1=finding f2=finding` | the same |
| `dismiss` | `dismissed+f2 \| c1=dismissed>f2 f1=finding f2=retracted` | `dismissed+f1+f2 \| c1=dismissed>f2 f1=retracted f2=retracted` |

- **Cause:** a suspected bug remembered one entry.
- **Fix:** each entry lists its `candidates`, and a dismissal retracts all of them, questions included. This list replaces
  `candidate` in the result of `record_finding`.

### 3. A retracted finding left its suspected bug recorded

`check_model` went on showing "recorded as f1" for a finding that had been withdrawn.

| Input | Before | After |
|---|---|---|
| `check` `replay` `record` | `saved:f1 \| c1=recorded>f1 f1=finding` | the same |
| `retract` | `saved:f1 \| c1=recorded>f1 f1=retracted` | `saved:f1 \| c1=dismissed>f1 f1=retracted` |

- **Fix:** a suspected bug is `recorded` while an entry from it stands and `dismissed` once all are retracted. Bringing
  an entry back brings its suspected bug back.

### 4. A dismissal could not be undone as advised

The refusal said to replay the suspected bug first. The replay showed it, and the refusal stayed.

| Input | Before | After |
|---|---|---|
| `dismiss` `replay` | `replay:dismissed(shown) \| c1=dismissed` | the same |
| `record` | `refused:replay-first \| c1=dismissed` | `saved:f1 \| c1=recorded>f1 f1=finding` |

- **Fix:** the same as for 1. A dismissed suspected bug can be recorded once a run has shown it.

### 5. A replay that missed looked like a reproduction

After the target was repaired, a replay gave other outputs and still answered `status: reproduced` with "The system shows
it".

| Input | Before and after |
|---|---|
| `replay` | `replay:reproduced(shown) \| c1=reproduced` |
| `repair`, then `replay` | `replay:reproduced(not shown) \| c1=reproduced` |

- **By design:** the status keeps an earlier reproduction, since a rare race need not recur. The models are therefore the
  same here.
- **Fix:** the result has `matches` for this replay, and `next` says that it did not show the suspected bug.

### 6. `set_budget` removed the limits it was not given

| Input | Before | After |
|---|---|---|
| `limit_queries` | `set \| queries=left` | the same |
| `limit_steps` | `set \| steps=left` | `set \| queries=left steps=left` |
| `limit_queries`, then `look` (no arguments) | `set \| no limits` | `set \| queries=left` |

- **Cause:** a limit left out arrived as null, and null removes a limit. Reading the budget removed every limit.
- **Fix:** a limit left out stays, null removes it, and a negative one is refused.

### 7. `set_input_adapter` failed after switching the adapter

`load_zero` loads a revision with `same_as` and `sample=0`.

| Input | Before | After |
|---|---|---|
| `load_a` | `loaded \| a open traces=some+conflict` | the same |
| `load_zero` | `bad-sample \| a2 open traces=none` | `bad-sample \| a open traces=some+conflict` |

Direct calls showed the same for a used-up budget, with and without `same_as`, and for `same_as` under a mapper that fails.

- **Fix:** a bad `sample` is refused before anything is loaded. In the other cases the result names the loaded adapter and
  says what did not finish, in `same_as` or in `validation.not_run`. Evidence reused before is kept.

### 8. A split or merge was reported as failed, but applied

`mapper_bad` installs a mapper that fails on stored observations.

| Input | Before | After |
|---|---|---|
| `mapper_bad` | `mapper:fails \| a bad split view-fails c1=open` | the same |
| `merge` | `error: ... KeyError \| a bad merged view-fails c1=open` | `groups \| a bad merged view-fails c1=open` |

- **Fix:** the result has the new inputs, and the mapper's error in `view`, as for `set_output_mapper`.

### 9. A sleeping machine used up the time limit

The laptop slept during the run, and two experiments jumped from 4 to 30 minutes. `time_limit_s` was compared with the
wall clock, so an experiment with a limit would have ended on waking.

- **Fix:** the limit uses a monotonic clock. The elapsed time an experiment shows still includes the sleep.
- **Evidence:** a test that moves the clock. It was not replayed on a live server.

### 10. A batch is gone after a restart

| Input | Before and after |
|---|---|
| `batch` | `running \| batch=running(running,-) RUNNING on a` |
| `restart` | `exit0 \| job=stopped on a` |

The experiments of a batch are restored, the batch is not, so nothing says which adapters were never learned.

- **Changed:** asking for such a batch names the call that lists its experiments. Restoring batches is open.

### 11. `absent_after` did not say what a releasing target means

A step that matches both `release` and `target` violates the property. A budget rule written without knowing that reported
a violation that was none. The tool description says it now.

## Second round: a target that changes

After the fixes above, the fixed Otchri was learned again with a fixture that can be repaired while its adapter version
stays the same, as when a bug in the target is fixed. Fixes: [changelog](../../../CHANGELOG.md#2026-12-17), "four problems
found by learning the current Otchri with Otchri again". No models of this round were kept.

### 12. `verify` said `verified` for a model that no longer held

A verification without `oracle.seed` repeated the learning experiment's tests, and stored traces answered them. On 10
changed targets, 4 passed, with at most one new test each.

- **Fix:** a verification without a seed takes one that no experiment of the project has used. One that passes without a
  live query ends `not_tested`, not `verified`, and `next_tools` says how to test.

### 13. After a target change the reports said only to learn again

An experiment sets aside one outdated run at a time, so learning again took 113 experiments until a model was finished.

- **Fix:** `refuted`, `not_reproduced` for a run older than the experiment, `inherited_evidence_mismatch`, and a replay
  that contradicts a model say to load the adapter as a new version without `same_as`, which takes one experiment.

### 14. A bound on a split action was refused without naming its groups

A bound on an action that had been split since was refused as outside the alphabet.

- **Fix:** the message names the action's groups and the alphabet, as for `alphabet`.

### 15. An interrupted experiment's model could not be labelled

The model of an experiment that ended with its server could not be labelled.

- **Fix:** only a running experiment refuses labels.

## What held

- **Restart:** a server restart changes nothing in any state of `candidates`, `evidence`, `versions`, `groups`, `budget` and
  `context`.
- **Running experiments:** nothing else reaches the target while an experiment runs. A kill gives `interrupted`, a
  disconnect gives `stopped`, and a new experiment starts from every state.
- **Replays in a changed context:** a suspected bug replays the same under every mapper, group and adapter, and leaves
  them as they were.
- **Verification:** `verify` runs only under the experiment's own setup, and otherwise names exactly what differs.
- **Input groups:** each adapter version gets its own groups back.

## Models

Each file starts with the time it was learned, the commit, its size and how to read its labels. Render one with
`dot -Tsvg FILE -o model.svg`.

Only the last model of each feature is kept: the one learned after the fixes, and for `jobs` the one before them.

| model | behaviour | states before the fixes | after |
|---|---|---|---|
| [candidates](learned_models/candidates.dot) | A suspected bug and the entries recorded from it | 16 | 13 |
| [evidence](learned_models/evidence.dot) | Whether a finding needs a run that showed it | 38 | 48 |
| [versions](learned_models/versions.dot) | Adapter versions and `same_as` | 19 | 7 |
| [groups](learned_models/groups.dot) | Input groups across versions | 19 | 11 |
| [budget](learned_models/budget.dot) | Limits and the runs that spend them | 15 | 20 |
| [jobs](learned_models/jobs.dot) | Experiments that finish, are stopped or killed | 14 | not learned again |
| [context](learned_models/context.dot) | A saved model while its setup changes | 24 | 24 |

`versions` and `groups` shrank because a refused load no longer makes a state. `budget` grew because two limits can hold at
once, and `evidence` because a dismissed suspected bug remembers whether a run showed it.

## Limits

- The models hold for small fixtures of one or two states and the inputs listed in each file. Random tests support them and
  do not prove them.
- The adapters cap what grows: two entries in `candidates` and `evidence`, three runs in `budget`. A capped input answers
  `(bounded)`. The refused `run` that changes the state in `budget` is this count, not Otchri.
- `versions`, `groups` and `budget` were first learned as two larger features. Both were still growing, at 64 and 48 states, and
  were cut down.
- The adapters, mappers and traces of these rounds are not kept.
