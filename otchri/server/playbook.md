# Otchri playbook

Learn one feature at a time with a small alphabet (about 4–8 inputs). Otchri learns a Mealy machine from
reset, with an output on each transition. The abstraction needs to expose finite-state behavior. Work only
on systems you are authorized to test. When resuming, call `project_summary` for existing jobs and findings.

The tools come in groups:

- **Guide**: `guide` (`workflow`: this text; `adapter`, `mapper`: the contracts).
- **Abstraction**, what learning sees: `set_input_adapter` (inputs, validated on load), `set_output_mapper` (outputs),
  `input_partitioning` (split or merge parameter classes), `probe` (evidence for those choices), `propose_scenarios`.
- **Evidence and project**: `run_word`, `runs`, `observations`, `project_summary`, `set_budget`,
  `record_finding`.
- **Learning jobs**: `start_learning`, `job_status`, `stop_job`, `diagnose_growth`.
- **Models**, no system queries except fuzzing: `get_hypothesis`, `query_model` (predict, path, distinguish),
  `check_model` (properties, suspicious, same_state, equivalent), `fuzz_values`.

What looks like a bug becomes a **finding candidate**: a `check_model` witness, a `fuzz_values` deviation or error,
a property violation confirmed while learning, or nondeterminism with `lean: system`. `run_word(candidate=id)`
replays it on the system (on every adapter version it names, with the same concrete inputs each time) and marks it
`reproduced` or `not_reproduced`; `record_finding(candidate_id=id)` records a reproduced one with its word, jobs and
runs. The same behaviour (the same word with the same outputs on the same adapter version) found again, by a later
job or another check, is the same candidate. It keeps its ID and decision. `job_status` lists prior decisions under
`seen_before`, and `check_model` shows them on the witness.
A candidate with the word of an earlier one but other outputs, often the same bug seen at a finer abstraction level,
names it in `same_word_as`; `record_finding(candidate_id=..., id=<its finding>)` adds it to that finding. A finding
needs a run that showed its candidate, also when it starts as a question. `matches` says whether this replay showed
it; `status` keeps an earlier reproduction or decision. `record_finding(kind='retracted', candidate_id=[...])`
dismisses candidates the specification allows. `project_summary(section='candidates')` lists them.

## Setup

1. **Scope the feature.** Read the interface specification. Pick inputs that change or reveal state, and
   define named parameter classes where different values may change behavior. Select the feature with
   `start_learning(alphabet=[...])`.

2. **Build the adapter.** Read `guide('adapter')`, then `set_input_adapter`: it validates every input once and
   shows each distinct raw observation once, with the inputs that returned it. Reset both the target and the
   adapter's per-run state. Act like a real client by reusing tokens and IDs it received. Return raw observations.
   Fix each constant to its input; entities of one kind (two clients) each get their own constants and inputs. Use
   `same_as` for revisions that preserve earlier behavior so verified traces can be reused.

3. **Map outputs.** Read `guide('mapper')` and use `probe(kind='volatility')` to identify noisy fields. Start
   with coarse symbols such as status, error, or entity state. Drop volatile IDs and timestamps and group raw
   counts into a few classes if needed. `set_output_mapper` applies the mapping to stored traces. Declare an output in
   `TERMINAL` only if all subsequent actions give that same output.

   Then try a few longer words with `run_word`, and repeat one after a run that changed the state. An input that
   fails, or a word that answers differently after another run, needs a fix in the adapter (often in `reset`). A value
   that changes in every run needs a coarser mapper, and classes that behave differently need `input_partitioning`.
   Start learning when no input fails, `observations` shows no conflicts and no terminal violations, and
   `probe(kind='volatility')` answers `mapper_stable: true`. Learning tries many more words and reports what is left.

## Learning

