"""One input mapper for four DB-API connections: sqlite3 (legacy, autocommit=False, autocommit=True) and duckdb.

config: {"target": "legacy" | "autocommit_false" | "autocommit_true" | "duckdb"}

Every step returns the outcome of the call (exception class names and message, or ok) and the committed rows,
read through a second connection that is opened for the read and closed after it.
"""
import os
import shutil
import sqlite3
import sys
import tempfile

import duckdb

from otchri.input_mapper import InputMapper, action

KEYS = {"a": 1, "b": 2, "c": 3}
NAMES = {v: k for k, v in KEYS.items()}
INSERT = "INSERT INTO t VALUES (?)"


class InputMapperAbort(Exception):
    """Raised by the input mapper inside a `with conn:` block; the only exception it catches there."""


class DBAPI(InputMapper):
    def setup(self):
        self.target = self.config.get("target", "legacy")
        assert self.target in ("legacy", "autocommit_false", "autocommit_true", "duckdb"), self.target
        self.tmpdir = None
        self.path = None
        self.conn = None
        self.cur = None

    # ---- connection handling -------------------------------------------------------------------
    def _open(self):
        t = self.target
        if t == "duckdb":
            return duckdb.connect(self.path)
        if t == "legacy":
            return sqlite3.connect(self.path, timeout=0)
        if t == "autocommit_false":
            return sqlite3.connect(self.path, timeout=0, autocommit=False)
        return sqlite3.connect(self.path, timeout=0, autocommit=True)

    def _close_all(self):
        for h in (self.cur, self.conn):
            if h is not None:
                try:
                    h.close()
                except Exception:
                    pass
        self.cur = None
        self.conn = None

    def reset(self):
        self._close_all()
        if self.tmpdir is not None:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
        self.tmpdir = tempfile.mkdtemp(prefix=f"otchri_tx_{self.target}_w{getattr(self, 'worker', 0)}_")
        self.path = os.path.join(self.tmpdir, "test.db")
        if self.target == "duckdb":
            c = duckdb.connect(self.path)
            c.execute("CREATE TABLE t(k INTEGER PRIMARY KEY)")
            c.close()
        else:
            c = sqlite3.connect(self.path, timeout=0, autocommit=True)
            c.execute("CREATE TABLE t(k INTEGER PRIMARY KEY)")
            c.close()
        self.conn = self._open()
        self.cur = self.conn.cursor()

    def teardown(self):
        self._close_all()
        if self.tmpdir is not None:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            self.tmpdir = None

    # ---- observation ---------------------------------------------------------------------------
    def _committed(self):
        """Committed rows, read through a fresh separate connection that is closed afterwards."""
        try:
            if self.target == "duckdb":
                r = duckdb.connect(self.path)
            else:
                r = sqlite3.connect(self.path, timeout=0, autocommit=True)
            try:
                rows = r.execute("SELECT k FROM t ORDER BY k").fetchall()
            finally:
                r.close()
            return {"rows": [NAMES.get(k, str(k)) for (k,) in rows]}
        except Exception as e:  # the read itself failed (e.g. database is locked)
            return {"read_error": _exc(e)}

    def _step(self, fn):
        try:
            fn()
            outcome = {"ok": True}
        except InputMapperAbort:
            raise
        except Exception as e:
            outcome = {"ok": False, "error": _exc(e)}
        return {"outcome": outcome, "committed": self._committed()}

    # ---- inputs --------------------------------------------------------------------------------
    @action(doc="start a transaction the documented way: duckdb begin(), sqlite3 execute('BEGIN')")
    def begin(self):
        if self.target == "duckdb":
            return self._step(lambda: self.conn.begin())
        return self._step(lambda: self.conn.execute("BEGIN"))

    @action(doc="conn.execute insert row a (k=1)")
    def insert_a(self):
        return self._step(lambda: self.conn.execute(INSERT, (KEYS["a"],)))

    @action(doc="conn.execute insert row b (k=2)")
    def insert_b(self):
        return self._step(lambda: self.conn.execute(INSERT, (KEYS["b"],)))

    @action(doc="conn.execute insert row a again")
    def insert_dup(self):
        return self._step(lambda: self.conn.execute(INSERT, (KEYS["a"],)))

    @action(doc="conn.execute SELECT * FROM missing")
    def bad_sql(self):
        return self._step(lambda: self.conn.execute("SELECT * FROM missing"))

    @action(doc="conn.commit()")
    def commit(self):
        return self._step(lambda: self.conn.commit())

    @action(doc="conn.rollback()")
    def rollback(self):
        return self._step(lambda: self.conn.rollback())

    @action(doc="close the connection under test, open it again the same way, take a new cursor")
    def reconnect(self):
        def f():
            self._close_all()
            self.conn = self._open()
            self.cur = self.conn.cursor()
        return self._step(f)

    @action(doc="cursor (taken at reset).execute insert row b")
    def cur_insert_b(self):
        return self._step(lambda: self.cur.execute(INSERT, (KEYS["b"],)))

    @action(doc="cursor (taken at reset).execute insert row a again")
    def cur_insert_dup(self):
        return self._step(lambda: self.cur.execute(INSERT, (KEYS["a"],)))

    @action(doc="with conn: conn.execute(insert b)")
    def with_insert_b(self):
        def f():
            with self.conn:
                self.conn.execute(INSERT, (KEYS["b"],))
        return self._step(f)

    @action(doc="with conn: insert b, then raise InputMapperAbort in the block (caught outside)")
    def with_insert_b_raise(self):
        def f():
            try:
                with self.conn:
                    self.conn.execute(INSERT, (KEYS["b"],))
                    raise InputMapperAbort()
            except InputMapperAbort:
                pass
        return self._step(f)

    @action(doc="conn.executemany insert rows b, a, c in that order")
    def many_bac(self):
        return self._step(lambda: self.conn.executemany(INSERT, [(KEYS["b"],), (KEYS["a"],), (KEYS["c"],)]))

    @action(doc="conn.execute('BEGIN')")
    def sql_begin(self):
        return self._step(lambda: self.conn.execute("BEGIN"))

    @action(doc="conn.execute('COMMIT')")
    def sql_commit(self):
        return self._step(lambda: self.conn.execute("COMMIT"))

    @action(doc="conn.execute('ROLLBACK')")
    def sql_rollback(self):
        return self._step(lambda: self.conn.execute("ROLLBACK"))

    @action(doc="versions of Python, SQLite, sqlite3 module and DuckDB (not part of any feature)")
    def version_info(self):
        return {
            "python": sys.version,
            "sqlite": sqlite3.sqlite_version,
            "duckdb": duckdb.__version__,
            "outcome": {"ok": True},
            "committed": self._committed(),
        }


def _exc(e):
    return {"types": [c.__module__ + "." + c.__name__ for c in type(e).__mro__], "msg": str(e)}
