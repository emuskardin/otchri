# Otchri playbook

Learn one feature at a time with a small alphabet (about 4–8 inputs). Otchri learns a Mealy machine from
reset, with an output on each transition. The abstraction needs to expose finite-state behavior. Work only
on systems you are authorized to test. When resuming, call `project_summary` for existing jobs and findings.

1. **Scope the feature.** Read the interface specification. Pick inputs that change or reveal state, and
   define named parameter classes where different values may change behavior. Select the feature with
   `start_learning(alphabet=[...])`.

2. **Build the adapter.** Read `adapter_contract`, then use `load_adapter` and `validate_adapter`. Reset both
   the target and the adapter's per-run state. Act like a real client by reusing tokens and IDs it received.
   Return raw observations and supply fresh or bounded values when repeated writes would introduce a count.
   Use `same_as` for revisions that preserve earlier behavior so verified traces can be reused.

3. **Map outputs.** Read `mapper_contract` and use `probe_volatility` to identify noisy fields. Start with
   coarse symbols such as status, error, or entity state. Drop volatile IDs and timestamps and group
   raw counts into a few classes if needed. `set_mapper` applies the mapping to stored traces. Declare an
   output in `TERMINAL` only if all subsequent actions give that same output.

4. **Learn and check.** Use `propose_scenarios` for risky histories such as a client reusing a token after
   logout. Pass the specification's requirements as `properties` (see `check_property`): each is checked on every
   hypothesis and a violation is run on the system at once. A finished model also agrees with every stored trace,
   including words you tried with `run_word`. Call `start_learning` and poll `job_status(wait_s=...)` within the client timeout. The wait can return on
   a growth warning. Estimate the model size from what the abstraction can tell apart (for example 3 session states
   times 4 cart states). The same system can have 10 states or 200, depending on the abstraction. `max_states`
   defaults to 200: set it to a few times your estimate, or null for no cap. In combined mode, `walks_per_scenario`
   controls additional walks from scenario endpoints.
   Parallel equivalence tests need isolated resources for each `self.worker`. If a time-limited job reports
   `likely_final`, say that its equivalence check was cut short. Otherwise give it more time or narrow the
   feature. After `done`, check model stability with a larger equivalence-test budget. Review
   `merge_candidates` for inputs you can combine with `merge_input`.

5. **Refine on evidence.** For `needs_refinement`, read the report and follow its `next` field. Restart
   after the smallest change that explains the evidence. Stored traces can be reused.

   - `input` calls for `probe_params` and `split_input`. For `outputs_too_fine`, remove the noisy field.
   - A conflict whose runs used the same concrete inputs is replayed from reset (`determinism_check`). Identical
     inputs should give identical outputs, so it is either a modelling problem or the system's own
     nondeterminism, and that can be a bug. `nondeterministic` with `lean: modelling`: values new in every run
     (ids, timestamps) reached the symbols, or the adapter varies what it sends; fix the mapper or adapter.
     `lean: system`: the target chose between recurring outcomes for the same inputs. Decide from the
     specification whether that is allowed; if not, `record_finding` with the word and the outcomes' run ids,
     then make learning deterministic again (control the cause in the adapter, or merge the outcomes in the
     mapper and say so). `not_reproduced` means the completed replay check agreed with one side and set the odd run
     aside. Restart and watch for that behavior to recur. `inherited_evidence_mismatch` means replays on the current
     adapter contradicted an inherited run. Follow the report's `next` field to restart or recheck inheritance.
     An incomplete replay check keeps both original runs as evidence.
   - For `unbounded_state`, read the included `diagnosis` or run `diagnose_growth(job_id)` if the report only
     lists candidate segments. Leave out the counting inputs or bound the count. Use `bounds` when inputs
     determine the count, and track observed values in the adapter otherwise. See `adapter_contract` for
     `reusable_prefix` and report any bound with the model. To continue learning after an early counter stop,
     rerun with `stop_on_counter=false`.
   - If the cause is `budget`, compare the size with your estimate from step 4. If the growth is plausible, raise
     `max_states` or pass null. Otherwise coarsen the abstraction. For `terminal_violation`, correct the terminal
     declaration. For worker interference, isolate workers or rerun with `workers=1`.

6. **Analyze.** Inspect `get_hypothesis` and label meaningful states with `label_states`. Call `find_suspicious` for
   inputs that change the state although they report an error, or again when repeated. Use `compare_histories` for
   expectations such as "logout undoes login" or "a cancelled order leaves nothing behind", and `check_property` for
   requirements you did not pass to `start_learning`. Replay suspected violations with `run_word`.

7. **Fuzz values (optional).** The model covers only the declared parameter classes. On a finished job,
   `fuzz_values` sends, from every state, one value outside the classes: mutations of a class value (empty,
   padded, long, unicode, NUL, newline, special characters, overflowing numbers, wrong types) or `values` you
   give. The value is used for the whole episode, including the access word: every step that uses the same class
   of that parameter gets it, so the system sees one entity, not `John` and later `John\n`. A divergence can show
   already in the access word. Results are grouped by parameter class and effect. A `new_output` deviation, such as a 500 or a crash, or an error where
   the target hangs or drops the connection, is a finding candidate; replay it with the run ids before you
   record it. A deviation with known outputs usually means the value needs its own class, for example an
   unknown username. Add the class to the adapter only if it matters for the feature. Fuzz runs are never
   learning evidence. Continue with `start=next_start`.

8. **Compare implementations.** Learn each independently with matching input semantics, parameter
   classes, mapper, reset conditions, scenarios, and bounds. The `adapters` option can run these jobs in
   sequence. Use `compare_models(job_a, job_b)` to check output sequences from reset on the shared inputs.
   A behavioral difference has a distinguishing input word, and the tool returns a shortest witness
   for each reported group. Equivalent models can have different state layouts.

   Replay the witness on both implementations with `run_word`, matching the concrete parameter classes
   and any input filter. If it fails to reproduce, check reset and abstraction and keep the word as a scenario.
   Explain the first observed divergence and its effect on clients. Cite the violated requirement for a bug,
   identify the choice the specification leaves open for underspecified behavior, or cite the implementation's
   documentation for a documented quirk.

9. **Report.** Record confirmed findings with `record_finding`. Include the input word, the divergent or
   failing step, observed outputs, job IDs, replay run IDs, and the evidence for your interpretation.
   Use `kind="question"` for unresolved findings. Summarize scope, model sizes, query counts, and refinements.
