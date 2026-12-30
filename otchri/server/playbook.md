# Otchri playbook

Learn one feature at a time with a small alphabet (about 4–8 inputs). Otchri learns a Mealy machine from
reset, with an output on each transition. The abstraction needs to expose finite-state behavior. Work only
on systems you are authorized to test. When resuming, call `project_summary` for existing experiments and
suspected bugs.

The tools come in groups:

- **Guide**: `guide` (`workflow`: this text; `input_mapper`, `output_mapper`: the contracts).
- **Abstraction**, what learning sees: `set_input_mapper` (inputs, validated on load), `set_output_mapper` (outputs),
  `input_partitioning` (split or merge parameter classes), `probe` (evidence for those choices), `propose_scenarios`.
- **Evidence and project**: `query_sul`, `queries`, `observations`, `project_summary`, `set_budget`,
  `judge_suspected_bug`.
- **Learning experiments**: `start_learning`, `experiment_status`, `stop_experiment`, `diagnose_growth`.
- **Models**: `get_hypothesis` and `query_model` (predict, path, distinguish) read a model. `check_model` (properties,
  suspicious, same_state), `compare_models` and `fuzz_values` look for bugs and send what they find to the system.

The goal is to find the system's bugs; the models are the way there. What looks like a bug and was seen on the system
is a **suspected bug**: a word and the outputs the system gave. `check_model` and `compare_models` send each word they
find right away, learning does the same for property violations, and `fuzz_values` and nondeterminism come from queries
anyway. If the system answers otherwise, the model is wrong and nothing is saved. You decide what each suspected bug is,
with `judge_suspected_bug` (step 9). The same behaviour (same word, outputs and input mapper version) found again is the same
suspected bug, with its ID and category. `project_summary(section='suspected_bugs')` lists them.

## Setup

1. **Scope the feature.** Read the interface specification. Pick inputs that change or reveal state, and
   define named parameter classes where different values may change behavior. Select the feature with
   `start_learning(alphabet=[...])`.

2. **Build the input mapper.** Read `guide('input_mapper')`, then `set_input_mapper`: it validates every input once and
   shows each distinct raw observation once, with the inputs that returned it. Reset both the target and the
   input mapper's per-query state. Act like a real client by reusing tokens and IDs it received. Return raw observations.
   Fix each constant to its input; entities of one kind (two clients) each get their own constants and inputs. Use
   `same_as` for revisions that preserve earlier behavior so verified traces can be reused.

3. **Map outputs.** Read `guide('output_mapper')` and use `probe(kind='volatility')` to identify noisy fields. Start
   with coarse symbols such as status, error, or entity state. Drop volatile IDs and timestamps and group raw
   counts into a few classes if needed. `set_output_mapper` applies the mapping to stored traces. Declare an output in
   `TERMINAL` only if all subsequent actions give that same output.

   Then try a few longer words with `query_sul`, and repeat one after a query that changed the state. An input that
   fails, or a word that answers differently after another query, needs a fix in the input mapper (often in `reset`). A value
   that changes in every query needs a coarser output mapper, and classes that behave differently need `input_partitioning`.
   Start learning when no input fails, `observations` shows no conflicts and no terminal violations, and
   `probe(kind='volatility')` answers `output_mapper_stable: true`. Learning tries many more words and reports what is left.

## Learning

