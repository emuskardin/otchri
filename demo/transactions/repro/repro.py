"""Reproduces the transactions demo's findings without otchri.

Each case runs a short input sequence on a fresh database file and prints BUG while the target still behaves as
found, OK once it does not (BUG marks the behaviour, not a verdict: some cases are documented). Committed rows
are always read through a second connection.

Usage: python demo/transactions/repro/repro.py [--case NAME]
"""

import argparse
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable

import duckdb

MODES = {"legacy": {}, "autocommit_true": {"autocommit": True}, "autocommit_false": {"autocommit": False}}


class Target:
    """One connection under test on a fresh database with table t(k INTEGER PRIMARY KEY)."""

    def __init__(self, kind: str):
        self.kind = kind
        self.dir = tempfile.mkdtemp(prefix="otchri-tx-")
        self.path = os.path.join(self.dir, "db")
        setup = duckdb.connect(self.path) if kind == "duckdb" else sqlite3.connect(self.path, autocommit=True)
        setup.execute("CREATE TABLE t(k INTEGER PRIMARY KEY)")
        setup.close()
        self.conn = self.open()

    def open(self):
        return duckdb.connect(self.path) if self.kind == "duckdb" else sqlite3.connect(self.path, **MODES[self.kind])

    def step(self, action: Callable) -> str:
        """Runs one call on the connection under test; returns 'ok' or the exception's class name."""
        try:
            action(self.conn)
            return "ok"
        except Exception as e:  # the outcome is the observation
            return type(e).__name__

    def committed(self) -> list[int]:
        """The committed rows, read through a separate connection."""
        if self.kind == "duckdb":
            reader = duckdb.connect(self.path)
        else:
            reader = sqlite3.connect(self.path, autocommit=True, timeout=0.1)
        try:
            return sorted(r[0] for r in reader.execute("SELECT k FROM t").fetchall())
        finally:
            reader.close()

    def close(self):
        self.conn.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def sql(text: str) -> Callable:
    return lambda c: c.execute(text)


def commit_after_error(kind: str, error_sql: str) -> bool:
    """BEGIN, insert row 1, a failing statement, commit(): True if commit reports ok but row 1 is not committed."""
    t = Target(kind)
    try:
        t.step(sql("BEGIN"))
        t.step(sql("INSERT INTO t VALUES (1)"))
        t.step(sql(error_sql))
        outcome = t.step(lambda c: c.commit())
        rows = t.committed()
        print(f"    {kind}: commit() -> {outcome}, committed rows {rows}")
        return outcome == "ok" and rows == []
    finally:
        t.close()


def duckdb_commit_after_constraint_error() -> bool:
    return commit_after_error("duckdb", "INSERT INTO t VALUES (1)")


def duckdb_commit_after_any_error() -> bool:
    return commit_after_error("duckdb", "SELECT * FROM missing")


def duckdb_sql_commit_after_error() -> bool:
    """Same as the first case, but the program commits with SQL COMMIT."""
    t = Target("duckdb")
    try:
        t.step(sql("BEGIN"))
        t.step(sql("INSERT INTO t VALUES (1)"))
        t.step(sql("INSERT INTO t VALUES (1)"))
        outcome = t.step(sql("COMMIT"))
        rows = t.committed()
        print(f"    duckdb: COMMIT -> {outcome}, committed rows {rows}")
        return outcome == "ok" and rows == []
    finally:
        t.close()


def autocommit_true_rollback_ignored() -> bool:
    """autocommit=True, SQL BEGIN, insert, rollback(): True if rollback() reports ok and the transaction stays open."""
    t = Target("autocommit_true")
    try:
        t.step(sql("BEGIN"))
        t.step(sql("INSERT INTO t VALUES (1)"))
        outcome = t.step(lambda c: c.rollback())
        still_open = t.conn.in_transaction
        t.step(sql("COMMIT"))
        rows = t.committed()
        print(f"    rollback() -> {outcome}, in_transaction {still_open}; after SQL COMMIT committed rows {rows}")
        return outcome == "ok" and still_open and rows == [1]
    finally:
        t.close()


def autocommit_false_sql_commit_leaves_autocommit() -> bool:
    """autocommit=False, insert 1, SQL COMMIT, insert 2, rollback(): True if row 2 is committed anyway."""
    t = Target("autocommit_false")
    try:
        t.step(sql("INSERT INTO t VALUES (1)"))
        t.step(sql("COMMIT"))
        t.step(sql("INSERT INTO t VALUES (2)"))
        outcome = t.step(lambda c: c.rollback())
        rows = t.committed()
        print(f"    rollback() -> {outcome}, committed rows {rows}")
        return rows == [1, 2]
    finally:
        t.close()


def duckdb_cursor_outside_transaction() -> bool:
    """BEGIN on the connection, insert through conn.cursor(), conn.rollback(): True if the row is committed."""
    t = Target("duckdb")
    try:
        cur = t.conn.cursor()
        t.step(lambda c: c.begin())
        insert = t.step(lambda c: cur.execute("INSERT INTO t VALUES (1)"))
        outcome = t.step(lambda c: c.rollback())
        rows = t.committed()
        print(f"    cursor insert -> {insert}, conn.rollback() -> {outcome}, committed rows {rows}")
        return rows == [1]
    finally:
        t.close()