4. **Learn and check.** Use `propose_scenarios` for risky histories such as a client reusing a token after
   logout. Pass the specification's requirements as `checks={properties: [...]}` (each takes `check_model`'s
   arguments for a property kind): each is checked on every hypothesis and a violation is run on the system at once. A finished
   model also agrees with every stored trace, including words you tried with `run_word`. Call `start_learning`
   and poll `job_status(wait_s=...)` within the client timeout. The wait can return on a growth warning.
   Estimate the model size from what the abstraction can tell apart (for example 3 session states times 4 cart
   states). The same system can have 10 states or 200, depending on the abstraction. `limits={max_states}`
   defaults to 200: set it to a few times your estimate, or null for no cap. In combined mode,
   `oracle={walks_per_scenario}` controls additional walks from scenario endpoints.
   Parallel equivalence tests need isolated resources for each `self.worker`. If a time-limited job reports
   `likely_final`, say that its equivalence check was cut short. Otherwise give it more time or narrow the
   feature. After `done`, check the model with a larger equivalence-test budget:
   `start_learning(verify=job_id, oracle={walks_per_state: ...})` tests it without learning again and ends
   `verified`, or `refuted` with a stored counterexample that the next `start_learning` starts from. Leave `seed` out:
   verify then draws tests that no job has run. `not_tested` means that stored traces answered every test, so nothing
   was checked on the system: use more or longer walks. Verify again whenever the target may have changed. A finished job
   lists `next_tools`. Verification uses the saved model's bounds. Review `merge_candidates` for inputs you can
   combine with `input_partitioning(merge=...)`.

## Refinement

5. **Refine on evidence.** For `needs_refinement`, read the report and follow its `next` field. Restart
   after the smallest change that explains the evidence. Stored traces can be reused.

   - `input` means the runs drew different parameter classes and each run, replayed with its own, repeated
     its outputs: the classes behave differently. Run `probe(kind='params', input=...)` and pass its
     `suggested_groups` directly as `input_partitioning(split=..., groups=...)`. Omit `groups` to split into one group
     per class combination.
     For named groups, pass an object keyed by group name. For example, with classes `one`, `many`, and `zero`,
     use `input_partitioning(split='set_value', groups={'positive': {'value': ['one', 'many']}, 'zero': {'value': ['zero']}})`.
     Each group can also list explicit combinations, such as `[{'value': 'one'}, {'value': 'many'}]`.
   - For `outputs_too_fine`, remove the noisy field. For `output_budget`, the outputs repeat: raise
     `limits.max_outputs` (default 40), or make the mapper coarser if it tells apart more than the feature needs.
     A report's `raw_diff` lists the raw fields that alone change the symbol; `changes_mapper_ignores` counts the others.
   - Every conflict's runs are replayed six times from reset with their own concrete inputs (`determinism_check`; its
     `inputs` name them when the runs drew different classes). When a run does not repeat itself, the classes are not
     the cause: do not split. Identical inputs should give identical outputs, so it is either a modelling problem or
     the system's own nondeterminism, and that can be a bug. `nondeterministic` with `lean: modelling`: values new in
     every run (ids, timestamps) reached the symbols, or the adapter varies what it sends; fix the mapper or adapter.
     `lean: system`: the target chose between recurring outcomes for the same inputs. Decide from the specification
     whether that is allowed; if not, `record_finding(candidate_id=...)` with the report's `candidate`, then make
     learning deterministic again (control the cause in the adapter, or merge the outcomes in the mapper and say so).
     `not_reproduced` means all replays of a run agreed with each other and not with it; that run is set aside.
     Restart and watch for that behavior to recur. If the target changed since that run (a fix, an update), do not
     restart: each job sets aside only one outdated run. Load the adapter as a new version, with a changed file or
     config and without `same_as`, and learn on that. The same holds for a model that verify `refuted` after a change.
     `inherited_evidence_mismatch` means replays on the current adapter
     contradicted an inherited run. Follow the report's `next` field to restart or recheck inheritance. When
     `determinism_check` has `replays_stopped`, the check did not finish and the cause is not proven, also for `input`:
     follow `next`. Read any run with `runs(run_id)`.
   - For `unbounded_state`, read the included `diagnosis` or run `diagnose_growth(job_id)` if the report only
     lists candidate segments. Leave out the counting inputs or bound the count. Use `checks={bounds}` when inputs
     determine the count, and track observed values in the adapter otherwise. See `guide('adapter')` for
     `reusable_prefix` and report any bound with the model. To continue learning after an early counter stop,
     rerun with `checks={stop_on_counter: false}`.
   - If the cause is `budget`, compare the size with your estimate from step 4. If the growth is plausible, raise
     `limits={max_states}` or pass null. Otherwise coarsen the abstraction. For `terminal_violation`, correct the terminal
     declaration. For worker interference, isolate workers or rerun with `oracle={workers: 1}`.

