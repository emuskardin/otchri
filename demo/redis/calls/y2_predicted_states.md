Prediction for the alphabet `set_a sadd_a get_a watch_a multi exec other_set_a other_del_a` (the second-client run, with
`sadd_a` instead of `discard`), written before the reference, the minimizer, and any run. `exec` is the only way out of
MULTI. Key `a` is absent, a string or a set.

By-hand estimate of the number of states: **40**.

The queue, as a function of the key it meets at EXEC. Own commands are `set_a` (S: any key -> string), `sadd_a`
(A: absent -> set, set -> set, string -> string with an error) and `get_a` (G: changes nothing, error on a set). A
queue is the composition of these. With each starting key k it gives (key after, error?): there are 10 different
queues, the empty one and 9 others.

- outside MULTI: key (3) x watch (none, clean, dirty) = 9
- MULTI, dirty watch: the queue is ignored, only the key matters (it can still be changed by the other client) = 3
- MULTI, clean watch: any change by the other client dirties it, except DEL of an absent key, so the key cannot change
  without leaving the state. What counts is whether the key is absent, and what EXEC would do: empty queue, 3 states
  (one per key); non-empty: from an absent key 5 results ((absent,ok), (string,ok), (set,ok), (set,err), (string,err));
  from a string or a set 4 results ((string,ok), (string,err), (set,ok), (set,err)); that is 9. Total 12.
- MULTI, no watch: the other client can still change the key before EXEC, so the state is the key and the queue as seen on
  the keys that can still come up. After merging queues that do the same on those keys: 12 states while the key is absent
  or a string, and 4 more while the key is a set (the empty queue, `get_a`, `get_a set_a`, `get_a sadd_a`, which differ
  from every other queue only on a set) = 16.

9 + 3 + 12 + 16 = 40.

Expected properties: all hold on every state: `exec / nil array` needs a `watch_a / ok` and a write that changes the
key since the last EXEC (`sadd_a / int 1`, `set_a / ok`, `other_set_a / ok`, `other_del_a / int 1`); only `exec`
answers an array; `exec / array with error` needs a queued `sadd_a` or `get_a`; after `exec / nil array` there is no
nil array until `watch_a`. A control that must fail: `exec / nil array` needs a `set_a / ok` or `other_set_a / ok`
(a `sadd_a / int 1` or `other_del_a / int 1` is enough to dirty). `suspicious`: none (no `bad` in this alphabet, and
the errors WRONGTYPE, EXEC without MULTI, nested MULTI and WATCH inside MULTI leave the state as it was).

## Correction, written after the reference and the minimizer existed and before any run on Redis

The reference (`ref_watch_types_adapter.py`) agrees with all 30 expected words in `y1_expected.json`. The minimizer
(`minimize_reference.py`) finds **45** states in the reference, not 40, and disagrees with 3 of my 34 `same_state`
predictions in `y5_expected.json`. Both come from one thing I left out: in a MULTI with no watch, `other_del_a` answers
`int 1` when the key is there and `int 0` when it is not, so "absent" and "present" can be told apart even when the
queue would leave the same key. The first estimate of 40 is kept above, as written.

Recount with that: in a MULTI with no watch, an absent key is told apart from a present one, so it has its own states.
- Absent key: 7 states. The 10 queues act on an absent key and on a string only up to 7 kinds: `set_a` and `get_a set_a`
  act alike, `sadd_a` and `get_a sadd_a` act alike, and `sadd_a set_a` and `get_a sadd_a set_a` act alike (they differ
  only on a set, which cannot come up from an absent key).
- String: the same 7.
- Set: all 10 queues differ, but 3 of them (`set_a`, `set_a sadd_a`, `get_a sadd_a set_a`) end exactly as a queue does on
  a string, so they are the same state as that string state: 7 more.
That is 7 + 7 + 7 = 21 instead of 16, and 9 + 3 + 12 + 21 = 45. I found this by looking at the minimizer's number, so it
is not a prediction; the prediction is 40, and it was wrong. The three pairs are changed to "different" in
`y5_expected.json`, each marked with `was_predicted_same` and the reason. From here on the expected count is 45, because
the reference says so; the run on Redis can still say otherwise.
