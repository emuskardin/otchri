# How learning works

The system under learning (SUL) is the API, protocol implementation, or CLI Otchri observes. An input mapper translates
abstract inputs into concrete actions. An output mapper turns observations into output symbols. Otchri uses AALpy's KV or
L# algorithm to learn a Mealy machine, then can check a saved model in a verification experiment.

These words have one meaning each, in this document, the guide, the tools and the code:

| Term | Meaning |
|---|---|
| Abstraction | The input mapper, the output mapper and the input groups the agent wrote |
| Experiment | One attempt to learn a model with exactly one abstraction, or to verify a finished one |
| Learning round | One hypothesis of AALpy and its tests. An experiment has as many as AALpy needs. |
| Query | One word on the SUL: a sequence of steps from reset |
| Step | One input and its output |
| Suspected bug | Something the SUL did that may be a bug: a word and the outputs the SUL gave. For a difference between implementations, the word with the outputs of each. |
| Category | What the agent decided a suspected bug is, for example a bug or an underspecification |

AALpy refines its hypothesis within an experiment, once per learning round. The agent refines the abstraction between
experiments: a conflict or too many outputs ends the experiment with a report, and the changed abstraction gets a new
one. Learning one feature often takes several:

```
feature "upload"
  experiment 1: learning rounds 1 to 2   a conflict: the agent splits an input
  experiment 2: learning rounds 1 to 3   too many outputs: the agent changes the output mapper
  experiment 3: learning rounds 1 to 4   AALpy returns a model, but a stored trace contradicts it: AALpy learns again
                learning rounds 5 to 6   the model passes all checks: done
```

## Overview

The goal is to find bugs in a system that can only be observed from outside. The agent describes how to talk to it,
Otchri learns a model of what it does, and the model shows where to look for bugs. For one feature, that goes through
three stages:

```mermaid
flowchart TD
    subgraph Before["Before learning: the agent writes the abstraction"]
        Write["Write the input mapper (what to send) and the output mapper (what to keep of each answer)"]
        Write --> Try{"Try some words on the SUL: do the answers make sense?"}
        Try -->|"no: fix the input mapper, the output mapper or the input groups"| Write
    end
    subgraph During["During an experiment: AALpy learns, Otchri watches and checks"]
        Learn["AALpy queries the SUL and builds a model"]
        Learn --> Check{"Is the model right about the stored traces, the scenarios and every broken property it shows?"}
        Check -->|"no: AALpy learns on from that word"| Learn
    end
    subgraph After["After learning: the model is used to find bugs"]
        Find["Find: search the models for broken requirements and for differences between implementations"]
        Find --> Confirm{"Confirm: does the SUL do what the model predicts?"}
        Confirm -->|"yes: a suspected bug"| Judge["Judge: the agent decides with the specification"]
    end
    Try -->|"yes: start_learning"| Learn
    Learn -->|"the abstraction does not work: Otchri stops with a report"| Write
    Check -->|"yes: done"| Find
    Confirm -->|"no: the model is wrong"| Learn
    Judge -->|"the abstraction caused it"| Write
    Judge --> Bugs(["The bugs of this feature"])
```