## After learning

6. **Analyze.** Inspect `get_hypothesis` and name meaningful states with its `labels`. Navigate the model with
   `query_model`: `predict` a word's outputs, find the `path` to an output, or `distinguish` two states. Call
   `check_model(kind='suspicious')` for inputs that change the state although they report an error, or again when
   repeated. It does not list an error that leaves the state as it was, such as a server error or a crash: ask for
   those with `never` and a pattern for that output. Use `check_model(kind='same_state')` for expectations such as
   "logout undoes login" or "a cancelled order leaves nothing behind", and the property kinds (`never`, `requires`,
   `absent_after`) for requirements you did not pass to `start_learning`. Replay each witness with
   `run_word(candidate=...)`.

7. **Fuzz values (optional).** The model covers only the declared parameter classes. On a finished job, `fuzz_values`
   sends, from every state, one value outside the classes: mutations of a class value (empty, padded, long, unicode,
   NUL, newline, special characters, overflowing numbers, wrong types) or `values` you give. The value is used for
   the whole episode, including the access word: every step that uses the same class of that parameter gets it, so
   the system sees one entity, not `John` and later `John\n`. A divergence can show already in the access word.
   The job's bounds apply to every episode. `bounded_tests_skipped` counts tests whose fuzzed input was blocked.
   For a mapper error in `errors`, inspect the raw run with `runs(run_id)` and adjust the mapper. An error that says
   "the adapter's own code raised" failed on a line of your adapter, not in the target, and has no candidate:
   the adapter receives the fuzzed value exactly as it receives a class value, so make it send that value as it is.
   Results are grouped by parameter class and effect. A `new_output` deviation, such as a 500 or a crash, or an error
   where the target hangs or drops the connection, is a finding candidate (`candidate`): replay it with
   `run_word(candidate=...)`, which sends the same value again, before you record it. For fuzzing, drop size classes
   and echoes of the value from the mapper. Keep relations such as whether a published copy is equal in size or
   shorter. Each deviation names what the model predicts for the same word with the class's own value
   (`class_value_gives`): the value, not the word, made the difference. With a known output it often means the value
   needs its own class, for example an unknown username; a relation that changes (`equal` becomes `shorter`) is a bug
   candidate like a new output. `other_class` lists values the system treated like another class, one group per
   mutation: right for a long mutation and a long class, a bug for a short text with a line break that is published
   like the long text. Compare the value with that class's own; each group is a candidate too. Add the class to the
   adapter only if it matters for the feature. Fuzz runs are never learning evidence. The parameters take turns by
   name, each mutation is tried once before it repeats on another entity's input, and every value is sent once,
   each from the next state, before any is sent from a second state. A value shows a bug only from a state whose
   episode uses its effect, such as publishing the text: `values_not_sent` counts the values no state has received
   yet, and later pages send each value from the other states. Continue with `start=next_start`.

8. **Compare implementations.** Learn each independently with matching input semantics, parameter
   classes, mapper, reset conditions, scenarios, and bounds. The `adapters` option can run these jobs in
   sequence. Use `check_model(kind='equivalent', job_id=a, other_job=b)` to check output sequences from reset on
   the shared inputs. It lists contexts: pairs of states both models reach by the same shortest word, each with
   every input that first answers differently there. The search stops at a difference, so an early one (an input
   one system refuses) can hide the rest: once it is explained, pass its word in `known` and compare again.
   Equivalent models can have different state layouts.

   Each candidate has a witness whose steps, including the differing input, are permitted by both jobs' bounds.
   Replay it on both adapter versions with `run_word(candidate=...)`. If it fails to reproduce, check reset and
   abstraction and keep the word as a scenario.
   Explain the first observed divergence and its effect on clients. Cite the violated requirement for a bug,
   identify the choice the specification leaves open for underspecified behavior, or cite the implementation's
   documentation for a documented quirk.

9. **Report.** Record confirmed findings with `record_finding(candidate_id=...)`, which fills in the input word,
   job IDs and replay run IDs; add the divergent or failing step, observed outputs and the evidence for your
   interpretation in `detail`.
   Use `kind="question"` for unresolved findings. Summarize scope, model sizes, query counts, and refinements.
