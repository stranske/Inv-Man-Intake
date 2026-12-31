"""Tests for document intake lineage column migration."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

from inv_man_intake.data.migrations.core_schema import apply_core_schema
from inv_man_intake.data.migrations.document_intake_lineage import (
    apply_document_intake_lineage_schema,
    ensure_document_intake_lineage_columns,
    rollback_document_intake_lineage_schema,
)


def _connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _table_columns(connection: sqlite3.Connection, table_name: str) -> dict[str, tuple[str, int]]:
    rows = connection.execute(f"PRAGMA table_info('{table_name}')").fetchall()
    return {row[1]: (row[2], row[3]) for row in rows}


def test_concurrent_ensure_document_intake_lineage_columns_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "lineage_race.sqlite"
    setup = sqlite3.connect(db_path)
    apply_core_schema(setup)
    rollback_document_intake_lineage_schema(setup)
    setup.close()

    # Both workers reach each ALTER only after both have seen the column missing.
    before_alter = threading.Barrier(2)
    duplicate_errors: list[str] = []
    errors: list[BaseException] = []

    class _RacingConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if not sql.startswith("ALTER TABLE"):
                return super().execute(sql, parameters)
            before_alter.wait(timeout=30.0)
            try:
                return super().execute(sql, parameters)
            except sqlite3.OperationalError as exc:
                duplicate_errors.append(str(exc))
                raise

    def _ensure_lineage() -> None:
        try:
            connection = sqlite3.connect(db_path, timeout=30.0, factory=_RacingConnection)
            try:
                ensure_document_intake_lineage_columns(connection)
            finally:
                connection.close()
        except BaseException as exc:
            errors.append(exc)
            before_alter.abort()

    threads = [threading.Thread(target=_ensure_lineage, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60.0)

    assert not any(thread.is_alive() for thread in threads)
    assert not errors
    assert sorted(duplicate_errors) == [
        "duplicate column name: received_page_hint",
        "duplicate column name: source_ref",
    ]
    inspect_connection = sqlite3.connect(db_path)
    document_columns = _table_columns(inspect_connection, "documents")
    inspect_connection.close()
    assert "source_ref" in document_columns
    assert "received_page_hint" in document_columns


def test_rollback_document_intake_lineage_schema_drops_lineage_columns() -> None:
    conn = _connection()
    apply_core_schema(conn)
    apply_document_intake_lineage_schema(conn)

    conn.execute(
        (
            "INSERT INTO firms (firm_id, legal_name, aliases_json, created_at) "
            "VALUES (?, ?, ?, ?)"
        ),
        ("firm_1", "Alpha Capital", None, "2026-03-01T09:00:00Z"),
    )
    conn.execute(
        (
            "INSERT INTO funds (fund_id, firm_id, fund_name, strategy, asset_class, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)"
        ),
        (
            "fund_1",
            "firm_1",
            "Alpha Market Neutral",
            "market_neutral",
            "equity_market_neutral",
            "2026-03-01T09:00:00Z",
        ),
    )
    conn.execute(
        (
            "INSERT INTO documents (document_id, fund_id, file_name, file_hash, received_at, "
            "version_date, source_channel, created_at, source_ref, received_page_hint) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        ),
        (
            "doc_lineage",
            "fund_1",
            "deck.pdf",
            "hash_lineage",
            "2026-03-01T09:00:00Z",
            "2026-03-01",
            "email",
            "2026-03-01T09:00:00Z",
            "portal:upload-2001",
            3,
        ),
    )

    rollback_document_intake_lineage_schema(conn)

    document_columns = _table_columns(conn, "documents")
    assert "source_ref" not in document_columns
    assert "received_page_hint" not in document_columns

    row = conn.execute(
        (
            "SELECT document_id, fund_id, file_name, file_hash, received_at, version_date, "
            "source_channel, created_at FROM documents WHERE document_id = ?"
        ),
        ("doc_lineage",),
    ).fetchone()
    assert row == (
        "doc_lineage",
        "fund_1",
        "deck.pdf",
        "hash_lineage",
        "2026-03-01T09:00:00Z",
        "2026-03-01",
        "email",
        "2026-03-01T09:00:00Z",
    )
