"""Tests for provenance and correction-history schema behavior."""

from __future__ import annotations

import sqlite3

import pytest

from inv_man_intake.data.migrations.core_schema import apply_core_schema
from inv_man_intake.data.migrations.provenance_history import apply_provenance_history_schema
from inv_man_intake.data.provenance import ExtractedFieldRecord
from inv_man_intake.data.repository import FieldProvenanceRepository


def _table_names(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(row[0]) for row in rows}


def _connection() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")
    apply_core_schema(conn)
    conn.execute(
        "INSERT INTO firms (firm_id, legal_name, aliases_json, created_at) VALUES (?, ?, ?, ?)",
        ("firm_1", "Alpha Capital", None, "2026-03-01T08:00:00Z"),
    )
    conn.execute(
        (
            "INSERT INTO funds (fund_id, firm_id, fund_name, strategy, asset_class, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)"
        ),
        (
            "fund_1",
            "firm_1",
            "Alpha Fund",
            "market_neutral",
            "equity_market_neutral",
            "2026-03-01T08:30:00Z",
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
            "hash_doc_1",
            "2026-03-01T09:00:00Z",
            "2026-03-01",
            "email",
            "2026-03-01T09:00:00Z",
        ),
    )
    conn.commit()
    return conn


def test_apply_provenance_schema_requires_core_documents_table() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")

    with pytest.raises(RuntimeError, match="documents table is required"):
        apply_provenance_history_schema(conn)


def test_apply_provenance_schema_creates_tables() -> None:
    conn = _connection()
    apply_provenance_history_schema(conn)

    tables = _table_names(conn)
    assert "extracted_fields" in tables
    assert "field_corrections" in tables


def test_corrections_are_append_only_and_latest_value_comes_from_last_correction() -> None:
    conn = _connection()
    apply_provenance_history_schema(conn)
    repo = FieldProvenanceRepository(conn)

    repo.insert_extracted_field(
        ExtractedFieldRecord(
            field_id="field_1",
            document_id="doc_1",
            field_key="terms.management_fee",
            value="2%",
            confidence=0.82,
            source_page=4,
            source_snippet="Management fee: 2%",
            extracted_at="2026-03-01T09:05:00Z",
        )
    )

    repo.append_correction(
        field_id="field_1",
        corrected_value="1.9%",
        corrected_at="2026-03-01T10:00:00Z",
        reason="Analyst correction",
        corrected_by="analyst@example.com",
    )
    repo.append_correction(
        field_id="field_1",
        corrected_value="1.85%",
        corrected_at="2026-03-01T11:00:00Z",
        reason="Updated term sheet",
        corrected_by="analyst@example.com",
    )

    assert repo.get_latest_value("field_1") == "1.85%"

    history = repo.get_correction_history("field_1")
    assert len(history) == 2
    assert history[0].corrected_value == "1.9%"
    assert history[1].corrected_value == "1.85%"


def test_correction_history_orders_by_corrected_at_not_insert_order() -> None:
    conn = _connection()
    apply_provenance_history_schema(conn)
    repo = FieldProvenanceRepository(conn)

    repo.insert_extracted_field(
        ExtractedFieldRecord(
            field_id="field_3",
            document_id="doc_1",
            field_key="terms.lockup",
            value="12 months",
            confidence=0.75,
            source_page=6,
            source_snippet="Lock-up: 12 months",
            extracted_at="2026-03-01T09:05:00Z",
        )
    )
    repo.append_correction(
        field_id="field_3",
        corrected_value="18 months",
        corrected_at="2026-03-03T09:00:00Z",
        reason="later update",
    )
    repo.append_correction(
        field_id="field_3",
        corrected_value="15 months",
        corrected_at="2026-03-02T09:00:00Z",
        reason="backfilled correction",
    )

    history = repo.get_correction_history("field_3")
    assert [entry.corrected_value for entry in history] == ["15 months", "18 months"]


def test_latest_value_returns_original_when_no_correction_exists() -> None:
    conn = _connection()
    apply_provenance_history_schema(conn)
    repo = FieldProvenanceRepository(conn)

    repo.insert_extracted_field(
        ExtractedFieldRecord(
            field_id="field_2",
            document_id="doc_1",
            field_key="personnel.cio",
            value="Jane Doe",
            confidence=0.91,
            source_page=2,
            source_snippet="Chief Investment Officer: Jane Doe",
            extracted_at="2026-03-01T09:03:00Z",
        )
    )

    assert repo.get_latest_value("field_2") == "Jane Doe"


def test_list_and_refresh_uncorrected_extracted_fields_preserves_corrected_rows() -> None:
    conn = _connection()
    apply_provenance_history_schema(conn)
    repo = FieldProvenanceRepository(conn)

    uncorrected = ExtractedFieldRecord(
        field_id="doc_1:terms.management_fee",
        document_id="doc_1",
        field_key="terms.management_fee",
        value="0.75%",
        confidence=0.85,
        source_page=2,
        source_snippet="Management fee: 0.75%",
        extracted_at="2026-03-01T09:05:00Z",
    )
    corrected = ExtractedFieldRecord(
        field_id="doc_1:strategy.asset_class",
        document_id="doc_1",
        field_key="strategy.asset_class",
        value="orphan-class",
        confidence=0.85,
        source_page=1,
        source_snippet="Strategy asset class: orphan-class",
        extracted_at="2026-03-01T09:05:00Z",
    )
    stale = ExtractedFieldRecord(
        field_id="doc_1:team.key_person_risk",
        document_id="doc_1",
        field_key="team.key_person_risk",
        value="orphan-risk",
        confidence=0.85,
        source_page=1,
        source_snippet="Key person risk: orphan-risk",
        extracted_at="2026-03-01T09:05:00Z",
    )
    for record in (uncorrected, corrected, stale):
        repo.insert_extracted_field(record)

    repo.append_correction(
        field_id=corrected.field_id,
        corrected_value="analyst-credit",
        corrected_at="2026-03-02T10:00:00Z",
        reason="analyst review",
        corrected_by="analyst_001",
    )

    assert [row.field_key for row in repo.list_extracted_fields("doc_1")] == [
        "strategy.asset_class",
        "team.key_person_risk",
        "terms.management_fee",
    ]

    refreshed = ExtractedFieldRecord(
        field_id=uncorrected.field_id,
        document_id="doc_1",
        field_key="terms.management_fee",
        value="1.25%",
        confidence=0.90,
        source_page=1,
        source_snippet="Management fee: 1.25%",
        extracted_at="2026-03-03T12:00:00Z",
    )
    assert repo.update_uncorrected_extracted_field(refreshed) is True
    assert repo.get_latest_value(uncorrected.field_id) == "1.25%"

    attempted_override = ExtractedFieldRecord(
        field_id=corrected.field_id,
        document_id="doc_1",
        field_key="strategy.asset_class",
        value="credit",
        confidence=0.90,
        source_page=1,
        source_snippet="Strategy asset class: credit",
        extracted_at="2026-03-03T12:00:00Z",
    )
    assert repo.update_uncorrected_extracted_field(attempted_override) is False
    assert repo.delete_uncorrected_extracted_field(corrected.field_id) is False
    assert repo.get_latest_value(corrected.field_id) == "analyst-credit"

    assert repo.delete_uncorrected_extracted_field(stale.field_id) is True

    remaining = {row.field_key: row for row in repo.list_extracted_fields("doc_1")}
    assert set(remaining) == {"strategy.asset_class", "terms.management_fee"}
    assert remaining["terms.management_fee"] == refreshed
    assert remaining["strategy.asset_class"] == corrected
