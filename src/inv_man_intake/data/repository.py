"""Repository layer for core hierarchy CRUD and lookup helpers."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any, TypeVar

from inv_man_intake.data.migrations.core_schema import upgrade_document_registration_schema
from inv_man_intake.data.migrations.document_intake_lineage import (
    ensure_document_intake_lineage_columns,
)
from inv_man_intake.data.models import Document, Firm, Fund
from inv_man_intake.data.provenance import (
    CorrectionRecord,
    ExtractedFieldRecord,
    VisualArtifactFeedbackRecord,
    VisualArtifactRecord,
)

_T = TypeVar("_T")


class CoreRepository:
    """Repository for firm/fund/document persistence and lookups."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._defer_commits = False

    def run_write_serialized(self, operation: Callable[[], _T]) -> _T:
        """Run one write-critical section with SQLite write locking across connections.

        Callers should initialize the schema via ``ensure_core_schema`` before
        entering this method; calling ``ensure_core_schema`` inside ``operation``
        raises ``RuntimeError`` so SQLite's ``executescript`` cannot implicitly
        commit pending writes.
        """
        previous = self._defer_commits
        self._defer_commits = True
        try:
            if self._connection.in_transaction:
                # Caller owns the transaction: never commit or roll it back here.
                return operation()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                result = operation()
                self._connection.commit()
                return result
            except BaseException:
                self._connection.rollback()
                raise
        finally:
            self._defer_commits = previous

    def _maybe_commit(self) -> None:
        if self._defer_commits:
            return
        self._connection.commit()

    def ensure_core_schema(self) -> None:
        """Create or migrate the core tables outside serialized write sections.

        Callers must initialize the schema during repository or connection setup,
        before opening a write transaction or entering ``run_write_serialized``.
        Calling this method while ``run_write_serialized`` is deferring commits
        raises ``RuntimeError`` before invoking SQLite's ``executescript``, which
        would otherwise implicitly commit pending writes.
        """
        if self._defer_commits:
            # SQLite's executescript implicitly commits pending writes before running DDL.
            raise RuntimeError("ensure_core_schema must be called before run_write_serialized")

        self._connection.executescript("""
            CREATE TABLE IF NOT EXISTS firms (
                firm_id TEXT PRIMARY KEY,
                legal_name TEXT NOT NULL,
                aliases_json TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS funds (
                fund_id TEXT PRIMARY KEY,
                firm_id TEXT NOT NULL,
                fund_name TEXT NOT NULL,
                strategy TEXT,
                asset_class TEXT,
                created_at TEXT NOT NULL,
                aliases_json TEXT,
                FOREIGN KEY (firm_id) REFERENCES firms (firm_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS documents (
                document_id TEXT PRIMARY KEY,
                fund_id TEXT NOT NULL,
                file_name TEXT NOT NULL,
                file_hash TEXT NOT NULL,
                received_at TEXT NOT NULL,
                version_date TEXT NOT NULL,
                source_channel TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (fund_id) REFERENCES funds (fund_id) ON DELETE CASCADE
            );
            """)
        fund_columns = {
            str(row[1]) for row in self._connection.execute("PRAGMA table_info(funds)").fetchall()
        }
        if "aliases_json" not in fund_columns:
            self._connection.execute("ALTER TABLE funds ADD COLUMN aliases_json TEXT")
        ensure_document_intake_lineage_columns(self._connection)
        self._maybe_commit()
        upgrade_document_registration_schema(self._connection)

    def create_firm(self, firm: Firm) -> None:
        self._connection.execute(
            "INSERT INTO firms (firm_id, legal_name, aliases_json, created_at) VALUES (?, ?, ?, ?)",
            (firm.firm_id, firm.legal_name, firm.aliases_json, firm.created_at),
        )
        self._maybe_commit()

    def get_firm(self, firm_id: str) -> Firm | None:
        row = self._connection.execute(
            "SELECT firm_id, legal_name, aliases_json, created_at FROM firms WHERE firm_id = ?",
            (firm_id,),
        ).fetchone()
        if row is None:
            return None
        return Firm(
            firm_id=str(row[0]),
            legal_name=str(row[1]),
            aliases_json=None if row[2] is None else str(row[2]),
            created_at=str(row[3]),
        )

    def update_firm_aliases(self, firm_id: str, aliases_json: str | None) -> None:
        cursor = self._connection.execute(
            "UPDATE firms SET aliases_json = ? WHERE firm_id = ?",
            (aliases_json, firm_id),
        )
        if cursor.rowcount == 0:
            raise KeyError(f"unknown firm_id={firm_id}")
        self._maybe_commit()

    def list_firms(self, *, by_registration: bool = False) -> tuple[Firm, ...]:
        """List firms by ID, or oldest registration first.

        ``created_at`` holds the bundle's received date, which can be backdated, so
        registration order is SQLite's insertion order (``rowid``).
        """
        order = "rowid" if by_registration else "firm_id"
        rows = self._connection.execute(
            f"SELECT firm_id, legal_name, aliases_json, created_at FROM firms ORDER BY {order}"
        ).fetchall()
        return tuple(
            Firm(
                firm_id=str(row[0]),
                legal_name=str(row[1]),
                aliases_json=None if row[2] is None else str(row[2]),
                created_at=str(row[3]),
            )
            for row in rows
        )

    def create_fund(self, fund: Fund) -> None:
        self._connection.execute(
            (
                "INSERT INTO funds "
                "(fund_id, firm_id, fund_name, strategy, asset_class, created_at, aliases_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)"
            ),
            (
                fund.fund_id,
                fund.firm_id,
                fund.fund_name,
                fund.strategy,
                fund.asset_class,
                fund.created_at,
                fund.aliases_json,
            ),
        )
        self._maybe_commit()

    def get_fund(self, fund_id: str) -> Fund | None:
        row = self._connection.execute(
            (
                "SELECT fund_id, firm_id, fund_name, strategy, asset_class, created_at, aliases_json "
                "FROM funds WHERE fund_id = ?"
            ),
            (fund_id,),
        ).fetchone()
        if row is None:
            return None
        return Fund(
            fund_id=str(row[0]),
            firm_id=str(row[1]),
            fund_name=str(row[2]),
            strategy=None if row[3] is None else str(row[3]),
            asset_class=None if row[4] is None else str(row[4]),
            created_at=str(row[5]),
            aliases_json=None if row[6] is None else str(row[6]),
        )

    def update_fund(self, fund: Fund) -> None:
        cursor = self._connection.execute(
            (
                "UPDATE funds SET firm_id = ?, fund_name = ?, strategy = ?, asset_class = ?, "
                "aliases_json = ? "
                "WHERE fund_id = ?"
            ),
            (
                fund.firm_id,
                fund.fund_name,
                fund.strategy,
                fund.asset_class,
                fund.aliases_json,
                fund.fund_id,
            ),
        )
        if cursor.rowcount == 0:
            raise KeyError(f"unknown fund_id={fund.fund_id}")
        self._maybe_commit()

    def list_funds(
        self, firm_id: str | None = None, *, by_registration: bool = False
    ) -> tuple[Fund, ...]:
        """List funds by ID, or oldest registration first (see ``list_firms``)."""
        order = "rowid" if by_registration else "fund_id"
        if firm_id is None:
            rows = self._connection.execute(
                "SELECT fund_id, firm_id, fund_name, strategy, asset_class, created_at, aliases_json "
                f"FROM funds ORDER BY {order}"
            ).fetchall()
        else:
            rows = self._connection.execute(
                (
                    "SELECT fund_id, firm_id, fund_name, strategy, asset_class, created_at, "
                    "aliases_json "
                    f"FROM funds WHERE firm_id = ? ORDER BY {order}"
                ),
                (firm_id,),
            ).fetchall()
        return tuple(
            Fund(
                fund_id=str(row[0]),
                firm_id=str(row[1]),
                fund_name=str(row[2]),
                strategy=None if row[3] is None else str(row[3]),
                asset_class=None if row[4] is None else str(row[4]),
                created_at=str(row[5]),
                aliases_json=None if row[6] is None else str(row[6]),
            )
            for row in rows
        )

    def create_document(self, document: Document) -> None:
        self._connection.execute(
            (
                "INSERT INTO documents (document_id, fund_id, file_name, file_hash, received_at, "
                "version_date, source_channel, created_at, source_ref, received_page_hint) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            (
                document.document_id,
                document.fund_id,
                document.file_name,
                document.file_hash,
                document.received_at,
                document.version_date,
                document.source_channel,
                document.created_at,
                document.source_ref,
                document.received_page_hint,
            ),
        )
        self._maybe_commit()

    def get_document(self, document_id: str) -> Document | None:
        row = self._connection.execute(
            (
                "SELECT document_id, fund_id, file_name, file_hash, received_at, version_date, "
                "source_channel, created_at, source_ref, received_page_hint "
                "FROM documents WHERE document_id = ?"
            ),
            (document_id,),
        ).fetchone()
        if row is None:
            return None
        return _document_from_row(row)

    def update_document(self, document: Document) -> None:
        """Update a document; stored lineage may be filled in but never replaced or cleared."""
        cursor = self._connection.execute(
            (
                "UPDATE documents SET fund_id = ?, file_name = ?, file_hash = ?, received_at = ?, "
                "version_date = ?, source_channel = ?, source_ref = ?, received_page_hint = ? "
                "WHERE document_id = ? "
                "AND (source_ref IS NULL OR source_ref IS ?) "
                "AND (received_page_hint IS NULL OR received_page_hint IS ?)"
            ),
            (
                document.fund_id,
                document.file_name,
                document.file_hash,
                document.received_at,
                document.version_date,
                document.source_channel,
                document.source_ref,
                document.received_page_hint,
                document.document_id,
                document.source_ref,
                document.received_page_hint,
            ),
        )
        if cursor.rowcount == 0:
            if self.get_document(document.document_id) is None:
                raise KeyError(f"unknown document_id={document.document_id}")
            raise ValueError(
                f"document_id={document.document_id!r} collision: stored lineage differs"
            )
        self._maybe_commit()

    def list_document_versions(self, fund_id: str, file_name: str) -> tuple[Document, ...]:
        rows = self._connection.execute(
            (
                "SELECT document_id, fund_id, file_name, file_hash, received_at, version_date, "
                "source_channel, created_at, source_ref, received_page_hint "
                "FROM documents WHERE fund_id = ? AND file_name = ? "
                "ORDER BY version_date ASC, received_at ASC, document_id ASC"
            ),
            (fund_id, file_name),
        ).fetchall()
        return tuple(_document_from_row(row) for row in rows)

    def count_core_rows(self) -> tuple[int, int, int]:
        """Return deterministic (firms, funds, documents) row counts for smoke assertions."""
        firm_count = int(self._connection.execute("SELECT COUNT(*) FROM firms").fetchone()[0])
        fund_count = int(self._connection.execute("SELECT COUNT(*) FROM funds").fetchone()[0])
        document_count = int(
            self._connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        )
        return firm_count, fund_count, document_count

    def list_provenance_rows(self, document_id: str) -> tuple[tuple[str, str, int], ...]:
        """Return provenance rows when extracted_fields table exists, else empty tuple."""
        table_exists = self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'extracted_fields'"
        ).fetchone()
        if table_exists is None:
            return ()

        rows = self._connection.execute(
            (
                "SELECT field_key, value, source_page FROM extracted_fields "
                "WHERE document_id = ? ORDER BY field_key"
            ),
            (document_id,),
        ).fetchall()

        return tuple((str(row[0]), str(row[1]), int(row[2])) for row in rows)


