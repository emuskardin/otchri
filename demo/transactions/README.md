# Transactions: three sqlite3 modes and DuckDB

Python's sqlite3 has three transaction modes, and DuckDB implements the same API (DB-API, PEP 249). An agent learned a
model of each, checked the models against the specification, compared them, and replayed every finding.

**Targets:** unmodified Python 3.12.12 (PSF-2.0) with SQLite 3.50.4 (public domain), and DuckDB 2.0.1 (MIT), each on a
fresh database file with one table `t(k INTEGER PRIMARY KEY)`. After every step a second connection reads which rows are
committed.

The agent gets [task.md](task.md) and Otchri, and no shell. One session of 18 minutes and about 17,700 queries, on
2026-12-10.

| feature | inputs | legacy | autocommit_false | autocommit_true | duckdb |
|---|---|---|---|---|---|
| api | `begin insert_a insert_b insert_dup bad_sql commit rollback reconnect` | 13 states | 9 | 13 | 17 |
| handles | `begin insert_a cur_insert_b cur_insert_dup commit rollback` | 13 | 9 | 13 | 16 |
| context | `begin insert_a with_insert_b with_insert_b_raise commit rollback` | 10 | 6 | 13 | 11 |
| batch | `begin insert_a many_bac commit rollback` | 12 | 8 | 9 | 14 |
| sql_mixing | `sql_begin insert_a insert_b sql_commit sql_rollback commit rollback` | 13 | 13 | 13 | 17 |

`legacy` is sqlite3's default. `insert_dup` inserts key 1 again, `bad_sql` reads a missing table, `cur_*` use a cursor,
`with_*` a `with conn:` block, and `many_bac` is `executemany` of keys 2, 1, 3.

**Run again on 2026-12-24** with Otchri 0.2.0 and SQLite 3.53.1: a new agent wrote its own input mapper and output mapper in a session of 29
minutes and about 77,600 queries. It got the same 20 sizes and the same findings, and no new one. The causes below predict
every one of the 1,569 transitions of its models.

## DuckDB

- **A commit reports success after an error lost the writes.** `begin, insert_a, insert_dup, commit`: every mode of sqlite3
  keeps row a in the transaction. DuckDB aborts the whole transaction on any error, also a typo in a `SELECT`, and
  `commit()` then reports ok and commits nothing. [Filed](https://github.com/duckdb/duckdb/issues/30180).
- **A clean `with conn:` block inside a transaction loses it.** `begin, insert_a, with_insert_b` reports ok at every step and
  commits nothing: the block closes the connection.
- **A cursor is outside the connection's transaction.** `begin, cur_insert_b, rollback` commits row b. Its docstring calls a
  cursor "a duplicate of the current connection".
- **The connection starts in autocommit.** PEP 249 says it must not.
- `rollback()` without a transaction raises; `commit()` does not. sqlite3 accepts both.

## sqlite3

- **With `autocommit=False`, one SQL `COMMIT` or `ROLLBACK` switches to autocommit.** `insert_a, sql_commit, insert_b,
  rollback`: row b is committed at once and `rollback()` fails, while `conn.autocommit` still reads `False`.
- **With `autocommit=True`, `commit()` and `rollback()` do nothing**, also after an SQL `BEGIN`: `begin, insert_a, commit,
  reconnect` reports ok at every step and loses row a. Documented.
- `with conn:` commits or rolls back the whole transaction, not only the block. Documented.
- `executemany` is not atomic: after the error at key 1, key 2 stays in the transaction. PEP 249 leaves this open.

The agent judged what is documented from its own knowledge. Of that, only DuckDB's docstring was checked afterwards.

## Run it

[repro/repro.py](repro/repro.py) checks each finding without Otchri. It prints `BUG` while a target behaves as found, also
where that is documented. The recorder needs Claude Code and runs Otchri without network.

```bash
uv sync --all-extras
uv run python demo/transactions/repro/repro.py
demo/transactions/record.sh
```

[dbapi_input_mapper.py](dbapi_input_mapper.py) and [output_mapper.py](output_mapper.py) are the agent's. [learned_models/](learned_models) has ten of the
20 models: `api` of all four targets, and for `handles`, `context` and `sql_mixing` the target with the finding next to
`legacy`.
