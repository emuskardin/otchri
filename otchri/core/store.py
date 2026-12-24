"""Concrete trace store (SQLite).

Every query Otchri sends is kept concretely: the adapter version that ran it, the abstract inputs, and the raw
observation of each step. Abstract views (observation trees per mapper version) are *derived* from these traces,
so changing the mapper never requires re-querying the system.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from otchri.core.fields import given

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
CREATE TABLE IF NOT EXISTS inherited_runs (
    adapter_id TEXT NOT NULL REFERENCES adapters(id), run_id INTEGER NOT NULL REFERENCES runs(id),
    mapper_id TEXT REFERENCES mappers(id), PRIMARY KEY (adapter_id, run_id)
);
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
    ("runs", "attempted_steps", "INTEGER"),  # older queries are charged by their recorded observations
    ("runs", "job_id", "TEXT"),
    ("runs", "worker", "INTEGER"),
    ("inherited_runs", "steps", "INTEGER"),  # reused up to this many steps (the adapter's reusable_prefix); NULL: all
    ("steps", "vals", "TEXT"),  # concrete values sent instead of their class's value (fuzzing); NULL: none
    ("runs", "failed_step", "TEXT"),  # the input that failed, with its classes and values; NULL: none did
)

COMPLETE, ERROR = "complete", "error"
INTERFERED = "interfered"  # ran next to other workers and disagreed with sequential queries: not evidence
NOT_REPRODUCED = "not_reproduced"  # disagreed with replays of its own concrete inputs, which all agreed: not evidence
PARALLEL_PENDING = "parallel_pending"  # kept for inspection until the concurrent evidence is accepted
FUZZ = "fuzz"  # sent a value outside the declared classes (post-learning fuzzing): never evidence


def adapter_id(source: str, config: dict[str, Any]) -> str:
    """Hash an adapter together with the configuration that selects its target.

    :param source: Adapter source text.
    :param config: JSON-serializable adapter configuration.
    :return: The content-addressed adapter ID.
    """
    blob = source.encode() + b"\0" + json.dumps(config, sort_keys=True).encode()
    return "ad_" + hashlib.sha256(blob).hexdigest()[:12]


def mapper_id(source: str) -> str:
    """Hash a mapper version.

    :param source: Mapper source text.
    :return: The content-addressed mapper ID.
    """
    return "mp_" + hashlib.sha256(source.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class Trace:
    query_id: int
    actions: tuple[str, ...]  # as the adapter names them
    raws: tuple[Any, ...]
    status: str
    params: tuple[dict[str, str], ...]  # chosen parameter class per step ({} for actions without parameters)

    def prefix(self, steps: int) -> Trace:
        """:return: The first steps of the trace."""
        if steps == len(self.actions):
            return self
        return replace(self, actions=self.actions[:steps], raws=self.raws[:steps], params=self.params[:steps])


# Fields of saved events that have a newer name in the code. They keep the old name on disk, so that a project of any
# version can be read.
SAVED_NAMES = {"experiment": "job", "experiment_id": "job_id", "experiment_ids": "job_ids", "experiments": "jobs",
               "query_id": "run_id", "query_ids": "run_ids", "queries": "runs",
               "suspected_bug": "candidate", "suspected_bugs": "candidates"}
QUERY_COUNTS = ("learning", "labels")  # an experiment's events, where `queries` has always been a number of queries
EARLIER_LISTS = ("candidates", "findings")  # metadata of versions before 0.2.0 with such fields, only read


def _to_saved(kind: str, record: dict[str, Any]) -> dict[str, Any]:
    """Give the fields of a record the names they are saved under.

    :param kind: Event type.
    :param record: Record with the names the code uses.
    :return: The record to save.
    """
    kept = {"queries"} if kind in QUERY_COUNTS else set()
    return {field if field in kept else SAVED_NAMES.get(field, field): value for field, value in record.items()}


def _from_saved(record: dict[str, Any]) -> dict[str, Any]:
    """Give the fields of a saved record the names the code uses.

    :param record: Record as saved, by this or an earlier version.
    :return: The record with the names the code uses.
    """
    names = {saved: name for name, saved in SAVED_NAMES.items()}
    renamed = {names.get(field, field): value for field, value in record.items()}
    if renamed.get("phase") == "preflight":  # its name before 0.2.0
        renamed["phase"] = "abstraction_check"
    return renamed


class TraceStore:
    def __init__(self, path: Path):
        """Open the trace database and apply pending schema migrations.

        :param path: Path to the SQLite file.
        :return: None.
        """
        self.path = Path(path)
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        for table, column, decl in MIGRATIONS:
            cols = {r[1] for r in self._db.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        self._db.execute("CREATE INDEX IF NOT EXISTS runs_job_status ON runs(job_id, status) WHERE job_id IS NOT NULL")
        self._db.execute("CREATE INDEX IF NOT EXISTS runs_job_order ON runs(job_id, id) WHERE job_id IS NOT NULL")
        # every use of the connection: sqlite3 shares prepared statements, so two threads running the same query
        # at once (parallel learning workers) can lose rows
        self._lock = threading.RLock()
        self._totals: dict[str, float] | None = None  # counts() over all queries, kept current by add_query

    def close(self) -> None:
        """Close the database connection.

        :return: None.
        """
        with self._lock:
            self._db.close()

    # -- meta --------------------------------------------------------------------------------------------------
    def _one(self, sql: str, args: tuple | dict[str, Any] = ()) -> tuple | None:
        """Execute a query and fetch its first row while holding the database lock.

        :param sql: SQL query with positional or named placeholders.
        :param args: Values for the placeholders.
        :return: The first row, or ``None``.
        """
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple | dict[str, Any] = ()) -> list[tuple]:
        """Execute a query and fetch all its rows while holding the database lock.

        :param sql: SQL query with positional or named placeholders.
        :param args: Values for the placeholders.
        :return: All result rows.
        """
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def get_meta(self, key: str, default: Any = None) -> Any:
        """Read a JSON metadata value.

        :param key: Metadata key.
        :param default: Value returned for an absent key.
        :return: The stored value or the supplied default.
        """
        row = self._one("SELECT value FROM meta WHERE key=?", (key,))
        if row is None:
            return default
        value = json.loads(row[0])
        return [_from_saved(entry) for entry in value] if key in EARLIER_LISTS else value

    def set_meta(self, key: str, value: Any) -> None:
        """Write a JSON metadata value.

        :param key: Metadata key.
        :param value: JSON-serializable value to store.
        :return: None.
        """
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value)))

    # -- adapters ----------------------------------------------------------------------------------------------
    def add_adapter(self, source: str, config: dict[str, Any], origin: str, inputs: dict[str, str],
                    params: dict[str, dict[str, list[str]]] | None = None) -> str:
        """Save the definition of a content-addressed adapter version.

        :param source: Adapter source text.
        :param config: Configuration supplied to the adapter.
        :param origin: Original source path.
        :param inputs: Action descriptions by name.
        :param params: Optional parameter classes by action and parameter.
        :return: The adapter version ID.
        """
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
        """Read a saved adapter definition.

        :param aid: Adapter version ID.
        :return: The version record, or ``None``.
        """
        row = self._one(
            "SELECT id, source, config, origin, inputs, created, params, inherits FROM adapters WHERE id=?", (aid,)
        )
        if row is None:
            return None
        return {"id": row[0], "source": row[1], "config": json.loads(row[2]), "origin": row[3],
                "inputs": json.loads(row[4]), "created": row[5], "params": json.loads(row[6]), "inherits": row[7]}

    def adapters(self) -> list[dict[str, Any]]:
        """List adapter versions with their direct trace counts.

        :return: Adapter records in creation order.
        """
        rows = self._all(
            "SELECT a.id, a.config, a.origin, a.inputs, a.created, a.inherits, "
            "(SELECT COUNT(*) FROM runs r WHERE r.adapter_id = a.id AND r.status = ?) "
            "FROM adapters a ORDER BY a.created", (COMPLETE,))
        return [{"id": r[0], "config": json.loads(r[1]), "origin": r[2], "inputs": sorted(json.loads(r[3])),
                 "created": r[4], "inherits": r[5], "own_traces": r[6]} for r in rows]

    def set_inherits(self, aid: str, parent: str, query_ids: list[int] | None = None,
                     *, mapper: str | None = None, raw_verified: frozenset[int] | set[int] = frozenset(),
                     prefixes: dict[int, int] | None = None) -> None:
        """Record a fixed set of eligible historical queries for an adapter.

        :param aid: Adapter receiving the evidence.
        :param parent: Version named as the source of the evidence.
        :param query_ids: Eligible query IDs, or ``None`` to snapshot the parent's eligible traces.
        :param mapper: Required mapper ID, or ``None`` for evidence verified against raw observations.
        :param raw_verified: Queries with individually verified raw observations, reusable under any mapper.
        :param prefixes: Queries reused only up to a number of steps, by query ID.
        :return: None.
        """
        prefixes = prefixes or {}
        with self._lock:
            if query_ids is None:
                evidence = self._evidence_query(incremental=True)
                rows = self._all(evidence, {"aid": parent, "mapper": mapper, "after": 0, "status": COMPLETE})
                query_ids = [query_id for query_id, _ in rows]
            parent_cuts = self._cuts(parent)  # a query the parent reuses only up to a cut stays cut for this version
            rows = []
            for query_id in query_ids:
                cuts = [steps[query_id] for steps in (prefixes, parent_cuts) if query_id in steps]
                mapper_needed = None if query_id in raw_verified else mapper
                rows.append((aid, query_id, mapper_needed, min(cuts, default=None)))

            self._db.execute("BEGIN")
            try:
                self._db.execute("UPDATE adapters SET inherits=? WHERE id=?", (parent, aid))
                self._db.execute("DELETE FROM inherited_runs WHERE adapter_id=?", (aid,))
                self._db.executemany("INSERT INTO inherited_runs (adapter_id, run_id, mapper_id, steps) "
                                     "VALUES (?, ?, ?, ?)", rows)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _cuts(self, aid: str, after: int = 0) -> dict[int, int]:
        """Queries an adapter reuses only up to a number of steps.

        :param aid: Adapter version.
        :param after: Exclusive lower bound on query IDs.
        :return: Steps kept, by query ID.
        """
        return dict(self._all("SELECT run_id, steps FROM inherited_runs WHERE adapter_id=? AND run_id>? "
                              "AND steps IS NOT NULL", (aid, after)))

    def revoke_inheritance(self, aid: str, parent: str, mapper: str | None, *, query_id: int | None = None) -> bool:
        """Withdraw a failed comparison and its eligible evidence from the named parent.

        :param aid: Adapter receiving the evidence.
        :param parent: Earlier adapter version being rechecked.
        :param mapper: Mapper used for the failed check, or None for a raw comparison.
        :param query_id: Withdraw only this trace when supplied.
        :return: Whether any inherited traces were withdrawn.
        """
        with self._lock:
            row = self._one("SELECT inherits FROM adapters WHERE id=?", (aid,))
            if row is None or row[0] != parent:
                return False
            self._db.execute("BEGIN")
            try:
                removed = self._db.execute(
                    "DELETE FROM inherited_runs WHERE adapter_id=? AND (mapper_id IS NULL OR mapper_id=?) "
                    "AND (? IS NULL OR run_id=?)", (aid, mapper, query_id, query_id),
                ).rowcount
                self._db.execute("UPDATE adapters SET inherits=NULL WHERE id=? AND NOT EXISTS "
                                 "(SELECT 1 FROM inherited_runs WHERE adapter_id=?)", (aid, aid))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            return bool(removed)

    def lineage(self, aid: str) -> list[str]:
        """Follow recorded inheritance links, stopping at a repeated version.

        :param aid: Starting adapter version ID.
        :return: Version IDs in child-to-parent order.
        """
        out = [aid]
        while True:
            row = self._one("SELECT inherits FROM adapters WHERE id=?", (out[-1],))
            if row is None or row[0] is None or row[0] in out:
                return out
            out.append(row[0])

    # -- mappers ---------------------------------------------------------------------------------------------------
    def add_mapper(self, source: str, origin: str) -> str:
        """Save the definition of a content-addressed mapper version.

        :param source: Mapper source text.
        :param origin: Original source path.
        :return: The mapper version ID.
        """
        mid = mapper_id(source)
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO mappers VALUES (?, ?, ?, ?)", (mid, source, origin, time.time()))
        return mid

    def mapper_origin(self, mid: str) -> str | None:
        """Look up the source path of a saved mapper.

        :param mid: Mapper version ID.
        :return: The original source path, or ``None``.
        """
        row = self._one("SELECT origin FROM mappers WHERE id=?", (mid,))
        return row[0] if row else None

    def mapper_source(self, mid: str) -> str | None:
        """Return the saved source of a mapper version, if present."""
        row = self._one("SELECT source FROM mappers WHERE id=?", (mid,))
        return row[0] if row else None

    # -- event log (what a replay is rendered from) ---------------------------------------------------------------
    def log_event(self, kind: str, data: dict[str, Any]) -> int:
        """Append a project event to the replay log.

        :param kind: Event type.
        :param data: Event payload.
        :return: The new event ID.
        """
        with self._lock:
            cur = self._db.execute("INSERT INTO events (t, kind, data) VALUES (?, ?, ?)",
                                   (time.time(), kind, json.dumps(_to_saved(kind, data), default=str)))
        return cur.lastrowid

    def events(self, after: int = 0, kind: str | None = None) -> list[dict[str, Any]]:
        """Read project events in append order.

        :param after: Exclusive lower bound on event IDs.
        :param kind: Optional event type filter.
        :return: Matching event records.
        """
        if kind is None:
            rows = self._all("SELECT id, t, kind, data FROM events WHERE id>? ORDER BY id", (after,))
        else:
            rows = self._all("SELECT id, t, kind, data FROM events WHERE id>? AND kind=? ORDER BY id", (after, kind))
        return [{"id": r[0], "t": r[1], "kind": r[2], "data": _from_saved(json.loads(r[3]))} for r in rows]

    def learning_params(self, experiment_id: str) -> dict[str, Any] | None:
        """Read an experiment's saved configuration without loading its hypotheses."""
        row = self._one("SELECT json_extract(data, '$.params') FROM events WHERE kind='learning' "
                        "AND json_extract(data, '$.type') IN ('admitted', 'started') "
                        "AND json_extract(data, '$.job')=? ORDER BY id LIMIT 1", (experiment_id,))
        return json.loads(row[0]) if row and row[0] is not None else None

    # -- queries -----------------------------------------------------------------------------------------------
    def add_query(self, aid: str, inputs: list[str], raws: list[Any], *, status: str = COMPLETE,
                  error: str | None = None, purpose: str = "explore", wall_s: float = 0.0,
                  params: list[dict[str, str]] | None = None, attempted_steps: int | None = None,
                  experiment_id: str | None = None, worker: int | None = None,
                  values: list[dict[str, Any] | None] | None = None) -> int:
        """Write a query and its successful observation prefix in one transaction.

        :param aid: Adapter version that executed the query.
        :param inputs: Actions attempted or submitted for the query.
        :param raws: Successful raw observations in step order.
        :param status: Recorded query status.
        :param error: Optional failure details.
        :param purpose: Reason for executing the query.
        :param wall_s: Elapsed seconds charged to the query.
        :param params: Chosen classes by step, with empty classes by default.
        :param attempted_steps: Number of dispatched actions, defaulting to the number of observations.
        :param experiment_id: Learning experiment that scheduled the query, if any.
        :param worker: Worker index when the query ran concurrently.
        :param values: Concrete values sent instead of their class's value, by step (``None``: none).
        :return: The new query ID.
        """
        if len(raws) > len(inputs):
            raise ValueError("more observations than inputs")
        if attempted_steps is None:
            attempted_steps = len(raws)
        if not len(raws) <= attempted_steps <= len(inputs):
            raise ValueError("dispatched steps must cover the observations and fit in the input word")
        params = params or [{} for _ in inputs]
        values = values or [None for _ in inputs]
        failed_step = None
        index = len(raws)
        if index < attempted_steps:
            failed_step = {"index": index, "input": inputs[index],
                           **given(params=params[index] or None, values=values[index] or None)}
        with self._lock:
            self._db.execute("BEGIN")
            try:
                cur = self._db.execute(
                    "INSERT INTO runs (adapter_id, inputs, status, error, purpose, created, wall_s, attempted_steps, "
                    "job_id, worker, failed_step) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (aid, json.dumps(inputs), status, error, purpose, time.time(), wall_s,
                     attempted_steps, experiment_id, worker, json.dumps(failed_step) if failed_step else None),
                )
                query_id = cur.lastrowid
                steps = [(query_id, i, inputs[i], json.dumps(raw), json.dumps(params[i]),
                          json.dumps(values[i]) if values[i] else None) for i, raw in enumerate(raws)]
                self._db.executemany(
                    "INSERT INTO steps (run_id, idx, input, raw, params, vals) VALUES (?, ?, ?, ?, ?, ?)", steps)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            if self._totals is not None:
                self._totals["queries"] += 1
                self._totals["steps"] += attempted_steps
                self._totals["wall_s"] += wall_s
        return query_id

    def set_status(self, query_ids: list[int], status: str, *, previous: str | None = None) -> None:
        """Update the status of existing queries.

        :param query_ids: IDs of queries to update.
        :param status: Status to assign.
        :param previous: Restrict the update to queries with this status, if supplied.
        :return: None.
        """
        if not query_ids:
            return
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._db.executemany("UPDATE runs SET status=? WHERE id=? AND (? IS NULL OR status=?)",
                                     ((status, query_id, previous, previous) for query_id in query_ids))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def pending_parallel_queries(self, experiment_id: str) -> list[int]:
        """List successful concurrent queries that have yet to become eligible evidence.

        :param experiment_id: Learning experiment that scheduled the queries.
        :return: Pending query IDs in recording order.
        """
        return [row[0] for row in self._all("SELECT id FROM runs WHERE job_id=? AND status=? ORDER BY id",
                                            (experiment_id, PARALLEL_PENDING))]

    def experiment_query_usage(self, experiment_id: str, *, after: int = 0) -> tuple[int, dict[str, dict[str, int]]]:
        """Count committed queries and attempted steps by purpose, returning the last included query ID."""
        rows = self._all("SELECT purpose, COUNT(*), SUM(COALESCE(attempted_steps, "
                         "(SELECT COUNT(*) FROM steps WHERE run_id=runs.id))), MAX(id) "
                         "FROM runs WHERE job_id=? AND id>? GROUP BY purpose", (experiment_id, after))
        return (max((row[3] for row in rows), default=after),
                {purpose: {"queries": queries, "steps": steps}
                 for purpose, queries, steps, _ in rows})

    def query(self, query_id: int) -> dict[str, Any] | None:
        """Read a recorded query, its successful steps, and any recorded failed-step inputs.

        :param query_id: Query ID.
        :return: Query record with observations, or ``None``.
        """
        row = self._one(
            "SELECT id, adapter_id, inputs, status, error, purpose, created, wall_s, job_id, worker, failed_step "
            "FROM runs WHERE id=?", (query_id,)
        )
        if row is None:
            return None
        steps = []
        for action, raw, params, values in self._all(
                "SELECT input, raw, params, vals FROM steps WHERE run_id=? ORDER BY idx", (query_id,)):
            steps.append({"input": action, "raw": json.loads(raw),
                          **given(params=json.loads(params) or None, values=json.loads(values) if values else None)})
        (query_id, aid, inputs, status, error, purpose, created, wall_s, experiment_id, worker, failed_step) = row
        return {"query_id": query_id, "adapter_id": aid, "inputs": json.loads(inputs), "status": status,
                "error": error, "purpose": purpose, "created": created, "wall_s": wall_s,
                **given(experiment_id=experiment_id, worker=worker,
                        failed_step=json.loads(failed_step) if failed_step else None),
                "steps": steps}

    def list_queries(self, aid: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """List recently recorded queries.

        :param aid: Optional adapter version filter.
        :param limit: Maximum number of rows.
        :return: Query summaries in descending ID order.
        """
        sql = "SELECT id, adapter_id, inputs, status, purpose, created, job_id, worker FROM runs"
        args: tuple = ()
        if aid is not None:
            sql, args = sql + " WHERE adapter_id=?", (aid,)
        rows = self._all(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))
        return [{"query_id": query_id, "adapter_id": adapter, "inputs": json.loads(inputs), "status": status,
                 "purpose": purpose, "created": created, **given(experiment_id=experiment_id, worker=worker)}
                for query_id, adapter, inputs, status, purpose, created, experiment_id, worker in rows]

    @staticmethod
    def _evidence_query(*, incremental: bool = False, include_failed: bool = False) -> str:
        filters = " AND r.id>:after" if incremental else ""
        if not include_failed:
            filters += " AND r.status=:status"
        # Search each index independently. A cycle can list an adapter's own query as inherited too.
        return (
            f"SELECT r.id, r.status FROM runs r WHERE r.adapter_id=:aid{filters} "
            "UNION ALL "
            "SELECT r.id, r.status FROM inherited_runs i JOIN runs r ON r.id=i.run_id "
            "WHERE i.adapter_id=:aid AND (i.mapper_id IS NULL OR i.mapper_id=:mapper) "
            f"AND r.adapter_id<>:aid{filters}"
        )

    def trace_count(self, aid: str, mapper: str | None) -> int:
        """Count complete traces eligible as evidence.

        :param aid: Adapter version to examine.
        :param mapper: Current mapper ID, or ``None`` to include only raw-verified inherited evidence.
        :return: Count of eligible traces.
        """
        evidence = self._evidence_query()
        return self._one(f"SELECT COUNT(*) FROM ({evidence})",
                         {"aid": aid, "mapper": mapper, "status": COMPLETE})[0]

    def traces(self, aid: str, *, include_failed: bool = False, after: int = 0,
               mapper: str | None = None) -> list[Trace]:
        """Read raw traces eligible for an adapter and mapper.

        :param aid: Adapter version to examine.
        :param include_failed: Whether to include queries whose status is other than complete.
        :param after: Exclusive lower bound on query IDs.
        :param mapper: Current mapper ID, or ``None`` to include only raw-verified inherited evidence.
        :return: Query traces in ascending ID order.
        """
        evidence = self._evidence_query(incremental=True, include_failed=include_failed)
        args = {"aid": aid, "mapper": mapper, "after": after, "status": COMPLETE}
        with self._lock:
            rows = self._all(f"SELECT r.id, r.status, s.input, s.raw, s.params FROM ({evidence}) r "
                             "LEFT JOIN steps s ON s.run_id = r.id ORDER BY r.id, s.idx", args)
            cut = self._cuts(aid, after)
        out = []
        for query_id, rows_of_query in itertools.groupby(rows, key=lambda r: r[0]):
            rows_of_query = list(rows_of_query)
            steps = [r for r in rows_of_query if r[2] is not None]  # none when the query failed at reset
            if query_id in cut:
                steps = steps[:cut[query_id]]  # inherited up to where this version starts to answer differently
            out.append(Trace(query_id, tuple(r[2] for r in steps), tuple(json.loads(r[3]) for r in steps),
                             rows_of_query[0][1], tuple({} if r[4] == "{}" else json.loads(r[4]) for r in steps)))
        return out

    def counts(self, *, rounded: bool = True) -> dict[str, float]:
        """Read committed query, step, and wall-time totals.

        :param rounded: Whether to round elapsed seconds to three decimal places.
        :return: Usage totals across all recorded queries.
        """
        with self._lock:
            if self._totals is None:
                queries, wall, steps = self._one(
                    "SELECT COUNT(*), COALESCE(SUM(wall_s), 0), COALESCE(SUM(COALESCE(attempted_steps, "
                    "(SELECT COUNT(*) FROM steps WHERE run_id=runs.id))), 0) FROM runs"
                )
                self._totals = {"queries": queries, "steps": steps, "wall_s": wall}
            totals = self._totals.copy()
        if rounded:
            totals["wall_s"] = round(totals["wall_s"], 3)
        return totals
