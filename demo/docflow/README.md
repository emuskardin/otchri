# DocFlow: one system at three levels of abstraction

A small document review service ([target.py](target.py)) is learned three times: with a coarse abstraction, a
middle one and a fine one. Each level sees more of the system and finds more of its three planted bugs. No level is
learned in one go: each one first stops on a conflict that its abstraction causes, and learns a verified model
only after the change the conflict report asks for.

This demo is scripted. The adapter and the mappers are hand-written, and [driver.py](driver.py) plays the agent: it
calls Otchri's MCP tools in-process, reads each refinement report and makes the change the report names. It is
also an end-to-end test of Otchri ([tests/e2e/test_levels.py](../../tests/e2e/test_levels.py)).

```bash
.venv/bin/python -m demo.docflow.run            # a new project under demo/docflow/project/
.venv/bin/python -m pytest -q -p no:cacheprovider tests/e2e/test_levels.py
```

Both take under 20 seconds. The system is pure Python, with no network and no timing.

## The system

One document, two users: alice writes it, bob reviews it. The document goes draft → in_review → approved →
published; bob can also reject it, and then alice has to edit it before she can submit it again. alice can withdraw
it from review or approval. An empty text is refused, alice cannot review her own document, and nothing changes
after publishing. The docstring of [target.py](target.py) has the full specification. Every error response has a
code and a message; the message ends with a request number that the server counts up and never resets.

Planted bugs:

| bug | what happens | the specification says |
|---|---|---|
| B1 | an approved document can still be edited; it stays approved, so the new text is published unreviewed | 409 locked |
| B2 | submitting an approved document answers `500 internal` | 409 already_submitted |
| B3 | publishing keeps only the first 64 characters of the text | the whole text is published |

## The abstraction levels

All levels use one adapter ([adapter.py](adapter.py)). It has one input per user and action (`approve_bob`,
`approve_alice`), fixed texts, and one parameter: the text of `edit`, with the classes `short` (32 characters),
`long` (130 characters) and `empty`. The levels differ in their alphabet, their mapper and how the classes of
`edit` are grouped. A split of `edit` carries over to the next level.

| level | inputs | mapper | outputs |
|---|---|---|---|
| coarse | edit, submit, approve_bob, publish | [coarse.py](mappers/coarse.py): `ok` or `error` | 2 |
| middle | coarse + reject, withdraw | [middle.py](mappers/middle.py): status and error code | 11 |
| fine | middle + approve_alice | [fine.py](mappers/fine.py): on success the document's state, the text's size class (short, long), and `truncated` if the published copy is shorter | 21 |

Each level gets the same three properties, one per bug, in `start_learning(checks={properties})`
([levels.py](levels.py)):

| bug | property |
|---|---|
| B1 | `requires`: `^publish / ok` needs `^approve_bob / ok` since the last `^edit.* / ok` |
| B2 | `never`: `/ 500` |
| B3 | `never`: `truncated` |

## What happens at each level

**Coarse.** The first job stops before its first query, because the traces `load_adapter` stored while validating
already conflict. `edit` gives `ok` for a short or long text and `error` for an empty one. The report has
`cause: input`, `parameter_classes_differ: text short / empty`. `probe(kind='params', input='edit')` groups the
classes into `short_long` and `empty`, and `input_groups(split='edit', groups=...)` makes them two inputs. Learning
again gives 5 states:

```
s0  (reached by: ε)
  edit[short_long] / ok -> s1
s1  (reached by: edit[short_long])
  submit / ok -> s2
s2  (reached by: edit[short_long] submit)
  approve_bob / ok -> s3
s3  (reached by: edit[short_long] submit approve_bob)
  publish / ok -> s4
  stays: approve_bob/error, edit[empty]/error, edit[short_long]/ok, submit/error
s4  (reached by: edit[short_long] submit approve_bob publish)
```

B1 is the self-loop `edit[short_long] / ok` in s3. The B1 property is violated by `edit[short_long] submit
approve_bob edit[short_long] publish`. B2 is in the model too (`submit / error` in s3), but `error` is also the
right answer there, so it cannot be told apart. The coarse level has no output that could show B3.

**Middle.** The first mapper, [middle_first.py](mappers/middle_first.py), keeps the error message, which reads like
an error kind. `set_mapper` already reports thousands of distinct outputs and conflicting stored traces. The job
replays the first conflict (`edit[empty]`) five times from reset and reports `cause: nondeterministic, lean:
modelling`: `body.error.message` is new in every run. [middle.py](mappers/middle.py) keeps the error code instead,
and learning again gives 6 states (the coarse 5 plus rejected). B1 is found again. The B2 property is violated by
`edit[short_long] submit approve_bob submit`, which answers `500 internal`. B3 is still hidden: every publish answers
`ok`.

**Fine.** The fine mapper shows the size of the text. Under it the stored traces conflict on `edit[short_long]`:
`ok draft short` against `ok draft long`. The report has `cause: input` again. `probe` splits the group into
`edit[short]` and `edit[long]`, and learning gives 9 states: the initial empty draft, then draft, in_review and
approved, each with a short or a long text, then rejected and published. A rejected short text and a rejected long
text behave the same, because the next edit overwrites the text, so they are one state. The B3 property is
violated by `edit[long] submit approve_bob publish`, which ends in `ok published long truncated`. B1 and B2 are
found again.

After it converges, every level is checked with `start_learning(verify=job_id)` and a larger random-W budget, and
ends `verified`. Each violated property's candidate is replayed with `run_word(candidate=...)` and comes back
`reproduced`. Each bug is recorded once, at the first level that finds it, with `record_finding(candidate_id=...)`.

## Results

From `python -m demo.docflow.run`; the numbers are the same on every run (fixed seeds):

| level | states | learning queries | queries for the level | refinement | bugs confirmed |
|---|---|---|---|---|---|
| coarse | 5 | 197 | 639 | split `edit` into `edit[short_long]`, `edit[empty]` | B1 |
| middle | 6 | 201 | 734 | mapper keeps the error code, not the message | B1, B2 |
| fine | 9 | 334 | 1153 | split `edit[short_long]` into `edit[short]`, `edit[long]` | B1, B2, B3 |

"Queries for the level" counts everything that level ran on the system: learning, the verify job, probes,
determinism replays and candidate replays. None of the refinements re-queries the system for traces it already has:
a new mapper or a new input split re-abstracts the stored traces, and the next job starts from them.

## Notes

- `check_model(kind='suspicious')` on the fine model reports `reject` as an input that "answers with an error yet
  changes the state". That is because the default error pattern matches the word `rejected` in `ok rejected long`.
  Pass `error='^[45]\d\d'` for this mapper.
- Only bug B3 depends on a parameter class. B1 and B2 are visible to every level that has the inputs involved;
  B2 needs error codes in the outputs to tell `500 internal` from the expected `409`.
