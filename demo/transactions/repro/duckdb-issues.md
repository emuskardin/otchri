# DuckDB 2.0.1: two transaction issues

Two separate issues for [duckdb/duckdb](https://github.com/duckdb/duckdb/issues/new) (core: both reproduce with plain
SQL in the CLI), in the fields of its bug report template. Both were found with the transactions demo
(`demo/transactions`) and checked on the official v2.0.1 CLI and the Python client. Fill in Full Name and Affiliation
before submitting. Not checked on versions before 2.0.1 or on a nightly build.

---

## Issue 1

**Title:** `COMMIT` of an aborted transaction succeeds silently and discards its writes

### What happens?

After a statement fails inside a transaction, the transaction is aborted (later statements fail with "Current
transaction is aborted (please ROLLBACK)"). A `COMMIT` sent then returns no error, but commits nothing: every write
of the transaction is discarded. The same holds for `commit()` in the Python client.

The client has no way to learn from the commit that nothing was committed. A program that handles the statement's
error and then commits, or that only checks the result of `COMMIT`, loses its writes while every call it checks
reports success. When a commit fails for another reason (a conflict detected at commit), DuckDB does raise
`TransactionContext Error: Failed to commit: ...` (second example below), so an aborted transaction is the one case
where a commit that commits nothing looks like a successful one.

Expected: `COMMIT` of an aborted transaction raises an error (for example "Current transaction is aborted, rolled
back instead of committed"), as a failed commit does. PostgreSQL, which also aborts a transaction on an error, at
least answers such a `COMMIT` with the command tag `ROLLBACK`, not `COMMIT`.

### To Reproduce

SQL (CLI, `duckdb < commit.sql`):

```sql
CREATE TABLE t (k INTEGER PRIMARY KEY);
BEGIN;
INSERT INTO t VALUES (1);
INSERT INTO t VALUES (1);
COMMIT;
SELECT count(*) AS committed_rows FROM t;
```

Output (the only error is the expected constraint violation; `COMMIT` reports nothing, and the row is gone):

```
Constraint Error: PRIMARY KEY or UNIQUE constraint violation: duplicate key "1"
┌────────────────┐
│ committed_rows │
│     int64      │
├────────────────┤
│              0 │
└────────────────┘
```

Python:

```python
import duckdb

con = duckdb.connect()
con.execute("CREATE TABLE t (k INTEGER PRIMARY KEY)")

# 1. An error aborts the transaction; commit() then reports success and discards the insert.
con.begin()
con.execute("INSERT INTO t VALUES (1)")
try:
    con.execute("INSERT INTO t VALUES (1)")
except duckdb.ConstraintException as e:
    print("expected:", e)
con.commit()  # no exception
print("after commit():", con.execute("SELECT count(*) FROM t").fetchone()[0], "rows")

# 2. For comparison: when the commit itself fails, commit() does raise.
other = con.cursor()  # a second connection to the same database
con.begin()
con.execute("INSERT INTO t VALUES (2)")
other.execute("INSERT INTO t VALUES (2)")  # autocommitted
try:
    con.commit()
except duckdb.TransactionException as e:
    print("commit() raised:", e)
```

Output:

```
expected: Constraint Error: PRIMARY KEY or UNIQUE constraint violation: duplicate key "1"
after commit(): 0 rows
commit() raised: TransactionContext Error: Failed to commit: PRIMARY KEY or UNIQUE constraint violation: duplicate key "2"
```

The same happens with any error that aborts the transaction (see issue 2), and with SQL `COMMIT` sent through
`execute` instead of `commit()`.

### Environment

- **OS:** Ubuntu 26.04.1 LTS, x86_64
- **DuckDB Version:** v2.0.1 (8d78114e90)
- **DuckDB Client:** CLI, and Python (duckdb 2.0.1 on Python 3.12.12)
- **Hardware:** not relevant
- **Full Name:** <!-- fill in -->
- **Affiliation:** <!-- fill in -->

### Before Submitting

- [x] Did you include all relevant configuration (e.g., CPU architecture, Linux distribution) to reproduce the issue? Yes, I have
- [x] Did you include all code required to reproduce the issue? Yes, I have
- **Did you include all relevant data sets for reproducing the issue?** Not applicable - the reproduction does not
  require a data set

---

## Issue 2

**Title:** Parser and binder errors abort the transaction, contrary to the design stated in #8352

### What happens?

In #8352 the maintainers explained that, by design, "Parser exceptions and binder exceptions do not invalidate
transactions", because they are usually typos in interactive use. In v2.0.1 they do: a syntax error, a missing
column or a missing table inside a transaction aborts it, the next statement fails with "Current transaction is
aborted (please ROLLBACK)", and because of issue 1 the following `COMMIT` reports success and discards every
earlier write. So a single typo in an interactive session silently loses the transaction's work.

Expected: as described in #8352, a parser, binder or catalog error is reported and the transaction continues. If
the design has changed since, then the documentation should say which errors abort a transaction, and `COMMIT`
should not succeed silently afterwards (issue 1).

### To Reproduce

SQL (CLI), with the typo:

```sql
CREATE TABLE t (k INTEGER);
BEGIN;
INSERT INTO t VALUES (1);
SELEC 1;
INSERT INTO t VALUES (2);
COMMIT;
SELECT count(*) AS committed_rows FROM t;
```

Output:

```
Parser Error: syntax error at or near "1"

LINE 1: SELEC 1;
              ^
TransactionContext Error: Current transaction is aborted (please ROLLBACK)
┌────────────────┐
│ committed_rows │
│     int64      │
├────────────────┤
│              0 │
└────────────────┘
```

Replacing `SELEC 1;` with `SELECT nope FROM t;` (Binder Error) or `SELECT * FROM missing;` (Catalog Error) gives the
same result: the next `INSERT` fails with "Current transaction is aborted", `COMMIT` reports nothing, and 0 rows are
committed. The Python client behaves the same, whether the transaction is started with `con.begin()` or
`con.execute("BEGIN")`.

### Environment

- **OS:** Ubuntu 26.04.1 LTS, x86_64
- **DuckDB Version:** v2.0.1 (8d78114e90)
- **DuckDB Client:** CLI, and Python (duckdb 2.0.1 on Python 3.12.12)
- **Hardware:** not relevant
- **Full Name:** <!-- fill in -->
- **Affiliation:** <!-- fill in -->

### Before Submitting

- [x] Did you include all relevant configuration (e.g., CPU architecture, Linux distribution) to reproduce the issue? Yes, I have
- [x] Did you include all code required to reproduce the issue? Yes, I have
- **Did you include all relevant data sets for reproducing the issue?** Not applicable - the reproduction does not
  require a data set