class FieldProvenanceRepository:
    """Persistence API for extracted fields and append-only correction history."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def insert_extracted_field(self, record: ExtractedFieldRecord) -> None:
        self._connection.execute(
            (
                "INSERT INTO extracted_fields (field_id, document_id, field_key, value, confidence, "
                "source_page, source_snippet, extracted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            (
                record.field_id,
                record.document_id,
                record.field_key,
                record.value,
                record.confidence,
                record.source_page,
                record.source_snippet,
                record.extracted_at,
            ),
        )
        self._connection.commit()

    def list_extracted_fields(self, document_id: str) -> tuple[ExtractedFieldRecord, ...]:
        """Return all extracted field provenance rows for ``document_id``."""
        rows = self._connection.execute(
            (
                "SELECT field_id, document_id, field_key, value, confidence, "
                "source_page, source_snippet, extracted_at "
                "FROM extracted_fields WHERE document_id = ? "
                "ORDER BY field_key ASC, field_id ASC"
            ),
            (document_id,),
        ).fetchall()
        return tuple(
            ExtractedFieldRecord(
                field_id=str(row[0]),
                document_id=str(row[1]),
                field_key=str(row[2]),
                value=str(row[3]),
                confidence=float(row[4]),
                source_page=int(row[5]),
                source_snippet=None if row[6] is None else str(row[6]),
                extracted_at=str(row[7]),
            )
            for row in rows
        )

    def update_uncorrected_extracted_field(self, record: ExtractedFieldRecord) -> bool:
        """Refresh one extracted field row only when it has no recorded corrections."""
        cursor = self._connection.execute(
            (
                "UPDATE extracted_fields "
                "SET value = ?, confidence = ?, source_page = ?, source_snippet = ?, "
                "extracted_at = ? "
                "WHERE field_id = ? AND document_id = ? AND field_key = ? "
                "AND NOT EXISTS ("
                "SELECT 1 FROM field_corrections WHERE field_id = extracted_fields.field_id"
                ")"
            ),
            (
                record.value,
                record.confidence,
                record.source_page,
                record.source_snippet,
                record.extracted_at,
                record.field_id,
                record.document_id,
                record.field_key,
            ),
        )
        self._connection.commit()
        return cursor.rowcount > 0

    def delete_uncorrected_extracted_field(self, field_id: str) -> bool:
        """Delete one stale extracted field row only when it has no recorded corrections."""
        cursor = self._connection.execute(
            (
                "DELETE FROM extracted_fields "
                "WHERE field_id = ? "
                "AND NOT EXISTS ("
                "SELECT 1 FROM field_corrections WHERE field_id = extracted_fields.field_id"
                ")"
            ),
            (field_id,),
        )
        self._connection.commit()
        return cursor.rowcount > 0

    def append_correction(
        self,
        field_id: str,
        corrected_value: str,
        corrected_at: str,
        reason: str | None = None,
        corrected_by: str | None = None,
    ) -> CorrectionRecord:
        cursor = self._connection.execute(
            (
                "INSERT INTO field_corrections (field_id, corrected_value, reason, corrected_by, "
                "corrected_at) VALUES (?, ?, ?, ?, ?)"
            ),
            (field_id, corrected_value, reason, corrected_by, corrected_at),
        )
        self._connection.commit()

        correction_id = cursor.lastrowid
        assert correction_id is not None
        return CorrectionRecord(
            correction_id=int(correction_id),
            field_id=field_id,
            corrected_value=corrected_value,
            reason=reason,
            corrected_by=corrected_by,
            corrected_at=corrected_at,
        )

    def get_latest_value(self, field_id: str) -> str:
        correction = self._connection.execute(
            (
                "SELECT corrected_value FROM field_corrections WHERE field_id = ? "
                "ORDER BY corrected_at DESC, correction_id DESC LIMIT 1"
            ),
            (field_id,),
        ).fetchone()
        if correction is not None:
            return str(correction[0])

        original = self._connection.execute(
            "SELECT value FROM extracted_fields WHERE field_id = ?",
            (field_id,),
        ).fetchone()
        if original is None:
            raise KeyError(f"field_id={field_id} not found")
        return str(original[0])

    def get_correction_history(self, field_id: str) -> tuple[CorrectionRecord, ...]:
        rows = self._connection.execute(
            (
                "SELECT correction_id, field_id, corrected_value, reason, corrected_by, corrected_at "
                "FROM field_corrections WHERE field_id = ? "
                "ORDER BY corrected_at ASC, correction_id ASC"
            ),
            (field_id,),
        ).fetchall()
        return tuple(
            CorrectionRecord(
                correction_id=int(row[0]),
                field_id=str(row[1]),
                corrected_value=str(row[2]),
                reason=None if row[3] is None else str(row[3]),
                corrected_by=None if row[4] is None else str(row[4]),
                corrected_at=str(row[5]),
            )
            for row in rows
        )


class VisualArtifactRepository:
    """Persistence API for extracted visual artifact references and hashes."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._connection.execute("PRAGMA foreign_keys = ON")

    def ensure_schema(self) -> None:
        if not self._documents_table_exists():
            raise RuntimeError(
                "documents table missing; apply core schema before visual artifact schema"
            )
        self._connection.executescript("""
            CREATE TABLE IF NOT EXISTS visual_artifacts (
                artifact_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL,
                source_type TEXT NOT NULL,
                source_page INTEGER,
                source_slide INTEGER,
                source_ref TEXT,
                storage_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                byte_size INTEGER NOT NULL,
                extracted_at TEXT NOT NULL,
                FOREIGN KEY (document_id) REFERENCES documents (document_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_visual_artifacts_document_id
                ON visual_artifacts (document_id);
            CREATE INDEX IF NOT EXISTS idx_visual_artifacts_document_sha256
                ON visual_artifacts (document_id, sha256);
            """)
        self._connection.commit()

    def ensure_feedback_schema(self) -> None:
        if not self._visual_artifacts_table_exists():
            raise RuntimeError(
                "visual_artifacts table missing; apply visual artifact schema before feedback schema"
            )
        self._connection.executescript("""
            CREATE TABLE IF NOT EXISTS visual_artifact_feedback (
                artifact_id TEXT NOT NULL,
                reviewer TEXT NOT NULL,
                is_informative INTEGER NOT NULL CHECK (is_informative IN (0, 1)),
                quality_rank INTEGER NOT NULL CHECK (quality_rank BETWEEN 1 AND 5),
                reviewed_at TEXT NOT NULL,
                notes TEXT,
                PRIMARY KEY (artifact_id, reviewer),
                FOREIGN KEY (artifact_id) REFERENCES visual_artifacts (artifact_id)
                    ON DELETE CASCADE
            );

            DROP INDEX IF EXISTS idx_visual_artifact_feedback_artifact_id;
            CREATE INDEX IF NOT EXISTS idx_visual_artifact_feedback_artifact_reviewed_at
                ON visual_artifact_feedback (artifact_id, reviewed_at, reviewer);
            CREATE INDEX IF NOT EXISTS idx_visual_artifact_feedback_reviewed_at
                ON visual_artifact_feedback (reviewed_at);
            """)
        self._connection.commit()

    def _documents_table_exists(self) -> bool:
        row = self._connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'documents'"
        ).fetchone()
        return row is not None

    def _visual_artifacts_table_exists(self) -> bool:
        row = self._connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'visual_artifacts'"
        ).fetchone()
        return row is not None

    def insert_artifact(self, record: VisualArtifactRecord) -> None:
        self.insert_artifacts((record,))

    def insert_artifacts(self, records: Iterable[VisualArtifactRecord]) -> None:
        """Insert a batch atomically, retaining any rows already keyed by artifact ID."""

        with self._connection:
            self._connection.executemany(
                "INSERT OR IGNORE INTO visual_artifacts (artifact_id, document_id, source_type, source_page, "
                "source_slide, source_ref, storage_path, sha256, mime_type, byte_size, extracted_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    (
                        record.artifact_id,
                        record.document_id,
                        record.source_type,
                        record.source_page,
                        record.source_slide,
                        record.source_ref,
                        record.storage_path,
                        record.sha256,
                        record.mime_type,
                        record.byte_size,
                        record.extracted_at,
                    )
                    for record in records
                ),
            )

    def list_artifacts(self, document_id: str) -> tuple[VisualArtifactRecord, ...]:
        rows = self._connection.execute(
            (
                "SELECT artifact_id, document_id, source_type, source_page, source_slide, source_ref, "
                "storage_path, sha256, mime_type, byte_size, extracted_at "
                "FROM visual_artifacts WHERE document_id = ? "
                "ORDER BY COALESCE(source_page, 0), COALESCE(source_slide, 0), artifact_id"
            ),
            (document_id,),
        ).fetchall()
        return tuple(
            VisualArtifactRecord(
                artifact_id=str(row[0]),
                document_id=str(row[1]),
                source_type=str(row[2]),
                source_page=None if row[3] is None else int(row[3]),
                source_slide=None if row[4] is None else int(row[4]),
                source_ref=None if row[5] is None else str(row[5]),
                storage_path=str(row[6]),
                sha256=str(row[7]),
                mime_type=str(row[8]),
                byte_size=int(row[9]),
                extracted_at=str(row[10]),
            )
            for row in rows
        )

    def upsert_feedback(self, record: VisualArtifactFeedbackRecord) -> None:
        self._connection.execute(
            (
                "INSERT INTO visual_artifact_feedback (artifact_id, reviewer, is_informative, "
                "quality_rank, reviewed_at, notes) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(artifact_id, reviewer) DO UPDATE SET "
                "is_informative = excluded.is_informative, "
                "quality_rank = excluded.quality_rank, "
                "reviewed_at = excluded.reviewed_at, "
                "notes = excluded.notes"
            ),
            (
                record.artifact_id,
                record.reviewer,
                1 if record.is_informative else 0,
                record.quality_rank,
                record.reviewed_at,
                record.notes,
            ),
        )
        self._connection.commit()

    def get_feedback(self, artifact_id: str, reviewer: str) -> VisualArtifactFeedbackRecord | None:
        row = self._connection.execute(
            (
                "SELECT artifact_id, is_informative, quality_rank, reviewer, reviewed_at, notes "
                "FROM visual_artifact_feedback WHERE artifact_id = ? AND reviewer = ?"
            ),
            (artifact_id, reviewer),
        ).fetchone()
        if row is None:
            return None
        return _feedback_from_row(row)

    def list_feedback(self, artifact_id: str) -> tuple[VisualArtifactFeedbackRecord, ...]:
        rows = self._connection.execute(
            (
                "SELECT artifact_id, is_informative, quality_rank, reviewer, reviewed_at, notes "
                "FROM visual_artifact_feedback WHERE artifact_id = ? "
                "ORDER BY reviewed_at ASC, reviewer ASC"
            ),
            (artifact_id,),
        ).fetchall()
        return tuple(_feedback_from_row(row) for row in rows)

    def list_all_feedback(
        self, *, reviewed_from: str | None = None, reviewed_to: str | None = None
    ) -> tuple[VisualArtifactFeedbackRecord, ...]:
        """Return feedback records across artifacts, optionally filtered by review time.

        ``reviewed_from`` and ``reviewed_to`` are normalized to the canonical
        UTC ``...Z`` form used by stored ``reviewed_at`` values before being
        compared, so callers can pass any ISO-8601 timestamp with timezone
        information (e.g. ``2026-03-01T10:00:00+00:00``) without producing
        silently incorrect TEXT comparisons. Invalid ISO-8601 or naive
        timestamps raise ``ValueError``.
        """

        predicates: list[str] = []
        params: list[str] = []
        if reviewed_from is not None:
            predicates.append("reviewed_at >= ?")
            params.append(_normalize_reviewed_bound(reviewed_from, field="reviewed_from"))
        if reviewed_to is not None:
            predicates.append("reviewed_at <= ?")
            params.append(_normalize_reviewed_bound(reviewed_to, field="reviewed_to"))

        where_clause = f" WHERE {' AND '.join(predicates)}" if predicates else ""
        rows = self._connection.execute(
            (
                "SELECT artifact_id, is_informative, quality_rank, reviewer, reviewed_at, notes "
                f"FROM visual_artifact_feedback{where_clause} "
                "ORDER BY reviewed_at ASC, artifact_id ASC, reviewer ASC"
            ),
            tuple(params),
        ).fetchall()
        return tuple(_feedback_from_row(row) for row in rows)


