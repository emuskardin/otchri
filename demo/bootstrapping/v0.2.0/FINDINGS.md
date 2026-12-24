# Findings on v0.2.0: Otchri learns Otchri

**Run:** 2026-12-24, on commit `190408d` with the uncommitted changes of version 0.2.0. All eight findings
were fixed on the same day, after the run ([CHANGELOG](../../../CHANGELOG.md)). The findings and models describe the
state before the fixes.

[repro.py](../repro.py) puts a fresh project in the situation of each finding and shows what Otchri answers now:

```bash
uv run python demo/bootstrapping/repro.py
```

The inner Otchri learned a box that holds one thing: `fill` answers `ok` or `full`, `take` answers `taken` or `empty`.
Files switch the box while it runs: `buggy` (an empty box answers `taken`) and `raise` (the target is down).

| # | Finding | Kind | Seen in |
|---|---|---|---|
| [1](#1-probe-takes-failed-queries-for-behaviour) | `probe` takes failed queries for behaviour | bug | reading single replies |
| [2](#2-a-target-that-is-down-looks-like-a-fixed-bug) | A target that is down looks like a fixed bug | bug | `down` |
| [3](#3-different-mappers-look-like-different-implementations) | Different mappers look like different implementations | bug | `mixed`, `versions` |
| [4](#4-a-restart-loses-merge_candidates) | A restart loses `merge_candidates` | bug | random walks |
| [5](#5-check_model-depends-on-what-was-saved-before) | `check_model` depends on what was saved before | undesired path | `changing`, `again` |
| [6](#6-learning-after-a-fix-confirms-the-old-behaviour) | Learning after a fix confirms the old behaviour | undesired path | `again` |
| [7](#7-verify-forgets-the-output-limit) | `verify` forgets the output limit | bug | the outer Otchri |
| [8](#8-probe-throws-away-the-answers-it-got) | `probe` throws away the answers it got | friction | random walks |

## 1. `probe` takes failed queries for behaviour

`probe(kind='params')` compares the classes of an input by what each query answers. An error message counts as an answer.

- The target is down, so all three queries fail: `behaviour_classes: 1`, "Combinations in one group behaved identically",
  and a proposal that puts all classes in one group.
- One query of three fails because of a dropped connection: `behaviour_classes: 3`, and a proposal to split `medium` from
  `small`, which behave alike.

**Expected:** a failed query says nothing about a class. Name it, and propose no groups from it.
**Cause:** `probe_params` groups by `_probe_outputs`, which returns the error as text (`learning/refinement/probes.py`).

**Fixed:** The failed inputs are named in `not_compared`, and no groups are suggested.

## 2. A target that is down looks like a fixed bug

`query_sul(suspected_bug='b1')` while the target is down answers `matches: false` and "The system did not do it this time
... a bug that was fixed does not [come back]". The failed query also lowers the count for good, to "1 of 2 times".

**Expected:** what `check_model` does with the same failure: `not_confirmed`, with nothing counted.
**Cause:** `send_again` does not look at `error` before it counts the answer (`analysis/confirming/sending.py`). A
suspected bug that is itself a failing query must keep matching when it fails again.

**Fixed:** `matches` is null, nothing is counted, and `next` says to send it again.

## 3. Different mappers look like different implementations

Two copies of the same box, one learned with a mapper that says `ok` and `taken`, one with a mapper that says `yes` for
both. `compare_models` answers `equivalent: false` and saves four suspected bugs: `ok` or `yes`, `empty` or `no`, and so
on. All are false, and each counts as confirmed, since every implementation answers as its own model predicts.

The playbook asks for the same mapper, but the tool neither checks it nor mentions it. With one adapter version it does:
the same two mappers then give `not_confirmed`, with the reason.

**Expected:** a warning that names the mappers, or a refusal. Implementations that need their own mappers can still give
the same symbols, so a refusal would need a way around it.

**Fixed:** When all implementations return the same raw observations, the place is `not_confirmed` with that reason and nothing
is saved. `different_mappers` names the mapper of each model. Models whose raw observations differ are compared as before,
also with different mappers, so two names for one meaning can still look like a difference there.

## 4. A restart loses `merge_candidates`

Load, split `put`, learn, restart the server. Before the restart, `experiment_status` says that `put[small]` and
`put[medium]` can be merged. After it, that is gone, and `next_tools` no longer names `input_partitioning(merge=...)` or
`fuzz_values`. Everything else the read-only tools say is the same, except AALpy's own timing numbers (`stats`).

**Cause:** a restored experiment has no input abstraction (`self.abstraction` is None), and the notes that need it are
skipped (`learning/experiments/progress.py`).

**Fixed:** The restored experiment gets its input abstraction back.

## 5. `check_model` depends on what was saved before

A model breaks a rule, the target is fixed, and the rule is checked on the old model again:

| Was the suspected bug saved before the fix? | `check_model` answers |
|---|---|
| no | `holds: null`, `model_error`: the system never does this, in 6 tries |
| yes | `holds: false`, "The system does this", without a query |

The second answer stays even after `query_sul(suspected_bug=...)` has just said `matches: false`.

A saved suspected bug is not sent again by design ([workflow](../../../docs/learning-workflow.md#2-confirm)). But the
call then claims something that a newer query contradicts. **Possible change:** when the latest answer did not match, say
so in the place and in `next`.

**Fixed:** `not_seen_last_time` names the suspected bugs that the system did not do when they were last sent, `next`
says so, and `holds` is null when nothing else breaks the property. Until `query_sul` has sent it again, the answer is
still the saved one: that is the design.

## 6. Learning after a fix confirms the old behaviour

The target is fixed, the adapter version stays the same, and the agent learns again with the property. The experiment ends
`done`, with "0 live queries ... 1 property violation confirmed". Every answer came from traces made before the fix.

`start_learning(verify=...)` has the status `not_tested` for exactly this. A learning experiment has nothing like it: only
the number in `summary` shows it. **Possible change:** say in the result that no query reached the system, and that the
traces can be older than a change of the target.

**Fixed:** The result has `stored_evidence_only`, the summary says "from stored traces only", and `next_tools` proposes a
verification first. The status stays `done`.

## 7. `verify` forgets the output limit

A verification uses the alphabet and the bounds of the model it tests, but not its `max_outputs`. The outer Otchri had
learned a model with 99 outputs under `max_outputs: 600`. `start_learning(verify=...)` went back to the default of 40 and
ended `needs_refinement` before its first query, with the advice to change the mapper of a finished model.

**Fixed:** A verification takes `max_states` and `max_outputs` from the model's experiment unless the call gives others.

## 8. `probe` throws away the answers it got

When the budget ends or the mapper fails partway, `probe` answers with the error alone. The queries it made are spent and
stored, but the reply does not say so or name them. `fuzz_values` and `check_model` keep what they have so far.

**Fixed:** `probe` returns the answers it got, with `stopped` when the budget ended, or the mapper's error.

## What held

In the eleven finished models:

- No call crashed, no refused call changed the state, and no decision was lost.
- `restart` changes nothing in every state of `judging`, `budget`, `bounds`, `stale`, `mixed` and `again`. In `running` it
  stops a running experiment, which is then `stopped`. After a batch, `experiment_status()` without an ID describes the
  last experiment instead of the batch. Both are documented.
- While an experiment runs, everything that would change the target or the evidence is refused.

The rules were also checked on every query of the four features that did not finish, and on about 15,000 random calls.

## Models

Fifteen features, eleven finished. Each finished model passed a verification with new tests.

| model | behaviour | states | queries | to verify |
|---|---|---|---|---|
| [judging](learned_models/judging.dot) | Checks, and judging what they find | 14 | 467 | 254 |
| [again](learned_models/again.dot) | Sending a suspected bug again while the target is fixed and breaks again | 22 | 741 | 252 |
| [changing](learned_models/changing.dot) | Verifying and learning again on a target that changes | 86 | 2,649 | 386 |
| [groups](learned_models/groups.dot) | Splitting and merging parameter classes | 12 | 316 | 191 |
| [budget](learned_models/budget.dot) | Limits, and the calls that spend them | 24 | 877 | 329 |
| [running](learned_models/running.dot) | Experiments and batches that finish, are stopped or killed | 25 | 595 | 123 |
| [verifying](learned_models/verifying.dot) | A verification that finishes, is stopped or killed | 10 | 268 | 120 |
| [bounds](learned_models/bounds.dot) | Bounds, terminal outputs and mapper changes | 44 | 1,226 | 223 |
| [faults](learned_models/faults.dot) | A target that is down or dies | 32 | 974 | 427 |
| [stale](learned_models/stale.dot) | A saved model while its mapper, groups and adapter change | 32 | 1,003 | 176 |
| [mixed](learned_models/mixed.dot) | Comparing models of two adapters with two mappers | 20 | 559 | 128 |

Four features were too large as cut and ran out of time twice, after 15 and 18 minutes: `down` (110 states in the last
hypothesis), `moved` (195), `versions` (80) and `during` (51). Their models are not kept.

A sixteenth feature, `timed`, gave an experiment a limit of 0.3 seconds. The same inputs ended as `done` or as
`time_limit`, depending on the load of the computer. That is time in the abstraction, a mistake of this adapter, and not a
bug of Otchri. `verifying` replaces it.

## Limits

- The models hold for a box of two states and the inputs of each feature. Tests support them and do not prove them.
- The adapter caps the experiments of a project at two or three. A capped input answers `(bounded)`.
- The state in an output is what the feature is about, not everything the tools say. Differences outside it were looked for
  with the rules of [random_walks.py](../random_walks.py), not with the models.
- `inputs` that wait for a running experiment hold its first query at a file. Other moments of a run were not tried.
