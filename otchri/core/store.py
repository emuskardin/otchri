"""Concrete trace store (SQLite).

Every query Otchri sends is kept concretely: the adapter version that ran it, the abstract inputs, and the raw
observation of each step. Abstract views (observation trees per mapper version) are *derived* from these traces,
so changing the mapper never requires re-querying the system.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS adapters (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, config TEXT NOT NULL, origin TEXT NOT NULL,
    inputs TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, adapter_id TEXT NOT NULL REFERENCES adapters(id),
    inputs TEXT NOT NULL, status TEXT NOT NULL, error TEXT, purpose TEXT NOT NULL,
    created REAL NOT NULL, wall_s REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS steps (
    run_id INTEGER NOT NULL REFERENCES runs(id), idx INTEGER NOT NULL, input TEXT NOT NULL, raw TEXT NOT NULL,
    PRIMARY KEY (run_id, idx)
);
CREATE INDEX IF NOT EXISTS runs_adapter ON runs(adapter_id, status);
CREATE TABLE IF NOT EXISTS mappers (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, origin TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL
);
"""

# columns added after the first release; created on open when missing
MIGRATIONS = (
    ("steps", "params", "TEXT NOT NULL DEFAULT '{}'"),  # chosen parameter class per step
    ("adapters", "params", "TEXT NOT NULL DEFAULT '{}'"),  # action -> {param: [class names]}
    ("adapters", "inherits", "TEXT"),  # an earlier version shown to behave the same: its traces count for this one
)

COMPLETE, ERROR = "complete", "error"
INTERFERED = "interfered"  # ran next to other workers and disagreed with sequential runs: not evidence


def adapter_id(source: str, config: dict[str, Any]) -> str:
    """Content address of an adapter version: its source and its config (a different target is a different id)."""
    blob = source.encode() + b"\0" + json.dumps(config, sort_keys=True).encode()
    return "ad_" + hashlib.sha256(blob).hexdigest()[:12]


