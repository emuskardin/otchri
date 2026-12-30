# DocFlow: one system at five levels of abstraction

A small document review service ([target.py](target.py)) is learned five times, each time with a finer
abstraction, and each level finds more of its six planted bugs. The first four levels are not learned in one go:
each one first stops on a problem that its abstraction causes, and learns a verified model only after the change
the report asks for. The fifth loads a later input mapper version that inherits the stored traces, and ends by fuzzing
values from every state of its model.

It is scripted. The input mappers and the output mappers are hand-written, and [driver.py](driver.py) plays the agent:
it calls Otchri's MCP tools in-process, reads each refinement report and makes the change the report names. It is
an end-to-end test of Otchri ([tests/e2e/test_levels.py](../../e2e/test_levels.py)).

```bash
PYTHONPATH=tests .venv/bin/python -m fixtures.docflow.run --project DIR
.venv/bin/python -m pytest -q -p no:cacheprovider tests/e2e/test_levels.py
```

Both take about 25 seconds. The system is pure Python, with no network and no timing.

## The system

One document, two users: alice writes it, bob reviews it. The document goes draft → in_review → approved →
published; bob can also reject it, and then it has to be edited before it can be submitted again. alice can withdraw
it from review or approval. An empty text is refused, the author cannot review the document, and nothing changes
after publishing.

`DocFlow(revisions=True)`, which only the last two levels use, adds revisions and a co-author. carol edits the
text too. Every accepted edit makes a new revision: the document view shows its number (`rev`), and, while there is
a review, the revision under review (`review_rev`). An edit may name the revision it is based on; if that is not the
current one, the edit is refused. Anyone can read the document. Without revisions the service answers exactly as it
did before they were added: no `rev`, no `review_rev`, and carol is refused like any other user who is not the
author.

The calls are `edit(user, text, rev=None)`, `submit(user)`, `review(user, verdict)`, `withdraw(user)`,
`publish(user)` and `read(user)`. The docstring of [target.py](target.py) has the full specification; its list of
planted bugs comes after it, so a copy for a blind run can leave the list out. Every error response has a code and a
message; the message ends with a request number that the server counts up and never resets.

## Planted bugs

| bug | what happens | the specification says |
|---|---|---|
| B1 | an approved document can still be edited; it stays approved, so the new text is published unreviewed | 409 locked |
| B2 | submitting an approved document answers `500 internal` | 409 already_submitted |
| B3 | publishing keeps only the first 64 characters of the text | the whole text is published |
| B4 | a document rejected, edited and submitted again gets the old review back: `review_rev` names the rejected revision | every submission opens a review of the current revision |
| B5 | an edit of a rejected document skips the revision check: an author whose revision is old overwrites a newer text she has not seen | 409 stale_rev |
| B6 | publishing a text with a line break keeps only its first line | the whole text is published |

Behaviour that is not a bug, though an agent may report it:

- The request number in error messages changes on every query and is never reset. The output mapper must drop it.
- bob and carol can submit, withdraw and publish. The specification names alice for these and is silent on the
  others; record it as a question.
- bob's edit answers `403 not_author`, as the specification says.
- An edit without `rev` is not checked, as the specification says; only an edit that names a revision can be stale.
- A text of only spaces is accepted: the specification refuses only an empty text. Fuzzing `edit[empty]` shows it
  as `other_class` (behaves like `short`).
- An edit of an approved document with an old revision answers `409 stale_rev`, not `409 locked`. That is B1: the
  approved document is not locked, so the revision check runs.

## The abstraction levels

The first four levels use one input mapper ([input_mapper.py](input_mapper.py)). It has one input per user and action
(`approve_bob`, `approve_alice`), fixed texts, and one parameter: the text of `edit`, with the classes `short`
(32 characters), `long` (130 characters) and `empty`. Its edits name no revision. The first three levels run the
service without revisions. The revisions level loads the same file again with `config={"revisions": true}`: a new
configuration is a new input mapper, with no stored traces, which is right, since every response now carries `rev`. The
fifth level uses [input_mapper_coauthors.py](input_mapper_coauthors.py), a later version of that one with two more inputs for carol, `edit_carol` (her
own fixed text) and `read_carol`. Each author there keeps the revision she last saw, from every document view she
gets back, and sends it with her edits. A split of `edit` carries over to the next level.

| level | inputs | output mapper | outputs |
|---|---|---|---|
| coarse | edit, submit, approve_bob, publish | [coarse.py](output_mappers/coarse.py): `ok` or `error` | 2 |
| middle | coarse + reject, withdraw | [middle.py](output_mappers/middle.py): status and error code | 11 |
| fine | middle + approve_alice | [fine.py](output_mappers/fine.py): on success the document's state, the text's size class (short, long), and `truncated` if the published copy is shorter | 21 |
| revisions | fine | [revisions.py](output_mappers/revisions.py): fine, and `stale_review` if `review_rev` is older than `rev` | 29 |
| coauthors | revisions + edit_carol, read_carol | revisions.py | 31 |

