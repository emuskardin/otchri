# How learning works

The system under learning (SUL) is the API, protocol implementation, or CLI Otchri observes. An adapter translates
abstract inputs into concrete actions. A mapper turns observations into output symbols. Otchri uses AALpy's KV or
L# algorithm to learn a Mealy machine, then can check a saved model in a verification job.

## Overview

```mermaid
flowchart TD
    Setup["Before learning: build and try the abstraction"] --> Job["During a job: learn or verify a model"]
    Job -->|"done, verified or not_tested"| Analysis["Inspect the saved model"]
    Job -->|"time_limit, with a snapshot available"| Preview["Inspect the latest hypothesis"]
    Job -->|"needs_refinement"| Report["Inspect the refinement report"]
    Report --> Setup
    Job -->|"refuted"| Retry["Learn again with the counterexample in the store"]
    Retry --> Job
    Job -->|"refuted or not_reproduced after the target changed"| Version["Load the adapter as a new version, without same_as"]
    Version --> Job
    Job -->|"stopped, failed, interrupted, or timeout without a snapshot"| Status["Inspect job status"]
    Analysis -->|"verify an eligible model"| Job
```

`start_learning(adapters=[...])` runs one job per adapter in sequence, each loaded like `set_input_adapter`, and stops
at the first job that ends other than `done` or `time_limit`. `stop_job` ends a job or batch as `stopped`. When
the project budget (`set_budget`) is used up, the job ends as `stopped` too. After a server restart the jobs of a batch
are restored, the batch itself is not.

A stopped, refuted or interrupted job can still have an inspectable hypothesis, and its states can be labelled; only a
running job refuses labels. `job_status.model_status` distinguishes
inspection from eligibility as a verification source and completion of the configured checks. A timeout can make a
snapshot eligible when enough oracle comparisons passed and the observation tree agrees with it. Its checks are
still marked incomplete.

## Before learning

```mermaid
flowchart TD
    Adapter["set_input_adapter: run every input once"] --> Mapper["set_output_mapper: turn raw outputs into symbols"]
    Mapper --> Try["run_word and probe: try longer and repeated words"]
    Try --> Signs{"What do the replies and observations show?"}
    Signs -->|"an input fails, or reset leaves state behind"| Adapter
    Signs -->|"the mapper fails, keeps a value that changes in every run, or declares a wrong terminal output"| Mapper
    Signs -->|"parameter classes of one input behave differently"| Groups["input_partitioning: split the input"]
    Groups --> Try
    Signs -->|"none of these"| Plan["Choose alphabet, properties, limits and bounds; optionally propose_scenarios"]
    Plan --> Start(["start_learning: continues in During a job"])
```

The input adapter turns each abstract input into real actions, and the output mapper turns each raw output into a
symbol. The adapter comes first, because the mapper is written for the raw outputs that its inputs return. Changing
one keeps the other set.

| What shows | Where | Fix |
|---|---|---|
| An input fails | `validation.failed` in the reply of `set_input_adapter`; `status: error` in `run_word` | The adapter |
| `reset` leaves state behind | A word answers differently after a run that changed the state: `conflicts` in `observations`. Repeats in one `probe(kind='volatility')` can all agree, since they start from the same leftover state. | `reset` in the adapter |
| The mapper fails on an output | `error` in the reply of `set_output_mapper` | The mapper |
| A value changes in every run | `mapper_stable: false` in `probe(kind='volatility')` | Drop the value in the mapper |
| A trace goes on after a terminal output | `terminal.violations` in the reply of `set_output_mapper` and in `observations` | `TERMINAL` in the mapper |
| Parameter classes behave differently | `conflicts`, often in the first reply of `set_output_mapper`, since every class was run once; `behaviour_classes` above 1 in `probe(kind='params')` | `input_partitioning(split=...)` |

