"""Registry persistence for headless visual artifacts (#1149)."""

from __future__ import annotations

import sqlite3

from inv_man_intake.data.migrations.core_schema import apply_core_schema
from inv_man_intake.data.repository import VisualArtifactRepository
from inv_man_intake.images.classifier import VisualArtifactClassification
from inv_man_intake.images.models import ArtifactSource, VisualArtifact
from inv_man_intake.images.service import ClassifiedVisualArtifact
from inv_man_intake.v1_smoke import _persist_visual_artifacts


def _classified(
    *,
    artifact_id: str,
    page_number: int | None,
    slide_number: int | None,
) -> ClassifiedVisualArtifact:
    artifact = VisualArtifact(
        artifact_id=artifact_id,
        source=ArtifactSource(
            source_doc_id="doc_primary",
            page_number=page_number,
            slide_number=slide_number,
            source_ref="source-ref",
        ),
        mime_type="image/png",
        sha256="abc123",
        byte_size=64,
        storage_path="artifacts/doc_primary/va_persist_1.png",
        content=b"pixels",
    )
    return ClassifiedVisualArtifact(
        artifact=artifact,
        classification=VisualArtifactClassification(
            artifact_id=artifact.artifact_id,
            label="informative",
            confidence=0.75,
            reason_codes=("informative_terms",),
            rationale="test",
        ),
    )


def _registry_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA foreign_keys = ON")
    apply_core_schema(connection)
    connection.execute(
        "INSERT INTO firms (firm_id, legal_name, aliases_json, created_at) VALUES (?, ?, ?, ?)",
        ("firm_1", "Alpha Capital", None, "2026-03-01T08:00:00Z"),
    )
    connection.execute(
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
    connection.execute(
        (
            "INSERT INTO documents (document_id, fund_id, file_name, file_hash, received_at, "
            "version_date, source_channel, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        ),
        (
            "doc_primary",
            "fund_1",
            "manager_deck.pdf",
            "hash_doc_primary",
            "2026-03-01T09:00:00Z",
            "2026-03-01",
            "email",
            "2026-03-01T09:00:00Z",
        ),
    )
    connection.commit()
    return connection


def test_persist_visual_artifacts_keys_source_type_on_slide_not_page() -> None:
    connection = _registry_connection()
    try:
        _persist_visual_artifacts(
            connection,
            (
                _classified(artifact_id="va_pdf_unpaged", page_number=None, slide_number=None),
                _classified(artifact_id="va_pptx_slide", page_number=None, slide_number=2),
                _classified(artifact_id="va_pdf_paged", page_number=1, slide_number=None),
            ),
        )
        repository = VisualArtifactRepository(connection)
        rows = {
            (row.artifact_id, row.source_type, row.source_page, row.source_slide)
            for row in repository.list_artifacts("doc_primary")
        }
        assert rows == {
            ("va_pdf_unpaged", "pdf", None, None),
            ("va_pptx_slide", "pptx", None, 2),
            ("va_pdf_paged", "pdf", 1, None),
        }
    finally:
        connection.close()