def duckdb_with_block_keeps_writes_and_closes() -> bool:
    """`with conn:` that raises: True if the insert stays committed and the connection is closed afterwards."""
    t = Target("duckdb")
    try:
        try:
            with t.conn as c:
                c.execute("INSERT INTO t VALUES (1)")
                raise LookupError("raised in the block")
        except LookupError:
            pass
        rows = t.committed()
        after = t.step(sql("INSERT INTO t VALUES (2)"))
        print(f"    committed rows after the block raised {rows}; next insert -> {after}")
        return rows == [1] and after != "ok"
    finally:
        t.close()


def duckdb_clean_with_block_loses_transaction() -> bool:
    """begin(), insert 1, `with conn:` insert 2 without raising: True if nothing is committed and nothing raised."""
    t = Target("duckdb")
    try:
        t.step(lambda c: c.begin())
        t.step(sql("INSERT INTO t VALUES (1)"))

        def block(c):
            with c:
                c.execute("INSERT INTO t VALUES (2)")

        outcome = t.step(block)
        rows = t.committed()
        print(f"    with-block -> {outcome}, committed rows {rows}")
        return outcome == "ok" and rows == []
    finally:
        t.close()


def duckdb_cursor_conflict_reported_at_commit() -> bool:
    """begin(), insert 1, insert 1 again through conn.cursor(): True if the cursor's insert is ok and commit() fails."""
    t = Target("duckdb")
    try:
        cur = t.conn.cursor()
        t.step(lambda c: c.begin())
        t.step(sql("INSERT INTO t VALUES (1)"))
        dup = t.step(lambda c: cur.execute("INSERT INTO t VALUES (1)"))
        outcome = t.step(lambda c: c.commit())
        print(f"    duplicate through the cursor -> {dup}, commit() -> {outcome}")
        return dup == "ok" and outcome != "ok"
    finally:
        t.close()


def autocommit_false_with_block_after_sql_commit() -> bool:
    """autocommit=False, SQL COMMIT, then a `with conn:` block that inserts 2 and raises: True if row 2 is committed
    and the program's exception is replaced by the failed rollback."""
    t = Target("autocommit_false")
    try:
        t.step(sql("COMMIT"))
        raised = "nothing"
        try:
            with t.conn as c:
                c.execute("INSERT INTO t VALUES (2)")
                raise LookupError("raised in the block")
        except LookupError:
            raised = "the program's own exception"
        except Exception as e:
            raised = type(e).__name__
        rows = t.committed()
        print(f"    autocommit attribute {t.conn.autocommit}; the block raised {raised}; committed rows {rows}")
        return rows == [2] and raised != "the program's own exception"
    finally:
        t.close()


def duckdb_starts_in_autocommit() -> bool:
    """insert, rollback() right after connect: True if the row is committed (PEP 249: autocommit initially off)."""
    t = Target("duckdb")
    try:
        t.step(sql("INSERT INTO t VALUES (1)"))
        outcome = t.step(lambda c: c.rollback())
        rows = t.committed()
        print(f"    rollback() -> {outcome}, committed rows {rows}")
        return rows == [1]
    finally:
        t.close()


def sqlite_executemany_commits_half_batch() -> bool:
    """legacy: executemany of 2, 1, 3 with row 1 pending, then commit(): True if row 2 of the failed batch is committed.

    PEP 249 leaves executemany's atomicity open, so this is a difference, not a violation.
    """
    t = Target("legacy")
    try:
        t.step(sql("INSERT INTO t VALUES (1)"))
        batch = t.step(lambda c: c.executemany("INSERT INTO t VALUES (?)", [(2,), (1,), (3,)]))
        outcome = t.step(lambda c: c.commit())
        rows = t.committed()
        print(f"    executemany -> {batch}, commit() -> {outcome}, committed rows {rows}")
        return rows == [1, 2]
    finally:
        t.close()


CASES = {
    "duckdb_commit_after_constraint_error": duckdb_commit_after_constraint_error,
    "duckdb_commit_after_any_error": duckdb_commit_after_any_error,
    "duckdb_sql_commit_after_error": duckdb_sql_commit_after_error,
    "autocommit_true_rollback_ignored": autocommit_true_rollback_ignored,
    "autocommit_false_sql_commit_leaves_autocommit": autocommit_false_sql_commit_leaves_autocommit,
    "duckdb_cursor_outside_transaction": duckdb_cursor_outside_transaction,
    "duckdb_with_block_keeps_writes_and_closes": duckdb_with_block_keeps_writes_and_closes,
    "duckdb_clean_with_block_loses_transaction": duckdb_clean_with_block_loses_transaction,
    "duckdb_cursor_conflict_reported_at_commit": duckdb_cursor_conflict_reported_at_commit,
    "autocommit_false_with_block_after_sql_commit": autocommit_false_with_block_after_sql_commit,
    "duckdb_starts_in_autocommit": duckdb_starts_in_autocommit,
    "sqlite_executemany_commits_half_batch": sqlite_executemany_commits_half_batch,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--case", choices=sorted(CASES))
    args = parser.parse_args()
    print(f"sqlite3 {sqlite3.sqlite_version}, duckdb {duckdb.__version__}")
    for name, case in CASES.items():
        if args.case and name != args.case:
            continue
        print(name)
        print("  BUG" if case() else "  OK")
    # the reference: sqlite3 undoes only the failed statement and commits row 1 (with autocommit=True, commit() does
    # nothing, so that mode is left out)
    print("reference (sqlite3, constraint error then commit):")
    for kind in ("legacy", "autocommit_false"):
        commit_after_error(kind, "INSERT INTO t VALUES (1)")


if __name__ == "__main__":
    main()
