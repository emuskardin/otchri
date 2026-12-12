# Otchri playbook: learn a stateful system's state machine

Goal: a Mealy machine of the target (abstract inputs -> abstract outputs), learned with AALpy, and the
behaviors in it that look wrong. You write the abstraction; Otchri runs the queries, learns, and tells you when
the abstraction breaks. Work only on systems you are authorized to test.

Learning assumes the system, as your abstraction shows it, is finite-state: its behaviour is a regular language.
Anything that depends on an unbounded count or nesting (how many items or lines, add/remove that must balance,
depth, ever-new ids) is not, and the model never stops growing. Ids and values that only show in the outputs go
to bounded classes in the mapper. A system that itself counts or nests cannot be fixed in the mapper (it still
counts behind the symbols): leave the inputs out, or bound them (`start_learning(bounds=...)` for a count of
inputs, the adapter for a count of observed values). `diagnose_growth` tells which case you have.

Otchri learns Mealy machines, and that stays the right choice even when the outputs are only accept/reject or
success/failure, where a DFA or Moore machine might look more natural: keep such outputs as Mealy output symbols
(e.g. "OK" / "NOK"). A Mealy machine puts outputs on transitions and needs far fewer states than a DFA or Moore
machine of the same behavior, and the number of states is what drives the cost of learning.

Learn one feature at a time. Learning cost grows quickly with the input alphabet (every state is explored with
every input, and the equivalence tests grow with both), and to a lesser degree with the number of output symbols.
Rarely learn a whole system at once: pick the inputs of one feature and learn them, then the next feature in
another run, e.g. for Git first create/change/add/commit/push, then add/commit/amend, then branching; for a web app
first login/logout/session, then the cart and checkout. Keep each alphabet small (about 4-8 inputs) and treat
each run as an independent experiment from the reset state; learn a combination of features only when a question
needs it. One adapter can define all actions; `start_learning(alphabet=[...])` picks a feature's inputs.

