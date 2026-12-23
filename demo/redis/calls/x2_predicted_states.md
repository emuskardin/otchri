Prediction for the run-time-error alphabet `set_a sadd_a get_a del_a multi exec discard bad`, written before the
adapter was changed and before anything ran (see calls/x1_expected.json for the words).

Key `a` is absent, a string or a set. Predicted number of states: 27.

- outside MULTI: 3 (key absent, string, set)
- MULTI with an empty queue: 3 (the key at the start of MULTI)
- MULTI with commands queued, not doomed: 18 = (key at the start, key after EXEC, any run-time error) = 3 x 3 x 2.
  The start shows through DISCARD, the end through what EXEC leaves, the error through `array with error`.
  Reasoning: set_a, del_a, sadd_a and get_a compose to every (start, end, error) triple: for example from a string,
  `sadd_a` gives (string, string, error), `del_a sadd_a` gives (string, set, no error), `sadd_a del_a` gives
  (string, absent, error).
- MULTI doomed by `bad`: 3 (EXEC answers EXECABORT whatever is queued, so only the start key matters)

Predicted properties: an `exec / array with error` needs a queued `sadd_a` or `get_a` since the last EXEC or DISCARD;
`exec / error EXECABORT` needs an earlier `bad`.

Added before the checks ran (the learning and the comparison with the reference were done; the state count of 27 was
as predicted):

- `suspicious` with `error="^error"`: I expect candidates and expect all of them to involve `bad` inside MULTI or the
  EXECABORT that follows (an error that changes the state: it dooms the transaction, or it ends MULTI). I expect none
  for WRONGTYPE, nested MULTI, or EXEC/DISCARD without MULTI, which leave the state as it was. Those I will replay and
  retract as documented behaviour, as with c1 and c2 in the first run.
- Two controls, claims that are wrong on purpose, must fail with a witness: `never` an `exec / array with error`, and
  `exec / array with error` requires a queued `sadd_a` (a queued `get_a` on a set is enough).
