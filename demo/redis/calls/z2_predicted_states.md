Prediction for the alphabet `set_a sadd_a watch_a multi exec other_set_a other_sadd_a other_del_a`, written before the
reference was extended, before the minimizer, and before any run. It is the watch-types alphabet with `get_a` replaced by
`other_sadd_a` (SADD a 1 on the second connection), so the other client now has a writer of each type (SET, SADD) and a
deleter, and the alphabet stays at 8. `exec` is the only way out of MULTI. Key `a` is absent, a string or a set.

What I noticed before predicting, and what it means for this run: outside MULTI, `other_sadd_a` and `sadd_a` are the
same command on the same data (answer 1 on an absent key, 0 on a set, WRONGTYPE on a string; a modification only when it
creates the set), and `other_set_a` and `set_a` likewise. So outside MULTI the new input can add nothing; the earlier
run already showed that a SADD of a member that is there leaves a watch clean. The new input differs only inside MULTI,
where an own command is queued and a foreign one runs at once. That is what this run can test: a foreign SADD between
queued commands and EXEC, on a clean watch, a dirty watch and no watch. I predict they are interchangeable outside MULTI
(pairs in `z5_expected.json`).

By-hand estimate of the number of states: **38**.

The queue now holds only `set_a` (S: any key -> string) and `sadd_a` (A: absent -> set, set -> set, string -> string
with an error). With a start key k (absent, string, set) a queue gives (key after, error?). Up to what they do there are
5 queues:
- the empty queue: key unchanged, no error, and EXEC answers an empty array;
- `S`: (string, no error) from every key;
- `A`: (set, no error), (string, error), (set, no error);
- `A S`: (string, no error), (string, error), (string, no error);
- `S A`: (string, error) from every key.
Appending S or A to any of these gives one of the five again.

- outside MULTI: key (3) x watch (none, clean, dirty) = 9
- MULTI, dirty watch: the queue is ignored, only the key matters (the other client can still change it) = 3
- MULTI, clean watch: any change by the other client dirties the watch, except DEL of an absent key, SADD of a member
  that is there and SADD on a string, so the key cannot change without leaving the state. What counts is the key and
  what EXEC would do on it. From an absent key: empty, S, A, S A = 4. From a string: empty, S (no error), A (error) = 3.
  From a set: empty, S, A, S A = 4. Total 11.
- MULTI, no watch: the other client can change the key, so the state is the key and the whole queue (all 5 kinds differ on
  some key, and the key is told apart by what `other_sadd_a` and `other_del_a` answer): 3 x 5 = 15.

9 + 3 + 11 + 15 = 38.

Expected properties, all on every state: `exec / nil array` needs a `watch_a / ok` and a write that changed the key since
(`sadd_a / int 1`, `other_sadd_a / int 1`, `set_a / ok`, `other_set_a / ok`, `other_del_a / int 1`); only `exec` answers
an array; `exec / array with error` needs a queued `sadd_a` (the only queued command that can fail in this alphabet);
after `exec / nil array` there is no nil array until `watch_a`; `other_sadd_a` answers only `int 1`, `int 0` or WRONGTYPE.
A control that must fail: `exec / nil array` needs a write by the other client (`other_set_a / ok`, `other_sadd_a / int 1`
or `other_del_a / int 1`); it fails on `watch_a sadd_a multi exec`, where our own SADD dirties it. `suspicious`: none.

## Result (added after the runs)

Written before the reference was extended and before the minimizer: 38. The minimizer on the extended reference says 38
(54 reference states, 38 after merging), agreeing with all 30 words and all 40 pairs. Redis: the learned model has 38
states (`job_8b0343f2`, verified `job_75951b79`), the 30 words and the 40 pairs held as written, and no pair was revised.
I also wrote "`suspicious`: none". That held with `error="^error"`; with the default error pattern it found one entry (`c13`),
because the pattern matches my own symbol `array with error`: the exec after it answers `EXEC without MULTI`. Replayed and
retracted as documented behaviour.