def _document_from_row(row: sqlite3.Row | tuple[Any, ...]) -> Document:
    return Document(
        document_id=str(row[0]),
        fund_id=str(row[1]),
        file_name=str(row[2]),
        file_hash=str(row[3]),
        received_at=str(row[4]),
        version_date=str(row[5]),
        source_channel=str(row[6]),
        created_at=str(row[7]),
        source_ref=None if row[8] is None else str(row[8]),
        received_page_hint=None if row[9] is None else int(row[9]),
    )


def _feedback_from_row(row: sqlite3.Row | tuple[Any, ...]) -> VisualArtifactFeedbackRecord:
    return VisualArtifactFeedbackRecord(
        artifact_id=str(row[0]),
        is_informative=bool(row[1]),
        quality_rank=int(row[2]),
        reviewer=str(row[3]),
        reviewed_at=str(row[4]),
        notes=None if row[5] is None else str(row[5]),
    )


def _normalize_reviewed_bound(value: str, *, field: str) -> str:
    candidate = value.strip()
    if not candidate:
        raise ValueError(f"{field} must be a non-empty ISO-8601 timestamp")
    iso = candidate.removesuffix("Z") + "+00:00" if candidate.endswith("Z") else candidate
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f"{field} must be ISO-8601 (got {value!r})") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include timezone information (got {value!r})")
    return parsed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