Continuing a project: call `project_summary` first. It lists the adapters, the mapper, every learning job (earlier
sessions' included: their models can be read, compared and checked without learning them again) and the findings,
notes and open questions recorded so far. Do not redo what it already covers.

1. **Understand the interface.** Read the target's API description (e.g. its OpenAPI document), list its features,
   and pick the inputs of the first feature you will learn (see above). Prefer actions that change or reveal state. Where a parameter value may
   change behavior (a quantity, a role, a payload, valid or invalid credentials), give the action a few named
   value classes instead of one fixed value; otherwise use one concrete choice.

2. **Adapter.** Read `adapter_contract`. Write the adapter in a file in your working directory, then
   `load_adapter(path, config)` and `validate_adapter`. Fix it until every input works from the initial state.
   Use `raw_limit` on `validate_adapter`, `run_word`, or `get_run` to control the preview size per observation.
   Pass `raw_limit=null` to read the full observation.
   Behave like a real client: keep and reuse what the system gave you (tokens, ids), even after logout.
   Declare value classes with `@action(params={...})`. Inputs that write content should write fresh content each
   time: repeating identical content turns "equal or not" into a count, and the model never converges.
   Every change to the adapter file or its config is a new version, and a new version starts with no stored traces.
   When a change should not change what the system answers (a refactor, a fix elsewhere, an added input or value
   class), load it with `same_as` set to the previous version's id. When the sample agrees, the new version can
   reuse the checked evidence under the current mapper. Runs verified against raw observations are reusable under
   any mapper. `list_adapters` shows the versions and their eligible traces.

3. **Mapper: start coarse.** Read `mapper_contract`. Call `probe_volatility` on a short word to see which raw
   fields change between identical runs. Write the coarsest `abstract(raw) -> str` you can justify: usually the
   status code plus an error code or the state of the entity the action touched. Leave out ids, timestamps,
   counters, list contents and wording. Do not add detail in advance: Otchri tells you when the abstraction is
   too coarse (a conflict) and shows you the evidence, and a small model is easier to read and check.
   `set_mapper(path)` re-abstracts every stored trace and reports distinct outputs and conflicts.
   If an output means nothing else can follow (a closed connection, a crashed process), declare it in the mapper:
   `TERMINAL = {"NO_CONN"}`. Queries then stop at it instead of running their dead remainder, which on network
   protocols is most of the steps. Otchri still runs a sample of them to the end and stops with a
   `terminal_violation` report if anything else follows.

4. **Scenarios.** Think about what could go wrong in this kind of system and `propose_scenarios`: input words
   that exercise it (reusing a session after logout, paying then cancelling then ordering again, repeating a
   step, skipping a step). Learning checks them against every hypothesis. Set `walks_per_scenario` in
   `start_learning()` to choose how many additional walks start where each scenario ends in combined mode.

5. **Learn.** `start_learning()`, then wait with `job_status(wait_s=...)`; its `summary` says where the job is
   (round, equivalence tests done of planned, query rate). Choose a wait that fits your client timeout.
   The call returns early when the job ends or a warning appears. To learn the same feature on several
   implementations or configurations, pass them all at once: `start_learning(alphabet=[...], adapters=[{"path":
   ..., "config": {...}}, ...])` learns each in turn, and one `job_status` waits for all. A `warning` appears when
   the hypothesis keeps
   growing round after round: check the abstraction for unbounded behaviour before the state budget runs out.
   Most of the time goes into equivalence tests, and they can run in parallel: `start_learning(workers=N)` runs N
   copies of your adapter. Only do this if the copies cannot see each other: give each its own resources through
   `self.worker` (its own temporary directory, account, server or port). A shared server-side cart, database or a
   reset that wipes shared data makes them interfere. Otchri checks this first (each copy must answer the same
   together as alone) and learns on one worker if they do not; interference found later stops the job with an
   `interference` report. On a slow system, give the job a `time_limit_s`. The last equivalence check usually
   takes longest, because it searches its whole budget and finds nothing. When time runs out during that check, the
   status is `time_limit` and the `time_limit` report says whether the hypothesis is `likely_final`: it passed more
   tests than any earlier check needed to refute one. If so, use the model and note that its check was cut short.
   If not, learn again with more time or workers; stored traces make the restart quick. If the status is
   `needs_refinement`, read the
   refinement report's `cause` and make the smallest change that explains the evidence; stored traces are reused,
   so restarting is cheap:
   - `input`: the two runs chose different parameter classes for one input. `probe_params` groups the classes
     that behave alike; `split_input` with those groups.
   - `output_or_reset`: same inputs and classes, different outputs. The raw diff shows what the mapper drops
     (refine it with `set_mapper`), or reset leaks state (fix the adapter).
   - `outputs_too_fine`: too many symbols; drop the volatile field the report shows.
   - `unbounded_state`: outputs are stable but repeating the segment in `pumps` keeps reaching new states. Do not
     raise the state budget. Run `diagnose_growth(job_id)`: it checks the segment on the system and names what it
     counts. `counter` or `nesting` (another segment takes the count back: a stack or depth) has no finite model;
     there are two fixes. Leave the inputs out, or bound them: for a count of inputs, `start_learning(bounds=[{"up":
     [...], "down": [...], "max": 3}])` (past the depth, `up` inputs are not taken and output `(bounded)`; stored
     traces stay valid); for a count of observed values (a term, a lag), the adapter tracks it and answers the input
     as not taken past a small bound. Then load the adapter with `same_as` and give it `reusable_prefix` (see
     adapter_contract), so the stored traces are reused up to the bound. The model then holds within the bound;
     say so when you report it. `periodic` or `bounded`: finite after all; let it run or raise `max_states`.
   - `budget`: the system has more states than `max_states`; start again with a larger one.
   - `terminal_violation`: an output declared in TERMINAL was followed by another one. Take it out of TERMINAL or
     make the mapper tell the absorbing case apart.
   - `interference`: parallel workers changed each other's answers. Isolate them with `self.worker`, or use
     `workers=1`; the parallel runs are discarded, everything else is kept.
   - `parallel_confirmation_pending`: parallel runs disagreed and the sequential check could not finish.
     Inspect the conflicting runs with `get_run` and restart with `workers=1` to check the behavior sequentially.
     Pending parallel runs stay out of learning evidence.
   When a job is `done`, start one more with a larger budget (e.g. walks_per_state=150, walk_len=20). If the model
   does not grow, it is stable. `merge_candidates` in the status lists split inputs that turned out to act alike:
   merge them (`merge_input`) for a smaller model.

6. **Analyze.** After the job finishes, read `get_hypothesis(format="text")` and use `label_states` with short
   meanings ("signed in, cart
   empty"). State what must hold as properties and `check_property` them, e.g. every successful confirm requires a
   payment since the last checkout; after logout, authenticated actions fail until the next login. Use
   `shortest_path`, `model_query` and `distinguishing_sequence` for other questions. To compare two
   implementations or interfaces, learn both with the same alphabet and mapper and use `compare_models`. Confirm
   every violation or difference on the real system with `run_word`. As soon as a finding is confirmed,
   `record_finding` it (input word, outputs, job and run ids), and record decisions a later session needs as notes
   and what is still open as questions: they outlive the session, the conversation may not.

7. **Report** each finding with its input sequence, the observed outputs, and why it is wrong; then the model's
   size, the number of queries, and the refinements you needed (mapper versions, input splits).