**When to stop.** Start learning when no input fails, `observations` shows no conflicts and no terminal violations, and
`mapper_stable` is true. This covers only the words tried. Learning tries many more, and a job that ends
`needs_refinement` leads back here with a report (see [Overview](#overview)).

Otchri does not enforce this. `start_learning` refuses only a missing adapter or mapper, a mapper that fails on a stored
output, invalid options, and a start while another job runs. Preflight then stops the job on stored conflicts, terminal
violations or more outputs than `limits.max_outputs`. While a job runs, the adapter, mapper and input groups cannot
change.

Nothing reports a mapper that is too coarse: it causes no conflict, only a small model, so compare its symbols with the
specification. It also hides differences between classes, because `probe(kind='params')` compares them through the
mapper: probe them again after making the mapper finer.

Both `@action` and `@action()` register methods with default input metadata. By default, `set_input_adapter` runs
each concrete input from reset to validate it. `set_input_adapter(same_as=...)` can
reuse earlier adapter evidence after comparing a replay sample; when it is refused, the adapter is still loaded,
without that evidence. A comparison or validation that cannot finish (the project budget, a mapper that fails) is
reported in the result, with the adapter loaded; evidence reused before stays.
Mapped comparisons scope reuse to the mapper, while raw-verified traces can remain eligible
under other mappers. An adapter can also limit reuse to a prefix. Each adapter version keeps its own input groups:
loading it again restores them, and a version loaded for the first time starts from the groups of `same_as` or of
the adapter it replaces. An existing version in an older project takes its initial groups from the project's
legacy partition, fitted to that version's inputs.
`set_output_mapper` and `input_partitioning` re-abstract eligible stored observations without querying the SUL. Pass
`probe(kind='params')`'s `suggested_groups` directly to `input_partitioning(split=..., groups=...)`. A malformed
group request returns a validation error before it changes the partition. `input_partitioning(merge=...)` joins groups
again, for example those a finished job lists in `merge_candidates` because they behaved alike. Successful validation and probing runs
can seed the job. Raw observations and failed runs remain available for inspection.

## During a job

A job repeats one loop: learn a hypothesis, check it, and learn again from the first counterexample. Every stage
gets its outputs the same way (see [Answering a word](#answering-a-word)), and any new run can end the job with a
report (see [Why a job stops](#why-a-job-stops)).

`start_learning(verify=...)` uses the saved model's alphabet and bounds. Omit `checks.bounds` when verifying.
A different bound requires a new learning job. Without `oracle.seed`, a learning job uses seed 1, so that a repeated job
finds its tests in the store, and a verification the smallest seed that no job of the project has used, so that its
tests are new. A verification that passes without a single live query ends `not_tested`, not `verified`: stored traces
can be older than a change of the target. When the stored traces already conflict under the current mapper
and groups, `start_learning` says so in `stored_conflicts`: the job starts but stops at preflight.

### The loop

```mermaid
flowchart TD
    Preflight["Preflight and worker isolation"] -->|"learn"| Learn["Membership: build or refine a hypothesis"]
    Preflight -->|"verify"| Load["Load the saved model"]
    Learn --> Size["Hypothesis: check its size and growth"]
    Size --> Check["Stored traces, then properties, then equivalence tests"]
    Load --> Check
    Check -->|"all agree"| Done["done, verified, or not_tested without a live query"]
    Check -->|"counterexample"| Recheck["Send it again with other parameter classes"]
    Recheck -->|"learn"| Learn
    Recheck -->|"verify"| Refuted["refuted"]
```

| Stage | When | Evidence and result |
|---|---|---|
| Preflight | Once, at startup | Project stored traces to the alphabet and bounds, then check consistency, terminal declarations, and output variety. A conflict can lead to live replays before the learner's first membership query. |
| Worker isolation | When more than one worker is requested | Start workers and reuse a compatible isolation result or compare sequential and concurrent runs. Each sequential run enters the job's evidence through the on-run checks as it is made, so a conflict stops the job before the concurrent runs. Concurrent runs that match are accepted for later jobs. On isolation failure, fall back to one worker and keep the sequential evidence. |
| Membership | When KV or L# builds or refines a hypothesis | The learner asks for the words it needs, as ordinary or adaptive queries. |
| Hypothesis and growth | On each new learned hypothesis | Snapshot the model and inspect its state count and growing chains. The state budget is checked before optional growth confirmation, which can reuse traces or query the SUL. A chain must grow over `checks.counter_rounds` hypotheses in a row (default 3); its confirmation runs at most `checks.counter_queries` words (default 300, as in `diagnose_growth`). |
| Stored traces | First, on each hypothesis or loaded model | Compare it with the observation tree, without queries. A disagreement supplies a counterexample, so no test is spent on what the store already contradicts. |
| Properties | After the stored traces, when configured | Find a witness on the model. Compare it with an exact stored answer or a live run. A mismatch is a counterexample. Agreement confirms the violation and checking continues. |
| Equivalence | After property checks | Compare scenario or random-W outputs using cached or live answers. Combined mode runs scenarios, scenario-seeded walks, then random-W. Live work can run in parallel. Comparisons consume results in test order. Random-W reaches each state by its shortest access word and uses a characterization set computed in that order, with walks seeded per access word and walk, so the same hypothesis gets the same tests whatever path learning took and a repeated job reuses stored answers. |

Every counterexample, from the stored traces, a property witness or an equivalence test, is sent once more before
it reaches the learner: each input that stands for several parameter classes gets another class than the run that
answered it, and the replay runs the whole word, past a terminal output too. Inputs the bounds block are not sent.
A conflict stops the job with a refinement report. The counterexample still reaches the learner or refutes a
verification model if the project budget prevents that replay from finishing.

### Answering a word

```mermaid
flowchart TD
    Word["A word from any stage"] --> Known{"Is the answer known?"}
    Known -->|"in the observation tree"| Reuse["Reuse the stored outputs"]
    Known -->|"blocked by a bound, or past a terminal output"| Infer["Supply the outputs without a run"]
    Known -->|"no"| Live["Reset, execute, map, and store the trace"]
    Live --> OnRun["On run: check the new trace"]
```

Ordinary membership queries can also be answered by AALpy's own cache, before they reach the observation tree.
Adaptive queries use the tree when it knows every answer, and otherwise reset and run live. One answer can reuse a
stored prefix and infer the rest.

The on-run checks see every new trace as it enters the tree: consistency, terminal declarations, and output variety.
The first output that a bound supplies counts towards the output budget too. One in `checks.terminal_audit_every`
queries cut at a terminal output (default 20) runs to the end to check the terminal declaration.

### Why a job stops

A refinement report names what the evidence shows:

| Report `kind` | Found by | Meaning |
|---|---|---|
| `conflict` or `interference` | Preflight, on run | One abstract word gave two different outputs. Diagnosed below. |
| `terminal_violation` | Preflight, on run | An output declared terminal was followed by another output. |
| `output_variety` | Preflight, on run | More distinct outputs than `limits.max_outputs`. |
| `state_budget` | Hypothesis | More states than `limits.max_states`. |
| `unbounded_state` | Growth | The SUL counts or nests without a bound. |

A conflict is diagnosed by replaying its runs alone, from reset, with their own concrete inputs, six times per
concrete word:

```mermaid
flowchart TD
    Conflict["One abstract word, two outputs"] --> Replay["Replay the conflicting runs alone"]
    Replay -->|"each run repeats its outputs"| Input["input: the classes behave differently"]
    Replay -->|"the replays disagree"| Varies["nondeterministic: the system, or a modelling problem"]
    Replay -->|"the replays agree, against a run"| Odd{"How was that run made?"}
    Odd -->|"next to other workers"| Workers["interference"]
    Odd -->|"by an earlier adapter"| Inherited["inherited_evidence_mismatch"]
    Odd -->|"alone, by this adapter"| Once["not_reproduced"]
```

- Runs that sent the same inputs are one word. Runs that drew different input classes are two words, replayed one
  after the other, a run made next to other workers first: the classes are the cause only when both runs repeat their
  outputs, and the first run that does not decides the diagnosis.
- `interference` discards every run the job made in parallel. `not_reproduced` sets the one run aside, and
  `inherited_evidence_mismatch` stops reusing it. Two runs made alone that both fail to recur are reported as
  `nondeterministic`.
- Stored runs can be older than a change of the target. A job sets aside only one of them, so after `not_reproduced` for
  a run from before the job, `inherited_evidence_mismatch`, or a refuted model, the report names the way on: load the
  adapter as a new version (a changed file or config, without `same_as`), which starts without those runs.
- If the replays cannot finish (an error, the project budget, a stopped job, its time limit), the cause stays open and
  both runs remain evidence. `determinism_check.replays_stopped` says why. The report keeps `cause: input`, and how to
  split, only while no replay contradicts the classes.
- The job's parallel runs stay out of the evidence when a conflicting run was made next to other workers and its replays
  did not finish, or were never made because the other run decided the diagnosis (`not_replayed`).
- These live runs count even if preflight found the conflict.

### Counters and progress

`job_status` counts persisted live runs in `system_queries`, including isolation and diagnostic queries, failed
resets, and interrupted runs that had already started. `reused_from_store` counts used observation-tree answers.
`synthetic_steps` counts outputs supplied by bounds or terminal inference. Calls that AALpy's own cache answers
reach none of these counters.

The `model_status.oracle_comparisons` fields show completed and passed oracle comparisons for the latest snapshot
and an approximate plan. A completed comparison either matches the entire test or finds a differing prefix.
Parallel work can finish even when an earlier test interrupts the batch. Results beyond that interruption do not
count as passed comparisons. At a time limit the latest hypothesis is likely final when it passed at least
`limits.likely_final_factor` (default 2) times the tests any earlier round needed for its counterexample, and at
least `limits.likely_final_min_tests` (default 20). It is then compared with the stored traces once more, without
queries and outside any phase, since parallel tests cut off by the limit are stored but were never compared. The
deadline is checked at query and step boundaries. It counts time the machine runs: sleep does not use it up.

`job_status(verbose=true)` also shows `system_runs_by_purpose` and the check outcomes for recent rounds in
`checks_per_round`. Use `job_status(include_phases=true)` to also see the timing and costs of completed phases
from setup and the latest five rounds. For older jobs, the portion of the saved totals that cannot be attributed
to individual runs appears under `unattributed`. A verification that made zero live queries, including during setup,
ends `not_tested`; `verification.stored_evidence_only` says whether stored evidence answered it. Jobs recorded before
that status existed keep `verified`.

## After a job

```mermaid
flowchart TD
    Status["job_status and model_status"] -->|"snapshot available"| Read["get_hypothesis or query_model"]
    Status -->|"eligible for verification"| Verify["start_learning with verify"]
    Verify -->|"verified, not_tested or refuted"| Status
    Verify -->|"refuted"| Learn["Learn again with the stored counterexample"]
    Read --> ModelCheck["check_model"]
    Read --> Growth["diagnose_growth"]
    Growth -->|"confirmation requested"| Observe["Use stored answers or run the SUL"]
    Read --> Fuzz["Optional fuzz_values"]
    ModelCheck -->|"candidate produced"| Candidate["Inspect candidate status"]
    Fuzz -->|"candidate produced"| Candidate
    Status -->|"candidate from learning or verification"| Candidate
    Candidate -->|"open or not reproduced"| Replay["run_word with candidate ID"]
    Candidate -->|"already reproduced"| Record["record_finding"]
    Replay -->|"reproduced"| Record
    Replay -->|"not reproduced"| Candidate
    Candidate -->|"unresolved"| Question["Record a question"]
    Candidate -->|"not a bug"| Dismiss["record_finding kind=retracted"]
```

Model inspection tools work with any saved snapshot, including a provisional hypothesis. `check_model` reads the
model and can save candidates. It names each model whose job did not finish its checks in `provisional`, since
such a model can disagree with the system. `check_model(kind='equivalent')` compares two models on their shared
inputs. A difference between adapter versions becomes a candidate when both bounds permit the same steps of the
witness, including the differing input. Differences caused by bounds can still appear in the model comparison.
`fuzz_values`, live `diagnose_growth`, verification, and `run_word` can all contact the SUL. `diagnose_growth`
with `confirm=false` inspects the hypothesis alone.

`fuzz_values` applies the saved bounds to the access word, fuzzed input, and suffix. `bounded_tests_skipped`
counts tests whose fuzzed input would be blocked. Predictions use the inputs that reached the system. A mapper
error appears in `errors` with run IDs for inspecting raw observations before adjusting the mapper. An error
Python raised on a line of the adapter file (not a `raise` or `assert` the adapter wrote) says "the adapter's own
code raised" and gets no candidate: the adapter, not the target, failed on the value.

A confirmed property violation or nondeterministic outcome can already be reproduced by the time the job reports
it. Fuzzing can also reproduce a candidate during confirmation. Replay uses each expected run's saved adapter,
mapper, input groups, and concrete values where available. A reproduced candidate can be recorded directly. An
unresolved candidate can be recorded as a question, and one that is not a bug dismissed with
`record_finding(kind='retracted', candidate_id=...)`.

A candidate becomes a finding only after a run showed it, also when a question was recorded from it first. Each entry
lists its `candidates`, and their status follows it: `recorded` while an entry from the candidate stands, `dismissed`
once all are retracted, by entry or by candidate. Recording a dismissed candidate again undoes the dismissal. `matches`
in a replay says whether that replay showed the candidate; `status` keeps an earlier reproduction or decision.