def mapper_id(source: str) -> str:
    return "mp_" + hashlib.sha256(source.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class Trace:
    run_id: int
    actions: tuple[str, ...]  # as the adapter names them
    raws: tuple[Any, ...]
    status: str
    params: tuple[dict[str, str], ...]  # chosen parameter class per step ({} for actions without parameters)


class TraceStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        for table, column, decl in MIGRATIONS:
            cols = {r[1] for r in self._db.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        # every use of the connection: sqlite3 shares prepared statements, so two threads running the same query
        # at once (parallel learning workers) can lose rows
        self._lock = threading.RLock()
        self._totals: dict[str, float] | None = None  # counts() over all runs, kept current by add_run

    def close(self) -> None:
        self._db.close()

    # -- meta --------------------------------------------------------------------------------------------------
    def _one(self, sql: str, args: tuple = ()) -> tuple | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self._one("SELECT value FROM meta WHERE key=?", (key,))
        return json.loads(row[0]) if row else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value)))

    # -- adapters ----------------------------------------------------------------------------------------------
    def add_adapter(self, source: str, config: dict[str, Any], origin: str, inputs: dict[str, str],
                    params: dict[str, dict[str, list[str]]] | None = None) -> str:
        aid = adapter_id(source, config)
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO adapters (id, source, config, origin, inputs, created, params) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (aid, source, json.dumps(config, sort_keys=True), origin, json.dumps(inputs), time.time(),
                 json.dumps(params or {})),
            )
        return aid

    def adapter(self, aid: str) -> dict[str, Any] | None:
        row = self._one(
            "SELECT id, source, config, origin, inputs, created, params, inherits FROM adapters WHERE id=?", (aid,)
        )
        if row is None:
            return None
        return {"id": row[0], "source": row[1], "config": json.loads(row[2]), "origin": row[3],
                "inputs": json.loads(row[4]), "created": row[5], "params": json.loads(row[6]), "inherits": row[7]}

    def adapters(self) -> list[dict[str, Any]]:
        """Every adapter version, oldest first, with its own complete runs."""
        rows = self._all(
            "SELECT a.id, a.config, a.origin, a.inputs, a.created, a.inherits, "
            "(SELECT COUNT(*) FROM runs r WHERE r.adapter_id = a.id AND r.status = ?) "
            "FROM adapters a ORDER BY a.created", (COMPLETE,))
        return [{"id": r[0], "config": json.loads(r[1]), "origin": r[2], "inputs": sorted(json.loads(r[3])),
                 "created": r[4], "inherits": r[5], "own_traces": r[6]} for r in rows]

    def set_inherits(self, aid: str, parent: str) -> None:
        with self._lock:
            self._db.execute("UPDATE adapters SET inherits=? WHERE id=?", (parent, aid))

    def lineage(self, aid: str) -> list[str]:
        """``aid`` and the versions it inherits traces from, newest first."""
        out = [aid]
        while True:
            row = self._one("SELECT inherits FROM adapters WHERE id=?", (out[-1],))
            if row is None or row[0] is None or row[0] in out:
                return out
            out.append(row[0])

    # -- mappers ---------------------------------------------------------------------------------------------------
    def add_mapper(self, source: str, origin: str) -> str:
        mid = mapper_id(source)
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO mappers VALUES (?, ?, ?, ?)", (mid, source, origin, time.time()))
        return mid

    def mapper(self, mid: str) -> dict[str, Any] | None:
        row = self._one("SELECT id, source, origin, created FROM mappers WHERE id=?", (mid,))
        return None if row is None else {"id": row[0], "source": row[1], "origin": row[2], "created": row[3]}

    # -- event log (what a replay is rendered from) ---------------------------------------------------------------
    def log_event(self, kind: str, data: dict[str, Any]) -> int:
        with self._lock:
            cur = self._db.execute("INSERT INTO events (t, kind, data) VALUES (?, ?, ?)",
                                   (time.time(), kind, json.dumps(data, default=str)))
        return cur.lastrowid

    def events(self, after: int = 0) -> list[dict[str, Any]]:
        rows = self._all("SELECT id, t, kind, data FROM events WHERE id>? ORDER BY id", (after,))
        return [{"id": r[0], "t": r[1], "kind": r[2], "data": json.loads(r[3])} for r in rows]

    # -- runs --------------------------------------------------------------------------------------------------
    def add_run(self, aid: str, inputs: list[str], raws: list[Any], *, status: str = COMPLETE,
                error: str | None = None, purpose: str = "explore", wall_s: float = 0.0,
                params: list[dict[str, str]] | None = None) -> int:
        """Record one query: the actions, the chosen parameter class of each step, and the raw observations.
        ``raws`` may be shorter than ``inputs`` when the run failed part-way."""
        if len(raws) > len(inputs):
            raise ValueError("more observations than inputs")
        params = params or [{} for _ in inputs]
        with self._lock:
            self._db.execute("BEGIN")
            try:
                cur = self._db.execute(
                    "INSERT INTO runs (adapter_id, inputs, status, error, purpose, created, wall_s) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (aid, json.dumps(inputs), status, error, purpose, time.time(), wall_s),
                )
                run_id = cur.lastrowid
                self._db.executemany(
                    "INSERT INTO steps (run_id, idx, input, raw, params) VALUES (?, ?, ?, ?, ?)",
                    [(run_id, i, a, json.dumps(r), json.dumps(params[i]))
                     for i, (a, r) in enumerate(zip(inputs, raws, strict=False))],
                )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            if self._totals is not None:
                self._totals["queries"] += 1
                self._totals["steps"] += len(raws)
                self._totals["wall_s"] += wall_s
        return run_id

    def set_status(self, run_ids: list[int], status: str) -> None:
        with self._lock:
            self._db.executemany("UPDATE runs SET status=? WHERE id=?", [(status, r) for r in run_ids])

    def run(self, run_id: int) -> dict[str, Any] | None:
        row = self._one(
            "SELECT id, adapter_id, inputs, status, error, purpose, created, wall_s FROM runs WHERE id=?", (run_id,)
        )
        if row is None:
            return None
        steps = self._all("SELECT input, raw, params FROM steps WHERE run_id=? ORDER BY idx",
                                 (run_id,))
        return {"run_id": row[0], "adapter_id": row[1], "inputs": json.loads(row[2]), "status": row[3],
                "error": row[4], "purpose": row[5], "created": row[6], "wall_s": row[7],
                "steps": [{"input": a, "raw": json.loads(r), **({"params": json.loads(p)} if p != "{}" else {})}
                          for a, r, p in steps]}

    def list_runs(self, aid: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        sql = "SELECT id, adapter_id, inputs, status, purpose, created FROM runs"
        args: tuple = ()
        if aid is not None:
            sql, args = sql + " WHERE adapter_id=?", (aid,)
        rows = self._all(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))
        return [{"run_id": r[0], "adapter_id": r[1], "inputs": json.loads(r[2]), "status": r[3], "purpose": r[4],
                 "created": r[5]} for r in rows]

    def traces(self, aid: str, *, include_failed: bool = False, after: int = 0) -> list[Trace]:
        """Traces recorded with one adapter version, or one it inherits from (those with a run id above
        ``after``), oldest first. Failed runs keep their successful prefix."""
        ids = self.lineage(aid)
        where = f"adapter_id IN ({','.join('?' * len(ids))}) AND id>?" + ("" if include_failed else " AND status=?")
        args = (*ids, after) if include_failed else (*ids, after, COMPLETE)
        runs = self._all(f"SELECT id, status FROM runs WHERE {where} ORDER BY id", args)
        out = []
        for run_id, status in runs:
            steps = self._all("SELECT input, raw, params FROM steps WHERE run_id=? ORDER BY idx",
                                     (run_id,))
            actions, raws, params = zip(*steps, strict=True) if steps else ((), (), ())
            out.append(Trace(run_id, tuple(actions), tuple(json.loads(r) for r in raws), status,
                             tuple({} if p == "{}" else json.loads(p) for p in params)))
        return out

    def counts(self, aid: str | None = None) -> dict[str, float]:
        """Queries, steps and wall time spent, in total or for one adapter version."""
        if aid is None:
            if self._totals is None:
                self._totals = self._count("", ())
            return {**self._totals, "wall_s": round(self._totals["wall_s"], 3)}
        return self._count("WHERE adapter_id=?", (aid,))

    def _count(self, where: str, args: tuple) -> dict[str, float]:
        queries, wall = self._one(
            f"SELECT COUNT(*), COALESCE(SUM(wall_s), 0) FROM runs {where}", args
        )
        steps = self._one(
            f"SELECT COUNT(*) FROM steps JOIN runs ON runs.id = steps.run_id {where}", args
        )[0]
        return {"queries": queries, "steps": steps, "wall_s": round(wall, 3) if where else wall}
