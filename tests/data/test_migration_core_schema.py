"""Tests for core firm/fund/document schema migration."""

from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from inv_man_intake.data.migrations import core_schema
from inv_man_intake.data.migrations.core_schema import apply_core_schema, rollback_core_schema
from inv_man_intake.data.migrations.provenance_history import apply_provenance_history_schema
from inv_man_intake.data.repository import CoreRepository


def _table_names(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


def _index_names(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    return {row[0] for row in rows}


def _connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _table_columns(connection: sqlite3.Connection, table_name: str) -> dict[str, tuple[str, int]]:
    rows = connection.execute(f"PRAGMA table_info('{table_name}')").fetchall()
    return {row[1]: (row[2], row[3]) for row in rows}


def test_apply_core_schema_creates_tables_and_indexes() -> None:
    conn = _connection()

    apply_core_schema(conn)

    assert {"firms", "funds", "documents"}.issubset(_table_names(conn))
    assert {"idx_funds_firm_id", "idx_documents_fund_id", "idx_documents_received_at"}.issubset(
        _index_names(conn)
    )


def test_apply_core_schema_defines_required_columns() -> None:
    conn = _connection()
    apply_core_schema(conn)

    firm_columns = _table_columns(conn, "firms")
    assert firm_columns["firm_id"] == ("TEXT", 0)
    assert firm_columns["legal_name"] == ("TEXT", 1)
    assert firm_columns["aliases_json"] == ("TEXT", 0)
    assert firm_columns["created_at"] == ("TEXT", 1)

    fund_columns = _table_columns(conn, "funds")
    assert fund_columns["fund_id"] == ("TEXT", 0)
    assert fund_columns["firm_id"] == ("TEXT", 1)
    assert fund_columns["fund_name"] == ("TEXT", 1)
    assert fund_columns["strategy"] == ("TEXT", 0)
    assert fund_columns["asset_class"] == ("TEXT", 0)
    assert fund_columns["created_at"] == ("TEXT", 1)

    document_columns = _table_columns(conn, "documents")
    assert document_columns["document_id"] == ("TEXT", 0)
    assert document_columns["fund_id"] == ("TEXT", 1)
    assert document_columns["file_name"] == ("TEXT", 1)
    assert document_columns["file_hash"] == ("TEXT", 1)
    assert document_columns["received_at"] == ("TEXT", 1)
    assert document_columns["version_date"] == ("TEXT", 1)
    assert document_columns["source_channel"] == ("TEXT", 1)
    assert document_columns["created_at"] == ("TEXT", 1)
    assert document_columns["source_ref"] == ("TEXT", 0)
    assert document_columns["received_page_hint"] == ("INTEGER", 0)


def _legacy_registry(
    autocommit: int | bool = sqlite3.LEGACY_TRANSACTION_CONTROL,
) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", autocommit=autocommit)
    apply_core_schema(conn)
    conn.executescript("""
        DROP TABLE documents;
        CREATE TABLE documents (
            document_id TEXT PRIMARY KEY, fund_id TEXT NOT NULL, file_name TEXT NOT NULL,
            file_hash TEXT NOT NULL, received_at TEXT NOT NULL, version_date TEXT NOT NULL,
            source_channel TEXT NOT NULL, created_at TEXT NOT NULL, source_ref TEXT,
            received_page_hint INTEGER,
            CONSTRAINT uq_document_version UNIQUE (fund_id, file_hash, version_date),
            FOREIGN KEY (fund_id) REFERENCES funds (fund_id) ON DELETE CASCADE
        );
        INSERT INTO firms (firm_id, legal_name, created_at)
        VALUES ('firm_1', 'Alpha Capital', '2026-03-01T09:00:00Z');
        INSERT INTO funds (fund_id, firm_id, fund_name, created_at)
        VALUES ('fund_1', 'firm_1', 'Alpha Fund', '2026-03-01T09:00:00Z');
        INSERT INTO documents VALUES (
            'doc_1', 'fund_1', 'deck.pdf', 'hash-1', '2026-03-01T09:00:00Z', '2026-03-01',
            'email', '2026-03-01T09:00:00Z', 'mail:deck', 2
        );
        """)
    apply_provenance_history_schema(conn)
    conn.executescript("""
        INSERT INTO extracted_fields VALUES (
            'field_1', 'doc_1', 'terms.management_fee', '1%', 0.8, 2, NULL, '2026-03-01T09:00:00Z'
        );
        INSERT INTO field_corrections (field_id, corrected_value, corrected_at)
        VALUES ('field_1', '0.9%', '2026-03-02T09:00:00Z');
        """)
    return conn


@pytest.mark.parametrize("use_repository", [False, True])
@pytest.mark.parametrize("autocommit", [sqlite3.LEGACY_TRANSACTION_CONTROL, True])
def test_document_schema_upgrade_preserves_existing_lineage(
    use_repository: bool, autocommit: int | bool
) -> None:
    conn = _legacy_registry(autocommit)

    repository = CoreRepository(conn)
    if use_repository:
        repository.ensure_core_schema()
    else:
        apply_core_schema(conn)

    original = repository.get_document("doc_1")
    assert original is not None
    assert (original.source_ref, original.received_page_hint) == ("mail:deck", 2)
    assert conn.execute("SELECT document_id FROM extracted_fields").fetchall() == [("doc_1",)]
    assert conn.execute("SELECT corrected_value FROM field_corrections").fetchall() == [("0.9%",)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
    assert not conn.in_transaction

    repository.create_document(replace(original, document_id="doc_2"))
    apply_core_schema(conn)
    assert len(repository.list_document_versions("fund_1", "deck.pdf")) == 2


def _legacy_registry_with_orphans() -> sqlite3.Connection:
    """Return a legacy registry holding an orphaned field and an orphaned document."""
    conn = _legacy_registry()
    conn.executescript("""
        PRAGMA foreign_keys = OFF;
        INSERT INTO extracted_fields VALUES (
            'field_orphan', 'doc_deleted', 'terms.management_fee', '2%', 0.8, 1, NULL,
            '2026-03-01T09:00:00Z'
        );
        INSERT INTO documents (rowid, document_id, fund_id, file_name, file_hash, received_at,
                               version_date, source_channel, created_at)
        VALUES (7, 'doc_orphan', 'fund_deleted', 'old.pdf', 'hash-old', '2026-03-01T09:00:00Z',
                '2026-03-01', 'email', '2026-03-01T09:00:00Z');
        PRAGMA foreign_keys = ON;
        """)
    return conn


def test_document_schema_upgrade_keeps_existing_orphans_and_accepts_second_registration() -> None:
    conn = _legacy_registry_with_orphans()
    baseline = conn.execute("PRAGMA foreign_key_check").fetchall()
    assert sorted(baseline) == [
        ("documents", 7, "funds", 0),
        ("extracted_fields", 2, "documents", 0),
    ]
    repository = CoreRepository(conn)

    repository.ensure_core_schema()

    assert sorted(conn.execute("PRAGMA foreign_key_check").fetchall()) == sorted(baseline)
    assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
    original = repository.get_document("doc_1")
    assert original is not None
    repository.create_document(replace(original, document_id="doc_2"))
    assert len(repository.list_document_versions("fund_1", "deck.pdf")) == 2


def test_document_schema_upgrade_rolls_back_violation_introduced_by_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _legacy_registry_with_orphans()
    before = list(conn.iterdump())
    read_sql = core_schema._read_sql

    def lossy_rebuild(resource_name: str) -> str:
        script = read_sql(resource_name)
        if resource_name == core_schema._REMOVE_VERSION_UNIQUENESS_RESOURCE:
            # Clearing one old orphan keeps the total unchanged, so a count alone would miss this.
            script += """
                DELETE FROM extracted_fields WHERE field_id = 'field_orphan';
                DELETE FROM documents WHERE document_id = 'doc_1';
            """
        return script

    monkeypatch.setattr(core_schema, "_read_sql", lossy_rebuild)

    with pytest.raises(
        sqlite3.IntegrityError,
        match=r"introduced 1 foreign key violation\(s\): extracted_fields row 1 "
        r"\(missing documents row\)",
    ):
        core_schema.upgrade_document_registration_schema(conn)

    assert list(conn.iterdump()) == before
    assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
    assert not conn.in_transaction


def test_apply_core_schema_enforces_foreign_key_relationships() -> None:
    conn = _connection()
    apply_core_schema(conn)

    conn.execute(
        "INSERT INTO firms (firm_id, legal_name, aliases_json, created_at) VALUES (?, ?, ?, ?)",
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
            "version_date, source_channel, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        ),
        (
            "doc_1",
            "fund_1",
            "alpha_deck.pdf",
            "hash-1",
            "2026-03-01T09:00:00Z",
            "2026-03-01",
            "email",
            "2026-03-01T09:00:00Z",
        ),
    )

    count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()
    assert count is not None
    assert count[0] == 1


def test_apply_core_schema_rejects_orphaned_children() -> None:
    conn = _connection()
    apply_core_schema(conn)

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            (
                "INSERT INTO funds (fund_id, firm_id, fund_name, strategy, asset_class, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)"
            ),
            (
                "fund_orphan",
                "missing_firm",
                "Orphan Fund",
                "long_short",
                "equity",
                "2026-03-01T09:00:00Z",
            ),
        )

    conn.execute(
        "INSERT INTO firms (firm_id, legal_name, aliases_json, created_at) VALUES (?, ?, ?, ?)",
        ("firm_1", "Alpha Capital", None, "2026-03-01T09:00:00Z"),
    )
    conn.execute(
        (
            "INSERT INTO funds (fund_id, firm_id, fund_name, strategy, asset_class, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)"
        ),
        ("fund_1", "firm_1", "Alpha Market Neutral", None, None, "2026-03-01T09:00:00Z"),
    )

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            (
                "INSERT INTO documents (document_id, fund_id, file_name, file_hash, received_at, "
                "version_date, source_channel, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            (
                "doc_orphan",
                "missing_fund",
                "orphan.pdf",
                "hash-orphan",
                "2026-03-01T09:00:00Z",
                "2026-03-01",
                "email",
                "2026-03-01T09:00:00Z",
            ),
        )


def test_apply_core_schema_cascades_deletes_down_hierarchy() -> None:
    conn = _connection()
    apply_core_schema(conn)

    conn.execute(
        "INSERT INTO firms (firm_id, legal_name, aliases_json, created_at) VALUES (?, ?, ?, ?)",
        ("firm_1", "Alpha Capital", None, "2026-03-01T09:00:00Z"),
    )
    conn.execute(
        (
            "INSERT INTO funds (fund_id, firm_id, fund_name, strategy, asset_class, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)"
        ),
        ("fund_1", "firm_1", "Alpha Market Neutral", None, None, "2026-03-01T09:00:00Z"),
    )
    conn.execute(
        (
            "INSERT INTO documents (document_id, fund_id, file_name, file_hash, received_at, "
            "version_date, source_channel, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        ),
        (
            "doc_1",
            "fund_1",
            "alpha_deck.pdf",
            "hash-1",
            "2026-03-01T09:00:00Z",
            "2026-03-01",
            "email",
            "2026-03-01T09:00:00Z",
        ),
    )

    conn.execute("DELETE FROM firms WHERE firm_id = ?", ("firm_1",))

    fund_count = conn.execute("SELECT COUNT(*) FROM funds").fetchone()
    document_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()
    assert fund_count is not None
    assert document_count is not None
    assert fund_count[0] == 0
    assert document_count[0] == 0


def test_apply_core_schema_rejects_blank_required_identifiers() -> None:
    conn = _connection()
    apply_core_schema(conn)

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO firms (firm_id, legal_name, aliases_json, created_at) VALUES (?, ?, ?, ?)",
            ("", "Alpha Capital", None, "2026-03-01T09:00:00Z"),
        )


def test_rollback_core_schema_drops_tables() -> None:
    conn = _connection()
    apply_core_schema(conn)
    rollback_core_schema(conn)

    assert "firms" not in _table_names(conn)
    assert "funds" not in _table_names(conn)
    assert "documents" not in _table_names(conn)


def test_rollback_core_schema_allows_clean_reapply() -> None:
    conn = _connection()
    apply_core_schema(conn)
    rollback_core_schema(conn)
    apply_core_schema(conn)

    conn.execute(
        "INSERT INTO firms (firm_id, legal_name, aliases_json, created_at) VALUES (?, ?, ?, ?)",
        ("firm_1", "Alpha Capital", None, "2026-03-01T09:00:00Z"),
    )
    count = conn.execute("SELECT COUNT(*) FROM firms").fetchone()
    assert count is not None
    assert count[0] == 1
