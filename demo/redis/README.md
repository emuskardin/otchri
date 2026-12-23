# Redis in Docker: transactions, watch and a second client

Redis 7.4.12 in a Docker container, learned as a Mealy machine in eight steps, each one adding something to the
alphabet: `MULTI`/`EXEC`/`WATCH` on one connection, a second client that changes a watched key, conditional writes, both
together, connection resets, run-time errors inside `EXEC`, a set key with watch and the second client, and the second
client's `SADD`. No Redis bug found. Every model matches what the Redis documentation says about transactions, and seven
of the eight were compared with an independent reference written in Python from the documentation: **0 differences**, in
models of up to 45 states. The demo shows three things the other demos do not: a target that runs in a Docker container
that the adapter owns, a verify job that refutes a model (below), and a method for checking a learned model mechanically
(predictions first, a reference, controls that must fail).

| step | alphabet adds | states | verified | equivalent to the reference |
|---|---|---|---|---|
| [one connection](#one-connection) | `set_a get_a del_a watch_a multi exec discard bad` | 16 | yes | no reference |
| [a second client](#a-second-client) | `other_set_a other_del_a` | 19 | yes, after a refutation | yes |
| [conditional writes](#conditional-writes) | `set_nx set_xx` | 12 | yes | yes |
| [both together](#the-second-client-and-conditional-writes-together) | the two above | 19 | yes | yes |
| [connection resets](#connection-resets) | `unwatch conn_reset flushall` | 14 | yes | yes |
| [run-time errors in EXEC](#run-time-errors-in-exec) | `sadd_a` | 27 | yes | yes |
| [a set key with watch and a second client](#a-set-key-with-watch-and-the-second-client) | `sadd_a` with the second client | 45 | yes | yes |
| [the second client's SADD](#the-second-clients-sadd) | `other_sadd_a` | 38 | yes | yes |

Each run has 8 inputs, learned with KV at 150 walks per state (the first two learning runs used 40) and verified with a
larger test (150 or 400 walks per state).

## Setup

This demo is not a `record.sh` recording. It was run in an interactive Claude Code session that had a shell and was
directed step by step in chat: the session wrote [the adapter](redis_adapter.py), [the mapper](redis_mapper.py) and the
references as files and called the Otchri tools through [drive.py](../drive.py), one JSON file of calls at a time
([calls/](calls)). [task.md](task.md) is the task in the form the other demos use. It was written afterwards from the
adapter, the mappers and the call files; no agent was given it, and it has not been run.

**Target:** Redis server 7.4.12 (`redis:7-alpine`, digest `sha256:7f7d30b7fdd0...`; the tag moves, the digest does not),
Docker 28.1.1, a rootful daemon, the user in the `docker` group. Otchri itself runs on the host.

**The adapter owns the container**, as [AGENTS.md](../../AGENTS.md) asks: `setup` starts it, `reset` does not restart it
but opens new connections and runs `FLUSHALL` (and checks `DBSIZE` is 0), which clears the data and, because `MULTI` and
`WATCH` belong to the connection, the transaction state. A lost container is started again; a container that does not
answer is a fault, raised and never an output symbol. There is one container per adapter process, so four with `workers:
4`. Each one runs with `--network none` (no interface but `lo`), a read-only root with an 8 MB tmpfs on `/data`,
`--cap-drop ALL`, `no-new-privileges`, 128 MB, 64 processes, 1 CPU, not privileged, the caller's uid, no published port,
and a life of two hours in case the adapter dies without removing it. Redis listens on a unix socket in a private
temporary directory (mode 0700), which is the only thing mounted. The label is `otchri-experiment=redis`. About 300 live
queries a second over 4 containers.

`container_checks.py` shows on a live container what learning does not exercise (output in
`calls/container_checks.out`):

| claim | result |
|---|---|
| network | `docker inspect`: `network=none`, `ports=map[]`; inside, `wget http://1.1.1.1` fails with "Network unreachable" and `/proc/net/dev` lists only `lo` |
| file system | `echo x > /etc/x` inside fails with "Read-only file system" |
| privileges | `capdrop=[ALL]`, `privileged=false`, `user=1000:1000`, `no-new-privileges` |
| container killed (`docker kill`) | the next `reset` sees a stopped container, starts a new one, and the run goes on; the data is gone, as after any reset |
| Redis running but silent (`docker pause`) | `reset` raises `redis is running but does not answer on its socket`; it is a fault, never an output symbol |
| teardown | the container and the temporary directory are both gone |

A user in the `docker` group can start any container as root, so this is isolation of the target, not a boundary against
the person running Otchri.

**Inputs** (17 in the adapter, 8 in each run) are single commands on key `a` with the constant value `1`:

| group | inputs |
|---|---|
| first connection | `set_a`, `get_a`, `del_a`, `watch_a`, `multi`, `exec`, `discard`, `bad` (`SET` without arguments, refused at once), `set_nx` (`SET a 1 NX`), `set_xx` (`SET a 1 XX`), `unwatch`, `conn_reset` (the `RESET` command; the name keeps it apart from the adapter's own `reset`), `flushall`, `sadd_a` (`SADD a 1`) |
| second connection, another client | `other_set_a`, `other_sadd_a`, `other_del_a` |

Both connections are opened again at every `reset`, and every action waits for its reply, so the order of the two
clients is fixed by the input word. `INCR` and `APPEND` are left out on purpose: their values grow, which is a counter.
The mapper turns a reply into its kind: `ok`, `queued`, `val 1`, `nil`, `int N`, `error TEXT`, and for the `EXEC` array
`array empty`, `array ok`, `array with error` or `nil array` (the watched key changed). The elements of an array are
left out, since they grow with the queue.

**The method**, from the third step on (the second step had loose expectations, the first none):

- The expected outputs of a set of words, and later the `same_state` pairs and a state count with its reasoning, were
  written into files (`*_expected.json`, `*_predicted_states.md`) before the adapter was changed and before anything
  ran.
- A reference in Python ([ref_two_clients_adapter.py](ref_two_clients_adapter.py) and two smaller ones) implements the
  rules as read from the documentation and the source, with the same raw replies, so the same mapper. It is learned like
  the target, and `check_model(kind='equivalent')` compares the two models. Its agreement with the predictions
  (`check_prediction_vs_reference.py`) shows only that both came from the same reading; Redis is the check that counts.
- [minimize_reference.py](minimize_reference.py) finds the smallest Mealy machine of a reference without Otchri, and
  checks predicted words and `same_state` pairs against it.
- Each batch of properties has controls, claims that were made too strong on purpose, which must fail with a witness.
  The witness is replayed on Redis (`run_word(candidate=...)`) and the candidate retracted.

## Results

### One connection

Inputs (8): `set_a get_a del_a watch_a multi exec discard bad`.

| step | result |
|---|---|
| learn (KV, 40 walks per state, 4 workers) | 16 states after 11 rounds, 1115 live queries, 4 s |
| verify (150 walks per state) | **verified**, 2285 live queries, 7 s |
| properties | `requires`: every `exec / array...` follows a `multi / ok` since the last `exec` or `discard`; `absent_after`: after a refused `bad`, no `exec` answers an array until `multi` or `discard`; `never`: none of `set_a`, `get_a`, `del_a`, `bad`, `watch_a` answers an array. All three hold on 16 of 16 states |
| `same_state` | `watch_a multi` = `multi` (a watch that is still clean cannot be seen); `watch_a del_a` = `watch_a` (`DEL` of a missing key does not touch the watch); `watch_a set_a` is not `set_a watch_a` (`exec` gives `nil array` against `array empty`); `multi bad exec` returns to the start |
| `suspicious`, `error="^error"` | 2 candidates, `multi bad` and the `exec` after it change state. Both replayed on Redis (reproduced) and retracted: a command refused while queued dooms the transaction (`EXECABORT`), documented behaviour |

The model matches the Redis documentation: nested `MULTI`, `EXEC` and `DISCARD` without `MULTI`, `WATCH` inside `MULTI`
refused (and it does not doom the transaction), `EXECABORT` after a queued command was refused, `EXEC` giving a nil
array when a watched key changed (also when the change came from the same connection before `MULTI`), and a queued
`SET`, `GET` or `DEL` only taking effect at `EXEC`. This run has no reference.

### A second client

The adapter got a second connection and two inputs, `other_set_a` (`SET a 1`) and `other_del_a` (`DEL a`) on it, which
is how another client changes a watched key. Alphabet (8): `set_a get_a watch_a multi exec discard other_set_a
other_del_a`. Eight words were run on Redis first, each chosen with an outcome in mind (the expected outputs were not
written into the file, so this is not a recorded prediction): `watch_a other_set_a multi exec` gives `nil array`; the
same with `other_del_a` of a missing key gives `array empty`; `watch_a` then `discard` outside `MULTI` keeps the watch;
`watch_a multi discard` drops it. The outputs matched in all eight.

| step | result |
|---|---|
| learn (40 walks per state) | 17 states, 1116 live queries |
| verify (150 walks per state) | **refuted** after 131 of 2550 planned tests, by `watch_a multi get_a exec other_del_a`: the model gave `int 1`, Redis gave `int 0` |
| learn again (150 walks per state) | 19 states, 2750 live queries |
| verify (400 walks per state) | **verified**, 7025 live queries |
| reference (150 walks per state) | 19 states, verified (400 walks per state) |
| `equivalent`, Redis against reference | **equivalent**, 0 differences |
| `equivalent`, refuted model against the corrected one | 8 contexts, 10 differences, all behind `watch_a multi get_a exec` |

The refuted model is the point of the verify step. With 40 walks per state the learner merged the state after `watch_a
multi get_a` with the one after `watch_a multi set_a`, which differ only in what the queue will do to the key. Redis
answers as the reference does: a queued `GET` changes nothing. The 17-state model passed its own 1116 queries and the
first round of tests; only the larger test found it. The same lesson as the first, wrong GIMP model ([gimp](../gimp)):
the number of walks per state is a choice, and the verify job has to be larger than the learning run. The refutation
belongs to that run: random walks are drawn anew, and a second run of `calls/t2.json` learned the 19 states at once and
verified them. A smaller learning budget makes a refutation likely, not certain.

| check on the 19-state model | result |
|---|---|
| `requires`: `exec / nil array` needs an earlier `watch_a / ok` since the last `exec` or `discard` | holds, 19 of 19 states |
| `requires`: `exec / nil array` needs an earlier write (`set_a` or `other_set_a` giving `ok`, `other_del_a` giving `int 1`) | holds |
| `never`: any input but `exec` answering an array | holds |
| `same_state` | `watch_a other_set_a` = `watch_a set_a` (own and foreign writes dirty the watch alike); `other_set_a` = `set_a`; `watch_a other_del_a` = `watch_a`; `watch_a multi other_set_a` = `watch_a other_set_a multi` (a foreign write counts during `MULTI` too); `watch_a other_set_a other_del_a` is not `watch_a other_set_a` (the key is gone; both stay dirty) |
| `suspicious`, `error="^error"` | none |
| `absent_after`: after `watch_a / ok`, no `exec / nil array` until a write | **failed**, witness `watch_a other_set_a watch_a multi exec`, candidate `c3` |

`c3` was the property being wrong: a second `WATCH` of a key that is already dirty does not clean it, because a watch
lasts until `EXEC`, `DISCARD` or `UNWATCH`. Replayed on Redis (reproduced) and retracted; the two `requires` checks say
the same thing without the flaw.

### Conditional writes

`set_nx` (`SET a 1 NX`) and `set_xx` (`SET a 1 XX`) answer `ok` when they wrote and `nil` when they did nothing; inside
`MULTI` they are queued. The question: does a write that changes nothing still dirty a watch? Alphabet (8): `set_a
set_nx set_xx del_a get_a watch_a multi exec`.

Ten words with their expected outputs were written to `calls/u1_expected.json` before anything ran, and
`check_expected.py` compared them with Redis: **10 of 10 as expected**. A failed `NX` (key present) and a failed `XX`
(key absent) leave a watch clean; a successful `NX` or `XX` dirties it; a queued `NX` sets an absent key at `EXEC`, and
a queued `XX` does not.

| step | result |
|---|---|
| learn (KV, 150 walks per state, 4 workers) | 12 states after 9 rounds, 1984 live queries |
| verify (400 walks per state) | **verified**, 4409 live queries |
| reference (150 walks per state) | 12 states, verified (4405 live queries) |
| `equivalent`, Redis against reference | **equivalent**, 0 differences |

All checks hold (`requires` a write and a `watch_a` for every `nil array`, `never` an array from another input, none
suspicious), and the `same_state` pairs say the same: `set_a watch_a set_nx` = `set_a watch_a` (a failed `NX` leaves no
trace); `watch_a set_xx` = `watch_a` (a failed `XX` neither); a successful conditional write is a write. The state count
(12) is lower than for the second client (19) because `discard` is not in the alphabet and, with one constant value,
`NX` writes whenever `SET` does and `XX` never changes the data: they differ only in what they do to a watch, which is
what the model shows. No candidate and no refutation in this run.

### The second client and conditional writes together

Alphabet (8): `set_nx set_xx other_set_a other_del_a watch_a multi exec get_a`. No adapter change. Thirteen words,
expected outputs written to `calls/v1_expected.json` before anything ran: the other client's write against a clean or
dirty watch, a failed `NX` or `XX` after a foreign write, queued `NX` and `XX` meeting a key that the other client set
or deleted before `EXEC`, and `EXEC` outside `MULTI` not ending a watch. **13 of 13 as expected.**

| step | result |
|---|---|
| learn (KV, 150 walks per state, 4 workers) | 19 states after 14 rounds, 3192 live queries |
| verify (400 walks per state) | **verified**, 7056 live queries |
| reference (150 walks per state) | 19 states, verified (7095 live queries) |
| `equivalent`, Redis against reference | **equivalent**, 0 differences |

The checks are those of the second-client run plus the conditional writes, and all hold. `same_state`: `watch_a
other_set_a` = `watch_a set_nx` (a foreign and an own write dirty alike); `other_set_a watch_a set_nx` = `other_set_a
watch_a`; `multi set_xx` = `multi get_a`; but `watch_a other_set_a` and `other_set_a watch_a` differ (`nil array`
against `array empty`: only a write after `WATCH` counts), and so do `multi set_nx` and `multi set_xx`. The state count
(19) equals that of the second-client run with a different alphabet; the two models are not the same machine, and no
reason for the equal count was looked for.

### Connection resets

Alphabet (8): `set_a get_a watch_a multi exec unwatch conn_reset flushall`. There is no second client: an own `set_a`
dirties the watch, and the second-client runs showed that an own and a foreign write do the same. `del_a`, `discard` and
`bad` are left out, so `flushall` is the only way to delete and `conn_reset` is a second way to leave `MULTI`.

Twenty words with expected outputs went into `calls/w1_expected.json` before the adapter was changed and before anything
ran, from memory of the Redis source (not re-read during the run): `UNWATCH` clears a dirty flag; a queued `UNWATCH`
does not, because `EXEC` checks the flag first; `FLUSHALL` dirties a watch only if the watched key exists; `RESET`
inside `MULTI` runs at once, drops the queue, the watch and the dirty flag, and keeps the data; a queued `FLUSHALL` runs
at `EXEC`, in queue order. The reference agreed with all 20 before Redis was asked, which shows only that the two came
from the same reading. **20 of 20 matched Redis on the first run.**

| step | result |
|---|---|
| learn (KV, 150 walks per state, 4 workers) | 14 states after 10 rounds, 2393 live queries |
| verify (400 walks per state) | **verified**, 5130 live queries, 5600 comparisons passed |
| reference (150 walks per state) | 14 states, verified (5178 queries) |
| `equivalent`, Redis against reference | **equivalent**, 0 differences |

The 14 states are 6 outside `MULTI` (key present or not, times no watch, a clean watch, a dirty watch), 6 in a `MULTI`
with a clean watch (empty queue: 2; a queue with commands: 4) and 2 in a `MULTI` with a dirty watch. The first hand
count was 12: `RESET` shows what the key was when `MULTI` began, so a queue with commands needs the key at the start and
the key `EXEC` would leave. A dirty `MULTI` ignores its queue, so only the key at the start matters. In `MULTI` a clean
watch and no watch are the same state (`watch_a multi` = `multi`): nothing can dirty it, since only queued commands run.

| check on the 14-state model | result |
|---|---|
| `requires`: `exec / nil array` needs an earlier `set_a / ok` or `flushall / ok` since the last `exec` answering an array or a nil array, `unwatch / ok` or `conn_reset` | holds, 14 of 14 states |
| `requires`: `exec / nil array` needs an earlier `watch_a / ok` since the same events; `exec / array ok` needs a queued command since the last `exec` or `conn_reset` | hold |
| `never`: any input but `exec` answering an array | holds |
| `absent_after`: after `conn_reset`, no `exec` array until `multi`; after `conn_reset` or `unwatch / ok`, no nil array until `watch_a` | hold |
| controls: two claims that were too strong on purpose | both fail with a witness (`conn_reset watch_a set_a multi exec` and `set_a conn_reset watch_a flushall multi exec`); reproduced on Redis and retracted |
| `same_state` | 21 predictions, written to `calls/w4_expected.json` before the run: **21 of 21 held** |
| `suspicious`, `error="^error"` | none; the errors are `EXEC without MULTI`, nested `MULTI` and `WATCH inside MULTI` |

A selection of the pairs, all as predicted. Equal: `watch_a set_a unwatch` = `set_a` (`UNWATCH` drops the dirty watch,
keeps the data); `set_a watch_a conn_reset` = `set_a` = `set_a watch_a unwatch` (two ways to drop a watch); `multi set_a
conn_reset` = `conn_reset` (the `SET` never ran); `watch_a flushall` = `watch_a` (`FLUSHALL` of an empty database does
not dirty); `watch_a set_a multi unwatch` = `watch_a set_a multi` (a dirty transaction ignores its queue, so a queued
`UNWATCH` cannot save it). Different: `set_a watch_a flushall` and `set_a flushall watch_a` (dirty against clean);
`set_a multi flushall` and `multi flushall` (`RESET` shows the key at the start of `MULTI`); `watch_a multi conn_reset`
and `watch_a` (`RESET` dropped the watch).

### Run-time errors in EXEC

Alphabet (8): `set_a sadd_a get_a del_a multi exec discard bad`. Key `a` is now absent, a string or a set; a set has the
one member `1`, so there is no growth. `SADD` works on an absent key or a set and fails with `WRONGTYPE` on a string;
`GET` fails on a set. Redis does not look at types when it queues, so inside `MULTI` both answer `queued` and fail only
at `EXEC`: a run-time error, as against `bad`, which Redis refuses while queueing and which dooms the transaction. There
is no second client, no watch and no reset in this run. The mapper did not change: it already answered `array with
error` when any element of the `EXEC` array is an error; it keeps neither the position nor the text of the error, which
is enough with one error kind.

Expected outputs of 23 words (`calls/x1_expected.json`) and a state count with its reasoning
(`calls/x2_predicted_states.md`) were written before the adapter was changed or anything ran: **27 states** = 3 outside
`MULTI` (key absent, string, set) + 3 in `MULTI` with an empty queue (the key at the start) + 18 in `MULTI` with
commands (key at the start, key after `EXEC`, any error: 3 x 3 x 2) + 3 in a doomed `MULTI` (only the start matters).
The reference agreed with the 23 words before Redis was asked, and **23 of 23 matched Redis on the first run**.

| step | result |
|---|---|
| learn (KV, 150 walks per state, 4 workers) | **27 states** after 15 rounds, 4477 live queries |
| verify (400 walks per state) | **verified**, 9988 live queries |
| reference (150 walks per state) | 27 states, verified (9977 queries) |
| `equivalent`, Redis against reference | **equivalent**, 0 differences |

What the words show, all as predicted: a run-time error gives `array with error` and not `EXECABORT`; the commands after
it still run (`set_a multi sadd_a del_a exec get_a` ends with `nil`: there is no rollback); the failed command changes
nothing; later commands see the effects of earlier ones in the same `EXEC`; `EXEC` ends `MULTI` either way; and
`EXECABORT` (a command refused at queue time) runs nothing and leaves the data.

| check on the 27-state model | result |
|---|---|
| `requires`: `exec / array with error` needs a queued `sadd_a` or `get_a` since the last `exec` or `discard` | holds, 27 of 27 states |
| `requires`: `exec / error EXECABORT` needs a `bad / error` since the last `multi / ok` | holds |
| `never`: any input but `exec` answering an array; `absent_after`: after `bad / error ERR wrong`, no `exec` array until `multi` or `discard` | hold |
| `absent_after`: after a queued `sadd_a` or `get_a`, no `EXECABORT` until `bad`, `multi` or `discard` (a claim that was predicted to hold) | **fails**, witness `multi bad get_a exec` (candidate `c6`) |
| controls, wrong on purpose: `never` an array with an error; an array with an error needs a queued `sadd_a` | both fail with a witness: `multi sadd_a get_a exec` and `sadd_a multi get_a exec` |
| `same_state` | 24 predictions, written to `calls/x5_expected.json` before the checks: **24 of 24 held** |
| `suspicious`, `error="^error"` | 2: `bad` inside `MULTI` and the `EXECABORT` after it |

The `absent_after` claim does not hold, and the model is right: the `bad` is a release, and a `get_a` queued after it
arms the trigger again while the transaction is already doomed. This is the same kind of mistake as `c3`. The `requires`
row and the corrected `absent_after` row say what was meant: a command that can only fail at run time cannot doom a
transaction. All five candidates were replayed on Redis and reproduced, and are retracted: the wrong property, the two
controls, and two that have the same words as the candidates of the first run (a refused command dooms the transaction).
Those two were expected, and none for `WRONGTYPE`, nested `MULTI` or `EXEC` and `DISCARD` outside `MULTI`; that
prediction was written after learning and the comparison with the reference, and before the checks
(`x2_predicted_states.md` says so).

A selection of the 24 pairs: `set_a multi sadd_a del_a exec` = the start (no rollback, so the string was deleted and the
connection is outside `MULTI`); `set_a multi sadd_a exec` = `set_a` (an error poisons nothing); `multi bad` = `multi
get_a bad` = `multi bad sadd_a` (a doomed `MULTI` ignores its queue), but `multi bad` and `set_a multi bad` differ (the
key at the start); `multi get_a` = `multi del_a` (from an absent key both leave it absent, without error) but `set_a
multi get_a` and `set_a multi del_a` differ (the key after `EXEC`).

### A set key with watch and the second client

Alphabet (8): `set_a sadd_a get_a watch_a multi exec other_set_a other_del_a`: the second-client alphabet with `sadd_a`
instead of `discard`, so `exec` is the only way out of `MULTI`. No change to the adapter or the mapper. Key `a` is
absent, a string or a set. A new reference, `ref_watch_types_adapter.py`, and `minimize_reference.py`.

Written before any run: 30 words with expected outputs (`calls/y1_expected.json`), 34 pairs of histories with "same
state or not" (`calls/y5_expected.json`), and a state count with its reasoning (`calls/y2_predicted_states.md`).
Expected: a `SADD` that creates a set dirties a watch; a `SADD` of a member that is there, a `SADD` on a string and a
`GET` on a set modify nothing and do not; and what a queued command does is decided by the key at `EXEC` time, which the
other client may have changed since the command was queued. **30 of 30 words matched Redis on the first run.**

The hand count was **40** states, and it was wrong. The minimizer, run on the reference before any run on Redis, says
**45**, and it disagreed with 3 of the 34 pairs. In a `MULTI` with no watch, `other_del_a` answers `int 1` when the key
is there and `int 0` when it is not, so an absent key is told apart from a present one even when the queue would leave
the same result. With that the count is 9 outside `MULTI` + 3 in a dirty `MULTI` + 12 in a `MULTI` with a clean watch +
21 in a `MULTI` with no watch (7 for an absent key, 7 for a string, 7 for a set) = 45. The recount came from the
minimizer's number, so it is not a prediction. The three pairs were changed to "different" before Redis ran, each marked
in `y5_expected.json` with `was_predicted_same` and the reason.

| step | result |
|---|---|
| learn (KV, 150 walks per state, 4 workers) | **45 states** after 31 rounds, 7775 live queries |
| verify (400 walks per state) | **verified**, 16739 live queries |
| reference (150 walks per state) | 45 states, verified (16812 queries) |
| `equivalent`, Redis against reference | **equivalent**, 0 differences |

| check on the 45-state model | result |
|---|---|
| `requires`: `exec / nil array` needs a `watch_a / ok` since the last `exec`; and a write that changes the key (`sadd_a / int 1`, `set_a / ok`, `other_set_a / ok`, `other_del_a / int 1`) | hold, 45 of 45 states |
| `never`: any input but `exec` answering an array; `requires`: `exec / array with error` needs a queued `sadd_a` or `get_a`; `absent_after`: after `exec / nil array`, no nil array until `watch_a` | hold |
| control, wrong on purpose: a nil array needs a `set_a / ok` or `other_set_a / ok` | fails, witness `watch_a sadd_a multi exec`; reproduced on Redis, retracted |
| `same_state` | 34 pairs: **34 of 34 held** (31 as first written, 3 revised before the run) |
| `suspicious`, `error="^error"` | none; the errors are `WRONGTYPE`, `EXEC without MULTI`, nested `MULTI` and `WATCH inside MULTI` |

What the pairs show: `sadd_a watch_a sadd_a`, `set_a watch_a sadd_a` and `sadd_a watch_a get_a` are each the same state
as the history without the last input (nothing was modified, so the watch stays clean); an own and a foreign `SET` over
a set dirty alike (`sadd_a watch_a set_a` = `sadd_a watch_a other_set_a`) but leave a different key (`watch_a sadd_a`
and `watch_a other_set_a` differ); in a clean watch, `set_a watch_a multi set_a` = `sadd_a watch_a multi set_a` (a
queued `SET` ends as a string from a string or from a set) but `watch_a multi set_a` and `set_a watch_a multi set_a`
differ (the other client's `DEL` dirties when the key is there and not when it is absent); `multi sadd_a get_a` differs
from `multi get_a sadd_a` (the `GET` fails on the set that the `SADD` made, or runs before it).

### The second client's SADD

Alphabet (8): `set_a sadd_a watch_a multi exec other_set_a other_sadd_a other_del_a`: the previous alphabet with `get_a`
replaced by `other_sadd_a` (`SADD a 1` on the second connection), so the other client has a writer of each type and a
deleter. One new input in the adapter and in `ref_watch_types_adapter.py`; the mapper is unchanged.

Before the adapter or the reference were changed, and before any run, 30 words (`calls/z1_expected.json`), 40 pairs of
histories (`calls/z5_expected.json`) and a state count with its reasoning (`calls/z2_predicted_states.md`) were written.
Writing them showed that this run is weaker than first thought. Outside `MULTI` a foreign `SADD` is the same command on
the same key as our own `sadd_a` (the same reply, the same effect on a watch), and `other_set_a` is the same as `set_a`,
so "does a foreign `SADD` of a member that is there leave a watch clean" was already answered by the previous run. The
new input differs only inside `MULTI`, where our commands are queued and the other client's run at once, and that is
what the words test: a foreign `SADD` between a queued command and `EXEC`, on a clean watch, a dirty watch and no watch.

The hand count was **38** states (9 outside `MULTI` + 3 in a dirty `MULTI` + 11 in a `MULTI` with a clean watch + 15 in
a `MULTI` with no watch). The minimizer, run afterwards, says 38 as well, and agreed with all 30 words and all 40 pairs;
so did Redis, which is the check that counts. No pair had to be revised.

| step | result |
|---|---|
| words on Redis | **30 of 30 as expected** |
| learn (KV, 150 walks per state, 4 workers) | **38 states** after 22 rounds, 6550 live queries |
| verify (400 walks per state) | **verified**, 14369 live queries |
| reference (150 walks per state) | 38 states after 23 rounds, verified (14405 queries) |
| `equivalent`, Redis against reference | **equivalent**, 0 differences; the two exported models are identical, state numbers included |

| check on the 38-state model | result |
|---|---|
| `requires`: `exec / nil array` needs a `watch_a / ok` since the last `exec`; and a write that changes the key | hold, 38 of 38 states |
| `never`: any input but `exec` answering an array; `requires`: `exec / array with error` needs a queued `sadd_a`; `absent_after`: after `exec / nil array`, no nil array until `watch_a`; `never`: `other_sadd_a` answering anything but `int 1`, `int 0` or `WRONGTYPE` | hold |
| control, wrong on purpose: a nil array needs a write by the other client | fails, witness `watch_a sadd_a multi exec`; reproduced on Redis, retracted |
| `same_state` | 40 pairs: **40 of 40 held**, none revised |
| `suspicious`, `error="^error"` | none |
| `suspicious`, default pattern | 1 entry, a false alarm: see below |

The default pattern for an error output also matches the mapper's own symbol `array with error` (an `EXEC` that ran and
had a failed queued command). After `multi other_set_a sadd_a exec` a second `exec` answers `EXEC without MULTI`,
because the first one ended the transaction: Redis does not roll back and does not keep the transaction open after a
run-time error. Replayed on Redis, reproduced, retracted. The previous run's summary has the same entry; its "none"
above was with `error="^error"` only. Naming the symbol without the word "error" would avoid it.

What the pairs show: a foreign `SADD` of a member that is there, or on a string, is the same state as the history
without it (`sadd_a watch_a other_sadd_a` = `sadd_a watch_a`), also inside `MULTI`; outside `MULTI` `other_sadd_a` =
`sadd_a` and `other_set_a` = `set_a`, but `multi other_sadd_a` and `multi sadd_a` differ (the foreign one made the set,
ours is only queued); the same queue on the same set is the same state in either order (`multi sadd_a other_sadd_a` =
`multi other_sadd_a sadd_a`); `multi sadd_a set_a` and `multi set_a` differ with no watch (they differ on a string,
which the other client can still make) but are the same under a clean watch, where the key cannot change.

## Limits

- One key, one value, one database. Several watched keys, `FLUSHDB`, `SELECT`, run-time errors other than `WRONGTYPE`,
  an unknown command at queue time and more than two connections are not covered.
- Each run has 8 inputs, so each leaves some out: the reset run has no second client and no `del_a`, `discard` or `bad`;
  the combined run has no own `set_a`, `del_a`, `discard` or `bad`; the run-time-error run has no watch, no second
  client and no reset; the last two runs have no `del_a`, `discard` or `bad`, and the last one no `get_a`. `unwatch`,
  `conn_reset` and `flushall` exist only on the first connection, and no run combines them with the second client or the
  conditional writes. `sadd_a` is combined with the watch and the second client, not with `discard`, `bad`, the resets
  or the conditional writes.
- The mapper keeps only whether any element of the `EXEC` array is an error, not which one or why. What the queued
  commands did shows only in later `GET`s. A second kind of error would need more.
- RESP2 only; no scripting, no expiry, no persistence (`--save ""`, `--appendonly no`).
- The first run has no reference: the agreement with the documentation is a reading of the model, not a mechanical
  check.
- Otchri itself was not run inside a container.
- The expected outputs, the references and the adapter come from the same reading of the documentation, so they share
  its misreadings; Redis itself is the independent check.

## What is in this folder

| file | what |
|---|---|
| `redis_adapter.py` | class `RedisDocker`: container lifecycle, a small RESP2 client over a unix socket, 17 inputs |
| `redis_mapper.py` | reply kind as the output symbol; the elements of an array are left out (they grow with the queue) |
| `ref_two_clients_adapter.py` | the transaction rules in plain Python, no Redis; same raw replies, so the same mapper. Has the 15 inputs up to the reset run (not `sadd_a`) |
| `ref_runtime_errors_adapter.py` | a smaller reference for the run-time-error run: one connection, key `a` absent, string or set; the 8 inputs of that run only |
| `ref_watch_types_adapter.py` | a reference for the two runs with a set key, watch and the second client: key absent, string or set; 9 inputs, 8 in each run |
| `minimize_reference.py` | the smallest Mealy machine of `ref_watch_types_adapter.py` over the alphabet given, found without Otchri, and a check of predicted words and `same_state` pairs against it |
| `check_expected.py` | compares `run_word` results with a file of expected outputs written before the run |
| `check_prediction_vs_reference.py` | runs an expected-outputs file on a Python reference (`... EXPECTED.json [REFERENCE.py]`) |
| `container_checks.py` | the container checks above |
| `task.md` | the task in the form of the other demos, reconstructed after the runs; not the text the session was given, and not run |
| `calls/` | call files and their outputs (paths shortened), by step: see below |
| `learned_models/` | `transactions_8_inputs`, `two_clients_8_inputs`, `conditional_writes_8_inputs`, `two_clients_conditional_writes_8_inputs`, `resets_8_inputs`, `runtime_errors_8_inputs`, `watch_types_8_inputs`, `foreign_sadd_8_inputs`, and the `_reference` of the last seven, each as text (per state: how it is reached, its moves and its self-loops) and as Graphviz `.dot`. Written with [export_models.py](../export_models.py) |

Calls, each with its `.out`; files named `*_expected.json` and `*_predicted_states.md` were written before the run they
belong to:

| step | calls |
|---|---|
| one connection | `r1` smoke test, `r2` learn and verify, `r3` checks, `r4` replay and retract, `r5` export |
| a second client | `t1` words, `t2` first learn and verify, `t3` and `t4` the refutation, `t5` learn and verify again, `t6` reference and comparisons, `t7` checks and export, `t8` replay and retract |
| conditional writes | `u1_expected.json`, `u1` words, `u2` learn and verify, `u3` reference and comparison, `u4` checks and export |
| both together | `v1_expected.json`, `v1` words, `v2` learn and verify, `v3` reference and comparison, `v4` checks and export |
| connection resets | `w1_expected.json` and `w1` words, `w2` learn and verify, `w3` reference and comparison, `w4_expected.json` and `w4` checks, `w5` two claims that are wrong on purpose, `w6` replay of their witnesses, `w7` retract and export |
| run-time errors | `x1_expected.json`, `x2_predicted_states.md` and `x1` words, `x3` learn and verify, `x4` reference and comparison, `x5_expected.json` and `x6` checks, controls and export, `x7` replay, `x8` retract and summary |
| a set key with watch | `y1_expected.json`, `y5_expected.json`, `y2_predicted_states.md` and `y1` words, `y3` learn and verify, `y4` reference and comparison, `y6` checks and export, `y7` replay, `y8` retract and summary |
| the second client's SADD | `z1_expected.json`, `z5_expected.json`, `z2_predicted_states.md` and `z1` words, `z3` learn and verify, `z4` reference and comparison, `z6` checks and export, `z7` replay, `z8` retract and summary |

The Otchri project of the run (traces, jobs and candidates) is not committed.

## Running it again

Needs Docker and the `redis:7-alpine` image.

```bash
uv sync --all-extras
.venv/bin/python demo/drive.py demo/redis/project demo/redis/calls/r2.json
```

`r2` learns the one-connection model and verifies it (about 45 s). Call files that check, replay or retract
(`check_model`, `run_word(candidate=...)`, `record_finding`) name jobs (`job_...`) and candidates (`c7`) of the original
project, whose trace store is not committed. They show what was asked; to run one on your own project, replace the ids
by those of your run.

The learning and verifying files (`r2`, `t5`, `u2`, `v2`, `w2`, `x3`, `y3`, `z3`) run on an empty project. Run again
from this folder on 2026-12-23, each gave the state count of its step above and was verified. `t2` is the first, smaller
learning run of the second-client step; run again it learned the 19 states at once instead of the 17 that were refuted.
`drive.py` replaces `$DEMO` in the call files by this folder, and the Otchri project goes to `demo/redis/project/`
(ignored by git).

If a run is killed hard, containers stay until their two hours are over. Remove them, and the pulled image if you want
it gone:

```bash
docker rm -f $(docker ps -aq --filter label=otchri-experiment=redis)
docker rmi redis:7-alpine
```
