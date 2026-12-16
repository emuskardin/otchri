# How learning works

The system under learning (SUL) is the API, protocol implementation, or CLI Otchri observes. An adapter translates
abstract inputs into concrete actions. A mapper turns observations into output symbols. Otchri uses AALpy's KV or
L# algorithm to learn a Mealy machine, then can check a saved model in a verification job.

## Overview

```mermaid
flowchart TD
    Setup["Build and probe the abstraction"] --> Job["Learning or verification job"]
    Job -->|"done or verified"| Analysis["Inspect the saved model"]
    Job -->|"time_limit, with a snapshot available"| Preview["Inspect the latest hypothesis"]
    Job -->|"needs_refinement"| Report["Inspect the refinement report"]
    Report --> Setup
    Job -->|"refuted"| Retry["Learn again with the counterexample in the store"]
    Retry --> Job
    Job -->|"stopped, failed, interrupted, or timeout without a snapshot"| Status["Inspect job status"]
    Analysis -->|"verify an eligible model"| Job
```

A stopped or refuted job can still have an inspectable hypothesis. `job_status.model_status` distinguishes
inspection from eligibility as a verification source and completion of the configured checks. A timeout can make a
snapshot eligible when enough oracle comparisons passed and the observation tree agrees with it. Its checks are
still marked incomplete.

## Before learning

```mermaid
flowchart TD
    Guide["guide"] --> Adapter["load_adapter"]
    Adapter --> Mapper["set_mapper"]
    Adapter -->|"raw observations"| Probe["run_word or probe"]
    Mapper --> Probe
    Probe -->|"adjust concrete actions or reset"| Adapter
    Probe -->|"adjust output symbols or terminal declarations"| Mapper
    Probe --> Groups["input_groups"]
    Groups --> Probe
    Probe --> Scenarios["Optional propose_scenarios"]
    Probe --> Plan["Choose alphabet, properties, limits, and bounds"]
    Scenarios --> Plan
    Plan --> Start["start_learning"]
```

Both `@action` and `@action()` register methods with default input metadata. By default, `load_adapter` runs
each concrete input from reset to validate it. `load_adapter(same_as=...)` can
reuse earlier adapter evidence after comparing a replay sample; when it is refused, the adapter is still loaded,
without that evidence. Mapped comparisons scope reuse to the mapper, while raw-verified traces can remain eligible
under other mappers. An adapter can also limit reuse to a prefix. Each adapter version keeps its own input groups:
loading it again restores them, and a version loaded for the first time starts from the groups of `same_as` or of
the adapter it replaces. An existing version in an older project takes its initial groups from the project's
legacy partition, fitted to that version's inputs.
`set_mapper` and `input_groups` re-abstract eligible stored observations without querying the SUL. Pass
`probe(kind='params')`'s `suggested_groups` directly to `input_groups(split=..., groups=...)`. A malformed
group request returns a validation error before it changes the partition. Successful validation and probing runs
can seed the job. Raw observations and failed runs remain available for inspection.

## During a job

`start_learning(verify=...)` uses the saved model's alphabet and bounds. Omit `checks.bounds` when verifying.
A different bound requires a new learning job.

```mermaid
flowchart TD
    Start["Start learning or verify a saved model"] --> Preflight["Preflight the stored evidence"]
    Preflight -->|"worker setup requested"| Isolation["Start workers and check or reuse isolation"]
    Isolation -->|"workers ready, or one-worker fallback"| Mode{"Job mode"}
    Preflight -->|"one worker"| Mode
    Mode -->|"learn"| Build["Membership queries build or refine a hypothesis"]
    Mode -->|"verify"| Load["Load the saved model"]
    Build --> Hypothesis["Inspect hypothesis and check the state budget"]
    Hypothesis -->|"growing chain qualifies"| Growth["Diagnose growth using stored answers and live queries"]
    Hypothesis -->|"continue"| Properties["Check configured properties"]
    Growth -->|"continue"| Properties
    Load --> Properties
    Properties -->|"no model disagreement"| Oracle["Run configured equivalence tests"]
    Oracle -->|"no counterexample"| Stored["Compare with the job's observation tree"]
    Properties -->|"witness disagrees"| Recheck["Send again with other parameter classes"]
    Oracle -->|"test disagrees"| Recheck
    Stored -->|"trace disagrees"| Recheck
    Recheck -->|"no conflict"| Counterexample{"Counterexample"}
    Recheck -.->|"replay run"| OnRun
    Counterexample -->|"learn"| Build
    Counterexample -->|"verify"| Refuted["refuted"]
    Stored -->|"all configured checks pass"| Done["done or verified"]
    Preflight -->|"conflict"| Diagnose["Diagnose the conflict, with live replay when needed"]
    Growth -->|"counter or nesting confirmed"| Report["Refinement report"]
    Diagnose --> Report

    subgraph Answers["Answering input words"]
        Query{"Available answer"}
        Query -->|"cache hit"| Cached["Reuse observed outputs"]
        Query -->|"bound or terminal inference"| Synthetic["Supply virtual outputs"]
        Query -->|"live work or audit"| Live["Reset, execute, map, and store the trace"]
        Live --> OnRun["Check the new run"]
        Synthetic -->|"new bounded output"| OnRun
    end
    Build -.-> Query
    Growth -.-> Query
    Properties -.-> Query
    Oracle -.-> Query
    Isolation -.->|"runs made one at a time"| OnRun
    OnRun -->|"conflict"| Diagnose
    OnRun -->|"terminal or output-budget violation"| Report
    Preflight -->|"terminal or output-budget violation"| Report
    Hypothesis -->|"state limit exceeded"| Report
```

