"""Apply and rollback core schema migrations for firm/fund/document entities."""

from __future__ import annotations

import sqlite3
from collections import Counter
from importlib import resources

from inv_man_intake.data.migrations.document_intake_lineage import (
    ensure_document_intake_lineage_columns,
)

_UP_RESOURCE = "0001_core_firm_fund_document.up.sql"
_DOWN_RESOURCE = "0001_core_firm_fund_document.down.sql"
_REMOVE_VERSION_UNIQUENESS_RESOURCE = "0004_remove_document_version_uniqueness.up.sql"


def _read_sql(resource_name: str) -> str:
    """Read a SQL migration script from the packaged sql directory.

    Uses importlib.resources so the SQL files are resolved correctly
    whether the package is run from a source checkout or installed as a wheel.
    """
    base = (
        resources.files(__package__)
        if __package__ is not None
        else resources.files(__name__.rpartition(".")[0])
    )
    return (base / "sql" / resource_name).read_text(encoding="utf-8")


def _foreign_key_violations(connection: sqlite3.Connection) -> Counter[tuple[object, ...]]:
    """Count violations by (child table, child rowid, parent table, foreign key index)."""
    return Counter(tuple(row) for row in connection.execute("PRAGMA foreign_key_check"))


def upgrade_document_registration_schema(connection: sqlite3.Connection) -> None:
    """Remove the original document version constraint after the core schema is initialized."""
    legacy_table = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'documents' "
        "AND instr(sql, 'CONSTRAINT uq_document_version') > 0"
    ).fetchone()
    if legacy_table is None:
        return
    if connection.in_transaction:
        raise RuntimeError("document schema upgrade requires a connection outside a transaction")

    # SQLite requires a table rebuild to remove a UNIQUE constraint. Suspend FK actions
    # on this connection during the swap so dependent provenance rows survive the drop.
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        # Violations the registry already had do not block the upgrade; only new ones do.
        baseline = _foreign_key_violations(connection)
        # executescript() would commit the open transaction, so run each statement separately.
        for statement in _read_sql(_REMOVE_VERSION_UNIQUENESS_RESOURCE).split(";"):
            connection.execute(statement)
        introduced = _foreign_key_violations(connection) - baseline
        if introduced:
            details = ", ".join(
                f"{table} row {rowid} (missing {parent} row)"
                for table, rowid, parent, _ in list(introduced)[:5]
            )
            raise sqlite3.IntegrityError(
                f"document schema upgrade introduced {introduced.total()} "
                f"foreign key violation(s): {details}"
            )
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


def apply_core_schema(connection: sqlite3.Connection) -> None:
    """Apply the core schema migration to the provided sqlite connection."""
    connection.executescript(_read_sql(_UP_RESOURCE))
    ensure_document_intake_lineage_columns(connection)
    connection.commit()
    upgrade_document_registration_schema(connection)


def rollback_core_schema(connection: sqlite3.Connection) -> None:
    """Rollback the core schema migration from the provided sqlite connection."""
    connection.executescript(_read_sql(_DOWN_RESOURCE))
    connection.commit()