4. **Learn and check.** Use `propose_scenarios` for risky histories such as a client reusing a token after
   logout. Pass the specification's requirements as `checks={properties: [...]}` (each takes `check_model`'s
   arguments for a property kind). AALpy learns the model and tests it with random-W. Then the finished model is
   checked against every stored trace (including words you tried with `query_sul`), the scenarios and the properties. A
   violation is run on the system, every one with its own word. A word the model gets wrong makes AALpy learn again with
   it. Call `start_learning`
   and poll `experiment_status(wait_s=...)` within the client timeout. The wait can return on a growth warning.
   Estimate the model size from what the abstraction can tell apart (for example 3 session states times 4 cart
   states). The same system can have 10 states or 200, depending on the abstraction. `limits={max_states}`
   defaults to 200: set it to a few times your estimate, or null for no cap.
   Parallel equivalence tests need isolated resources for each `self.worker`. If a time-limited experiment reports
   `likely_final`, say that its equivalence check was cut short. Otherwise give it more time or narrow the
   feature. After `done`, check the model with a larger equivalence-test budget:
   `start_learning(verify=experiment_id, oracle={walks_per_state: ...})` tests it without learning again and ends
   `verified`, or `refuted` with a stored counterexample that the next `start_learning` starts from. For several models
   pass all their IDs in one call, `verify=[...]`: they run one after another, and one that is refuted does not stop the
   others. Each model runs on the input mapper version it was learned with, and the last one stays loaded: `input_mapper_loaded`
   names it and the call that loads the one from before. Leave `seed` out:
   verify then draws tests that no experiment has run. `not_tested` means that stored traces answered every test, so
   nothing was checked on the system: use more or longer walks. Verify again whenever the target may have changed. A
   finished experiment lists `next_tools`. Verification uses the saved model's bounds. Review `merge_candidates` for
   inputs you can combine with `input_partitioning(merge=...)`.

## Refinement

5. **Refine on evidence.** For `needs_refinement`, read the report and follow its `next` field. Restart
   after the smallest change that explains the evidence. Stored traces can be reused.

   - `input` means the queries drew different parameter classes and each query, replayed with its own, repeated
     its outputs: the classes behave differently. Run `probe(kind='params', input=...)` and pass its
     `suggested_groups` directly as `input_partitioning(split=..., groups=...)`. Omit `groups` to split into one group
     per class combination. When a query failed or the budget ended, the probe names those inputs in `not_compared` and
     suggests no groups: remove the reason and probe again.
     For named groups, pass an object keyed by group name. For example, with classes `one`, `many`, and `zero`,
     use `input_partitioning(split='set_value', groups={'positive': {'value': ['one', 'many']}, 'zero': {'value': ['zero']}})`.
     Each group can also list explicit combinations, such as `[{'value': 'one'}, {'value': 'many'}]`.
   - For `outputs_too_fine`, remove the noisy field. For `output_budget`, the outputs repeat: raise
     `limits.max_outputs` (default 40), or make the output mapper coarser if it tells apart more than the feature needs.
     A report's `raw_diff` lists the raw fields that alone change the symbol; `changes_output_mapper_ignores` counts the others.
   - For cause `input`, `deciding_class` names one input whose class alone changes the output, and the two queries that
     show it. Split that input, not every one in `parameter_classes_differ`: probe it with the words `before` and `after`
     from the report as prefix and suffix. When it has `stopped`, the queries were cut short and any of `one_of_steps`
     can be the one.
   - Every conflict's queries are replayed six times from reset with their own concrete inputs (`determinism_check`; its
     `inputs` name them when the queries drew different classes). When a query does not repeat itself, the classes are
     not the cause: do not split. Identical inputs should give identical outputs, so it is either a modelling problem or
     the system's own nondeterminism, and that can be a bug. `nondeterministic` with `lean: modelling`: values new in
     every query (ids, timestamps) reached the symbols, or the input mapper varies what it sends; fix the output mapper or input mapper.
     `lean: system`: the target chose between recurring outcomes for the same inputs. Decide from the specification
     whether that is allowed, judge the report's `suspected_bug` with `judge_suspected_bug`, then make learning
     deterministic again (control the cause in the input mapper, or merge the outcomes in the output mapper and say so).
     `not_reproduced` means all replays of a query agreed with each other and not with it; that query is set aside.
     Restart and watch for that behavior to recur. If the target changed since that query (a fix, an update), do not
     restart: each experiment sets aside only one outdated query. Load the input mapper as a new version, with a changed file
     or config and without `same_as`, and learn on that. The same holds for a model that verify `refuted` after a
     change. `inherited_evidence_mismatch` means replays on the current input mapper
     contradicted an inherited query. Follow the report's `next` field to restart or recheck inheritance. When
     `determinism_check` has `replays_stopped`, the check did not finish and the cause is not proven, also for `input`:
     follow `next`. Read any query with `queries(query_id)`.
   - For `unbounded_state`, read the included `diagnosis` or run `diagnose_growth(experiment_id)` if the report only
     lists candidate segments. Leave out the counting inputs or bound the count. Use `checks={bounds}` when inputs
     determine the count, and track observed values in the input mapper otherwise. See `guide('input_mapper')` for
     `reusable_prefix` and report any bound with the model. To continue learning after an early counter stop,
     rerun with `checks={stop_on_counter: false}`.
   - If the cause is `budget`, compare the size with your estimate from step 4. If the growth is plausible, raise
     `limits={max_states}` or pass null. Otherwise coarsen the abstraction. For `terminal_violation`, correct the terminal
     declaration. For worker interference, isolate workers or rerun with `oracle={workers: 1}`.