| Stage | When | Evidence and result |
|---|---|---|
| Preflight | Once, at startup | Project stored traces to the alphabet and bounds, then check consistency, terminal declarations, and output variety. A conflict can lead to live diagnosis before the learner's first membership query. |
| Worker isolation | When more than one worker is requested | Start workers and reuse a compatible isolation result or compare sequential and concurrent runs. Each sequential run enters the job's evidence through the on-run checks as it is made, so a conflict stops the job before the concurrent runs. Concurrent runs that match are accepted for later jobs. On isolation failure, fall back to one worker and keep the sequential evidence. |
| Membership | When KV or L# builds or refines a hypothesis | Ordinary membership queries can use AALpy's cache and the observation tree. Adaptive queries can use the tree or reset and run live. Bounds and terminal declarations may supply synthetic outputs. |
| On run | During membership, worker isolation, and checks that obtain new observations | Check consistency, terminal declarations, and output variety as runs enter the tree. Some cached bounded answers also go through the output-budget check. |
| Hypothesis and growth | On each new learned hypothesis | Snapshot the model and inspect its state count and growing chains. The state budget is checked before optional growth confirmation, which can reuse traces or query the SUL. |
| Properties | Before the equivalence tests, when configured | Find a witness on the model. Compare it with an exact stored answer or a live run. A mismatch is a counterexample. Agreement confirms the violation and checking continues. |
| Equivalence | After property checks | Compare scenario or random-W outputs using cached or live answers. Combined mode runs scenarios, scenario-seeded walks, then random-W. Live work can run in parallel. Comparisons consume results in test order. |
| Stored traces | After the oracle returns without a counterexample | Compare the hypothesis with the observation tree, without queries. A disagreement supplies a counterexample. |
| Conflict diagnosis | When evidence contains a conflict | Classify differences in input classes or, when needed, replay the concrete inputs from reset. A parallel conflict can trigger sequential confirmation. These live runs count even if preflight found the conflict. |

Every counterexample, from a property witness, an equivalence test or the stored traces, is sent once more before
it reaches the learner: each input that stands for several parameter classes gets another class than the run that
answered it, and the replay runs the whole word, past a terminal output too. Inputs the bounds block are not sent.
A conflict stops the job with a refinement report. The counterexample still reaches the learner or refutes a
verification model if the project budget prevents that replay from finishing.

`job_status` counts persisted live runs in `system_queries`, including isolation and diagnostic queries, failed
resets, and interrupted runs that had already started. `reused_from_store` counts used observation-tree answers.
`synthetic_steps` counts outputs supplied by bounds or terminal inference. A single answer can reuse a stored
prefix and synthesize the rest. AALpy's own membership cache can answer calls before they reach these counters.

The `model_status.oracle_comparisons` fields show completed and passed oracle comparisons for the latest snapshot
and an approximate plan. A completed comparison either matches the entire test or finds a differing prefix.
Parallel work can finish even when an earlier test interrupts the batch. Results beyond that interruption do not
count as passed comparisons. The timeout heuristic uses the passed comparisons and runs the stored-traces check on the latest hypothesis,
without queries and outside any phase. The deadline is checked at query and step boundaries.

`job_status(verbose=true)` also shows `system_runs_by_purpose` and the check outcomes for recent rounds in
`checks_per_round`. Use `job_status(include_phases=true)` to also see the timing and costs of completed phases
from setup and the latest five rounds. For older jobs, the portion of the saved totals that cannot be attributed
to individual runs appears under `unattributed`. Cached-only verification is marked in `verification` when it
used stored evidence and made zero live queries, including during setup.

## After a job

```mermaid
flowchart TD
    Status["job_status and model_status"] -->|"snapshot available"| Read["get_hypothesis or query_model"]
    Status -->|"eligible for verification"| Verify["start_learning with verify"]
    Verify -->|"verified or refuted"| Status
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
error appears in `errors` with run IDs for inspecting raw observations before adjusting the mapper.

A confirmed property violation or nondeterministic outcome can already be reproduced by the time the job reports
it. Fuzzing can also reproduce a candidate during confirmation. Replay uses each expected run's saved adapter,
mapper, input groups, and concrete values where available. A reproduced candidate can be recorded directly. An
unresolved candidate can be recorded as a question.