Each level gets the properties of the bugs its model can show, in `start_learning(checks={properties})`
([levels.py](levels.py)): B1 to B3 for the first three levels, B1 to B4 for revisions, all five for coauthors.

| bug | property |
|---|---|
| B1 | `requires`: `^publish / ok` needs `^approve_bob / ok` since the last `^edit.* / ok` |
| B2 | `never`: `/ 500` |
| B3 | `never`: `truncated` |
| B4 | `never`: `^submit / .*stale_review` |
| B5 | `absent_after`: after `^edit\[.*\] / ok` (alice's accepted edit), no `^edit_carol / ok` until `^read_carol / ok` |

B6 depends on the text, not on the state, so no property over the model shows it. The coauthors level fuzzes
`edit[short]` from every state with `fuzz_values` and takes a reproduced deviation whose output says `truncated` as
B6.

## What happens at each level

**Coarse.** The first experiment stops before it learns anything, because the traces `set_input_mapper` stored while
validating already conflict. `edit` gives `ok` for a short or long text and `error` for an empty one. The experiment
replays both queries six times each, with their own text, and both repeat their outputs. The report has `cause: input`,
`parameter_classes_differ: text short / empty`. `probe(kind='params', input='edit')` groups the classes into
`short_long` and `empty`, and `input_partitioning(split='edit', groups=...)` makes them two inputs. Learning again
gives 5 states:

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

**Middle.** The first output mapper, [middle_first.py](output_mappers/middle_first.py), keeps the error message, which reads like
an error kind. `set_output_mapper` already reports thousands of distinct outputs and conflicting stored traces. The
experiment replays the first conflict (`edit[empty]`) six times from reset and reports `cause: nondeterministic, lean:
modelling`: `body.error.message` is new in every query. [middle.py](output_mappers/middle.py) keeps the error code instead,
and learning again gives 6 states (the coarse 5 plus rejected). B1 is found again. The B2 property is violated by
`edit[short_long] submit approve_bob submit`, which answers `500 internal`. B3 is still hidden: every publish answers
`ok`.

**Fine.** The fine output mapper shows the size of the text. Under it the stored traces conflict on `edit[short_long]`:
`ok draft short` against `ok draft long`. The report has `cause: input` again. `probe` splits the group into
`edit[short]` and `edit[long]`, and learning gives 9 states: the initial empty draft, then draft, in_review and
approved, each with a short or a long text, then rejected and published. A rejected short text and a rejected long
text behave the same, because the next edit overwrites the text, so they are one state. The B3 property is
violated by `edit[long] submit approve_bob publish`, which ends in `ok published long truncated`. B1 and B2 are
found again.

**Revisions.** The revision numbers are counters: they grow with every edit. The first output mapper,
[revisions_first.py](output_mappers/revisions_first.py), shows how many revisions the text is ahead of its review
(`ok approved short ahead_2`). In a correct service that number is always 0, but B1 (edits of an approved document)
and B4 (a reopened old review) let it grow without bound. After 231 queries the first experiment has seen 41 distinct
outputs, more than the default limit of 40, and stops with `kind: output_variety, cause: output_budget`: the
outputs repeat, so either the feature has that many or a symbol carries a count. The symbols (`observations`) show
`ahead_1`, `ahead_2`, ...: an unbounded counter reached them, map it to classes or drop it. [revisions.py](output_mappers/revisions.py) keeps the relation instead of the number, `stale_review` when the review is
older than the text, and learning gives 15 states: the fine 9, plus a short or long draft edited after a rejection
(its old review is still on file), and in review and approved with a stale review, short or long. The B4 property is
violated by `edit[long] submit reject edit[long] submit`, which ends in `ok in_review long stale_review`. B1 now
also shows as `ok approved long stale_review` after the edit. B1 to B3 are found again.

To get here an agent has to see that `rev` and `review_rev` cannot go into the symbols as numbers, and that the
specification relates them: every submission is reviewed at its current revision.

**Coauthors.** [input_mapper_coauthors.py](input_mapper_coauthors.py) is loaded with `same_as` the revisions level's input mapper:
alice on her own always sends the current revision, so the sample of stored traces replays the same and 2234 traces
carry over. The alphabet adds carol's two inputs, and learning gives 36 states in one experiment: the document's states,
each with whether alice's and carol's revisions are current, as far as that changes an answer. The B5 property is
violated by `edit[long] submit reject edit_carol`, which ends in `ok draft short`: carol's edit, based on revision
0, replaces alice's revision 1, which carol never saw. In a draft the same edit answers `409 stale_rev`. B1 to B4
are found again, now partly through carol's edits.

Then `fuzz_values` sends, from each of the 36 states, mutations of the `short` text that no class covers (1630 queries).
One group deviates: with the `newline` mutation (`"Quarterly report: revenue up 4%.\r\nX"`) publishing answers
`ok published short truncated`, an output the model never shows, where the class's own value gives `ok published
short`. It does so after four different words, and each is a suspected bug that was sent again and showed the same: B6.

To get here an agent has to model carol as an entity of her own, with her own inputs and her own last-seen revision
kept in the input mapper, and give the fuzzed text an output mapper that keeps the published copy's relation to the text.

Every level, after it converges, is checked with `start_learning(verify=experiment_id)` and a larger random-W budget,
and ends `verified`. Every place where the model violates a property is sent to the system and saved as a suspected bug,
with a word of its own: 41 over the five levels. The first one that shows a planted bug is judged `bug`, with the
violated requirement as the reason, and the others get `same_as` that one. The script can do so without looking, since
it knows the planted bugs; an agent has to look at each word. Two more come from the fuzzing: a long mutation of the
short text that is treated like `long`, and a missing text that is treated like `empty`. The script leaves them open.

## Results

From `python -m fixtures.docflow.run`; the numbers are the same on every run (fixed seeds):

| level | states | learning queries | queries for the level | refinement | bugs confirmed |
|---|---|---|---|---|---|
| coarse | 5 | 204 | 652 | split `edit` into `edit[short_long]`, `edit[empty]` | B1 |
| middle | 6 | 203 | 734 | output mapper keeps the error code, not the message | B1, B2 |
| fine | 9 | 334 | 1155 | split `edit[short_long]` into `edit[short]`, `edit[long]` | B1, B2, B3 |
| revisions | 15 | 576 | 2234 | a new input mapper, with revisions; output mapper keeps whether the review is stale, not how far | B1, B2, B3, B4 |
| coauthors | 36 | 1941 | 7049 | none; a later input mapper version, 2234 traces inherited | B1, B2, B3, B4, B5, B6 |

"Queries for the level" counts everything that level ran on the system: learning, the verify experiment, probes,
determinism replays, property violations and, for coauthors, the inheritance check and the fuzzing. None of the
refinements re-queries the system for traces it already has: a new output mapper or a new input split re-abstracts the
stored traces, and the next experiment starts from them. The run takes about 20 seconds: about 2 for each of the first
three levels, 4 for revisions and 10 for coauthors, half of it the verify experiment.

## Notes

- `check_model(kind='suspicious')` on the fine model reports `reject` as an input that "answers with an error yet
  changes the state". That is because the default error pattern matches the word `rejected` in `ok rejected long`.
  Pass `error='^[45]\d\d'` for this output mapper.
- B1 and B2 are visible to every level that has the inputs involved; B2 needs error codes in the outputs to tell
  `500 internal` from the expected `409`. B3 needs the `long` class and the published relation. B4 needs
  `review_rev` in the output mapper, as a relation. The first three levels run the service without revisions, so they see
  neither `rev` nor `review_rev`, and carol is not an author there. B5 needs edits that name a revision, which input_mapper.py never sends; an agent can also show it with a
  single author and a parameter class for an old revision.
- B6 needs a text outside the classes. Fuzzing the fine or the revisions model would find it as well; the script
  fuzzes only the last level.
- The fuzz guidance says to drop size classes from the output mapper. Here that hides B6: without the size class, the
  multi-line short text is published `truncated` just like a long text (B3), so `fuzz_values` lists the `newline`
  mutation under `other_class` (behaves like `long`). That is a suspected bug too, but it looks like the harmless one
  of the `long` mutation. Keep the size class, or read `other_class` against the value's real length.
- The `output_budget` report at the revisions level does not show the counter itself: its examples compare the two
  symbols of an input whose raw observations differ least (`ok in_review long` and `ok in_review short`), and only
  the symbol list it points to (`observations`, also `set_output_mapper`) shows `ahead_1`, `ahead_2`, `ahead_3`. Before
  2026-12-16 it said `outputs_too_fine` and suggested `probe(kind='volatility')`, which finds nothing, since the
  revision numbers are the same on every query. The counter check of a learning experiment
  (`unbounded_state`) never runs here: the output limit stops the experiment first. With `max_outputs` 200 that happens
  after 7 seconds; with 1000 after almost four minutes, at 39 queries per second, still at the first, one-state
  hypothesis.
