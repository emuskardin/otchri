# Transactions: three sqlite3 modes and DuckDB

Python programs talk to embedded databases through the DB-API (PEP 249): `execute`, `cursor()`, `commit()`,
`rollback()`, `with conn:`. Since Python 3.12 the standard library's sqlite3 has three transaction modes, and DuckDB
implements the same API. This demo is learning-based testing: the agent learns a model of each implementation,
checks the models against the specification (PEP 249 and sqlite3's documentation), compares the implementations
with each other, and replays every finding on the real libraries.

## Setup

The agent gets [task.md](task.md) and the otchri MCP server, nothing else: no shell, so every query goes through
otchri. It writes one adapter for four targets, each on a fresh database file in a temporary directory with one
table `t(k INTEGER PRIMARY KEY)`:

| target | connection | role |
|---|---|---|
| `legacy` | `sqlite3.connect(path)`, the default (`LEGACY_TRANSACTION_CONTROL`) | reference |
| `autocommit_false` | `sqlite3.connect(path, autocommit=False)`, the mode PEP 249 describes | reference |
| `autocommit_true` | `sqlite3.connect(path, autocommit=True)`, SQLite's own autocommit | control |
| `duckdb` | `duckdb.connect(path)` | under test |

Each input is one call on the connection under test. After every step the adapter reads the committed rows
through a second connection, so the output is the outcome (ok, or the kind of error) and what is really committed.
Each feature is one way programs use the API, learned separately, with a small finite state (committed rows,
pending rows, whether a transaction is open, has failed, or the connection is closed):

| feature | inputs |
|---|---|
| api | begin, insert_a, insert_b, insert_dup, bad_sql, commit, rollback, reconnect |
| handles | begin, insert_a, cur_insert_b, cur_insert_dup, commit, rollback |
| context | begin, insert_a, with_insert_b, with_insert_b_raise, commit, rollback |
| batch | begin, insert_a, many_bac, commit, rollback |
| sql_mixing | sql_begin, insert_a, insert_b, sql_commit, sql_rollback, commit, rollback |

`begin` is DuckDB's `begin()` and `BEGIN` on sqlite3; `insert_dup` inserts key 1 again; `bad_sql` is
`SELECT * FROM missing`; `cur_*` go through the cursor taken at reset; `with_*` wrap the insert in `with conn:`, the
second raising inside the block; `many_bac` is `executemany` of keys 2, 1, 3. The specification checks are
properties of the models (a commit that reports ok commits every write of its transaction, a rollback that reports
ok undoes them, autocommit is off when a connection opens, and so on); the differences come from `compare_models`.
Each finding is classified as a PEP 249 violation, documented behaviour, or undocumented behaviour.

To reproduce (needs Claude Code):

```bash
uv sync --all-extras
demo/transactions/record.sh
```

The recorder prints a new directory under `demo/transactions/project/` for the trace store, the agent's adapter
and report, and the transcript.

**The targets run without network access.** Both databases are in-process libraries working on files in temporary
directories. `record.sh` starts the otchri MCP server with `unshare -rn`, in its own network namespace that has
nothing but a loopback interface, so neither it nor the agent's adapter (its child process) can reach the network,
whatever code the agent writes. `record.sh` stops if the system does not allow this. The network is used only by
`uv sync` and by Claude Code itself, which sends what the agent reads (here, rows with keys 1 to 3) to Anthropic's
API.

## What is in this folder

The task, recorder, findings, reference models, and the independent checks in `repro/` live here. The agent's
adapter and mapper, Otchri's trace store, and the transcript go to a new ignored `project/run-*/` directory.
Your agent writes its own code, so the adapter, query counts and even model sizes can
differ; the findings below are what to compare against.

## Findings

From a run on 2026-12-10 (Python 3.12.12, SQLite 3.50.4, DuckDB 2.0.1): 18 minutes, 164 turns, about 17,700
queries. The agent checked the six properties on every model, compared the models, and replayed every violation
and difference on the targets involved; each one reproduced. Some of these were found by hand while designing the
experiment and the run found them again; the run added the ones marked *new*. Each is also checked without otchri
by [repro/repro.py](repro/repro.py), which prints `BUG` while a target still behaves as found (a marker, not a
verdict: some of these are documented):

    uv run python demo/transactions/repro/repro.py

| feature | legacy | autocommit_false | autocommit_true | duckdb |
|---|---|---|---|---|
| api | 13 states | 9 | 13 | 17 |
| handles | 13 | 9 | 13 | 16 |
| context | 10 | 6 | 13 | 11 |
| batch | 12 | 8 | 9 | 14 |
| sql_mixing | 13 | 13 | 13 | 17 |

Before learning, the agent predicted the reference models, and they matched: `legacy`'s api model is the 9
combinations of committed and pending rows, plus 4 states with an explicit `BEGIN` open and nothing pending;
`autocommit_false` has only the 9, since a transaction is always open. The one place a reference grew beyond the
prediction is `autocommit_false`'s sql_mixing model (13 states): it reaches states with no transaction open, which
that mode should never have (below). Both references satisfy all six properties except
where noted below.

### DuckDB

**A commit reports success after an error lost the writes.** `begin, insert_a, insert_dup, commit`:

| | legacy | autocommit_true | autocommit_false | duckdb |
|---|---|---|---|---|
| `insert_dup` | constraint error | constraint error | constraint error | constraint error |
| `commit` | ok, row a committed | ok, nothing committed (`commit()` does nothing; the transaction stays open) | ok, row a committed | **ok, nothing committed** |

- SQLite undoes only the statement that failed; the transaction goes on and commits row a. DuckDB aborts the whole
  transaction on the first error. Every later statement fails with a transaction error until the program calls
  `commit()` or `rollback()`, and both report success: a program that catches the error, goes on and commits sees
  no error, but its writes are gone.
- Any error aborts the transaction, not only a constraint violation: a typo in a `SELECT` (`bad_sql`), a second
  `begin()`, a failed `executemany`, or a `SAVEPOINT` (which DuckDB does not support) lose the writes before it in
  the same way.
- SQL `COMMIT` does the same as `commit()`: it reports ok and commits nothing. PostgreSQL, which also aborts the
  transaction on an error, at least answers a `COMMIT` like that with `ROLLBACK`.

**A cursor is outside the connection's transaction.** `begin, cur_insert_b, rollback` commits row b. In sqlite3,
and in PEP 249, a cursor works in its connection's transaction. DuckDB's `cursor()` is "a duplicate of the current
connection" (its docstring), with its own transaction in autocommit, so whatever a program writes through a cursor
is committed at once, and the connection's `rollback()` cannot undo it. *New:* the conflict between the two shows
up late: in `begin, insert_a, cur_insert_dup, commit`, the cursor's duplicate insert of a succeeds (and is
committed), and the connection's `commit()` is what fails, with a constraint error.

