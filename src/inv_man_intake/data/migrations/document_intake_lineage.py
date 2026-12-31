"""Additive document intake provenance columns (source_ref, received_page_hint)."""

from __future__ import annotations

import sqlite3
from importlib import resources

_UP_RESOURCE = "0003_document_intake_lineage.up.sql"
_DOWN_RESOURCE = "0003_document_intake_lineage.down.sql"


def _read_sql(resource_name: str) -> str:
    base = (
        resources.files(__package__)
        if __package__ is not None
        else resources.files(__name__.rpartition(".")[0])
    )
    return (base / "sql" / resource_name).read_text(encoding="utf-8")


def _document_columns(connection: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in connection.execute("PRAGMA table_info(documents)").fetchall()}


def ensure_document_intake_lineage_columns(connection: sqlite3.Connection) -> None:
    """Ensure intake provenance columns exist on ``documents`` (idempotent)."""
    table_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'documents'"
    ).fetchone()
    if table_exists is None:
        return

    columns = _document_columns(connection)
    if "source_ref" not in columns:
        connection.execute("ALTER TABLE documents ADD COLUMN source_ref TEXT")
    if "received_page_hint" not in columns:
        connection.execute("ALTER TABLE documents ADD COLUMN received_page_hint INTEGER")


def apply_document_intake_lineage_schema(connection: sqlite3.Connection) -> None:
    """Apply document intake lineage migration when documents table is present."""
    documents_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'documents'"
    ).fetchone()
    if documents_table is None:
        raise RuntimeError(
            "documents table is required before applying document intake lineage schema; "
            "run core schema migration first"
        )
    ensure_document_intake_lineage_columns(connection)
    connection.commit()


def rollback_document_intake_lineage_schema(connection: sqlite3.Connection) -> None:
    """Rollback document intake lineage columns when supported by SQLite."""
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.executescript(_read_sql(_DOWN_RESOURCE))
    finally:
        connection.execute("PRAGMA foreign_keys = ON")
    connection.commit()
