# How learning works

The system under learning (SUL) is the API, protocol implementation, or CLI that Otchri observes. The AI agent
writes the adapter and mapper, loads them into Otchri through MCP, and starts learning jobs. A job learns a Mealy
machine with AALpy (KV or L#) and runs Otchri's checks at fixed stages of every round.

## Overview

```mermaid
stateDiagram-v2
    state "Before learning, build the abstraction" as Before
    state "Learning job" as Job
    state "Stopped with a refinement report" as Report
    state "After learning, analyse the model" as After

    [*] --> Before
    Before --> Job: start_learning
    Job --> Report: A check stops the job
    Job --> [*]: stop_job, or a failure
    Report --> Before: Fix the adapter, mapper, input groups or bounds
    Job --> After: done, or time_limit with the latest hypothesis
    After --> Job: verify, or learn again after a refuted model
    After --> Before: Learn another feature or implementation
    After --> [*]: Findings recorded
```

## Before learning

Nothing here learns a model. Every word the agent runs is stored as a trace, and later jobs reuse those traces.

```mermaid
stateDiagram-v2
    state "guide (workflow, adapter and mapper contracts)" as Guide
    state "load_adapter (inputs and parameter classes, validated on load)" as Adapter
    state "set_mapper (raw observation to output symbol, terminal outputs)" as Mapper
    state "run_word and probe (volatile fields, behaviour per parameter class)" as Probe
    state "input_groups (split or merge parameter classes)" as Groups
    state "propose_scenarios (risky input words for the equivalence oracle)" as Scenarios
    state "Choose the feature alphabet, properties, limits and bounds" as Plan

    [*] --> Guide
    Guide --> Adapter
    Adapter --> Mapper
    Mapper --> Probe
    Probe --> Mapper: Noise reached the symbols
    Probe --> Groups: A class behaves differently
    Groups --> Probe
    Probe --> Scenarios
    Scenarios --> Plan
    Plan --> [*]
```

`set_mapper` maps all stored traces again and reports the conflicts they show. With a stored adapter version, a
changed adapter inherits the old traces only when it behaves the same.

## During a learning job

A round builds a hypothesis, then checks it. The first counterexample sends the learner back to build a larger one.
Every query passes through AALpy's cache, then through Otchri's observation tree, and only goes to the SUL when
neither knows the answer.

```mermaid
stateDiagram-v2
    state "Preflight (stored traces)" as Preflight
    state "Build the hypothesis (KV or L#)" as Build {
        state "Answer from the AALpy cache or the observation tree" as Cached
        state "Answer (bounded) for an input past its bound" as Bounded
        state "Reset the SUL, send concrete inputs, map each response" as Live
        state "On run (new trace)" as OnRun
        [*] --> Cached: Membership query
        Cached --> [*]: Known word
        Cached --> Bounded: Bounded input
        Bounded --> OnRun
        Cached --> Live: Unknown word
        Live --> OnRun: Trace stored
        OnRun --> [*]
    }
    state "On hypothesis (model only)" as OnHyp
    state "Confirm the count on the SUL (diagnose growth)" as Growth
    state "Equivalence (on the SUL)" as Eq {
        state "Properties, each violating word run on the SUL" as Props
        state "Equivalence tests (scenarios, random-W walks, parallel workers)" as Tests
        [*] --> Props
        Props --> Tests: None violated, or the violation is confirmed and reported
        Tests --> [*]
    }
    state "Post-equivalence (stored traces, no queries)" as Stored
    state "Stop with a report" as Stop

    [*] --> Preflight
    Preflight --> Build
    Preflight --> Stop: Stored traces disagree, break a terminal output, or have too many outputs
    Build --> OnHyp
    Build --> Stop: Conflict, terminal output broken, or too many outputs
    OnHyp --> Stop: More states than max_states
    OnHyp --> Growth: A pump chain grew in the last 3 hypotheses
    Growth --> Stop: Counter or stack confirmed (unbounded_state)
    Growth --> Eq: Not confirmed
    OnHyp --> Eq
    Eq --> Build: Counterexample (property word or test)
    Eq --> Stored: No counterexample
    Stored --> Build: A stored trace disagrees
    Stored --> [*]: done
    Stop --> [*]
```

A conflict means the same abstract word gave two different outputs. Before the job reports it, Otchri replays the
word from reset. If the outputs differ only in values that change on every run, such as ids or timestamps, the
report leans to modelling, and the mapper or adapter needs a fix. If the SUL chooses between a few recurring outcomes
for the same concrete inputs, the report leans to the system, and the conflict becomes a finding candidate.

| Stage | When | Checks |
|---|---|---|
| Preflight | once, before the first query | stored traces agree with each other, stop at terminal outputs, and fit the output budget |
| On run | every new answer from the SUL | the same three, on the new run |
| On hypothesis | every hypothesis, from the model alone | state budget; a pump chain that kept growing is confirmed on the SUL as a counter or stack |
| Equivalence | every hypothesis, on the SUL | properties, then the equivalence tests; the first counterexample ends the round |
| Post-equivalence | a hypothesis that passed | the stored traces, without queries |

The checks live in `otchri/learning/checks/`, one module per stage group. `job_status(verbose=true)` shows what
each check did in the latest rounds. A job stopped by a check ends `needs_refinement` with a report: its cause, the
evidence (words and run ids), and what to change. A job that reaches `limits.time_limit_s` ends `time_limit` with
its latest hypothesis, and says whether that hypothesis passed enough tests to be likely final.

## After learning

Only `fuzz_values`, `run_word` and `verify` send queries. The rest reads the model.

```mermaid
stateDiagram-v2
    state "job_status (property verdicts, merge candidates, suspicious, candidates, next_tools)" as Status
    state "start_learning(verify=job_id) runs only the equivalence stages" as Verify
    state "Read the model (get_hypothesis, query_model)" as Read
    state "check_model (never, requires, absent_after, suspicious, same_state, equivalent)" as Check
    state "fuzz_values (values outside the parameter classes, from every state)" as Fuzz
    state "Finding candidate" as Candidate
    state "run_word(candidate=...) replays it with the same concrete values" as Replay
    state "record_finding(candidate_id=...)" as Record

    [*] --> Status
    Status --> Verify
    Verify --> Status: verified
    Verify --> [*]: refuted, learn again from the stored counterexample
    Status --> Read
    Read --> Check
    Status --> Candidate: Property violated while learning
    Check --> Candidate: Witness word
    Status --> Fuzz
    Fuzz --> Candidate: New output or error
    Candidate --> Replay
    Replay --> Record: reproduced
    Replay --> Candidate: not reproduced, check reset and abstraction
    Record --> [*]
```

A property violation confirmed during learning is a reproduced candidate already. Every other candidate is open
until a replay reproduces it, and only a reproduced candidate can be recorded as a finding. An unresolved one can
be recorded as a question. `check_model(kind='equivalent')` compares two jobs, for example two implementations,
and each witness word replays on both adapter versions.