## After learning

Find what may be a bug (6 to 8), which Otchri confirms on the system, and judge it (9). Take the time this needs: the
checks list every place where something looks wrong, and a bug can hide in any of them. You are done when

- every model is `verified` with more tests than it was learned with (step 4). A state the model misses hides every bug
  behind it, and no check below can find those;
- every requirement of the specification is checked, and all implementations are compared, each until `to_judge` is 0;
- every suspected bug has a category: `project_summary` has no `to_judge`.

6. **Check the model against the specification.** Inspect `get_hypothesis` and name meaningful states with its
   `labels`. Navigate the model with `query_model`: `predict` a word's outputs, find the `path` to an output, or
   `distinguish` two states. Use `check_model` with the property kinds (`never`, `requires`, `absent_after`) for
   each requirement you did not pass to `start_learning`, and `kind='same_state'` for expectations such as "logout
   undoes login" or "a cancelled order leaves nothing behind": it lists everything that differs afterwards.
   `kind='suspicious'` lists inputs that change the state although they report an error, or again when repeated,
   each with one example of what changed; for the rest pass its `word` and `compare_with` to `same_state`. It does
   not list an error that leaves the state as it was, such as a server error or a crash: ask for those with `never`
   and a pattern for that output.

   `found` lists the places, grouped by what they show. A place is one state and one input, with a word of its own, and
   has one of these:
   - `suspected_bug`: the system did it. Judge it.
   - `model_error`: the system answered otherwise, so the model is wrong there. The queries are stored: call
     `start_learning` with the same alphabet, and the new model agrees with them. Then check again.
   - `not_confirmed`: the word was not sent, with the reason (an experiment is running, the budget is used up). It
     proves nothing until you check again.

   A saved suspected bug is not sent again. `not_seen_last_time` names those that the system did not do when you last
   sent them with `query_sul`, for example after a fix.

   A call sends and lists at most `limit` places, and `to_judge` counts all of them. Judge the listed ones and
   repeat the call: it then lists the next ones. Do not stop at the first page.

7. **Fuzz values (optional).** The model covers only the declared parameter classes. On a finished experiment,
   `fuzz_values` sends, from every state, one value outside the classes: mutations of a class value (empty, padded,
   long, unicode, NUL, newline, special characters, overflowing numbers, wrong types) or `values` you give. The
   value is used for the whole episode, including the access word: every step that uses the same class of that
   parameter gets it, so the system sees one entity, not `John` and later `John\n`. A divergence can show already in
   the access word. The experiment's bounds apply to every episode. `bounded_tests_skipped` counts tests whose
   fuzzed input was blocked. For an output mapper error in `errors`, inspect the raw query with `queries(query_id)` and
   adjust the output mapper. An error that says "the input mapper's own code raised" failed on a line of your input mapper, not in
   the target, and has no suspected bug: the input mapper receives the fuzzed value exactly as it receives a class value,
   so make it send that value as it is. Results are grouped by parameter class and effect. A `new_output` deviation,
   such as a 500 or a crash, or an error where the target hangs or drops the connection, is a suspected bug. Each
   word that deviates is one, and the group has their IDs in `suspected_bugs`; those of groups that `limit` leaves
   out are saved too, and `project_summary` lists them. For fuzzing, drop size classes and echoes of the value from
   the output mapper. Keep relations such as whether a published copy is equal in size or shorter. Each deviation names
   what the model predicts for the same word with the class's own value (`class_value_gives`): the value, not the
   word, made the difference. With a known output it often means the value needs its own class, for example an
   unknown username; a relation that changes (`equal` becomes `shorter`) is a suspected bug like a new output.
   `other_class` lists values the system treated like another class, one group per mutation: right for a long
   mutation and a long class, a bug for a short text with a line break that is published like the long text. Compare
   the value with that class's own; each group is one suspected bug. Add the class to the input mapper only if it matters
   for the feature. Fuzz queries are never learning evidence. The parameters take turns by name, each mutation is
   tried once before it repeats on another entity's input, and every value is sent once, each from the next state,
   before any is sent from a second state. A value shows a bug only from a state whose episode uses its effect, such
   as publishing the text: `values_not_sent` counts the values no state has received yet, and later pages send each
   value from the other states. Continue with `start=next_start`.

