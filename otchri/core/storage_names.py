"""Read projects written before the input and output mapper rename."""

from __future__ import annotations

import sqlite3
from typing import Any

EVENT_KINDS = {"adapter": "input_mapper", "adapter_inherits": "input_mapper_inherits", "mapper": "output_mapper"}
MAPPER_IDS = {"adapter_id": "input_mapper_id", "mapper_id": "output_mapper_id"}


def migrate_mapper_tables(db: sqlite3.Connection) -> None:
    """Rename stored tables, columns and active-version keys in one transaction.

    :param db: Connection to the trace database before the current schema is installed.
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if "adapters" in tables:
            db.execute("ALTER TABLE adapters RENAME TO input_mappers")
            db.execute("ALTER TABLE runs RENAME COLUMN adapter_id TO input_mapper_id")
            db.execute("DROP INDEX IF EXISTS runs_adapter")
        if "mappers" in tables:
            db.execute("ALTER TABLE mappers RENAME TO output_mappers")
        if "inherited_runs" in tables and "adapters" in tables:
            db.execute("ALTER TABLE inherited_runs RENAME COLUMN adapter_id TO input_mapper_id")
            db.execute("ALTER TABLE inherited_runs RENAME COLUMN mapper_id TO output_mapper_id")
        if "meta" in tables:
            db.execute("UPDATE meta SET key='current_input_mapper' WHERE key='current_adapter'")
            db.execute("UPDATE meta SET key='current_output_mapper' WHERE key='current_mapper'")
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def mapper_ids(record: dict[str, Any]) -> dict[str, Any]:
    """Read version IDs under their current names.

    :param record: The particular record that holds the IDs.
    :return: The record with its ID fields renamed.
    """
    return {MAPPER_IDS.get(field, field): value for field, value in record.items()}


def learning_mapper_names(record: dict[str, Any]) -> dict[str, Any]:
    """Read names in experiment metadata while preserving raw observations and input names.

    :param record: A saved learning event without its outer event envelope.
    :return: The learning event using the current mapper names.
    """
    if "params" in record:
        record["params"] = mapper_ids(record["params"])
    report = record.get("report")
    if report:
        if "changes_mapper_ignores" in report:
            report["changes_output_mapper_ignores"] = report.pop("changes_mapper_ignores")
        if "inherited_query" in report:
            report["inherited_query"] = mapper_ids(report["inherited_query"])
        if "next" in report:
            report["next"] = report["next"].replace("set_input_adapter", "set_input_mapper")
    return record


def independence_mapper_names(records: dict[str, Any]) -> dict[str, Any]:
    """Read the output mapper field of saved worker isolation checks.

    :param records: Prior checks by input mapper ID.
    :return: Checks using the current output mapper field name.
    """
    for record in records.values():
        scope = record.get("scope", {})
        if "mapper" in scope:
            scope["output_mapper"] = scope.pop("mapper")
    return records