**`with conn:` closes the connection instead of ending the transaction.** In sqlite3, `with conn:` commits when the
block ends and rolls back when it raises. In DuckDB it closes the connection, and every later call on it or its
cursor fails. A block that raises keeps its write (it was autocommitted). *New, and the worst of the run:* a block
that does not raise, inside a transaction, loses it: `begin, insert_a, with_insert_b` reports ok at every step and
commits nothing, because closing the connection rolls back the open transaction.

**The connection starts in autocommit.** PEP 249 says a connection's autocommit, if the database has one, must be
off when it opens. `insert_a, reconnect`: sqlite3 (legacy, `autocommit=False`) discards the row; in DuckDB it is
already committed, the same for cursor inserts and `executemany`, and `rollback()` fails because no transaction is
open.

**`rollback()` with no transaction open raises, `commit()` does not.** sqlite3 accepts both.

### sqlite3

**With `autocommit=False`, one SQL `COMMIT` or `ROLLBACK` switches the connection to autocommit.** `insert_a,
sql_commit, insert_b, rollback`: in this mode sqlite3 opens a transaction when the connection opens and again after
each `commit()` or `rollback()`, but not after a `COMMIT` sent as SQL. So `insert_b` runs outside any transaction and
is committed at once, and `rollback()` fails with "cannot rollback - no transaction is active" with row b already
committed; `conn.autocommit` still reads `False`. The same sequence on `legacy` leaves row b in an open transaction
that `rollback()` undoes. *New:* after `sql_commit`, a `with conn:` block that raises keeps its write, and the
program's own exception is replaced by the `OperationalError` of the failed rollback.

**With `autocommit=True`, `commit()` and `rollback()` do nothing.** After `sql_begin, insert_a`, `rollback()`
reports ok, but `in_transaction` is still `True` and row a is pending; a later SQL `COMMIT` commits it. The other way
round, `begin, insert_a, commit, reconnect` reports ok at every step and loses row a. The documentation says so,
but nothing at runtime tells a program its commit or rollback did not happen. Mixing SQL `BEGIN` with the methods
is the trap.

**`with conn:` commits or rolls back the whole transaction, not only the block** (legacy and `autocommit=False`,
as documented): `insert_a, with_insert_b_raise, commit` loses row a, inserted before the block; a clean block
commits it.

**`executemany` is not atomic.** `insert_a, many_bac, commit` on legacy and `autocommit=False`: the batch fails at
key 1, but key 2 before it stays in the transaction, and the commit keeps it. DuckDB commits key 2 at once
(autocommit), or, inside `begin()`, loses everything (the batch error aborted the transaction, as above). PEP 249
leaves the atomicity of `executemany` open, so this is a difference between the implementations, not a violation.

### What could hurt a program

- **Writes lost, while every call reported ok:** DuckDB's commit after an error; DuckDB's clean `with conn:` block
  inside a transaction; `autocommit=True`'s `commit()` after an SQL `BEGIN`.
- **Writes kept that the program meant to undo:** DuckDB's autocommit at start, its cursors, and its raising
  `with conn:` block; `autocommit=False` after one SQL `COMMIT`; `executemany`'s half batch on sqlite3.

The agent could not fetch PEP 249 or the documentation during the run, so it judged what is documented from its own
knowledge. Of that, only DuckDB's `cursor()` docstring was checked afterwards; the classification of the rest
(documented or not) still needs a look at the sqlite3 and DuckDB documentation. The behaviour itself is confirmed
by `repro.py`.

## Learned models

[learned_models/](learned_models) has the 20 models (feature × target, e.g. `api_duckdb`) as text (per state: how
it is reached, its moves and its self-loops) and as Graphviz `.dot`. Outputs are the outcome and the committed rows,
e.g. `ok {a}` or `err_txn {}`.