1. **[Before learning](#before-learning).** The agent decides which inputs the model has and what counts as the same
   answer. This is the part that needs judgment, and the first version is rarely right.
2. **[During an experiment](#during-an-experiment).** AALpy chooses the queries and builds the model. Otchri answers
   from stored traces what it can, sends the rest to the SUL, and stops the experiment when a query shows that no model
   can be learned with this abstraction: the same word gives two outputs, or the states or outputs do not stop growing.
3. **[After learning](#after-learning).** The model is a prediction. Otchri searches all of it, sends what it finds to
   the SUL, and keeps only what the SUL really does. The agent judges each of these against the specification.

Going back is normal. Every query is stored, so a new experiment after a change of the output mapper or the input groups
starts with the answers of the earlier ones. Traces of an earlier input mapper version are reused only on request
(`same_as`), after a comparison. The status an experiment ends with says where to go next:

| Status | What happened | Next |
|---|---|---|
| `done` | The model passed all checks | After learning |
| `needs_refinement` | The abstraction does not work, or a limit was reached. The report says why. | Before learning: change what the report names |
| `time_limit` | Time ran out. The latest hypothesis can be inspected, and used when it is marked `likely_final`. | After learning if it is, otherwise learn again with more time |
| `verified` | More tests found nothing wrong with a finished model | After learning |
| `refuted` | More tests found a word that a finished model gets wrong | Learn again: the word is stored. If the target changed, load the input mapper as a new version first, without `same_as`. |
| `not_tested` | A verification that sent no query to the SUL | Verify again when the target may have changed |
| `stopped`, `failed`, `interrupted` | The agent or the budget stopped it, something broke, or the server restarted | Read `experiment_status`, then learn again |

`start_learning(input_mappers=[...])` runs one experiment per input mapper in sequence, each loaded like `set_input_mapper`, and
stops at the first experiment that ends other than `done` or `time_limit`. `stop_experiment` ends an experiment or batch
as `stopped`. When the project budget (`set_budget`) is used up, the experiment ends as `stopped` too. After a server
restart the experiments of a batch are restored, the batch itself is not.

A stopped, refuted or interrupted experiment can still have an inspectable hypothesis, and its states can be labelled;
only a running experiment refuses labels. `experiment_status.model_status` distinguishes
inspection from eligibility as a verification source and completion of the configured checks. A timeout can make a
snapshot eligible when enough oracle comparisons passed and the observation tree agrees with it. Its checks are
still marked incomplete.

## Before learning

```mermaid
flowchart TD
    input_mapper["set_input_mapper: run every input once"] --> output_mapper["set_output_mapper: turn raw outputs into symbols"]
    output_mapper --> Try["query_sul and probe: try longer and repeated words"]
    Try --> Signs{"What do the replies and observations show?"}
    Signs -->|"an input fails, or reset leaves state behind"| input_mapper
    Signs -->|"the output mapper fails, keeps a value that changes in every query, or declares a wrong terminal output"| output_mapper
    Signs -->|"parameter classes of one input behave differently"| Groups["input_partitioning: split the input"]
    Groups --> Try
    Signs -->|"none of these"| Plan["Choose alphabet, properties, limits and bounds; optionally propose_scenarios"]
    Plan --> Start(["start_learning: continues in During an experiment"])
```

The input mapper turns each abstract input into real actions, and the output mapper turns each raw output into a
symbol. The input mapper comes first because the output mapper uses its raw outputs. You can update either one
independently.

| What shows | Where | Fix |
|---|---|---|
| An input fails | `validation.failed` in the reply of `set_input_mapper`; `status: error` in `query_sul` | The input mapper |
| `reset` leaves state behind | A word answers differently after a query that changed the state: `conflicts` in `observations`. Repeats in one `probe(kind='volatility')` can all agree, since they start from the same leftover state. | `reset` in the input mapper |
| The output mapper fails on an output | `error` in the reply of `set_output_mapper` | The output mapper |
| A value changes in every query | `output_mapper_stable: false` in `probe(kind='volatility')` | Drop the value in the output mapper |
| A trace goes on after a terminal output | `terminal.violations` in the reply of `set_output_mapper` and in `observations` | `TERMINAL` in the output mapper |
| Parameter classes behave differently | `conflicts`, often in the first reply of `set_output_mapper`, since every class was run once; `behaviour_classes` above 1 in `probe(kind='params')` | `input_partitioning(split=...)` |

**When to stop.** Start learning when no input fails, `observations` shows no conflicts and no terminal violations, and
`output_mapper_stable` is true. This covers only the words tried. Learning tries many more, and an experiment that ends
`needs_refinement` leads back here with a report (see [Overview](#overview)).

Otchri does not enforce this. `start_learning` refuses only a missing input mapper or output mapper, an output mapper that fails on a stored
output, invalid options, and a start while another experiment runs. The [abstraction check](#before-aalpy-starts) then
stops the experiment on stored conflicts, terminal violations or more outputs than `limits.max_outputs`. While an
experiment runs, the input mapper, output mapper and input groups cannot change.

Nothing reports an output mapper that is too coarse: it causes no conflict, only a small model, so compare its symbols with the
specification. It also hides differences between classes, because `probe(kind='params')` compares them through the
output mapper: probe them again after making the output mapper finer.

Both `@action` and `@action()` register methods with default input metadata. By default, `set_input_mapper` runs
each concrete input from reset to validate it. `set_input_mapper(same_as=...)` can
reuse earlier input mapper evidence after comparing a replay sample; when it is refused, the input mapper is still loaded,
without that evidence. A comparison or validation that cannot finish (the project budget, an output mapper that fails) is
reported in the result, with the input mapper loaded; evidence reused before stays.
Mapped comparisons scope reuse to the output mapper, while raw-verified traces can remain eligible
under other output mappers. An input mapper can also limit reuse to a prefix. Each input mapper version keeps its own input groups:
loading it again restores them, and a version loaded for the first time starts from the groups of `same_as` or of
the input mapper it replaces. An existing version in an older project takes its initial groups from the project's
legacy partition, fitted to that version's inputs.
`set_output_mapper` and `input_partitioning` re-abstract eligible stored observations without querying the SUL. Pass
`probe(kind='params')`'s `suggested_groups` directly to `input_partitioning(split=..., groups=...)`. A malformed
group request returns a validation error before it changes the partition. `input_partitioning(merge=...)` joins groups
again, for example those a finished experiment lists in `merge_candidates` because they behaved alike. Successful
validation and probing queries can seed the experiment. Raw observations and failed queries remain available for
inspection.

## During an experiment

AALpy does the learning: `run_KV` or `run_Lsharp` with AALpy's own random-W oracle. When AALpy returns a model, Otchri
checks it. When a query shows a problem that learning cannot solve, Otchri ends the experiment with a report, and you
change the abstraction or the settings.

| AALpy gets | What it uses it for |
|---|---|
| The system (`RecordingSUL`) | To get the outputs of an input word: from a stored trace if there is one, otherwise from a live query (see [Answering a word](#answering-a-word)) |
| A callback (`on_hypothesis`) | To hand over each new hypothesis before it is tested. Otchri saves it and checks its size and growth |
| An equivalence oracle (`RequiredThenRandomEqOracle`) | To test each hypothesis. It is AALpy's `RandomWMethodEqOracle`, with AALpy's `ProvidedSequencesOracleWrapper` to run chosen words first and AALpy's `ParallelOracleWrapper` to use several workers |

### Before AALpy starts

Two checks run before AALpy is called. The first reads stored traces only, the second runs words on the system:

- **Do the stored traces fit the abstraction?** (the abstraction check, phase `abstraction_check`) Traces from probing
  and from earlier experiments count as evidence, so the experiment first reads those within its alphabet and bounds,
  under the current output mapper and input groups. It stops if one input word has two different outputs, if an output declared
  terminal is followed by another, or if there are more distinct outputs than `limits.max_outputs`. The reply of
  `start_learning` already counts the conflicts, in `stored_conflicts`.
- **Do parallel workers disturb each other?** (phase `worker_isolation`, only when `oracle.workers` is above 1)
  Tests can run on several copies of the input mapper at once. If the copies share a directory, an account or a server, one
  changes what another sees. AALpy's `verify_parallelization` runs five random words of `oracle.walk_len` inputs: on
  one copy at a time, on all copies at once, and on one copy while another runs in between. That takes
  `2 * workers + 2` queries per word. If the outputs of a word are always the same, the tests run in parallel, the
  queries become evidence, and later experiments with the same input mapper, output mapper, input groups, alphabet, bounds and walk
  length skip the check. If not, the queries are discarded and the experiment goes on with one worker.

### The loop

```mermaid
flowchart TD
    subgraph Call["Inside AALpy"]
        Build["Ask for the outputs of the input words it needs and build a hypothesis"]
        Build --> Size{"Otchri's callback: is the hypothesis too large, or does the system count without bound?"}
        Size -->|"no"| Test{"Random-W tests: does the system answer one differently than the hypothesis?"}
        Test -->|"yes, a counterexample"| Build
    end
    Test -->|"no: AALpy returns the hypothesis as the model"| Check{"Otchri: is the model wrong about a stored trace, a scenario or a property?"}
    Check -->|"yes: AALpy learns again and tests that word first"| Build
    Check -->|"no"| Done(["done"])
    Size -->|"yes"| Report(["needs_refinement: see Why an experiment stops"])
    Build -->|"a query conflicts"| Report
    Test -->|"a query conflicts"| Report
    Check -->|"a query conflicts"| Report
```

One hypothesis is a learning round. "A query conflicts" means that a new query contradicts an earlier one, goes on after
an output declared terminal, or brings more distinct outputs than `limits.max_outputs`.

- **Building** (phase `membership`). The name comes from learning theory: a membership query asks the system for the
  outputs of one input word. AALpy sends as many as it needs for the next hypothesis, as ordinary or adaptive queries.
- **Size and growth** (phase `hypothesis`, and `diagnose` while a suspected counter runs on the system). A hypothesis
  with more than `limits.max_states` states stops the experiment. So does a counter or a nesting: an input sequence
  whose repetition reached more states in each of the last `checks.counter_rounds` hypotheses (default 3), confirmed on
  the system with at most `checks.counter_queries` words (default 300, as in `diagnose_growth`). It is confirmed when
  the system tells every repetition from the next one, well beyond the hypothesis, and the last one from all earlier
  ones. If the last one behaves like an earlier one, the sequence runs in a cycle (`periodic`) and learning goes on.
  `diagnose_growth` makes the same check on request, or only reads the hypothesis with `confirm=false`.
- **Testing** (phase `equivalence`). AALpy cannot tell on its own that a hypothesis is incomplete, so its random-W
  oracle tests it: go to a state, take a random walk, then send inputs that tell states apart. Each access word gets
  `oracle.walks_per_state` walks in the whole experiment. With several workers a batch of tests runs at once, and the
  first failed test in the order they were drawn is the counterexample. If a query of the batch conflicts, the
  experiment reports the conflict, also when another worker failed or reached a limit. The words of earlier
  counterexamples run first.
- **Checking the model** (phases `stored_traces`, `equivalence` for the scenarios, and `properties`). See the next part.

**When it stops.** The experiment ends `done` when the model passes these checks, and `needs_refinement` for the reasons
on the arrows to it. The time limit, the project budget and `stop_experiment` can end it earlier. `done` does not prove
the model: the tests are a sample, so [verify](#verifying-a-model) it with more.

### Checking the finished model

When AALpy returns a model, Otchri compares it with what else is known, the cheapest first:

1. **Stored traces.** Compare the model with every stored trace, without queries. AALpy knows only the words it asked
   for, so a word from `query_sul` or an earlier experiment can contradict its model unnoticed.
2. **Scenarios**, unless `oracle.kind` is `random_w`. The proposed scenarios run on the system, or are answered by
   stored traces, and are compared with the model. A scenario that names parameter classes always runs with them, past
   a terminal output too.
3. **Properties**, when `checks.properties` has any. Take every place (a state and an input) where the model violates
   one, with a shortest word for each, and get the system's answer from a stored trace or a live query. If the system
   answers one of them differently, the model is wrong, and the next model is checked from the start. If it answers all
   as predicted, each violation is a [suspected bug](#after-learning) of its own. When the time or the budget runs out
   halfway, those confirmed so far are kept.

A word the model gets wrong is a counterexample: AALpy learns again and tests that word first. It starts from an empty
model, but the stored traces answer what it asked before, and the counterexamples found so far are tested first, so
this costs few new queries.

An input can stand for several parameter classes, and a counterexample may hold only for the class that was sent. So
Otchri sends each counterexample with such an input once more, with other classes, before AALpy gets it. The replay
runs the whole word, past a terminal output too, without inputs that the bounds block. If the outputs differ, the
experiment stops with a conflict, and the diagnosis says whether the classes are the cause. If the project budget
prevents the replay, the counterexample counts as it is.

### Verifying a model

`start_learning(verify=experiment_id)` tests a saved model and learns nothing. It runs the checks from [Before AALpy
starts](#before-aalpy-starts), loads the model (phase `load_model`), and checks it as above. The random-W tests run
together with the scenarios.

| Result | Status |
|---|---|
| A counterexample | `refuted`. It is stored, so the next learning experiment starts from it |
| None found | `verified` |
| None found, and no live query counted | `not_tested`: the stored traces can be older than a change of the target |

Otchri first loads the input mapper version the model was learned with, from its saved source, and it stays loaded. When that
is another one than before, `input_mapper_loaded` in the reply says so, for a batch when it has ended. The output mapper and the input
groups must still be those of the model's experiment. `verify=[...]` takes several experiments and runs
them as a batch, those of one input mapper version together. When one of them cannot be verified, for example because its
input groups changed or `oracle.kind` needs scenarios and none fits its inputs, nothing starts. The batch goes on after a
refuted model, and ends early only when an experiment is stopped (by a call, or because the budget is used up) or does
not start.

A verify experiment uses the saved model's alphabet and bounds, so omit `checks.bounds`; a different bound needs a new
learning experiment. `limits.max_states` and `limits.max_outputs` are those of the saved model's experiment unless you
give others. Leave out `oracle.seed` as well. A learning experiment then uses seed 1, so that a repeated
experiment finds its tests in the store, and a verify experiment uses the smallest seed that no experiment of the
project has used, so that its tests are new.

### Answering a word

```mermaid
flowchart TD
    Word["A word from any stage"] --> Known{"Is the answer known?"}
    Known -->|"in the observation tree"| Reuse["Reuse the stored outputs"]
    Known -->|"blocked by a bound, or past a terminal output"| Infer["Supply the outputs without a query"]
    Known -->|"no"| Live["Reset, execute, map, and store the trace"]
    Live --> OnRun["On query: check the new trace"]
```

A live query is AALpy's `SUL.query` or `SUL.adaptive_query` on `RecordingSUL`: `pre` resets the input mapper, `step` sends
one input and maps its output, `post` stores the trace. Ordinary membership queries can also be answered by AALpy's own
cache, before they reach the observation tree. Adaptive queries use the tree when it knows every answer, and otherwise
reset and run live, past a terminal output too. One answer can reuse a stored prefix and infer the rest.

The on-query checks see every new trace as it enters the tree: consistency, terminal declarations, and output variety.
The first output that a bound supplies counts towards the output budget too. One in `checks.terminal_audit_every`
queries cut at a terminal output (default 20) runs to the end to check the terminal declaration.

### Why an experiment stops

A refinement report names what the evidence shows:

| Report `kind` | Found by | Meaning |
|---|---|---|
| `conflict` or `interference` | Abstraction check, on query | One abstract word gave two different outputs. Diagnosed below. |
| `terminal_violation` | Abstraction check, on query | An output declared terminal was followed by another output. |
| `output_variety` | Abstraction check, on query | More distinct outputs than `limits.max_outputs`. |
| `state_budget` | Hypothesis | More states than `limits.max_states`. |
| `unbounded_state` | Growth | The SUL counts or nests without a bound. |

A conflict is diagnosed by replaying its queries alone, from reset, with their own concrete inputs, six times per
concrete word:

```mermaid
flowchart TD
    Conflict["One abstract word, two outputs"] --> Replay["Replay the conflicting queries alone"]
    Replay -->|"each query repeats its outputs"| Input["input: the classes behave differently"]
    Replay -->|"the replays disagree"| Varies["nondeterministic: the system, or a modelling problem"]
    Replay -->|"the replays agree, against a query"| Odd{"How was that query made?"}
    Odd -->|"next to other workers"| Workers["interference"]
    Odd -->|"by an earlier input mapper"| Inherited["inherited_evidence_mismatch"]
    Odd -->|"alone, by this input mapper"| Once["not_reproduced"]
```

- Queries that sent the same inputs are one word. Queries that drew different input classes are two words, replayed one
  after the other, a query made next to other workers first: the classes are the cause only when both queries repeat
  their outputs, and the first query that does not decides the diagnosis.
- For `input`, the two queries can differ in the classes of many steps. Queries that mix the classes of both, half of the
  differing steps at a time, find one step whose class alone changes the outputs: 3 queries for 8 steps. The report names
  it in `deciding_class`, with the two queries that show it. Another input can matter too; learning again then reports it.
  If these queries are cut short, `deciding_class` lists the steps that are left, and the cause stays `input`.
- `interference` discards every query the experiment made in parallel. `not_reproduced` sets the one query aside, and
  `inherited_evidence_mismatch` stops reusing it. Two queries made alone that both fail to recur are reported as
  `nondeterministic`.
- Stored queries can be older than a change of the target. An experiment sets aside only one of them, so after
  `not_reproduced` for a query from before the experiment, `inherited_evidence_mismatch`, or a refuted model, the report
  names the way on: load the input mapper as a new version (a changed file or config, without `same_as`), which starts
  without those queries.
- If the replays cannot finish (an error, the project budget, a stopped experiment, its time limit), the cause stays
  open and both queries remain evidence. `determinism_check.replays_stopped` says why. The report keeps `cause: input`,
  and how to split, only while no replay contradicts the classes.
- The experiment's parallel queries stay out of the evidence when a conflicting query was made next to other workers and
  its replays did not finish, or were never made because the other query decided the diagnosis (`not_replayed`).
- These live queries count even if the abstraction check found the conflict.

### Counters and progress

`experiment_status` counts persisted live queries in `system_queries`, including isolation and diagnostic queries,
failed resets, and interrupted queries that had already started. `reused_from_store` counts used observation-tree
answers. `synthetic_steps` counts outputs supplied by bounds or terminal inference. Calls that AALpy's own cache answers
reach none of these counters.

The `model_status.oracle_comparisons` fields show completed and passed oracle comparisons for the latest snapshot
and the plan. A completed comparison either matches the entire test or finds a differing prefix.
A batch of parallel tests counts once all of them have finished: when the time limit or a conflict interrupts it, none
of its tests counts as compared, although the finished queries are stored. At a time limit the latest hypothesis is
likely final when it passed at least `limits.likely_final_factor` (default 2) times the tests any earlier learning round
needed for its counterexample, and at least `limits.likely_final_min_tests` (default 20), or when the time ran out
during the properties, after every test had passed. It is then compared with the stored traces once more, without
queries and outside any phase, since that check otherwise comes only after AALpy has finished. The
deadline is checked at query and step boundaries. It counts time the machine runs: sleep does not use it up.

`experiment_status(verbose=true)` also shows `system_queries_by_purpose` and the check outcomes for recent learning
rounds in `checks_per_learning_round`. Use `experiment_status(include_phases=true)` to also see the timing and costs of completed
phases from setup and the latest five learning rounds. For older experiments, the portion of the saved totals that
cannot be attributed to individual queries appears under `unattributed`. A verification that made no live query ends
`not_tested`, also when only a failed isolation check did, since its queries are discarded;
`verification.stored_evidence_only` says whether stored evidence answered it. Experiments recorded before that status
existed keep `verified`.

## After learning

The models are learned. This stage finds the bugs, which is what the models are for. It is complete rather than fast:
every place where a check finds something is counted, sent with its own word, and judged by itself. Nothing is sampled,
merged or judged along with another one. The one exception is counted too: a comparison does not list places behind an
earlier difference that only repeat answers.

```mermaid
flowchart TD
    Verify["Test the models with more queries: start_learning(verify=...)"] --> Find
    subgraph Find["1. Find: the agent asks, Otchri searches the whole model"]
        Spec["check_model: where does the model break a requirement of the specification?"]
        Compare["compare_models: where do the implementations answer differently?"]
    end
    Spec -->|"every place, with a word and the predicted outputs"| Confirm{"2. Confirm: Otchri sends the word. Does the SUL answer as predicted?"}
    Compare -->|"every place, with a word and the predicted outputs"| Confirm
    Queries["Queries the SUL answered already: fuzz_values, and those of an experiment"] -->|"some show a suspected bug, see below"| Saved
    Confirm -->|"yes"| Saved["Saved as a suspected bug"]
    Confirm -->|"no, never"| Wrong["model_error: the model is wrong, and the word is a counterexample"]
    Wrong -->|"learn again"| Again(["start_learning: continues in During an experiment"])
    Saved --> Judge["3. Judge: the agent gives it a category, using the specification"]
    Judge -->|"to_judge is not 0: repeat the check"| Find
```

Fuzzing and learning do not need the Confirm step, because the SUL has answered before anything is reported. Not every
answer is a suspected bug:

```mermaid
flowchart TD
    Fuzz["fuzz_values, optional: send a value outside the declared classes"] --> Expected{"Does the SUL answer as the model predicts for the class the value replaces?"}
    Expected -->|"yes"| Nothing(["Nothing to judge"])
    Expected -->|"no, or it fails on the value"| Saved["Saved as a suspected bug"]
    Expected -->|"the input mapper's own code or the output mapper fails"| Fix(["Not a bug of the SUL: fix the input mapper or the output mapper"])
    Property["During an experiment: the model breaks a property"] --> Breaks{"Does the SUL break it too?"}
    Breaks -->|"yes"| Saved
    Breaks -->|"no"| Relearn(["The model is wrong: AALpy learns on in the same experiment"])
    Conflict["During an experiment: the same inputs gave different outputs"] --> Replays{"Do replays show that the SUL itself varies?"}
    Replays -->|"yes"| Saved
    Replays -->|"no, or it stays unclear"| Report(["A refinement report says what to do"])
```

**When to stop.** All of these hold:

- every model is `verified` with more tests than it was learned with;
- every requirement of the specification is checked, and all implementations are compared, each with `to_judge: 0`;
- every suspected bug has a category (no `to_judge` in `project_summary`).

**What stays a sample.** The checks are complete on the model, not on the system. A model can miss a state, since it was
learned from a finite number of tests, and a bug behind a missing state is not found. [Verify](#verifying-a-model) each
model first, with more and longer walks. Fuzzed values are a sample too: nobody can send all values.

### 1. Find

| Tool | Finds |
|---|---|
| `check_model` | Every state and input where a property is broken (`never`, `requires`, `absent_after`). Also every state in which an input reports an error and changes the state all the same, or leaves a different state when repeated (`suspicious`), and everything that differs after two histories that should end in the same state (`same_state`) |
| `compare_models` | Every input that two implementations answer differently, in every combination of their states. Those that only repeat answers after an earlier difference are counted, not listed |
| `fuzz_values` | Values outside the declared classes that no class's prediction matches, or that behave like another class |

These need a model. `get_hypothesis` and `query_model` read one without a query. A model whose experiment did not finish
its checks is named in `provisional`: it is wrong more often.

**Places.** A place is a state and an input (for a property, also whether its target is forbidden there; for a
comparison, the states of all implementations). Each has a shortest word of its own. The result groups places that show
the same, for example the same input and outputs, only to be easier to read. A call sends and lists at most `limit`
places. `to_judge` counts all that have no category, listed or not, and `next` says how many are not listed: judge the
listed ones and repeat the call.

**Two histories.** `same_state` answers whether, for example, login and logout leave nothing behind. If they leave
something, it lists every input that is answered differently afterwards, since one difference can be harmless (the
cart is kept) and another a bug (paying still works). A `suspicious` place shows one example of what changed;
`same_state` with its `word` and `compare_with` as the histories shows all of it.

**Comparing implementations.** `compare_models` runs all models at once, from reset, on the shared inputs, through every
combination of states they reach together. For every two implementations it lists each input that they answer
differently in each combination of their two states. A place that only repeats what two implementations answer in the
same states, while a third is in another state, is left out.

- First come the differences between implementations that had answered alike until then.
- After them come those with `after_a_difference`: the word contains an earlier difference. They are often a consequence
  of it, but another bug can hide there, so they are to judge as well. Only those are listed that show a new answer (one
  implementation, in one state, to one input), since nearly every combination of states differs once the
  implementations have gone different ways. `only_repeat_answers` counts the rest: each of their answers is in a listed
  place, but not that combination. A place that cannot be sent does not count as showing its answers.
- An input that not all models have is not compared, and is named in `inputs_not_compared`.
- Models learned with different output mappers are named in `different_output_mappers`, since two symbols can be two names for one
  answer.

With many places, a smaller alphabet or two implementations at a time are easier to judge than one large comparison.

**Fuzzing.** `fuzz_values` sends each value from every state and then every suffix, also when an earlier suffix already
showed a deviation, and reports what each of them shows. Every word that deviates is a suspected bug of its own, cut
after the deviation when the rest is as expected, also those in groups beyond `limit`. When the project budget runs out
between two suffixes, what the test showed so far is saved, and the test is the next one to run. A value that the SUL
treats like another class (`other_class`) is one suspected bug for all words, since what is suspected is the class of
the value. Fuzzing applies the saved bounds to the access word, the fuzzed input and the suffix, and
`bounded_tests_skipped` counts tests whose fuzzed input would be blocked. Predictions use the inputs that reached the
system. An output mapper error appears in `errors` with query IDs for inspecting raw observations before adjusting the output mapper.
An error Python raised on a line of the input mapper file (not a `raise` or `assert` the input mapper wrote) says "the input mapper's
own code raised" and gives no suspected bug: the input mapper, not the target, failed on the value.

### 2. Confirm

A model is a prediction, so Otchri sends what it finds in one to the SUL before it reports it. Each word runs with the
input mapper version, the output mapper and the input groups its model was learned with, also after the project moved on. Bounds
that the experiment had block the same steps. Every listed place gets one result:

| Result | Meaning | What to do |
|---|---|---|
| `suspected_bug` | The SUL gave the predicted outputs. Saved with its queries. | Judge it |
| `model_error` | The SUL never gave them, in 6 tries with the same concrete inputs. Nothing is saved as a suspected bug, the queries are kept. | Learn again: the new experiment starts from the stored queries, and reports a conflict when the parameter classes of one input are the reason. If the target changed, load the input mapper as a new version |
| `not_confirmed` | The word could not be sent, or could not show anything: an experiment uses the SUL, the budget is used up, the input mapper failed, the bounds of two experiments block different steps, the models are from one input mapper version, or the implementations returned the same raw observations and only their output mappers differ | Remove the reason and check again |

- One matching query is enough. If the first one does not match, the word is sent again, up to 6 times in all. If only
  some of them match, the SUL does it only sometimes: `seen` says how often, for example "2 of 6 times". A query that
  matched counts also when the budget ends or the input mapper fails before the 6 tries are done.
- The last two stay in `to_judge`, so a check with a `model_error` or a `not_confirmed` place is not finished.
- The same behaviour is one suspected bug: the same word, outputs, input mapper version, output mapper and input groups, whatever
  the order in which the implementations or the two histories were named. When a later check finds it again it is not
  sent again, and it keeps its ID and category. One with the word of earlier ones but other outputs names them in
  `same_word_as`. Two `suspicious` places can have the same words with another input in question; they stay two.

`query_sul(suspected_bug=...)` sends a saved one again, for example after a fix, with the same concrete inputs and
fuzzed values. `matches` says whether the SUL still does it, and the counts in `seen` include it. A query that fails
before it can show it, for example because the target is down, says nothing: `matches` is null and nothing is counted.
When the SUL did not do it, later checks name it in `not_seen_last_time`, and `holds` is null when nothing else breaks
the property.

### 3. Judge

The specification decides, not Otchri and not the majority of the implementations. `judge_suspected_bug` gives one or
several suspected bugs a category and a reason:

| Category | Meaning | What follows |
|---|---|---|
| `bug` | The SUL does what the specification forbids | Report it, with the requirement |
| `underspecification` | The specification allows several behaviours, or does not say | Report the open choice |
| `intended` | The specification or the documentation describes it | Nothing |
| `abstraction_error` | The input mapper, the output mapper or the input groups made it up | Back to [Before learning](#before-learning) |
| `unclear` | Not decided yet | Say what is missing, and judge again later |

- A judgment holds for the suspected bugs it names and no others. `judged_alike` in a group names an earlier one per
  category that ends with the same input and outputs. That is a hint: the same answer can be right after one word and
  wrong after another.
- Judged places are not listed again, only counted in `judged`. When a property is broken in places that were judged
  otherwise than `bug`, `next` says so: they may have been judged against another requirement.
- One that shows the same bug as another gets `same_as` instead of a category, and follows the judgment of the other
  from then on. Judging again replaces the category and the reason.
- A bug that the agent found itself joins the list with the `query_id` of the query that shows it.

There is no other list: the bugs of a project are its suspected bugs with category `bug`, and `project_summary` names
them.

Projects from before version 0.2.0 had suspected bugs and findings in two lists. They are read once, when the project is
opened: a finding becomes a `bug`, a question `unclear`, and what was never seen on the SUL is left out. The old lists
stay in the store unchanged. Such projects can also have the categories `note` and `dismissed`.
