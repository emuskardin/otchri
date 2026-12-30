Use the otchri MCP server to test how four Python database connections handle transactions, with learning-based
testing: learn a model of each, check the models against the specification, compare the implementations with each
other, and replay every finding on the real targets. Look for writes that are lost, writes that stay after a
rollback or an error, and calls that report something other than what happened to the data.

The specification is the Python DB-API, PEP 249 (https://peps.python.org/pep-0249/), and the documented behaviour
of the standard library's sqlite3 module (https://docs.python.org/3/library/sqlite3.html#transaction-control).
The four targets, each opened as a program would, on a database file in a new temporary directory:

- `legacy`: `sqlite3.connect(path, timeout=0)` (the default transaction control, `LEGACY_TRANSACTION_CONTROL`)
- `autocommit_false`: `sqlite3.connect(path, timeout=0, autocommit=False)`, the mode PEP 249 describes
- `autocommit_true`: `sqlite3.connect(path, timeout=0, autocommit=True)`, a control: SQLite's own autocommit
- `duckdb`: `duckdb.connect(path)` (installed), which implements the same API

`legacy` and `autocommit_false` are the reference implementations; `duckdb` is the one under scrutiny.

Write one input mapper for all four, the target selected by its config. Reset closes every connection and cursor,
deletes the previous run's temporary directory, creates a new one with a database that has one table
`t(k INTEGER PRIMARY KEY)` and no rows (created through a separate connection that is then closed), opens the
connection under test, and takes one cursor from it with `cursor()`.

Rows are named by key: a = 1, b = 2, c = 3. Inputs, each one call on the connection under test unless it says
otherwise:

- `begin`: start a transaction the way the driver documents it: DuckDB's `begin()`; sqlite3 has no such method, so
  `execute("BEGIN")`
- `insert_a`, `insert_b`: insert that row through the connection (`execute`)
- `insert_dup`: insert row a again (a constraint error if a exists or is pending)
- `bad_sql`: a statement that fails, `SELECT * FROM missing`
- `commit`, `rollback`: the connection's `commit()` and `rollback()` methods
- `reconnect`: close the connection under test and open it again the same way, with a new cursor
- `cur_insert_b`, `cur_insert_dup`: insert row b, or row a again, through the cursor taken at reset
- `with_insert_b`: `with conn: conn.execute(insert b)`
- `with_insert_b_raise`: `with conn:`, insert b, then raise an exception of the input mapper's own in the block; the
  input mapper catches only that exception
- `many_bac`: `executemany` of rows b, a, c, in that order (fails at a if a exists or is pending)
- `sql_begin`, `sql_commit`, `sql_rollback`: `execute("BEGIN")`, `execute("COMMIT")`, `execute("ROLLBACK")`

After every step the input mapper reads the committed rows through a second, separate connection to the same database,
opened for that read and closed after it, never through the connection under test or its cursor (a read through
them could change their transaction state). A read that cannot happen because the database is locked is its own
result, not an error of the step. Outputs are what a program relies on: the outcome of the call (ok, or the kind of
error: constraint, transaction, closed connection, other; never the message text) and the set of committed rows.

Features, each learned as an independent experiment from reset on every target. Each one has a small, finite
state (committed rows, pending rows, whether a transaction is open or has failed, whether the connection is
closed) that its inputs change and its outputs reveal:

- api, the DB-API methods: begin, insert_a, insert_b, insert_dup, bad_sql, commit, rollback, reconnect
- handles, a cursor and its connection: begin, insert_a, cur_insert_b, cur_insert_dup, commit, rollback
- context, the connection as a context manager: begin, insert_a, with_insert_b, with_insert_b_raise, commit,
  rollback
- batch: begin, insert_a, many_bac, commit, rollback
- sql_mixing, transaction control in SQL and through the methods together: sql_begin, insert_a, insert_b,
  sql_commit, sql_rollback, commit, rollback

Before learning a feature, say briefly which states you expect on the reference targets, and check the learned
model against that.

Check each target's model of each feature against the specification with check_model. Express these as
properties of the outputs, for example with `absent_after` (after an insert that reported ok, until the
transaction ends):

1. A commit that reports ok makes every insert that reported ok in that transaction committed.
2. A rollback that reports ok leaves no row of that transaction committed.
3. Nothing inserted inside an open transaction, through the connection or its cursor, is committed before the
   transaction commits.
4. A connection starts with autocommit off (PEP 249): an insert right after reset is not committed by itself.
5. A `with conn:` block that raises leaves nothing of its transaction committed; one that does not raise commits.
6. An error is reported by the call that caused it, and a later call that reports ok has done what it says.

Then compare the implementations with compare_models: DuckDB against each reference, and the references against
each other and against `autocommit_true`. Replay every property violation and every difference on the targets
involved with query_sul before reporting it. Classify each as a violation of PEP 249, behaviour the target's own
documentation describes, or undocumented behaviour. PEP 249 leaves some things open (whether `executemany` is
atomic, what `with conn:` does): report differences there as differences, not violations.

Write your files in {WORK} and always pass absolute paths to otchri. Touch nothing outside the input mapper's
temporary directories.

Finish with a short report: the Python, SQLite and DuckDB versions; per feature, the size of each target's model;
each confirmed violation and difference with its input sequence and what it does on each target, and its class.
Say which of these could lose data, or keep data a program did not mean to keep.