8. **Compare implementations.** Learn each independently with matching input semantics, parameter classes, output mapper,
   reset conditions, scenarios, and bounds. The `input_mappers` option can run these experiments in sequence. Pass all of
   them to `compare_models(experiment_ids=[...])`. For every two implementations it finds each input they answer
   differently, in every combination of their states, and sends each difference to all of them. `answers` says which
   implementation gave which output. The one that stands alone is not always the wrong one, and implementations that
   agree can all be wrong: the specification decides. With `different_output_mappers` in the result, two symbols can be two
   names for one answer: learn all with one output mapper. Judge the listed places and compare again until `to_judge` is 0.

   The first differences come first. A place with `after_a_difference` comes only after the implementations have
   answered differently earlier in the word. It is often a consequence: then give it `same_as` the earlier difference.
   But look at each, since another bug can hide behind the first one. Only the later places that show a new answer (one
   implementation, in one state, to one input) are listed. `only_repeat_answers` counts the others: every answer in them
   is in a listed place, but not that combination of answers. If there are too many to look at, compare two
   implementations at a time, or learn a smaller alphabet, rather than skipping some. A difference that is
   `not_confirmed` because of the bounds needs experiments with the same bounds. Equivalent models can have different
   state layouts.

9. **Judge.** Give every suspected bug a category with `judge_suspected_bug(suspected_bug=..., category=..., reason=...)`.
   The `reason` names the requirement, document or observation that decides it.

   | `category` | When |
   |---|---|
   | `bug` | The system does something the specification forbids. Cite the requirement, the step and the effect on clients. |
   | `underspecification` | The specification allows more than one behaviour, or does not say. Name the open choice. |
   | `intended` | The specification or the implementation's documentation describes it. |
   | `abstraction_error` | The input mapper, the output mapper or the groups made it up. Fix them and learn again. |
   | `unclear` | You cannot decide it yet. Say what is missing. |

   Look at every word: the same answer can be right after one word and wrong after another. `judged_alike` names an
   earlier one per category that ends with the same input and outputs; it is a hint, not a judgment. Judge several at
   once with a list of IDs when you have looked at each and the reason holds for all. When one shows the same bug as
   another, for example the same word at a finer abstraction level (`same_word_as`) or a consequence of it, pass
   `same_as=<the judged one>` instead of a category: it then follows that one's judgment. Judging again replaces the
   category and the reason. `seen` such as
   "2 of 6 times" means the system does it only sometimes; say so in the reason. To add a bug you found yourself, pass
   the `query_id` of the query that shows it. After a fix, `query_sul(suspected_bug=...)` sends the word again to the
   input mapper versions it was found on, with the same concrete inputs; `matches` says whether the system still does it.
   Null means that a query failed, for example with the target down: that says nothing, so send it again.

10. **Report.** Report the suspected bugs of category `bug`, then what the specification leaves open. Summarize scope,
    model sizes, query counts, and refinements, and what is still `unclear`.
