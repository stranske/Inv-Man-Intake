"""Orchestration helper for v1 acceptance smoke tests."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import math
import os
import re
import sqlite3
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from xml.etree.ElementTree import ParseError

from inv_man_intake.contracts.intake_contract import PRIMARY_EXTENSIONS
from inv_man_intake.data.migrations.core_schema import apply_core_schema
from inv_man_intake.data.migrations.provenance_history import apply_provenance_history_schema
from inv_man_intake.data.models import Document
from inv_man_intake.data.provenance import ExtractedFieldRecord, VisualArtifactRecord
from inv_man_intake.data.repository import (
    CoreRepository,
    FieldProvenanceRepository,
    VisualArtifactRepository,
)
from inv_man_intake.extraction.confidence import (
    ThresholdConfig,
    attach_threshold_summary,
    evaluate_thresholds,
    load_threshold_config,
    select_threshold_profile,
)
from inv_man_intake.extraction.cross_check import CrossCheckReport, cross_check_extraction_results
from inv_man_intake.extraction.doc_type import classify_doc_type
from inv_man_intake.extraction.management_fee_identity import (
    management_fee_dedup_key,
    management_fee_schedule_step,
)
from inv_man_intake.extraction.orchestrator import ExtractionOrchestrator
from inv_man_intake.extraction.providers.base import ExtractedDocumentResult, ExtractedField
from inv_man_intake.extraction.providers.doc_lineage_adapter import DocumentTextCoverage
from inv_man_intake.extraction.service import (
    build_legacy_pdf_fixture_service,
    build_pyodide_light_service,
    extraction_service_extractor,
    read_pptx_monthly_return_rows,
    read_pptx_ordered_slides,
)
from inv_man_intake.images.service import (
    ClassifiedVisualArtifact,
    extract_and_classify_visual_artifacts,
)

if TYPE_CHECKING:
    from inv_man_intake.extraction.service import OrderedPptxSlide
from inv_man_intake.intake.integration import (
    filesystem_content_resolver,
    register_intake_bundle_file,
)
from inv_man_intake.intake.models import IngestRecord
from inv_man_intake.intake.service import IngestionService
from inv_man_intake.intake.standard_elements import load_standard_element_library
from inv_man_intake.observability import (
    FleetRunContext,
    InMemoryTraceSink,
    TraceContext,
    TraceEvent,
    Tracer,
    build_fleet_records,
    build_summary_from_pipeline,
    child_trace_context,
    derive_trace_url,
    ensure_correlation_id,
    extract_trace_context,
    inject_trace_context,
    new_trace_context,
)
from inv_man_intake.observability.langsmith_fleet import DEFAULT_PROJECT
from inv_man_intake.observability.tracing import tracing_enabled_from_env
from inv_man_intake.performance.characterize import (
    SeriesCharacterization,
    characterize_series,
    gate_scoring_submission,
    require_operator_confirmation,
    workbook_currency_requires_operator_review,
)
from inv_man_intake.performance.conflict_resolver import (
    DEFAULT_ESCALATION_THRESHOLD_PERCENT,
    ConflictResolutionResult,
    resolve_source_conflicts,
    values_exceed_tolerance,
)
from inv_man_intake.performance.contracts import (
    PerformancePayload,
    PerformancePoint,
    PerformanceSeries,
)
from inv_man_intake.performance.ingest import load_document_timeseries, load_xlsx_timeseries
from inv_man_intake.performance.metrics import compute_metrics
from inv_man_intake.performance.normalize import (
    NormalizedPerformancePayload,
    detect_missing_months,
    normalize_date_input,
    normalize_monthly_workbook_metadata,
    normalize_payload,
    normalize_series,
)
from inv_man_intake.queue.assignment import QueueAssignmentRecord, create_analyst_first_assignment
from inv_man_intake.scoring.contracts import ScoreComponent, ScoreSubmission
from inv_man_intake.scoring.engine import compute_score
from inv_man_intake.scoring.explainability import (
    ComponentProvenance,
    ScoreComponentInput,
    build_explainability_payload,
    format_explainability_payload,
)
from inv_man_intake.scoring.weights import (
    get_weight_set,
    normalize_asset_class,
    weights_for_registry,
)
from inv_man_intake.storage.document_store import (
    DocumentStore,
    FilesystemDocumentStore,
    InMemoryDocumentStore,
)
from inv_man_intake.workflow_validation import (
    ValidationQueueItem,
    create_queue_item,
    queue_replay_key,
)

# Single source of truth for the default extraction threshold policy. The production CLI
# (run.py) loads this same file; the smoke/demo fallback must not drift from it (see #694).
DEFAULT_THRESHOLD_CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "extraction_thresholds.yaml"
)
DEFAULT_STANDARD_ELEMENT_LIBRARY_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "standard_elements" / "_stub.json"
)


class _FanoutTraceSink:
    """Emit trace events to all sinks while keeping tracing non-blocking."""

    def __init__(self, *sinks: object) -> None:
        self._sinks = sinks

    def on_span_start(self, event: TraceEvent) -> None:
        for sink in self._sinks:
            on_span_start = getattr(sink, "on_span_start", None)
            if callable(on_span_start):
                try:
                    on_span_start(event)
                except Exception:
                    continue

    def on_span_end(self, event: TraceEvent) -> None:
        for sink in self._sinks:
            on_span_end = getattr(sink, "on_span_end", None)
            if callable(on_span_end):
                try:
                    on_span_end(event)
                except Exception:
                    continue


OPERATOR_CONFIRMATION_SCHEMA = "operator-confirmation/v1"
_OPERATOR_CONFIRMATION_REASON = "operator_confirmation_required"
SCORING_CURRENCY_NOT_CONVERTED_WARNING = "scoring:currency_not_converted"
_EVIDENCE_BACKED_SCORING_BLOCKED_REASON = "evidence_backed_scoring_blocked"
_EVIDENCE_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class OperatorConfirmationRecord:
    """Validated operator confirmation applied to unlock non-standard scoring."""

    schema_version: str
    package_id: str
    decision: str
    reviewer: str
    decided_at: str
    evidence_hash: str
    source_path: str
    note: str | None = None


@dataclass(frozen=True)
class _OperatorConfirmationCheck:
    record: OperatorConfirmationRecord | None
    rejection_reason: str | None = None


@dataclass(frozen=True)
class V1SmokeArtifacts:
    service: IngestionService
    core_repository: CoreRepository
    document_store: DocumentStore
    registration: object
    record: object
    sink: InMemoryTraceSink
    trace_context: object
    correlation_id: str
    intake_start: object
    extraction_start: object
    secondary_extraction_result: object
    performance_start: object
    threshold_decision: object
    extraction_with_thresholds: ExtractedDocumentResult
    conflict_result: object
    normalized: NormalizedPerformancePayload | None
    metrics: object
    queue_assignment: object
    score: object
    formatted_explainability: dict[str, object]
    langsmith_fleet_records: list[dict[str, Any]]
    performance: dict[str, Any]
    queue_items: tuple[ValidationQueueItem, ...] = ()
    document_dispositions: tuple[DocumentDisposition, ...] = ()
    primary_extractions: tuple[ExtractedDocumentResult, ...] = ()
    reconciliation: dict[str, Any] | None = None
    operator_confirmation: OperatorConfirmationRecord | None = None
    operator_confirmation_rejection: str | None = None
    registry_connection: sqlite3.Connection | None = None
    performance_workbook: Document | None = None
    performance_workbook_monthly_metadata: dict[str, dict[str, Any]] | None = None
    visual_artifacts: tuple[ClassifiedVisualArtifact, ...] = ()
    visual_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class DocumentPlan:
    """One registered document with its processing role and why it has that role."""

    document: Document
    role: str
    reason: str


@dataclass(frozen=True)
class DocumentDisposition:
    """What the run did with one registered document (see ``docs/runbooks/headless_ingest.md``)."""

    document_id: str
    file_name: str
    role: str
    status: str
    reason: str
    field_count: int | None = None
    pages_with_text: int | None = None
    text_basis: str | None = None
    pages_unreadable: int | None = None
    queue_item_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "file_name": self.file_name,
            "role": self.role,
            "status": self.status,
            "reason": self.reason,
            "field_count": self.field_count,
            "pages_with_text": self.pages_with_text,
            "text_basis": self.text_basis,
            "pages_unreadable": self.pages_unreadable,
            "queue_item_id": self.queue_item_id,
        }


ROLE_PRIMARY = "primary"
ROLE_PERFORMANCE_WORKBOOK = "performance_workbook"
ROLE_SECONDARY = "secondary"
STATUS_ANALYSED = "analysed"
STATUS_REVIEW_REQUIRED = "review_required"
STATUS_UNAVAILABLE = "unavailable"
STATUS_NOT_PROCESSED = "not_processed"
UNSUPPORTED_SECONDARY_REASON = "unsupported_secondary"
EXTRA_WORKBOOK_REASON = "extra_workbook"
PRIMARY_FIELD_CONFLICT_REASON = "primary_field_conflict"


def run_v1_smoke_pipeline(
    *,
    fixture_root: Path,
    intake_bundle_file: str = "pdf_primary_mixed_bundle.json",
    package_id: str,
    expected_document_ids: tuple[str, ...],
    allow_remote_tracing: bool = False,
) -> V1SmokeArtifacts:
    """Run the smoke pipeline with strict package/document-id assertions.

    Thin wrapper that delegates to :func:`_run_pipeline_core`, the single
    orchestration code path also used by the headless ``run_pipeline`` entry
    point in :mod:`inv_man_intake.run`. Keeping one core means the operator
    CLI and the acceptance smoke exercise identical pipeline behavior.

    ``allow_remote_tracing`` is an explicit synthetic-fixture opt-in; it also
    requires an enabled environment toggle and credentials. Production ingest
    does not expose it and always keeps its spans local.
    """

    return _run_pipeline_core(
        fixture_root=fixture_root,
        intake_bundle_file=intake_bundle_file,
        package_id=package_id,
        expected_document_ids=expected_document_ids,
        allow_remote_tracing=allow_remote_tracing,
    )


INCOMPLETE_EXTRACTION_DISPOSITION = "incomplete-extraction"


def _run_pipeline_core(
    *,
    fixture_root: Path,
    intake_bundle_file: str = "pdf_primary_mixed_bundle.json",
    package_id: str,
    expected_document_ids: tuple[str, ...] | None = None,
    threshold_config: ThresholdConfig | None = None,
    content_root: Path | None = None,
    allow_remote_tracing: bool = False,
    operator_confirmation_path: Path | None = None,
    operator_confirmation_bytes: bytes | None = None,
    registry_db: Path | None = None,
    document_store_root: Path | None = None,
) -> V1SmokeArtifacts:
    """Execute the deterministic intake-to-scoring pipeline once.

    Without ``registry_db``/``document_store_root`` the run uses a throwaway
    in-memory registry and document store. When both are supplied (durable
    mode) the run opens the on-disk SQLite registry, applies the core and
    provenance migrations, and stores document bytes under ``document_store_root``.
    It writes extracted field and visual artifact records to the registry. The durable
    connection is returned as ``registry_connection``; the caller closes it
    once it has finished reading the registry. It is closed here if the run
    fails.
    """

    if (registry_db is None) != (document_store_root is None):
        raise ValueError("registry_db and document_store_root must be supplied together")
    registry_connection: sqlite3.Connection | None = None
    document_store: DocumentStore
    field_provenance: FieldProvenanceRepository | None = None
    if registry_db is None or document_store_root is None:
        core_repository = CoreRepository(sqlite3.connect(":memory:"))
        document_store = InMemoryDocumentStore()
    else:
        registry_connection = _open_durable_registry(registry_db)
        core_repository = CoreRepository(registry_connection)
        field_provenance = FieldProvenanceRepository(registry_connection)
        try:
            document_store = FilesystemDocumentStore(document_store_root)
        except BaseException:
            registry_connection.close()
            raise
    try:
        artifacts = _run_pipeline_stages(
            fixture_root=fixture_root,
            intake_bundle_file=intake_bundle_file,
            package_id=package_id,
            expected_document_ids=expected_document_ids,
            threshold_config=threshold_config,
            content_root=content_root,
            allow_remote_tracing=allow_remote_tracing,
            operator_confirmation_path=operator_confirmation_path,
            operator_confirmation_bytes=operator_confirmation_bytes,
            core_repository=core_repository,
            document_store=document_store,
            field_provenance=field_provenance,
        )
        if registry_connection is not None:
            _persist_visual_artifacts(registry_connection, artifacts.visual_artifacts)
    except BaseException:
        if registry_connection is not None:
            registry_connection.close()
        raise
    return replace(artifacts, registry_connection=registry_connection)


def _persist_visual_artifacts(
    connection: sqlite3.Connection, visuals: tuple[ClassifiedVisualArtifact, ...]
) -> None:
    repository = VisualArtifactRepository(connection)
    repository.ensure_schema()
    repository.ensure_feedback_schema()
    extracted_at = datetime.now(UTC).isoformat()
    records = []
    for item in visuals:
        artifact = item.artifact
        source = artifact.source
        records.append(
            VisualArtifactRecord(
                artifact_id=artifact.artifact_id,
                document_id=source.source_doc_id,
                source_type="pptx" if source.slide_number is not None else "pdf",
                source_page=source.page_number,
                source_slide=source.slide_number,
                source_ref=source.source_ref,
                storage_path=artifact.storage_path,
                sha256=artifact.sha256,
                mime_type=artifact.mime_type,
                byte_size=artifact.byte_size,
                extracted_at=extracted_at,
            )
        )
    repository.insert_artifacts(records)


def _open_durable_registry(registry_db: Path) -> sqlite3.Connection:
    """Open an on-disk registry and apply the core and provenance migrations idempotently."""

    registry_db.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(registry_db)
    try:
        apply_core_schema(connection)
        apply_provenance_history_schema(connection)
    except BaseException:
        connection.close()
        raise
    return connection


def _extracted_field_matches(
    existing: ExtractedFieldRecord, incoming: ExtractedFieldRecord
) -> bool:
    return (
        existing.value == incoming.value
        and existing.confidence == incoming.confidence
        and existing.source_page == incoming.source_page
        and existing.source_snippet == incoming.source_snippet
    )


def _provenance_storage_dedup_keys(document_id: str, row: ExtractedFieldRecord) -> tuple[str, ...]:
    """Map a stored provenance row to deduplication keys used on re-ingest."""

    suffix = row.field_id.removeprefix(f"{document_id}:")
    if suffix == row.field_key:
        if row.field_key == "terms.management_fee":
            return (row.field_key, f"{row.field_key}:0")
        return (row.field_key,)
    return (suffix,)


def _provenance_field_id(document_id: str, field: ExtractedField) -> str:
    return f"{document_id}:{management_fee_dedup_key(field)}"


def _lookup_existing_provenance_row(
    existing: dict[str, ExtractedFieldRecord], field: ExtractedField
) -> ExtractedFieldRecord | None:
    dedup_key = management_fee_dedup_key(field)
    row = existing.get(dedup_key)
    if row is not None:
        return row
    step_info = management_fee_schedule_step(field)
    if step_info is not None and step_info[0] == 0:
        return existing.get(field.key)
    if step_info is None:
        return existing.get(field.key)
    return None


def _persist_extracted_fields(
    *,
    field_provenance: FieldProvenanceRepository,
    core_repository: CoreRepository | None = None,
    extraction: ExtractedDocumentResult,
) -> None:
    """Write one ``extracted_fields`` row per extracted field, keyed by registered document.

    Identical re-extractions keep existing rows untouched. When a re-ingest after an
    extractor change produces different values or provenance pointers, uncorrected rows
    are refreshed (and stale uncorrected rows no longer extracted are removed), while
    any field with recorded ``field_corrections`` keeps its original row and history.
    """

    del core_repository
    extracted_at = datetime.now(UTC).isoformat()
    document_ids = list(
        dict.fromkeys(
            (extraction.source_doc_id, *(field.source_doc_id for field in extraction.fields))
        )
    )
    existing_rows_by_doc: dict[str, tuple[ExtractedFieldRecord, ...]] = {
        document_id: field_provenance.list_extracted_fields(document_id)
        for document_id in document_ids
    }
    existing_by_doc: dict[str, dict[str, ExtractedFieldRecord]] = {}
    for document_id, rows in existing_rows_by_doc.items():
        by_dedup_key: dict[str, ExtractedFieldRecord] = {}
        for row in rows:
            for dedup_key in _provenance_storage_dedup_keys(document_id, row):
                if dedup_key not in by_dedup_key:
                    by_dedup_key[dedup_key] = row
        existing_by_doc[document_id] = by_dedup_key

    seen_dedup_keys_by_doc: dict[str, set[str]] = {
        document_id: set() for document_id in document_ids
    }
    retained_field_ids: dict[str, set[str]] = {document_id: set() for document_id in document_ids}
    for field in extraction.fields:
        document_id = field.source_doc_id
        dedup_key = management_fee_dedup_key(field)
        if dedup_key in seen_dedup_keys_by_doc[document_id]:
            continue
        seen_dedup_keys_by_doc[document_id].add(dedup_key)
        existing = _lookup_existing_provenance_row(existing_by_doc[document_id], field)
        field_id = (
            existing.field_id if existing is not None else _provenance_field_id(document_id, field)
        )
        incoming = ExtractedFieldRecord(
            field_id=field_id,
            document_id=document_id,
            field_key=field.key,
            value=field.value if isinstance(field.value, str) else json.dumps(field.value),
            confidence=field.confidence,
            source_page=field.source_page,
            source_snippet=field.snippet,
            extracted_at=extracted_at,
        )
        if existing is None:
            field_provenance.insert_extracted_field(incoming)
            retained_field_ids[document_id].add(incoming.field_id)
        else:
            retained_field_ids[document_id].add(existing.field_id)
            if not _extracted_field_matches(existing, incoming):
                field_provenance.update_uncorrected_extracted_field(
                    replace(incoming, field_id=existing.field_id)
                )

    for document_id in document_ids:
        kept_ids = retained_field_ids[document_id]
        for row in existing_rows_by_doc[document_id]:
            if row.field_id not in kept_ids:
                field_provenance.delete_uncorrected_extracted_field(row.field_id)


def _run_pipeline_stages(
    *,
    fixture_root: Path,
    intake_bundle_file: str,
    package_id: str,
    expected_document_ids: tuple[str, ...] | None,
    threshold_config: ThresholdConfig | None,
    content_root: Path | None,
    allow_remote_tracing: bool,
    operator_confirmation_path: Path | None,
    operator_confirmation_bytes: bytes | None = None,
    core_repository: CoreRepository,
    document_store: DocumentStore,
    field_provenance: FieldProvenanceRepository | None,
) -> V1SmokeArtifacts:
    """Run every pipeline stage against the supplied registry and document store.

    When ``expected_document_ids`` is provided (the smoke path), the registered
    package state is asserted exactly. When it is ``None`` (the headless
    ``run_pipeline`` path), registration is validated softly: a rejected bundle
    raises :class:`ValueError` instead of asserting, so the CLI can surface a
    clean non-zero exit rather than an ``AssertionError`` traceback.
    """

    smoke_mode = expected_document_ids is not None
    if operator_confirmation_path is not None:
        if not operator_confirmation_path.is_file():
            raise FileNotFoundError(
                f"operator confirmation not found: {operator_confirmation_path}"
            )
        if operator_confirmation_bytes is None:
            operator_confirmation_bytes = operator_confirmation_path.read_bytes()
    bundle_path = fixture_root / intake_bundle_file
    parsed_bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    raw_files = parsed_bundle.get("files")
    file_entries = raw_files if isinstance(raw_files, list) else []
    resolved_content_root = content_root or fixture_root
    content_resolver = None if smoke_mode else filesystem_content_resolver(resolved_content_root)

    sink = InMemoryTraceSink()
    tracer = _entrypoint_tracer(sink=sink, allow_remote_tracing=allow_remote_tracing)
    correlation_id = ensure_correlation_id()
    trace_tags = {
        "package_id": package_id,
        "stage": "intake",
        "correlation_id": correlation_id,
    }
    if allow_remote_tracing and tracing_enabled_from_env():
        trace_tags.update(_langsmith_context_tags())
    trace_context = new_trace_context(tags=trace_tags)

    service = IngestionService()
    with tracer.start_span(
        name="v1_acceptance.intake_register",
        context=trace_context,
        metadata={"fixture": intake_bundle_file},
    ):
        registration = register_intake_bundle_file(
            bundle_path,
            service,
            core_repository=core_repository,
            document_store=document_store,
            content_resolver=content_resolver,
        )

    if expected_document_ids is None:
        if not registration.accepted:
            rejected = ", ".join(issue.code for issue in registration.errors) or "unknown"
            raise ValueError(f"intake bundle registration rejected: {rejected}")
        record = service.get_record(package_id)
    else:
        record = _assert_registered_package_state(
            service=service,
            package_id=package_id,
            expected_document_ids=expected_document_ids,
        )
    intake_start = _start_event(sink, "v1_acceptance.intake_register")
    extracted_context = extract_trace_context(inject_trace_context(trace_context))
    assert extracted_context is not None
    extraction_context = child_trace_context(
        extracted_context,
        parent_span_id=intake_start.span_id,
        tags={"stage": "extract"},
    )

    document_plans = _select_extraction_documents(
        repository=core_repository, document_ids=record.document_ids, file_entries=file_entries
    )
    # Every supported primary is extracted in deterministic file-name order. The first one
    # that extracts anchors thresholds and scoring; the others are reconciled against it
    # (key numeric fields and MONTHLY_RETURN rows) rather than ranked by role.
    primary_runs: list[tuple[DocumentPlan, bytes, ExtractedDocumentResult]] = []
    primary_failures: list[tuple[DocumentPlan, ExtractionReviewRequiredError]] = []
    pptx_slides_by_doc: dict[str, tuple[OrderedPptxSlide, ...]] = {}
    visual_artifacts: list[ClassifiedVisualArtifact] = []
    visual_warnings: list[str] = []
    for plan in document_plans:
        if plan.role != ROLE_PRIMARY:
            continue
        plan_content = _pipeline_document_bytes(
            document_id=plan.document.document_id,
            fund_id=record.fund_id,
            file_name=plan.document.file_name,
            smoke_mode=smoke_mode,
            fixture_root=fixture_root,
            document_store=document_store,
        )
        document_id = plan.document.document_id
        extension = Path(plan.document.file_name).suffix.lower().lstrip(".")
        pptx_slides: tuple[OrderedPptxSlide, ...] | None = None
        if extension == "pptx":
            try:
                pptx_slides = read_pptx_ordered_slides(plan_content)
            except Exception:
                # Defer any preliminary read failure to document-level extraction recovery
                # so sibling primaries in the bundle continue uninterrupted.
                pptx_slides = None
        if pptx_slides is not None:
            pptx_slides_by_doc[document_id] = pptx_slides
        try:
            plan_result = _run_extraction_smoke(
                tracer=tracer,
                trace_context=extraction_context,
                source_doc_id=document_id,
                primary_file_name=plan.document.file_name,
                content=plan_content,
                correlation_id=correlation_id,
                smoke_mode=smoke_mode,
                ordered_slides=pptx_slides,
            )
        except ExtractionReviewRequiredError as failure:
            primary_failures.append((plan, failure))
        else:
            primary_runs.append((plan, plan_content, plan_result))

        # Visual extraction applies only to PDF/PPTX primaries and can still succeed
        # when the same document needs manual review for field extraction.
        if extension in PRIMARY_EXTENSIONS:
            try:
                visuals = extract_and_classify_visual_artifacts(
                    source_doc_id=document_id,
                    file_name=plan.document.file_name,
                    content=plan_content,
                    ordered_slides=pptx_slides,
                )
            except Exception as error:
                visual_warnings.append(
                    f"visual_artifacts:extraction_failed:{document_id}:{type(error).__name__}"
                )
                continue
            visual_artifacts.extend(visuals)
            for item in visuals:
                if item.artifact.unsupported_reason is not None:
                    visual_warnings.append(
                        f"visual_artifacts:{item.artifact.unsupported_reason}:"
                        f"{item.artifact.artifact_id}"
                    )
    if not primary_runs:
        raise primary_failures[0][1]
    primary_plan, primary_content, extraction_result = primary_runs[0]
    reconciliation = _primary_reconciliation(primary_runs)

    # Smoke bundles name synthetic DOCX/EML secondaries that are not checked in, so only
    # the workbook reaches the boundary there; production routes every non-primary.
    boundary_plans = (
        tuple(plan for plan in document_plans if plan.role == ROLE_PERFORMANCE_WORKBOOK)
        if smoke_mode
        else tuple(plan for plan in document_plans if plan.role != ROLE_PRIMARY)
    )
    secondary_extraction_result = None
    boundary_results: dict[str, Any] = {}
    for plan in boundary_plans:
        secondary_document = plan.document
        if smoke_mode:
            # Smoke bundles may name synthetic secondary files that are not checked in;
            # the boundary exercise only needs representative xlsx bytes.
            secondary_content = _fixture_bytes(
                fixture_root=fixture_root,
                file_name="summit_arc_track_record.xlsx",
            )
        else:
            secondary_content = _pipeline_document_bytes(
                document_id=secondary_document.document_id,
                fund_id=record.fund_id,
                file_name=secondary_document.file_name,
                smoke_mode=smoke_mode,
                fixture_root=fixture_root,
                document_store=document_store,
            )
        boundary_result = _run_secondary_extraction_boundary_smoke(
            tracer=tracer,
            trace_context=extraction_context,
            source_doc_id=secondary_document.document_id,
            content=secondary_content,
            correlation_id=correlation_id,
        )
        boundary_results[secondary_document.document_id] = boundary_result
        if plan.role == ROLE_PERFORMANCE_WORKBOOK:
            secondary_extraction_result = boundary_result
    with tracer.start_span(
        name="v1_acceptance.threshold_handling",
        context=extraction_context,
        metadata={"package_id": record.package_id},
    ):
        effective_threshold_config = threshold_config or load_threshold_config(
            DEFAULT_THRESHOLD_CONFIG_PATH
        )
        threshold_key_fields, threshold_profile_config = select_threshold_profile(
            document_type=classify_doc_type(
                _primary_doc_type_content(
                    file_name=primary_plan.document.file_name,
                    content=primary_content,
                    smoke_mode=smoke_mode,
                    ordered_slides=pptx_slides_by_doc.get(primary_plan.document.document_id),
                )
            ),
            key_fields=(
                "strategy.asset_class",
                "terms.management_fee",
                "performance.net_return_1y",
                "operations.aum",
                "team.key_person_risk",
            ),
            config=effective_threshold_config,
        )
        threshold_decision = evaluate_thresholds(
            result=extraction_result,
            key_fields=threshold_key_fields,
            config=threshold_profile_config,
        )
        extraction_with_thresholds = attach_threshold_summary(
            result=extraction_result,
            decision=threshold_decision,
        )
    if field_provenance is not None:
        _persist_extracted_fields(
            field_provenance=field_provenance,
            core_repository=core_repository,
            extraction=extraction_with_thresholds,
        )
        for _, _, additional_result in primary_runs[1:]:
            _persist_extracted_fields(
                field_provenance=field_provenance,
                core_repository=core_repository,
                extraction=additional_result,
            )

    extraction_start = _start_event(sink, "extraction_orchestrator.run")
    performance_context = child_trace_context(
        extraction_context,
        parent_span_id=extraction_start.span_id,
        tags={"stage": "performance"},
    )
    with tracer.start_span(
        name="v1_acceptance.performance_normalize",
        context=performance_context,
        metadata={"package_id": record.package_id},
    ):
        (
            xlsx_payload,
            deck_series,
            benchmark_series,
            workbook_metadata,
        ) = _resolve_performance_series(
            smoke_mode=smoke_mode,
            file_entries=file_entries,
            record=record,
            fund_id=record.fund_id,
            content_root=resolved_content_root,
            document_store=document_store,
            core_repository=core_repository,
        )
        xlsx_series = xlsx_payload.monthly if xlsx_payload is not None else None
        performance_workbook_monthly_metadata = (
            workbook_metadata.monthly if workbook_metadata is not None else None
        )
        conflict_result = normalized = metrics = characterization = None
        series_evidence_hash: str | None = None
        applied_operator_confirmation: OperatorConfirmationRecord | None = None
        operator_confirmation_rejection: str | None = None
        workbook_document = _performance_track_record_document(
            repository=core_repository,
            record=record,
            file_entries=file_entries,
        )
        # One comparison per extracted primary; each is reported and escalated separately.
        primary_comparisons: list[
            tuple[Document, PerformanceSeries | None, dict[str, Any], Any]
        ] = []
        for plan, plan_content, plan_extraction in primary_runs:
            plan_series, plan_comparison = _document_comparison_series(
                workbook_series=xlsx_series,
                supplied_series=deck_series,
                primary_document=plan.document,
                primary_content=plan_content,
                workbook_document=workbook_document,
                ordered_slides=pptx_slides_by_doc.get(plan.document.document_id),
                primary_extraction=plan_extraction,
                workbook_monthly_metadata=performance_workbook_monthly_metadata,
                workbook_annual_series=xlsx_payload.annual if xlsx_payload is not None else None,
                workbook_annual_metadata=workbook_metadata.annual if workbook_metadata else None,
            )
            plan_conflict = None
            if xlsx_series is not None:
                plan_conflict = resolve_source_conflicts(
                    xlsx_series=xlsx_series,
                    other_series=plan_series,
                )
                plan_comparison = _comparison_details(plan_comparison, plan_conflict)
            primary_comparisons.append((plan.document, plan_series, plan_comparison, plan_conflict))
        # ``comparison`` keeps its single-primary shape: the first comparable primary, else the
        # anchor. Workbook precedence makes the resolved series identical for every primary.
        _, comparison_series, comparison, conflict_result = next(
            (entry for entry in primary_comparisons if entry[1] is not None),
            primary_comparisons[0],
        )
        anchor_annual_comparison = primary_comparisons[0][2].get("annual_return_comparison")
        if xlsx_payload is not None:
            assert conflict_result is not None
            normalized = normalize_payload(
                replace(xlsx_payload, monthly=conflict_result.resolved_series)
            )
            metrics = compute_metrics(
                PerformancePayload(
                    monthly=normalized.monthly,
                    quarterly=normalized.quarterly,
                    annual=normalized.annual,
                ),
                benchmark_monthly=benchmark_series,
            )
            source_names = _document_source_names(
                repository=core_repository,
                document_ids=record.document_ids,
            )
            series_evidence_hash = _series_evidence_hash(
                normalized.monthly,
                source_names=source_names,
                workbook_monthly_metadata=performance_workbook_monthly_metadata,
            )
            confirmation_check: _OperatorConfirmationCheck | None = None
            if operator_confirmation_path is not None:
                confirmation_check = _validate_operator_confirmation(
                    operator_confirmation_path,
                    package_id=record.package_id,
                    evidence_hash=series_evidence_hash,
                    raw_bytes=operator_confirmation_bytes,
                )
            characterization = characterize_series(
                normalized.monthly,
                metrics,
                source_names=source_names,
                workbook_monthly_metadata=performance_workbook_monthly_metadata,
                standard_library=load_standard_element_library(
                    DEFAULT_STANDARD_ELEMENT_LIBRARY_PATH
                ),
            )
            if characterization.requires_operator_confirmation and confirmation_check is not None:
                if confirmation_check.record is not None:
                    characterization = require_operator_confirmation(characterization)
                    applied_operator_confirmation = confirmation_check.record
                else:
                    operator_confirmation_rejection = confirmation_check.rejection_reason
        performance = {
            "status": "available" if xlsx_series is not None else "unavailable",
            "source": "smoke_fixture" if smoke_mode else "submitted_workbook",
            "monthly": (
                [
                    {"as_of": point.as_of.isoformat(), "value": point.value}
                    for point in normalized.monthly.points
                ]
                if normalized is not None
                else None
            ),
            "metrics": metrics.to_canonical_dict() if metrics is not None else None,
            "comparison_available": comparison_series is not None,
            "comparison": comparison,
            "comparisons": [entry[2] for entry in primary_comparisons],
            "annual_return_comparison": anchor_annual_comparison,
            "benchmark_available": benchmark_series is not None,
        }

    performance_start = _start_event(sink, "v1_acceptance.performance_normalize")
    queue_context = child_trace_context(
        performance_context,
        parent_span_id=performance_start.span_id,
        tags={"stage": "queue"},
    )
    with tracer.start_span(
        name="v1_acceptance.queue_audit_output",
        context=queue_context,
        metadata={"package_id": record.package_id},
    ):
        queue_items: tuple[ValidationQueueItem, ...] = ()
        queue_assignment: QueueAssignmentRecord | ValidationQueueItem | None
        if smoke_mode:
            queue_assignment = create_analyst_first_assignment(
                item_id=f"{record.package_id}:validation:performance_conflict:{correlation_id}",
                analyst_id="analyst_001",
                created_at=datetime(2026, 3, 4, 10, 0, tzinfo=UTC),
            )
        else:
            queue_items = _production_queue_items(
                package_id=record.package_id,
                threshold_decision=threshold_decision,
                primary_comparisons=primary_comparisons,
                primary_failures=primary_failures,
                boundary_plans=boundary_plans,
                boundary_results=boundary_results,
                reconciliation=reconciliation,
            )
            queue_assignment = queue_items[0] if queue_items else None

    scoring_context = child_trace_context(
        performance_context,
        parent_span_id=performance_start.span_id,
        tags={"stage": "score"},
    )
    with tracer.start_span(
        name="v1_acceptance.scoring_compute",
        context=scoring_context,
        metadata={
            "manager_id": record.fund_id,
            "queue_item_id": queue_assignment.item_id if queue_assignment is not None else None,
            "correlation_id": correlation_id,
        },
    ):
        # Reference component values are smoke-only. Production scoring derives
        # components from submitted evidence (see
        # ``_evidence_backed_score_components``) and stays unavailable when that
        # evidence is below the documented minimum thresholds.
        score = None
        score_warnings: list[str] = []
        formatted_explainability = _unavailable_explainability(
            "evidence_backed_score_components_unavailable"
        )
        if not smoke_mode:
            annual_return_conflict = isinstance(anchor_annual_comparison, dict) and bool(
                anchor_annual_comparison.get("escalate")
            )
            derived = _evidence_backed_score_components(
                extraction=extraction_with_thresholds,
                metrics=metrics,
                workbook_ref=_workbook_provenance_ref(
                    repository=core_repository,
                    record=record,
                    file_entries=file_entries,
                ),
                score_warnings=score_warnings,
                annual_return_conflict=annual_return_conflict,
            )
            if derived is None and annual_return_conflict:
                formatted_explainability = _unavailable_explainability(
                    _ANNUAL_RETURN_CONFLICT_REASON
                )
            if (
                derived is None
                and not threshold_decision.escalate
                and (
                    blocking_field_keys := _evidence_backed_scoring_blocking_field_keys(
                        extraction=extraction_with_thresholds,
                        metrics=metrics,
                    )
                )
            ):
                queue_items = _append_queue_item(
                    queue_items,
                    create_queue_item(
                        item_id=queue_replay_key(
                            record.package_id, _EVIDENCE_BACKED_SCORING_BLOCKED_REASON
                        ),
                        package_id=record.package_id,
                        escalation_reason=_EVIDENCE_BACKED_SCORING_BLOCKED_REASON,
                        details={"blocking_field_keys": list(blocking_field_keys)},
                    ),
                )
                queue_assignment = queue_items[0] if queue_items else None
            if derived is not None and characterization is not None:
                try:
                    production_submission = gate_scoring_submission(
                        ScoreSubmission(
                            manager_id=record.fund_id,
                            asset_class=derived.asset_class,
                            components=derived.components,
                        ),
                        characterization=characterization,
                    )
                except PermissionError:
                    production_submission = None
                    formatted_explainability = _unavailable_explainability(
                        _OPERATOR_CONFIRMATION_REASON
                    )
                    assert series_evidence_hash is not None
                    # Package-scoped item added alongside the document-scoped ones.
                    queue_items = _append_operator_confirmation_item(
                        queue_items,
                        package_id=record.package_id,
                        characterization=characterization,
                        evidence_hash=series_evidence_hash,
                        workbook_document=workbook_document,
                    )
                    queue_assignment = queue_items[0] if queue_items else None
                if production_submission is not None:
                    score = compute_score(
                        production_submission,
                        weights_by_asset_class=weights_for_registry(),
                    )
                    production_explainability = build_explainability_payload(
                        components=_explainability_inputs(
                            score.asset_class,
                            derived.components,
                            rationales=derived.rationales,
                            provenances=derived.provenances,
                        ),
                        overall_score=score.final_score,
                    )
                    formatted_explainability = format_explainability_payload(
                        production_explainability
                    )
            elif characterization is not None and characterization.requires_operator_confirmation:
                assert series_evidence_hash is not None
                queue_items = _append_operator_confirmation_item(
                    queue_items,
                    package_id=record.package_id,
                    characterization=characterization,
                    evidence_hash=series_evidence_hash,
                    workbook_document=workbook_document,
                )
                queue_assignment = queue_items[0] if queue_items else None
            if (
                score is None
                and normalized is not None
                and workbook_currency_requires_operator_review(
                    normalized.monthly,
                    performance_workbook_monthly_metadata,
                )
                and SCORING_CURRENCY_NOT_CONVERTED_WARNING not in score_warnings
            ):
                score_warnings.append(SCORING_CURRENCY_NOT_CONVERTED_WARNING)
        if smoke_mode:
            assert metrics is not None and characterization is not None
            components = _score_components(metrics.benchmark_correlation)
            submission = gate_scoring_submission(
                ScoreSubmission(
                    manager_id=record.fund_id,
                    asset_class="credit",
                    components=components,
                ),
                characterization=characterization,
            )
            score = compute_score(
                submission,
                weights_by_asset_class=weights_for_registry(),
            )
            explainability = build_explainability_payload(
                components=_explainability_inputs(score.asset_class, components),
                overall_score=score.final_score,
            )
            formatted_explainability = format_explainability_payload(explainability)
    fleet_summary = build_summary_from_pipeline(
        document_ids=record.document_ids,
        extraction=extraction_with_thresholds,
        secondary_extraction=secondary_extraction_result,
        validation_status="escalated" if threshold_decision.escalate else "accepted",
        score_count=len(score.contributions) if score is not None else 0,
        review_queue_outcome=(
            getattr(queue_assignment, "owner_role", "none")
            if smoke_mode
            else "pending_triage" if queue_items else "none"
        ),
        artifact_refs=(
            f"artifact:packages/{record.package_id}/metadata.json",
            "artifact:extraction/threshold-summary.json",
            "artifact:scoring/explainability.json",
        ),
        trace_refs=(f"trace:{trace_context.trace_id}",),
        document_types=_derive_document_types(
            repository=core_repository, document_ids=record.document_ids
        ),
    )
    error_category = (
        threshold_decision.escalation_reason or "unknown_escalation_reason"
        if threshold_decision.escalate
        else "none"
    )

    langsmith_fleet_records = build_fleet_records(
        context=FleetRunContext(
            run_id=trace_context.run_id or trace_context.trace_id,
            package_id=record.package_id,
            provider=extraction_with_thresholds.provider_name,
            model="deterministic-pdf-parser",
            trace_id=trace_context.trace_id,
            trace_url=derive_trace_url(trace_context.trace_id),
            correlation_id=correlation_id,
            latency_ms=_pipeline_latency_ms(
                sink=sink, root_span_name="v1_acceptance.intake_register"
            ),
            error_category=error_category,
        ),
        summary=fleet_summary,
        artifact_ref="artifact:langsmith-fleet.ndjson",
    )

    return V1SmokeArtifacts(
        service=service,
        core_repository=core_repository,
        document_store=document_store,
        registration=registration,
        record=record,
        sink=sink,
        trace_context=trace_context,
        correlation_id=correlation_id,
        intake_start=intake_start,
        extraction_start=extraction_start,
        secondary_extraction_result=secondary_extraction_result,
        performance_start=performance_start,
        threshold_decision=threshold_decision,
        extraction_with_thresholds=extraction_with_thresholds,
        conflict_result=conflict_result,
        normalized=normalized,
        metrics=metrics,
        queue_assignment=queue_assignment,
        score=score,
        formatted_explainability=formatted_explainability,
        langsmith_fleet_records=langsmith_fleet_records,
        performance=performance,
        queue_items=queue_items,
        document_dispositions=_document_dispositions(
            document_plans=document_plans,
            primary_runs=primary_runs,
            primary_failures=primary_failures,
            boundary_results=boundary_results,
            performance_available=performance["monthly"] is not None,
            queue_items=queue_items,
        ),
        primary_extractions=tuple(result for _, _, result in primary_runs),
        reconciliation=reconciliation,
        operator_confirmation=applied_operator_confirmation if score is not None else None,
        operator_confirmation_rejection=operator_confirmation_rejection,
        performance_workbook=workbook_document,
        performance_workbook_monthly_metadata=performance_workbook_monthly_metadata,
        visual_artifacts=tuple(visual_artifacts),
        visual_warnings=(*visual_warnings, *score_warnings),
    )


def _workbook_point_currencies_for_hash(
    series: PerformanceSeries,
    workbook_monthly_metadata: dict[str, dict[str, Any]] | None,
) -> tuple[str, ...]:
    """Uppercased workbook currencies aligned to ``series.points`` for evidence hashing."""

    if not workbook_monthly_metadata:
        return ()
    currencies: list[str] = []
    for point in series.points:
        row_meta = workbook_monthly_metadata.get(point.as_of.isoformat(), {})
        raw = row_meta.get("currency")
        if raw is not None and str(raw).strip():
            currencies.append(str(raw).strip().upper())
        else:
            currencies.append("")
    return tuple(currencies)


def _series_evidence_hash(
    series: PerformanceSeries,
    *,
    source_names: Sequence[str],
    workbook_monthly_metadata: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Compute a deterministic SHA-256 hash over the normalized series and source names."""
    payload: dict[str, Any] = {
        "frequency": series.frequency,
        "points": [
            {
                "as_of": point.as_of.isoformat(),
                "value": 0.0 if point.value == 0 else point.value,
            }
            for point in series.points
        ],
        "source_names": sorted(source_names),
    }
    workbook_currencies = _workbook_point_currencies_for_hash(series, workbook_monthly_metadata)
    if workbook_currencies:
        payload["workbook_currencies"] = list(workbook_currencies)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _append_queue_item(
    queue_items: tuple[ValidationQueueItem, ...],
    item: ValidationQueueItem,
) -> tuple[ValidationQueueItem, ...]:
    return tuple(
        sorted(
            (*queue_items, item),
            key=lambda entry: (entry.escalation_reason, entry.document_id or ""),
        )
    )


def _append_operator_confirmation_item(
    queue_items: tuple[ValidationQueueItem, ...],
    *,
    package_id: str,
    characterization: SeriesCharacterization,
    evidence_hash: str,
    workbook_document: Document | None,
) -> tuple[ValidationQueueItem, ...]:
    return _append_queue_item(
        queue_items,
        create_queue_item(
            item_id=queue_replay_key(package_id, _OPERATOR_CONFIRMATION_REASON),
            package_id=package_id,
            escalation_reason=_OPERATOR_CONFIRMATION_REASON,
            details=_operator_confirmation_queue_details(
                characterization=characterization,
                evidence_hash=evidence_hash,
                workbook_document=workbook_document,
            ),
        ),
    )


def _operator_confirmation_queue_details(
    *,
    characterization: SeriesCharacterization,
    evidence_hash: str,
    workbook_document: Document | None,
) -> dict[str, Any]:
    return {
        "tag": characterization.tag,
        "rationale": characterization.rationale,
        "confidence": characterization.confidence,
        "evidence": list(characterization.evidence),
        "evidence_hash": evidence_hash,
        "workbook_source": _document_source_ref(workbook_document),
    }


def _validate_operator_confirmation(
    path: Path,
    *,
    package_id: str,
    evidence_hash: str,
    raw_bytes: bytes | None = None,
) -> _OperatorConfirmationCheck:
    """Validate an operator confirmation file against the current package and series hash.

    Returns a populated record only on an exact match. Malformed, mismatched, or
    stale confirmations are rejected so the scoring gate remains closed.
    """
    if raw_bytes is None:
        raw_bytes = path.read_bytes()
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except json.JSONDecodeError:
        return _OperatorConfirmationCheck(record=None, rejection_reason="invalid_json")
    if not isinstance(payload, dict):
        return _OperatorConfirmationCheck(record=None, rejection_reason="invalid_payload")

    required_fields = {
        "schema_version",
        "package_id",
        "decision",
        "reviewer",
        "decided_at",
        "evidence_hash",
    }
    allowed_fields = required_fields | {"note"}
    if set(payload) - allowed_fields:
        return _OperatorConfirmationCheck(record=None, rejection_reason="unexpected_fields")

    schema_version = payload.get("schema_version")
    if schema_version != OPERATOR_CONFIRMATION_SCHEMA:
        return _OperatorConfirmationCheck(
            record=None, rejection_reason="unsupported_schema_version"
        )

    reviewer = payload.get("reviewer")
    if not isinstance(reviewer, str) or not reviewer.strip():
        return _OperatorConfirmationCheck(record=None, rejection_reason="missing_reviewer")

    decision = payload.get("decision")
    if decision != "confirm":
        return _OperatorConfirmationCheck(record=None, rejection_reason="invalid_decision")

    decided_at = payload.get("decided_at")
    if not isinstance(decided_at, str) or not _is_timezone_aware_iso_timestamp(decided_at):
        return _OperatorConfirmationCheck(record=None, rejection_reason="invalid_decided_at")

    confirmed_package_id = payload.get("package_id")
    if not isinstance(confirmed_package_id, str) or confirmed_package_id != package_id:
        return _OperatorConfirmationCheck(record=None, rejection_reason="package_id_mismatch")

    confirmed_hash = payload.get("evidence_hash")
    if (
        not isinstance(confirmed_hash, str)
        or _EVIDENCE_HASH_RE.fullmatch(confirmed_hash) is None
        or not hmac.compare_digest(confirmed_hash, evidence_hash)
    ):
        return _OperatorConfirmationCheck(record=None, rejection_reason="evidence_hash_mismatch")

    note = payload.get("note")
    if note is not None and not isinstance(note, str):
        return _OperatorConfirmationCheck(record=None, rejection_reason="invalid_note")

    return _OperatorConfirmationCheck(
        record=OperatorConfirmationRecord(
            schema_version=schema_version,
            package_id=confirmed_package_id,
            decision=decision,
            reviewer=reviewer.strip(),
            decided_at=decided_at,
            evidence_hash=confirmed_hash,
            source_path=str(path),
            note=note,
        ),
        rejection_reason=None,
    )


def _is_timezone_aware_iso_timestamp(value: str) -> bool:
    if not value.strip():
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _entrypoint_tracer(*, sink: InMemoryTraceSink, allow_remote_tracing: bool = False) -> Tracer:
    """Keep local latency spans; remote export needs explicit synthetic-run opt-in."""
    if not allow_remote_tracing:
        return Tracer(enabled=True, sink=sink)

    if not tracing_enabled_from_env() or not os.getenv("LANGSMITH_API_KEY", "").strip():
        return Tracer(enabled=True, sink=sink)
    from inv_man_intake.observability.langsmith_fleet import ensure_langsmith_project_defaults
    from inv_man_intake.observability.langsmith_sink import LangSmithTraceSink

    ensure_langsmith_project_defaults()
    return Tracer(
        enabled=True,
        sink=_FanoutTraceSink(
            sink,
            LangSmithTraceSink.from_env(),
        ),
    )


def _langsmith_context_tags() -> dict[str, str]:
    if not os.getenv("LANGSMITH_API_KEY", "").strip():
        return {}
    project_name = os.getenv("LANGSMITH_PROJECT", "").strip() or DEFAULT_PROJECT
    return {
        "langsmith_enabled": "true",
        "langsmith_project": project_name,
    }


def _select_extraction_documents(
    *, repository: CoreRepository, document_ids: tuple[str, ...], file_entries: list[dict[str, Any]]
) -> tuple[DocumentPlan, ...]:
    """Plan every registered document, independently of submission order.

    Documents are ordered by file name (then ID). Supported PDF/PPTX files are primaries.
    The declared ``performance_track_record`` workbook (else the first XLSX) is the
    performance workbook. Every other document is a secondary for the review boundary.
    """
    documents = []
    for document_id in document_ids:
        document = repository.get_document(document_id)
        if document is None:
            raise ValueError(f"submitted document {document_id!r} is not registered")
        documents.append(document)
    documents.sort(key=lambda document: (document.file_name.casefold(), document.document_id))
    if not any(_is_primary_document(document) for document in documents):
        raise ValueError("intake bundle has no registered primary PDF or PPTX")
    workbooks = [
        document for document in documents if Path(document.file_name).suffix.lower() == ".xlsx"
    ]
    workbook_name = _performance_track_record_file_name(file_entries)
    preferred = next(
        (document for document in workbooks if document.file_name == workbook_name),
        workbooks[0] if workbooks else None,
    )
    plans = []
    for document in documents:
        if _is_primary_document(document):
            plans.append(DocumentPlan(document, ROLE_PRIMARY, "supported_primary_format"))
        elif document is preferred:
            reason = (
                "performance_track_record"
                if document.file_name == workbook_name
                else "first_workbook_without_track_record_role"
            )
            plans.append(DocumentPlan(document, ROLE_PERFORMANCE_WORKBOOK, reason))
        elif document in workbooks:
            plans.append(DocumentPlan(document, ROLE_SECONDARY, EXTRA_WORKBOOK_REASON))
        else:
            plans.append(DocumentPlan(document, ROLE_SECONDARY, UNSUPPORTED_SECONDARY_REASON))
    return tuple(plans)


def _is_primary_document(document: Document) -> bool:
    return Path(document.file_name).suffix.lower().lstrip(".") in PRIMARY_EXTENSIONS


def _primary_reconciliation(
    primary_runs: list[tuple[DocumentPlan, bytes, ExtractedDocumentResult]],
) -> dict[str, Any]:
    """Cross-check key numeric fields across extracted primaries without ranking them."""
    document_ids = [plan.document.document_id for plan, _, _ in primary_runs]
    if len(primary_runs) < 2:
        return {
            "status": "not_applicable",
            "document_ids": document_ids,
            "escalate": False,
            "reasons": [],
            "fields": [],
        }
    report: CrossCheckReport = cross_check_extraction_results(
        [result for _, _, result in primary_runs]
    )
    return {
        "status": "conflict" if report.escalate else "consistent",
        "document_ids": document_ids,
        "escalate": report.escalate,
        "reasons": list(report.escalation_reasons),
        "fields": [
            {
                "key": decision.key,
                "step": decision.step,
                "escalate": decision.escalate,
                "reason": decision.reason,
                "observations": [
                    {"value": observation.value, "source": observation.source}
                    for observation in decision.observations
                ],
            }
            for decision in report.fields
        ],
    }


def _production_queue_items(
    *,
    package_id: str,
    threshold_decision: Any,
    primary_comparisons: list[tuple[Document, PerformanceSeries | None, dict[str, Any], Any]],
    primary_failures: list[tuple[DocumentPlan, ExtractionReviewRequiredError]],
    boundary_plans: tuple[DocumentPlan, ...],
    boundary_results: dict[str, Any],
    reconciliation: dict[str, Any],
) -> tuple[ValidationQueueItem, ...]:
    """Build one queue item per package-scoped reason and per document needing review."""
    specs: list[tuple[str, str | None, dict[str, Any] | None]] = []
    if threshold_decision.escalate:
        specs.append((threshold_decision.escalation_reason or "extraction_escalation", None, None))
    if reconciliation["escalate"]:
        specs.append((PRIMARY_FIELD_CONFLICT_REASON, None, reconciliation))
    for document, _, comparison, conflict in primary_comparisons:
        if conflict is not None and conflict.escalate:
            specs.append((_PERFORMANCE_CONFLICT_REASON, document.document_id, comparison))
        annual_comparison = comparison.get("annual_return_comparison")
        if isinstance(annual_comparison, dict) and annual_comparison.get("escalate"):
            specs.append((_ANNUAL_RETURN_CONFLICT_REASON, document.document_id, annual_comparison))
    for plan, failure in primary_failures:
        specs.append(
            (
                INCOMPLETE_EXTRACTION_DISPOSITION,
                plan.document.document_id,
                {
                    "file_name": plan.document.file_name,
                    "role": plan.role,
                    "escalation_route": failure.escalation_route,
                    "escalation_reason": failure.escalation_reason,
                    "errors": list(failure.errors),
                },
            )
        )
    for plan in boundary_plans:
        if plan.role != ROLE_SECONDARY:
            continue
        boundary = boundary_results[plan.document.document_id]
        specs.append(
            (
                plan.reason,
                plan.document.document_id,
                {
                    "file_name": plan.document.file_name,
                    "role": plan.role,
                    "escalation_route": boundary.escalation_route,
                    "boundary_reason": boundary.escalation_reason,
                },
            )
        )
    specs.sort(key=lambda spec: (spec[0], spec[1] or ""))
    return tuple(
        create_queue_item(
            item_id=queue_replay_key(package_id, reason, document_id),
            package_id=package_id,
            escalation_reason=reason,
            details=details,
            document_id=document_id,
        )
        for reason, document_id, details in specs
    )


def _document_dispositions(
    *,
    document_plans: tuple[DocumentPlan, ...],
    primary_runs: list[tuple[DocumentPlan, bytes, ExtractedDocumentResult]],
    primary_failures: list[tuple[DocumentPlan, ExtractionReviewRequiredError]],
    boundary_results: dict[str, Any],
    performance_available: bool,
    queue_items: tuple[ValidationQueueItem, ...],
) -> tuple[DocumentDisposition, ...]:
    """Give every registered document exactly one explicit disposition."""
    extracted = {plan.document.document_id: result for plan, _, result in primary_runs}
    failed = {plan.document.document_id: failure for plan, failure in primary_failures}
    queue_ids: dict[str, str] = {}
    for item in queue_items:
        if item.document_id is not None:
            queue_ids.setdefault(item.document_id, item.item_id)
    dispositions = []
    for plan in document_plans:
        document_id = plan.document.document_id
        field_count = None
        pages_with_text = None
        text_basis = None
        pages_unreadable = None
        if plan.role == ROLE_PRIMARY and document_id in extracted:
            status, reason = STATUS_ANALYSED, "primary_extracted"
            field_count = len(extracted[document_id].fields)
            coverage = getattr(extracted[document_id], "coverage", None)
            if isinstance(coverage, DocumentTextCoverage):
                pages_with_text = coverage.pages_with_text
                text_basis = coverage.text_basis
                pages_unreadable = coverage.pages_unreadable
        elif plan.role == ROLE_PRIMARY and document_id in failed:
            status, reason = STATUS_REVIEW_REQUIRED, INCOMPLETE_EXTRACTION_DISPOSITION
            failure_coverage = failed[document_id].text_coverage
            if failure_coverage is not None:
                pages_with_text = failure_coverage.pages_with_text
                text_basis = failure_coverage.text_basis
                pages_unreadable = failure_coverage.pages_unreadable
        elif plan.role == ROLE_PERFORMANCE_WORKBOOK and performance_available:
            status, reason = STATUS_ANALYSED, plan.reason
        elif plan.role == ROLE_PERFORMANCE_WORKBOOK:
            status, reason = STATUS_UNAVAILABLE, "performance_unavailable"
        elif document_id in boundary_results:
            status, reason = STATUS_REVIEW_REQUIRED, plan.reason
        else:
            status, reason = STATUS_NOT_PROCESSED, "synthetic_fixture_secondary"
        dispositions.append(
            DocumentDisposition(
                document_id=document_id,
                file_name=plan.document.file_name,
                role=plan.role,
                status=status,
                reason=reason,
                field_count=field_count,
                pages_with_text=pages_with_text,
                text_basis=text_basis,
                pages_unreadable=pages_unreadable,
                queue_item_id=queue_ids.get(document_id),
            )
        )
    return tuple(dispositions)


def _text_coverage_from_escalation_payload(
    payload: dict[str, Any],
) -> DocumentTextCoverage | None:
    raw = payload.get("text_coverage")
    if not isinstance(raw, dict):
        return None
    basis = raw.get("text_basis")
    if basis is not None and basis not in ("native", "ocr", "mixed"):
        return None
    try:
        return DocumentTextCoverage(
            pages_with_text=int(raw["pages_with_text"]),
            text_basis=basis,
            pages_with_text_layer=int(raw["pages_with_text_layer"]),
            pages_recognized=int(raw["pages_recognized"]),
            pages_unreadable=int(raw["pages_unreadable"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


class ExtractionReviewRequiredError(ValueError):
    """Production primary extraction did not resolve; route the document to review.

    Carries the orchestrator's escalation disposition so the failure stays
    attributable to the provider that failed instead of collapsing into an
    id-only stand-in result.
    """

    def __init__(
        self,
        *,
        file_name: str,
        escalation_route: str | None,
        escalation_reason: str | None,
        errors: tuple[str, ...],
        text_coverage: DocumentTextCoverage | None = None,
    ) -> None:
        self.file_name = file_name
        self.disposition = INCOMPLETE_EXTRACTION_DISPOSITION
        self.escalation_route = escalation_route
        self.escalation_reason = escalation_reason
        self.errors = errors
        self.text_coverage = text_coverage
        detail = "; ".join(errors) or escalation_reason or "extraction-unresolved"
        super().__init__(
            f"{INCOMPLETE_EXTRACTION_DISPOSITION}: primary document extraction for "
            f"{file_name!r} routed to {escalation_route or 'review'}: {detail}"
        )


def _run_extraction_smoke(
    *,
    tracer: Tracer,
    trace_context: TraceContext,
    source_doc_id: str,
    primary_file_name: str,
    content: bytes,
    correlation_id: str,
    smoke_mode: bool = True,
    ordered_slides: Sequence[OrderedPptxSlide] | None = None,
) -> ExtractedDocumentResult:
    if smoke_mode:
        # This historical smoke corpus contains a deliberately minimal pseudo-PDF
        # understood by pdf-primary, not a conforming PDF for the shared extractor.
        # Keep its golden baseline explicit; production PDFs require Doc-Lineage.
        service = (
            build_legacy_pdf_fixture_service()
            if primary_file_name.lower().endswith(".pdf")
            else build_pyodide_light_service(primary_file_name)
        )
    else:
        # Missing extra -> MissingExtractionDependencyError; a transitive
        # ModuleNotFoundError (broken install) propagates unchanged.
        service = build_pyodide_light_service(primary_file_name, require_doc_lineage=True)
    fallback_name, fallback_extractor = (
        ("fixture-fallback", _fixture_id_only_extractor)
        if smoke_mode
        else (INCOMPLETE_EXTRACTION_DISPOSITION, _incomplete_extraction_extractor)
    )
    orchestrator = ExtractionOrchestrator(
        primary_name=service.backend_name,
        fallback_name=fallback_name,
        fallback_extractor=fallback_extractor,
        primary_extractor=extraction_service_extractor(service),
        tracer=tracer,
    )
    payload: dict[str, Any] = {
        "id": f"{source_doc_id}:extract",
        "document_id": source_doc_id,
        "content": content,
        "correlation_id": correlation_id,
    }
    if ordered_slides is not None:
        payload["ordered_slides"] = ordered_slides
    result = orchestrator.run(payload, trace_context=trace_context)
    if not result.resolved:
        escalation_payload = result.escalation_payload or {}
        raise ExtractionReviewRequiredError(
            file_name=primary_file_name,
            escalation_route=result.escalation_route,
            escalation_reason=result.escalation_reason,
            errors=tuple(str(error) for error in escalation_payload.get("errors", ())),
            text_coverage=_text_coverage_from_escalation_payload(escalation_payload),
        )
    if result.provider_used != service.backend_name or result.data is None:
        raise ValueError(f"primary document extraction unavailable for {primary_file_name!r}")
    extracted = result.data.get("result")
    if not isinstance(extracted, ExtractedDocumentResult):
        raise ValueError(
            f"primary document extraction returned no result for {primary_file_name!r}"
        )
    return extracted


def _fixture_id_only_extractor(payload: dict[str, Any]) -> dict[str, object]:
    # Smoke-only stand-in; _run_extraction_smoke rejects it via the provider_used check.
    return {"document_id": payload["document_id"]}


def _incomplete_extraction_extractor(payload: dict[str, Any]) -> dict[str, object]:
    raise ValueError(
        f"no production fallback extractor for {payload['document_id']!r}; "
        "route to extraction review"
    )


def _run_secondary_extraction_boundary_smoke(
    *,
    tracer: Tracer,
    trace_context: TraceContext,
    source_doc_id: str,
    content: bytes,
    correlation_id: str,
) -> object:
    service = build_pyodide_light_service("boundary.pdf")
    extractor_key = "_".join(("primary", "extractor"))
    orchestrator = ExtractionOrchestrator(
        primary_name=service.backend_name,
        fallback_name="secondary-unsupported-escalation",
        fallback_extractor=_unsupported_secondary_extractor,
        tracer=tracer,
        **{extractor_key: extraction_service_extractor(service)},  # type: ignore[arg-type]
    )
    result = orchestrator.run(
        {
            "id": f"{source_doc_id}:secondary-extract",
            "document_id": source_doc_id,
            "content": content,
            "correlation_id": correlation_id,
        },
        trace_context=trace_context,
    )
    assert result.resolved is False
    assert result.escalation_route == "ops_review"
    return result


def _unsupported_secondary_extractor(payload: dict[str, Any]) -> dict[str, object]:
    content = payload["content"]
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("document content must be bytes")
    raise ValueError(_unsupported_secondary_bytes_reason(bytes(content)))


def _fixture_bytes(*, fixture_root: Path, file_name: str) -> bytes:
    content_root = (fixture_root.parent / "extraction").resolve()
    source_path = (content_root / file_name).resolve()
    try:
        source_path.relative_to(content_root)
    except ValueError as exc:
        raise ValueError(
            f"intake entry file_name {file_name!r} escapes the content base directory"
        ) from exc
    return source_path.read_bytes()


def _pipeline_document_bytes(
    *,
    document_id: str,
    fund_id: str,
    file_name: str,
    smoke_mode: bool,
    fixture_root: Path,
    document_store: DocumentStore,
) -> bytes:
    if smoke_mode:
        return _fixture_bytes(fixture_root=fixture_root, file_name=file_name)
    document_key = f"{fund_id}/{document_id}"
    versions = document_store.list_versions(document_key)
    if not versions:
        raise ValueError(f"no persisted document bytes for {document_id}")
    return document_store.get(document_key, versions[-1].version_id)


def _bundle_has_performance_track_record(file_entries: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(entry, dict) and entry.get("role") == "performance_track_record"
        for entry in file_entries
    )


def _performance_track_record_file_name(file_entries: list[dict[str, Any]]) -> str | None:
    for entry in file_entries:
        if isinstance(entry, dict) and entry.get("role") == "performance_track_record":
            file_name = entry.get("file_name")
            if isinstance(file_name, str) and file_name.strip():
                return file_name
    return None


def _document_id_for_file_name(
    *,
    repository: CoreRepository,
    document_ids: tuple[str, ...] | list[str],
    file_name: str,
) -> str | None:
    for document_id in document_ids:
        document = repository.get_document(document_id)
        if document is not None and document.file_name == file_name:
            return document_id
    return None


def _require_valid_performance_track_record_bytes(content: bytes, *, file_name: str) -> None:
    if not content.startswith(b"PK\x03\x04"):
        raise ValueError(
            f"performance track record {file_name} is not a valid xlsx container: "
            f"{_unsupported_secondary_bytes_reason(content)}"
        )
    kind = _ooxml_zip_kind(content)
    if kind != "xlsx":
        raise ValueError(f"performance track record {file_name} must be xlsx bytes, got {kind}")


def _is_duplicate_period_normalization_error(exc: ValueError) -> bool:
    return "normalizes to duplicate period " in str(exc)


@dataclass(frozen=True)
class _WorkbookReturnMetadata:
    monthly: dict[str, dict[str, Any]]
    annual: dict[str, dict[str, Any]]


def _resolve_performance_series(
    *,
    smoke_mode: bool,
    file_entries: list[dict[str, Any]],
    record: IngestRecord | None = None,
    fund_id: str | None = None,
    content_root: Path | None = None,
    document_store: DocumentStore | None = None,
    core_repository: CoreRepository | None = None,
) -> tuple[
    PerformancePayload | None,
    PerformanceSeries | None,
    PerformanceSeries | None,
    _WorkbookReturnMetadata | None,
]:
    if smoke_mode:
        fixture_payload, deck, benchmark = _fixture_performance_series()
        return fixture_payload, deck, benchmark, None
    if _bundle_has_performance_track_record(file_entries):
        track_record_name = _performance_track_record_file_name(file_entries)
        if track_record_name is None:
            raise ValueError(
                "performance data unavailable: bundle declares performance_track_record without file_name"
            )
        if (
            record is None
            or fund_id is None
            or content_root is None
            or document_store is None
            or core_repository is None
        ):
            raise ValueError(
                "performance data unavailable: headless performance resolution requires pipeline context"
            )
        document_id = _document_id_for_file_name(
            repository=core_repository,
            document_ids=record.document_ids,
            file_name=track_record_name,
        )
        if document_id is None:
            raise ValueError(
                f"performance data unavailable: no registered document for {track_record_name}"
            )
        track_record_bytes = _pipeline_document_bytes(
            document_id=document_id,
            fund_id=fund_id,
            file_name=track_record_name,
            smoke_mode=False,
            fixture_root=content_root,
            document_store=document_store,
        )
        _require_valid_performance_track_record_bytes(
            track_record_bytes,
            file_name=track_record_name,
        )
        workbook_read = _workbook_performance_series(track_record_bytes)
        if workbook_read is None:
            return None, None, None, None
        payload, metadata = workbook_read
        try:
            normalized_monthly = normalize_monthly_workbook_metadata(metadata.monthly)
            normalize_payload(payload)
        except ValueError as exc:
            if not _is_duplicate_period_normalization_error(exc):
                raise
            return None, None, None, None
        return payload, None, None, replace(metadata, monthly=normalized_monthly)
    return None, None, None, None


_PERFORMANCE_CONFLICT_REASON = "performance_conflict"
_ANNUAL_RETURN_CONFLICT_REASON = "annual_return_mismatch"
_ANNUAL_WINDOW_MONTHS = 12

_NET_RETURN_GROSS_QUALIFIER_RE = re.compile(
    r"net\s+return\s+1y[ \t]*(?:"
    r"\([ \t]*[^)\r\n]*\bgross\b[^)\r\n]*\)[ \t]*[:\-]?[ \t]*[+-]?(?:\d+(?:\.\d+)?|\.\d+)[ \t]*%"
    r"|[:\-]?[ \t]*[+-]?(?:\d+(?:\.\d+)?|\.\d+)[ \t]*%[ \t]*"
    r"(?:\([ \t]*[^)\r\n]*(?:\bgross\b|\bbefore\s+fees\b)[^)\r\n]*\)"
    r"|[,;\-\u2013\u2014]?[ \t]*(?:gross[ \t]+of[ \t]+fees|before[ \t]+fees"
    r"|gross[ \t]*/[ \t]*net|gross[ \t]+vs\.?[ \t]+net"
    r"|gross(?![ \t]+(?:annual[ \t]+)?return\b))\b)"
    r")",
    re.IGNORECASE,
)
_PAGE_GROSS_RETURN_STATEMENT_RE = re.compile(
    r"\breturns?\s+(?:are\s+)?(?:shown|reported|stated|presented)\s+gross(?:\s+of\s+fees)?\b"
    r"|\bnet\s*/\s*gross\s+return\s+1y\b",
    re.IGNORECASE,
)
_PDF_ANNUAL_RETURN_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "net",
        "performance.net_return_1y",
        re.compile(
            r"(?:annual\s+net\s+return|net\s+annual\s+return"
            r"|(?:1y|1[\-\s]?year|annual)\s+return\s*\(\s*net(?:\s+of\s+fees)?\s*\))"
            r"\s*[:\-]?\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)%)",
            re.IGNORECASE,
        ),
    ),
    (
        "gross",
        "performance.gross_return_1y",
        re.compile(
            r"(?:gross\s+(?:annual\s+)?return(?:\s+1y|\s*\(\s*1y\s*\)|\s+1[\-\s]?year)?"
            r"|(?:1y|1[\-\s]?year|annual)\s+gross\s+return"
            r"|(?:1y|1[\-\s]?year|annual)\s+return\s*\(\s*gross(?:\s+of\s+fees)?\s*\))"
            r"\s*[:\-]?\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)%)",
            re.IGNORECASE,
        ),
    ),
    (
        "unspecified",
        "performance.annual_return",
        re.compile(
            r"(?:annual\s+return|1y\s+return|1[\-\s]?year\s+return|return\s+1y)"
            r"\s*[:\-]?\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)%)",
            re.IGNORECASE,
        ),
    ),
)
# The alternatives after the month-day form name periods the parser may reject. They must still
# match, so an unreadable reporting date is reviewed instead of being treated as undated.
_DECK_PERIOD_END_VALUE = (
    r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}|\d{4}"
    r"|[A-Za-z]+\.?[ \t]+\d{1,2}(?:st|nd|rd|th)?,?[ \t]+\d{4}"
    r"|\d{1,4}(?:[/.-]\d{1,4}){2}|\d{4}[/-]\d{1,4}|\d{1,2}[/-]\d{4}"
    r"|(?:\d{1,2}(?:st|nd|rd|th)?[ \t]+)?"
    r"(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?|q[1-4]),?[ \t]+\d{4}"
    r"|FY[ \t]*\d{2,4}"
    r")(?![/-]|\.\d)\b"
)
_DECK_PERIOD_END_RE = re.compile(
    r"\b(?:as[ \t]+of|(?:period|(?:(?:calendar|fiscal)[ \t]+)?year|12[ \t]+months|12-month[ \t]+period)"
    rf"[ \t]+end(?:ed|ing)?)[ \t]*:?[ \t]*{_DECK_PERIOD_END_VALUE}",
    re.IGNORECASE,
)
_DECK_RETURN_FOR_PERIOD_RE = re.compile(
    r"\b(?:for[ \t]+(?:(?:the[ \t]+)?(?:calendar[ \t]+)?year[ \t]+)?|CY[ \t]*)"
    + _DECK_PERIOD_END_VALUE,
    re.IGNORECASE,
)
# A period written directly after the claim's value or directly before its label.
_DECK_PERIOD_AFTER_CLAIM_RE = re.compile(r"\A[^\w%]*" + _DECK_PERIOD_END_VALUE, re.IGNORECASE)
_DECK_PERIOD_BEFORE_CLAIM_RE = re.compile(
    r"\b" + _DECK_PERIOD_END_VALUE + r"[^\w%]*\Z", re.IGNORECASE
)
# A page heading starts with its period, or names performance or returns shortly before it.
_DECK_PERIOD_HEADING_RE = re.compile(
    r"(?:[^;|%]*?\b(?:performance|returns?)\b(?:[^\w.;|%]*\b[A-Za-z]+\b){0,4}?|[^\w%]*for(?:[ \t]+the)?\b)?[^\w.;|%]*"
    + _DECK_PERIOD_END_RE.pattern,
    re.IGNORECASE,
)
_DECK_OTHER_METRIC_DATE_RE = re.compile(
    r"(?<!\band )(?<!& )\b(?:AUM|assets(?:[ \t]+under[ \t]+management)?|NAV)[ \t]*[(:,-]?[ \t]*\Z",
    re.IGNORECASE,
)
_DECK_NET_RETURN_LABEL_RE = re.compile(r"\bnet[ \t]+return[ \t]+1y\b", re.IGNORECASE)
# Mirrors the field extractor, which accepts a line break between the label and value.
_DECK_NET_RETURN_CLAIM_RE = re.compile(
    r"\bnet return 1y\s*[:\-]?\s*[0-9.-]+%",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _PdfAnnualReturnObservation:
    raw_value: str
    value: float | None
    basis: str
    field_key: str
    source_page: int | None
    snippet: str | None
    period_end: date | None
    period_unresolved: bool


def _primary_doc_type_content(
    *,
    file_name: str,
    content: bytes | str,
    smoke_mode: bool,
    ordered_slides: Sequence[OrderedPptxSlide] | None = None,
) -> str | bytes | tuple[str, ...]:
    """Build classifier input from visible extractor text plus filename cues."""

    filename = file_name.casefold()
    filename_cue = (Path(file_name).name,) if file_name else ()
    if filename.endswith(".pptx"):
        if ordered_slides is not None:
            from inv_man_intake.extraction.service import visible_text_from_pptx_slides

            visible = visible_text_from_pptx_slides(ordered_slides)
        else:
            from inv_man_intake.extraction.service import visible_text_from_pptx

            visible = visible_text_from_pptx(content if isinstance(content, bytes) else b"")
        return (visible, *filename_cue)
    if filename.endswith(".pdf") and isinstance(content, bytes):
        from inv_man_intake.extraction.service import visible_text_from_pdf

        visible = visible_text_from_pdf(content)
        if visible.strip() or not smoke_mode:
            return (visible, *filename_cue)
    return content


def _extract_pdf_text_pages(content: bytes) -> list[str]:
    """Return 1-indexed page texts from PDF bytes, falling back cleanly if unreadable."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(content))
        pages = [page.extract_text() or "" for page in reader.pages]
        if any(text.strip() for text in pages):
            return pages
    except Exception:
        pass
    decoded = content.decode("utf-8", errors="ignore")
    return [decoded] if decoded.strip() else []


def _parse_deck_period_end(value: str) -> date | None:
    if value.isdigit():
        value = f"{value}-12-31"
    try:
        if "-" in value or "/" in value:
            return normalize_date_input(value)
        month_format = "%b" if len(value.split()[0]) == 3 else "%B"
        return datetime.strptime(value.replace(",", ""), f"{month_format} %d %Y").date()
    except ValueError:
        return None


def _deck_period_values(text: str, pattern: re.Pattern[str]) -> list[str]:
    """Collect reporting periods, leaving out dates that label assets or NAV."""
    return [
        match.group(1)
        for match in pattern.finditer(text)
        if _DECK_OTHER_METRIC_DATE_RE.search(text[: match.start()]) is None
    ]


def _deck_return_period(page_text: str, claim: re.Match[str] | None) -> tuple[date | None, bool]:
    """Prefer a period following the claim, then a heading on its line or page."""
    periods: list[str] = []
    if claim is not None:
        line_start = page_text.rfind("\n", 0, claim.start()) + 1
        line_end = page_text.find("\n", claim.end())
        following_text = page_text[claim.end() : line_end if line_end >= 0 else None]
        preceding_text = page_text[line_start : claim.start()]
        for context, adjacent_period in (
            (following_text, _DECK_PERIOD_AFTER_CLAIM_RE),
            (preceding_text, _DECK_PERIOD_BEFORE_CLAIM_RE),
        ):
            periods = _deck_period_values(context, _DECK_PERIOD_END_RE)
            if not periods:
                periods = _deck_period_values(context, _DECK_RETURN_FOR_PERIOD_RE)
            if not periods:
                periods = _deck_period_values(context, adjacent_period)
            if periods:
                break
    if not periods:
        periods = [
            period
            for line in page_text.splitlines()
            if _DECK_PERIOD_HEADING_RE.match(line.strip()) is not None
            for period in _deck_period_values(line, _DECK_PERIOD_END_RE)
        ]
    if not periods:
        # With no performance heading, any other stated period is better than assuming none.
        periods = [
            period
            for line in page_text.splitlines()
            for period in _deck_period_values(line, _DECK_PERIOD_END_RE)
        ]
    if not periods:
        return None, False
    parsed = {_parse_deck_period_end(period) for period in periods}
    if len(parsed) != 1 or None in parsed:
        return None, True
    return next(iter(parsed)), False


def _extract_pdf_annual_return(
    *,
    primary_content: bytes,
    primary_extraction: ExtractedDocumentResult | None,
) -> _PdfAnnualReturnObservation | None:
    """Read the deck-stated 1Y or annual return and basis from a PDF primary."""
    page_texts = _extract_pdf_text_pages(primary_content)
    extracted_field = (
        next(
            (
                field
                for field in primary_extraction.fields
                if field.key == "performance.net_return_1y" and field.value.strip()
            ),
            None,
        )
        if primary_extraction is not None
        else None
    )
    if extracted_field is not None:
        raw_value = extracted_field.value.strip()
        basis = "net"
        snippet = extracted_field.snippet
        candidate_pages: list[str] = []
        claim_page = ""
        if extracted_field.source_page is not None and 1 <= extracted_field.source_page <= len(
            page_texts
        ):
            claim_page = page_texts[extracted_field.source_page - 1]
            candidate_pages.append(claim_page)
        else:
            matching_pages = [text for text in page_texts if _DECK_NET_RETURN_LABEL_RE.search(text)]
            if len(matching_pages) == 1:
                claim_page = matching_pages[0]
        candidate_pages.extend(page_texts)
        for text in candidate_pages:
            gross_qualifier = _NET_RETURN_GROSS_QUALIFIER_RE.search(text)
            if gross_qualifier is not None:
                basis = "gross_net_ambiguous"
                snippet = " ".join(gross_qualifier.group(0).split())
                break
            page_gross = _PAGE_GROSS_RETURN_STATEMENT_RE.search(text)
            if page_gross is not None:
                basis = "gross_net_ambiguous"
                snippet = " ".join(page_gross.group(0).split())
                break
        period_end, period_unresolved = _deck_return_period(
            claim_page,
            _DECK_NET_RETURN_CLAIM_RE.search(claim_page)
            or _DECK_NET_RETURN_LABEL_RE.search(claim_page),
        )
        return _PdfAnnualReturnObservation(
            raw_value=raw_value,
            value=_parse_percent(raw_value),
            basis=basis,
            field_key=extracted_field.key,
            source_page=extracted_field.source_page,
            snippet=snippet,
            period_end=period_end,
            period_unresolved=period_unresolved,
        )

    for basis, field_key, pattern in _PDF_ANNUAL_RETURN_PATTERNS:
        for page_index, text in enumerate(page_texts, start=1):
            match = pattern.search(text)
            if match is None:
                continue
            raw_value = match.group(1).strip()
            period_end, period_unresolved = _deck_return_period(text, match)
            return _PdfAnnualReturnObservation(
                raw_value=raw_value,
                value=_parse_percent(raw_value),
                basis=basis,
                field_key=field_key,
                source_page=page_index,
                snippet=" ".join(match.group(0).split()),
                period_end=period_end,
                period_unresolved=period_unresolved,
            )
    return None


def _is_month_end_market_holiday(day: date) -> bool:
    """Identify Memorial Day and Good Friday, which can fall on a month's last weekday."""
    if (day.month, day.day, day.weekday()) == (5, 31, 0):
        return True
    # Anonymous Gregorian algorithm for Easter Sunday; Good Friday is two days earlier.
    century, year_of_century = divmod(day.year, 100)
    golden = day.year % 19
    moon = (
        19 * golden + century - century // 4 - (century - (century + 8) // 25 + 1) // 3 + 15
    ) % 30
    weekday = (32 + 2 * (century % 4) + 2 * (year_of_century // 4) - moon - year_of_century % 4) % 7
    correction = (golden + 11 * moon + 22 * weekday) // 451
    month, day_index = divmod(moon + weekday - 7 * correction + 114, 31)
    return day == date(day.year, month, day_index + 1) - timedelta(days=2)


def _monthly_window_end(period_end: date, submitted_points: Sequence[PerformancePoint]) -> date:
    """Map a month's last trading day, or a submitted row's own date, to its month-end."""
    month_end = normalize_date_input(period_end, frequency="monthly")
    last_trading_day = month_end - timedelta(days=max(0, month_end.weekday() - 4))
    if _is_month_end_market_holiday(last_trading_day):
        last_trading_day -= timedelta(days=3 if last_trading_day.weekday() == 0 else 1)
    if period_end == last_trading_day or any(
        point.as_of == period_end for point in submitted_points
    ):
        return month_end
    return period_end


def _workbook_window_basis(
    window: Sequence[PerformancePoint],
    workbook_monthly_metadata: dict[str, dict[str, Any]] | None,
) -> str | None:
    if not workbook_monthly_metadata:
        return None
    bases: set[str] = set()
    for point in window:
        meta = workbook_monthly_metadata.get(point.as_of.isoformat())
        if not meta:
            continue
        basis = meta.get("return_basis")
        if isinstance(basis, str) and basis.strip():
            bases.add(basis.strip().lower())
    if not bases:
        return None
    if len(bases) == 1:
        return next(iter(bases))
    return "mixed"


def _compare_pdf_annual_return(
    *,
    workbook_series: PerformanceSeries | None,
    workbook_monthly_metadata: dict[str, dict[str, Any]] | None,
    primary_document: Document,
    primary_content: bytes,
    primary_extraction: ExtractedDocumentResult | None,
    workbook_document: Document | None,
    workbook_annual_series: PerformanceSeries | None = None,
    workbook_annual_metadata: dict[str, dict[str, Any]] | None = None,
    threshold_percent: float = DEFAULT_ESCALATION_THRESHOLD_PERCENT,
) -> dict[str, Any]:
    """Compare a deck claim with a workbook return for the same reporting period."""
    details: dict[str, Any] = {
        "status": "unavailable",
        "reason": None,
        "threshold_percent": threshold_percent,
        "workbook_source": _document_source_ref(workbook_document),
        "document_source": _document_source_ref(primary_document),
        "workbook_compounded_return": None,
        "workbook_window": None,
        "workbook_basis": None,
        "deck_return": None,
        "deck_return_raw": None,
        "deck_basis": None,
        "deck_evidence": None,
        "absolute_difference": None,
        "percent_difference": None,
        "escalate": False,
    }
    if workbook_series is None:
        details["reason"] = "workbook_unavailable"
        return details

    normalized_workbook = normalize_series(workbook_series)
    deck_observation = _extract_pdf_annual_return(
        primary_content=primary_content,
        primary_extraction=primary_extraction,
    )
    if deck_observation is None:
        details["reason"] = (
            "insufficient_workbook_history"
            if len(normalized_workbook.points) < _ANNUAL_WINDOW_MONTHS
            else "no_deck_annual_return"
        )
        return details

    details["deck_return_raw"] = deck_observation.raw_value
    details["deck_return"] = deck_observation.value
    details["deck_basis"] = deck_observation.basis
    details["deck_evidence"] = {
        "field_key": deck_observation.field_key,
        "source_doc_id": primary_document.document_id,
        "source_page": deck_observation.source_page,
        "snippet": deck_observation.snippet,
    }

    if deck_observation.period_unresolved:
        details.update(status="non_comparable", reason="unresolved_deck_period_end", escalate=True)
        return details
    period_end = deck_observation.period_end
    if period_end is not None:
        details["deck_period_end"] = period_end.isoformat()
    window_end = (
        _monthly_window_end(period_end, workbook_series.points) if period_end is not None else None
    )
    monthly_points = normalized_workbook.points
    window = tuple(
        point for point in monthly_points if window_end is None or point.as_of <= window_end
    )[-_ANNUAL_WINDOW_MONTHS:]
    window_reason = None
    if window_end is not None and (not window or window[-1].as_of != window_end):
        window_reason = "workbook_period_end_unavailable"
    elif len(window) < _ANNUAL_WINDOW_MONTHS:
        window_reason = "insufficient_workbook_history"
    elif detect_missing_months(PerformanceSeries("monthly", window)):
        window_reason = "non_contiguous_workbook_window"

    if window_reason is None:
        workbook_return = math.prod(1.0 + point.value for point in window) - 1.0
        workbook_basis = _workbook_window_basis(window, workbook_monthly_metadata)
        details["workbook_compounded_return"] = round(workbook_return, 8)
    else:
        # For an undated claim, only a reported annual return in the workbook's
        # latest monthly year is eligible as a fallback.
        annual_end = period_end or date(monthly_points[-1].as_of.year, 12, 31)
        annual_points = workbook_annual_series.points if workbook_annual_series else ()
        annual_point = next((point for point in annual_points if point.as_of == annual_end), None)
        if annual_point is None:
            # Only month-end and the last trading day are equivalent for annual rows.
            comparable_end = _monthly_window_end(annual_end, ())
            annual_point = next(
                (
                    point
                    for point in annual_points
                    if _monthly_window_end(point.as_of, ()) == comparable_end
                ),
                None,
            )
        if annual_point is None:
            details["reason"] = window_reason
            if len(window) == _ANNUAL_WINDOW_MONTHS:
                details["workbook_basis"] = _workbook_window_basis(
                    window, workbook_monthly_metadata
                )
                details["workbook_window"] = _workbook_window_details(window)
            if period_end is not None or window_reason == "non_contiguous_workbook_window":
                details.update(status="non_comparable", escalate=True)
            return details
        workbook_return = annual_point.value
        workbook_basis = _workbook_window_basis((annual_point,), workbook_annual_metadata)
        submitted_end = annual_point.as_of.isoformat()
        details["workbook_annual_period_end"] = submitted_end
        details["workbook_reported_annual_return"] = round(workbook_return, 8)
        if workbook_annual_metadata:
            details["workbook_annual_evidence"] = workbook_annual_metadata.get(submitted_end)
    details["workbook_basis"] = workbook_basis
    if window_reason is None:
        details["workbook_window"] = _workbook_window_details(window)

    if deck_observation.value is None:
        details.update(
            status="non_comparable",
            reason="unparseable_deck_annual_return",
            escalate=True,
        )
        return details

    absolute_difference = abs(deck_observation.value - workbook_return)
    exceeds_tolerance, percent_difference = values_exceed_tolerance(
        deck_observation.value,
        workbook_return,
        tolerance_percent=threshold_percent,
    )
    details["absolute_difference"] = round(absolute_difference, 8)
    details["percent_difference"] = round(percent_difference, 6)

    basis_mismatch = (
        deck_observation.basis == "gross_net_ambiguous"
        or workbook_basis == "mixed"
        or (deck_observation.basis == "gross" and workbook_basis != "gross")
        or (deck_observation.basis == "net" and workbook_basis == "gross")
    )
    if basis_mismatch:
        details.update(
            status="non_comparable",
            reason="gross_vs_net_mismatch",
            escalate=True,
        )
        return details

    if exceeds_tolerance:
        details.update(
            status="comparable",
            reason=_ANNUAL_RETURN_CONFLICT_REASON,
            escalate=True,
        )
        return details

    details.update(status="comparable", reason=None, escalate=False)
    return details


def _workbook_window_details(window: Sequence[PerformancePoint]) -> dict[str, str | int]:
    return {
        "start": window[0].as_of.isoformat(),
        "end": window[-1].as_of.isoformat(),
        "months": len(window),
    }


def _performance_track_record_document(
    *, repository: CoreRepository, record: IngestRecord, file_entries: list[dict[str, Any]]
) -> Document | None:
    file_name = _performance_track_record_file_name(file_entries)
    if file_name is None:
        return None
    document_id = _document_id_for_file_name(
        repository=repository, document_ids=record.document_ids, file_name=file_name
    )
    return repository.get_document(document_id) if document_id is not None else None


def _document_source_ref(document: Document | None) -> dict[str, str] | None:
    if document is None:
        return None
    return {"document_id": document.document_id, "file_name": document.file_name}


def _document_comparison_series(
    *,
    workbook_series: PerformanceSeries | None,
    supplied_series: PerformanceSeries | None,
    primary_document: Document,
    primary_content: bytes,
    workbook_document: Document | None,
    ordered_slides: Sequence[OrderedPptxSlide] | None = None,
    primary_extraction: ExtractedDocumentResult | None = None,
    workbook_monthly_metadata: dict[str, dict[str, Any]] | None = None,
    workbook_annual_series: PerformanceSeries | None = None,
    workbook_annual_metadata: dict[str, dict[str, Any]] | None = None,
) -> tuple[PerformanceSeries | None, dict[str, Any]]:
    """Return the document series to compare with the workbook, plus why it is (un)available.

    A supplied series (the smoke fixture deck) is used as-is. Otherwise only
    explicit ``MONTHLY_RETURN`` rows on a submitted PPTX primary are read, and
    only months present once in both sources are compared; the document points
    take the workbook's ``as_of`` so the resolver keeps workbook precedence and
    never adds document-only months to the resolved series. For PDF primaries,
    an annual / 1Y return comparison for the deck's reporting period is attached
    as ``annual_return_comparison``.
    """
    details: dict[str, Any] = {
        "status": "unavailable",
        "reason": None,
        "threshold_percent": DEFAULT_ESCALATION_THRESHOLD_PERCENT,
        "workbook_source": _document_source_ref(workbook_document),
        "document_source": _document_source_ref(primary_document),
        "document_row_count": 0,
        "unsupported_rows": [],
        "unmatched_document_periods": [],
        "overlap_count": 0,
        "conflict_count": 0,
        "conflict_percentage": None,
        "escalate": False,
        "audit": [],
    }

    def unavailable(reason: str, status: str = "unavailable") -> tuple[None, dict[str, Any]]:
        details.update(status=status, reason=reason)
        return None, details

    if supplied_series is not None:
        details.update(status="comparable", document_source={"source": "smoke_fixture"})
        details["document_row_count"] = len(supplied_series.points)
        return supplied_series, details
    if workbook_series is None:
        return unavailable("workbook_unavailable")
    suffix = Path(primary_document.file_name).suffix.lower()
    if suffix != ".pptx":
        if suffix == ".pdf":
            annual_comparison = _compare_pdf_annual_return(
                workbook_series=workbook_series,
                workbook_monthly_metadata=workbook_monthly_metadata,
                primary_document=primary_document,
                primary_content=primary_content,
                primary_extraction=primary_extraction,
                workbook_document=workbook_document,
                workbook_annual_series=workbook_annual_series,
                workbook_annual_metadata=workbook_annual_metadata,
            )
            if annual_comparison is not None:
                details["annual_return_comparison"] = annual_comparison
        return unavailable("unsupported_document_format")
    extracted = read_pptx_monthly_return_rows(
        primary_document.document_id,
        primary_content,
        ordered_slides=ordered_slides,
    )
    if extracted is None:
        return unavailable("unsupported_document_format")
    details["document_row_count"] = len(extracted.rows)
    details["unsupported_rows"] = list(extracted.unsupported_lines)
    if extracted.unsupported_lines:
        return unavailable("unsupported_document_rows")
    if not extracted.rows:
        return unavailable("no_document_monthly_rows")

    document_rows = sorted(extracted.rows, key=lambda row: row.as_of)
    try:
        document_series = load_document_timeseries(
            [row.as_timeseries_row() for row in document_rows]
        ).monthly
    except ValueError:
        return unavailable("ambiguous_document_rows", "non_comparable")
    document_by_period = _points_by_month(document_series)
    workbook_by_period = _points_by_month(workbook_series)
    if document_by_period is None:
        return unavailable("ambiguous_document_rows", "non_comparable")
    if workbook_by_period is None:
        return unavailable("ambiguous_workbook_periods", "non_comparable")

    evidence_by_as_of = {row.as_of: row for row in document_rows}
    overlap = sorted(set(document_by_period) & set(workbook_by_period))
    details["unmatched_document_periods"] = sorted(
        set(document_by_period) - set(workbook_by_period)
    )
    if not overlap:
        return unavailable("no_overlapping_periods", "non_comparable")
    details["document_evidence"] = {}
    for period in overlap:
        row = evidence_by_as_of[document_by_period[period].as_of.isoformat()]
        details["document_evidence"][workbook_by_period[period].as_of.isoformat()] = {
            "period": period,
            "document_as_of": row.as_of,
            "source_doc_id": row.source_doc_id,
            "source_page": row.source_page,
            "snippet": row.snippet,
        }
    details["status"] = "comparable"
    return (
        PerformanceSeries(
            "monthly",
            tuple(
                PerformancePoint(
                    as_of=workbook_by_period[period].as_of,
                    value=document_by_period[period].value,
                )
                for period in overlap
            ),
        ),
        details,
    )


def _points_by_month(series: PerformanceSeries) -> dict[str, PerformancePoint] | None:
    """Key points by ``YYYY-MM``; ``None`` when a month appears more than once."""
    by_period: dict[str, PerformancePoint] = {}
    for point in series.points:
        period = point.as_of.strftime("%Y-%m")
        if period in by_period:
            return None
        by_period[period] = point
    return by_period


def _comparison_details(
    details: dict[str, Any], conflict_result: ConflictResolutionResult
) -> dict[str, Any]:
    if details["status"] != "comparable":
        return details
    evidence = details.pop("document_evidence", {})
    return {
        **details,
        "overlap_count": conflict_result.overlap_count,
        "conflict_count": conflict_result.conflict_count,
        "conflict_percentage": conflict_result.conflict_percentage,
        "escalate": conflict_result.escalate,
        "audit": [
            {
                "workbook_as_of": entry.as_of.isoformat(),
                "workbook_value": entry.xlsx_value,
                "document_value": entry.other_value,
                "absolute_difference": entry.absolute_difference,
                "percent_difference": entry.percent_difference,
                "is_conflict": entry.is_conflict,
                "document_evidence": evidence.get(entry.as_of.isoformat()),
            }
            for entry in conflict_result.audit_entries
        ],
    }


def _workbook_performance_series(
    content: bytes,
) -> tuple[PerformancePayload, _WorkbookReturnMetadata] | None:
    """Read canonical XLSX rows without guessing units or selecting ambiguous tables.

    One sheet must have `as_of` and `value` headers, with optional `frequency`
    (defaults to monthly). Values are decimal returns; dates are ISO text or
    Excel dates. Unsupported, malformed, or ambiguous workbooks are unavailable.
    """
    from openpyxl import load_workbook  # type: ignore[import-untyped]
    from openpyxl.utils.exceptions import InvalidFileException  # type: ignore[import-untyped]

    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            candidates = []
            for sheet in workbook:
                rows = sheet.iter_rows(values_only=True)
                header = next(rows, ())
                names = [str(cell).strip().lower() if cell is not None else "" for cell in header]
                if not {"as_of", "value"}.issubset(names):
                    continue
                if any(
                    names.count(key) > 1
                    for key in ("as_of", "value", "frequency", "currency", "return_basis")
                ):
                    return None
                parsed = []
                metadata = _WorkbookReturnMetadata(monthly={}, annual={})
                for row_number, values in enumerate(rows, start=2):
                    if all(value is None for value in values):
                        continue
                    row = dict(zip(names, values, strict=True))
                    as_of = row.get("as_of")
                    if isinstance(as_of, datetime):
                        as_of = as_of.date()
                    if isinstance(as_of, date):
                        as_of = as_of.isoformat()
                    frequency = row.get("frequency", "monthly")
                    parsed.append(
                        {
                            "frequency": frequency,
                            "as_of": as_of,
                            "value": row.get("value"),
                        }
                    )
                    normalized_frequency = str(frequency).strip().lower()
                    if normalized_frequency in {"monthly", "annual"} and isinstance(as_of, str):
                        return_basis = row.get("return_basis")
                        currency = row.get("currency")
                        frequency_metadata = (
                            metadata.monthly
                            if normalized_frequency == "monthly"
                            else metadata.annual
                        )
                        # Annual lookups use the exact parsed date, so 20241231 needs its ISO key.
                        metadata_key = (
                            date.fromisoformat(as_of).isoformat()
                            if normalized_frequency == "annual"
                            else as_of
                        )
                        frequency_metadata[metadata_key] = {
                            "sheet": sheet.title,
                            "row": row_number,
                            "return_basis": (
                                str(return_basis).strip().lower()
                                if return_basis is not None
                                else None
                            ),
                            "currency": (
                                str(currency).strip().upper() if currency is not None else None
                            ),
                        }
                candidates.append((load_xlsx_timeseries(parsed), metadata))
            if len(candidates) != 1:
                return None
            return candidates[0]
        finally:
            workbook.close()
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        zipfile.BadZipFile,
        InvalidFileException,
        ParseError,
    ):
        return None


def _unsupported_secondary_bytes_reason(content: bytes) -> str:
    if content.startswith(b"PK\x03\x04"):
        # PK\x03\x04 is the shared ZIP magic for OOXML containers (pptx/xlsx/docx);
        # the byte prefix alone cannot distinguish them, so inspect the archive.
        return f"unsupported secondary document bytes format: {_ooxml_zip_kind(content)}"
    if content.startswith(b"%PDF-"):
        return "unsupported secondary document bytes format: pdf"
    return "unsupported secondary document bytes format: unknown"


def _ooxml_zip_kind(content: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = set(archive.namelist())
    except zipfile.BadZipFile:
        return "zip"
    if "ppt/presentation.xml" in names:
        return "pptx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    if "word/document.xml" in names:
        return "docx"
    return "zip"


def _fixture_performance_series() -> (
    tuple[PerformancePayload, PerformanceSeries, PerformanceSeries]
):
    xlsx = PerformanceSeries(
        "monthly",
        (
            PerformancePoint(as_of=date(2025, 1, 31), value=0.021),
            PerformancePoint(as_of=date(2025, 2, 28), value=-0.012),
            PerformancePoint(as_of=date(2025, 3, 31), value=0.018),
            PerformancePoint(as_of=date(2025, 4, 30), value=0.006),
            PerformancePoint(as_of=date(2025, 5, 31), value=-0.004),
            PerformancePoint(as_of=date(2025, 6, 30), value=0.014),
        ),
    )
    deck = PerformanceSeries(
        "monthly",
        (
            PerformancePoint(as_of=date(2025, 1, 31), value=0.021),
            PerformancePoint(as_of=date(2025, 2, 28), value=-0.012),
            PerformancePoint(as_of=date(2025, 3, 31), value=0.025),
            PerformancePoint(as_of=date(2025, 4, 30), value=0.006),
            PerformancePoint(as_of=date(2025, 5, 31), value=-0.004),
            PerformancePoint(as_of=date(2025, 6, 30), value=0.014),
        ),
    )
    benchmark = PerformanceSeries(
        "monthly",
        (
            PerformancePoint(as_of=date(2025, 1, 31), value=0.010),
            PerformancePoint(as_of=date(2025, 2, 28), value=-0.008),
            PerformancePoint(as_of=date(2025, 3, 31), value=0.012),
            PerformancePoint(as_of=date(2025, 4, 30), value=0.003),
            PerformancePoint(as_of=date(2025, 5, 31), value=-0.006),
            PerformancePoint(as_of=date(2025, 6, 30), value=0.009),
        ),
    )
    return PerformancePayload(monthly=xlsx), deck, benchmark


#: Minimum-evidence thresholds for production (evidence-backed) scoring.
#: All five key fields must be present with provenance and confidence at or
#: above ``_MIN_FIELD_CONFIDENCE``; the workbook must yield at least
#: ``_MIN_WORKBOOK_OBSERVATIONS`` monthly observations with volatility,
#: drawdown and Sharpe available. Below any threshold, scoring stays
#: unavailable (``evidence_backed_score_components_unavailable``).
_MIN_FIELD_CONFIDENCE = 0.50
_MIN_WORKBOOK_OBSERVATIONS = 3
_KEY_FIELD_KEYS = (
    "strategy.asset_class",
    "terms.management_fee",
    "performance.net_return_1y",
    "operations.aum",
    "team.key_person_risk",
)


@dataclass(frozen=True)
class _DerivedScoring:
    asset_class: str
    components: tuple[ScoreComponent, ...]
    rationales: dict[str, str]
    provenances: dict[str, tuple[ComponentProvenance, ...]]


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _team_experience_score(risk_value: str) -> float:
    """Score key-person risk text; adverse signals outrank reassuring ones.

    Matching is word-boundary based so substrings do not misfire (``high``
    in ``highly``, ``none`` in ``nonexistent``). A text that mentions both
    stability and a pending departure scores on the departure, not the
    reassurance.
    """

    risk_text = risk_value.lower()
    # Remove only an explicitly negated departure phrase. Other adverse
    # mentions in the same text must still outrank reassuring language.
    adverse_text = re.sub(r"\bno\s+(?:pending\s+)?departures?\b", "", risk_text)
    if re.search(r"\b(?:departure|pending|leaving|resigned)\b", adverse_text):
        return 0.35
    if re.search(r"\bhigh\b", risk_text):
        return 0.40
    if re.search(r"\b(?:moderate|medium)\b", risk_text):
        return 0.60
    if (
        "no key person" in risk_text
        or "low risk" in risk_text
        or "stable team" in risk_text
        or re.search(r"\bnone\b", risk_text)
    ):
        return 0.90
    return 0.65


def _field_provenance(field: Any) -> str:
    return f"{field.key}@{field.source_doc_id}:page {field.source_page} (confidence {field.confidence:.2f})"


def _field_component_provenance(field: Any) -> ComponentProvenance:
    return ComponentProvenance(
        source_kind="document",
        reference=str(field.key),
        source_doc_id=str(field.source_doc_id) or None,
        source_page=int(field.source_page) if field.source_page is not None else None,
    )


def _workbook_component_provenance(workbook_ref: str) -> ComponentProvenance:
    file_name, separator, document_id = workbook_ref.rpartition("@")
    if not separator:
        return ComponentProvenance(source_kind="workbook", reference=workbook_ref)
    return ComponentProvenance(
        source_kind="workbook",
        reference=file_name,
        source_doc_id=document_id or None,
    )


def _parse_percent(value: str) -> float | None:
    match = re.fullmatch(r"([+-]?[0-9]*\.?[0-9]+)\s*%", value.strip())
    return float(match.group(1)) / 100.0 if match else None


_AUM_AMOUNT = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_AUM_WITH_UNIT = re.compile(
    rf"\$?\s*(?<![0-9.,])(?P<amount>{_AUM_AMOUNT})\s*"
    r"(?P<unit>billion|million|thousand|bn|mm|[kmb])\b",
    re.IGNORECASE,
)
_AUM_UNITLESS = re.compile(rf"\s*\$?\s*(?P<amount>{_AUM_AMOUNT})\s*\Z")
_SUPPORTED_AUM_ISO_CURRENCIES = frozenset(
    {
        "USD",
        "EUR",
        "GBP",
        "CHF",
        "JPY",
        "CAD",
        "AUD",
        "HKD",
        "SGD",
        "CNY",
        "CNH",
        "SEK",
        "NOK",
        "DKK",
        "NZD",
        "INR",
        "KRW",
        "BRL",
        "MXN",
        "ZAR",
    }
)
_AUM_CURRENCY_SYMBOLS: dict[str, str] = {
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
    "$": "USD",
}
_AUM_TRAILING_CURRENCY_WORDS: dict[str, str] = {
    "euro": "EUR",
    "euros": "EUR",
    "pound": "GBP",
    "pounds": "GBP",
}
_AUM_CURRENCY_PREFIX = re.compile(r"^(?P<currency>[A-Z]{3})\s+(?P<rest>.+)$", re.IGNORECASE)
_AUM_LEADING_CURRENCY_BEFORE_AMOUNT = re.compile(
    r"(?:(?P<symbol>[€£¥$])|\b(?P<currency>[A-Z]{3}))\s*\Z",
    re.IGNORECASE,
)
_AUM_TRAILING_CURRENCY = re.compile(
    r"^(?:\s*(?P<symbol>[€£¥$])(?![0-9])|\s+(?P<word>[A-Za-z]+)\b)",
)
_AUM_UNITLESS_WITH_SURROUNDING = re.compile(
    rf"^(?P<before>(?:[€£¥$]|[A-Z]{{3}}\s+)?\s*)(?P<amount>{_AUM_AMOUNT})(?P<after>.*)\Z",
    re.IGNORECASE,
)


def _parse_aum(value: str) -> float | None:
    """Parse one unambiguous AUM amount without guessing from unrelated numbers."""

    candidates = list(_AUM_WITH_UNIT.finditer(value))
    if len(candidates) == 1:
        match = candidates[0]
        amount = float(match.group("amount").replace(",", ""))
        unit = match.group("unit").lower()
        multiplier = {
            "b": 1_000_000_000.0,
            "bn": 1_000_000_000.0,
            "billion": 1_000_000_000.0,
            "m": 1_000_000.0,
            "mm": 1_000_000.0,
            "million": 1_000_000.0,
            "k": 1_000.0,
            "thousand": 1_000.0,
        }[unit]
        return amount * multiplier
    if candidates:
        return None
    unitless = _AUM_UNITLESS.fullmatch(value)
    if unitless is None:
        return None
    return float(unitless.group("amount").replace(",", ""))


def _parse_leading_aum_currency(before: str) -> tuple[str | None, bool]:
    """Return ``(currency, conflicted)`` from text preceding an AUM amount."""

    trimmed = before.strip()
    if not trimmed:
        return None, False

    start_currency: str | None = None
    if trimmed[0] in _AUM_CURRENCY_SYMBOLS:
        start_currency = _AUM_CURRENCY_SYMBOLS[trimmed[0]]
    else:
        prefix = _AUM_CURRENCY_PREFIX.match(trimmed)
        if prefix is not None:
            code = prefix.group("currency").upper()
            if code in _SUPPORTED_AUM_ISO_CURRENCIES:
                start_currency = code

    end_currency: str | None = None
    end_match = _AUM_LEADING_CURRENCY_BEFORE_AMOUNT.search(trimmed)
    if end_match is not None:
        symbol = end_match.group("symbol")
        if symbol is not None:
            end_currency = _AUM_CURRENCY_SYMBOLS[symbol]
        else:
            code = end_match.group("currency").upper()
            if code in _SUPPORTED_AUM_ISO_CURRENCIES:
                end_currency = code

    if start_currency is not None and end_currency is not None and start_currency != end_currency:
        return None, True
    return end_currency or start_currency, False


def _parse_trailing_aum_currency(after: str) -> tuple[str | None, int]:
    """Return ``(currency, consumed_end)`` when a currency directly follows an AUM amount."""

    match = _AUM_TRAILING_CURRENCY.match(after)
    if match is None:
        return None, 0
    symbol = match.group("symbol")
    if symbol is not None:
        return _AUM_CURRENCY_SYMBOLS[symbol], match.end()
    word = match.group("word")
    if word is not None:
        upper = word.upper()
        if upper in _SUPPORTED_AUM_ISO_CURRENCIES:
            return upper, match.end()
        lower = word.lower()
        if lower in _AUM_TRAILING_CURRENCY_WORDS:
            return _AUM_TRAILING_CURRENCY_WORDS[lower], match.end()
    return None, 0


def _parse_aum_with_currency(value: str) -> tuple[float, str] | None:
    """Parse a single AUM amount and its declared currency without FX conversion."""

    text = value.strip()
    candidates = list(_AUM_WITH_UNIT.finditer(text))
    if len(candidates) > 1:
        return None
    if len(candidates) == 1:
        match = candidates[0]
        before = text[: match.start("amount")]
        after = text[match.end() :]
        amount = _parse_aum(match.group(0))
        strict_surroundings = False
    else:
        unitless_match = _AUM_UNITLESS_WITH_SURROUNDING.match(text)
        if unitless_match is None:
            return None
        before = unitless_match.group("before")
        after = unitless_match.group("after")
        amount = _parse_aum(unitless_match.group("amount"))
        strict_surroundings = True

    if amount is None:
        return None

    leading_currency, conflicted = _parse_leading_aum_currency(before)
    if conflicted or (strict_surroundings and before.strip() and leading_currency is None):
        return None

    trailing_currency, consumed = _parse_trailing_aum_currency(after)
    if (
        strict_surroundings
        and after.strip()
        and (trailing_currency is None or after[consumed:].strip())
    ):
        return None

    if (
        leading_currency is not None
        and trailing_currency is not None
        and leading_currency != trailing_currency
    ):
        return None
    return amount, leading_currency or trailing_currency or "USD"


def _unavailable_explainability(reason: str) -> dict[str, object]:
    return {"status": "unavailable", "overall_score": None, "reason": reason}


def _evidence_backed_scoring_blocking_field_keys(
    *,
    extraction: ExtractedDocumentResult,
    metrics: Any,
) -> tuple[str, ...]:
    """Field keys that block scoring when minimum workbook evidence is otherwise satisfied."""

    fields = {field.key: field for field in extraction.fields}
    for key in _KEY_FIELD_KEYS:
        field = fields.get(key)
        if field is None or field.confidence < _MIN_FIELD_CONFIDENCE:
            return ()
        if not field.source_doc_id or field.source_page is None or not field.value.strip():
            return ()
    if metrics is None or metrics.observation_count < _MIN_WORKBOOK_OBSERVATIONS:
        return ()
    if (
        metrics.annualized_volatility is None
        or metrics.max_drawdown is None
        or metrics.sharpe_ratio is None
    ):
        return ()

    blockers: list[str] = []
    try:
        normalize_asset_class(fields["strategy.asset_class"].value)
    except ValueError:
        blockers.append("strategy.asset_class")
    if _parse_percent(fields["performance.net_return_1y"].value) is None:
        blockers.append("performance.net_return_1y")
    if _parse_percent(fields["terms.management_fee"].value) is None:
        blockers.append("terms.management_fee")
    parsed_aum = _parse_aum_with_currency(fields["operations.aum"].value)
    if parsed_aum is None or parsed_aum[0] <= 0 or parsed_aum[1] != "USD":
        blockers.append("operations.aum")
    return tuple(blockers)


def _evidence_backed_score_components(
    *,
    extraction: ExtractedDocumentResult,
    metrics: Any,
    workbook_ref: str,
    score_warnings: list[str] | None = None,
    annual_return_conflict: bool = False,
) -> _DerivedScoring | None:
    """Map extracted fields and workbook metrics to the five score components.

    Returns ``None`` when evidence is below the minimum thresholds documented
    at ``_MIN_FIELD_CONFIDENCE`` / ``_MIN_WORKBOOK_OBSERVATIONS`` or when the
    deck-stated annual return conflicts with the workbook-compounded return and
    requires analyst review.

    Component mapping (each in [0, 1], deterministic):
    - ``performance_consistency``: workbook volatility and max drawdown.
    - ``risk_adjusted_returns``: workbook Sharpe/Sortino mapped around 0.5,
      blended with the extracted 1Y net return.
    - ``operational_quality``: extracted AUM (log scale) and management fee.
    - ``transparency``: mean confidence of the five provenance-backed fields.
    - ``team_experience``: rule-based reading of the key-person-risk field.
    """

    if annual_return_conflict:
        return None

    fields = {field.key: field for field in extraction.fields}
    key_fields = []
    for key in _KEY_FIELD_KEYS:
        field = fields.get(key)
        if field is None or field.confidence < _MIN_FIELD_CONFIDENCE:
            return None
        if not field.source_doc_id or field.source_page is None or not field.value.strip():
            return None
        key_fields.append(field)
    if metrics is None or metrics.observation_count < _MIN_WORKBOOK_OBSERVATIONS:
        return None
    if (
        metrics.annualized_volatility is None
        or metrics.max_drawdown is None
        or metrics.sharpe_ratio is None
    ):
        return None
    try:
        asset_class = normalize_asset_class(fields["strategy.asset_class"].value)
    except ValueError:
        return None
    net_return = _parse_percent(fields["performance.net_return_1y"].value)
    fee = _parse_percent(fields["terms.management_fee"].value)
    parsed_aum = _parse_aum_with_currency(fields["operations.aum"].value)
    if net_return is None or fee is None or parsed_aum is None:
        return None
    aum, aum_currency = parsed_aum
    if aum <= 0:
        return None
    if aum_currency != "USD":
        if score_warnings is not None:
            score_warnings.append(SCORING_CURRENCY_NOT_CONVERTED_WARNING)
        return None

    by_key = {field.key: field for field in key_fields}
    performance_consistency = round(
        _clamp01(
            0.6 * (1.0 - metrics.annualized_volatility)
            + 0.4 * (1.0 - min(metrics.max_drawdown * 4.0, 1.0))
        ),
        6,
    )
    sharpe_like = metrics.sharpe_ratio
    if metrics.sortino_ratio is not None:
        sharpe_like = (metrics.sharpe_ratio + metrics.sortino_ratio) / 2.0
    risk_adjusted = round(
        _clamp01(0.8 * _clamp01(0.5 + sharpe_like / 4.0) + 0.2 * _clamp01(0.5 + net_return / 0.20)),
        6,
    )
    aum_score = _clamp01((math.log10(aum) - 6.0) / 4.0)
    operational_quality = round(_clamp01(0.6 * aum_score + 0.4 * _clamp01(1.0 - fee / 0.03)), 6)
    transparency = round(
        _clamp01(sum(field.confidence for field in key_fields) / len(key_fields)), 6
    )
    team_experience = _team_experience_score(fields["team.key_person_risk"].value)

    components = (
        ScoreComponent("performance_consistency", performance_consistency),
        ScoreComponent("risk_adjusted_returns", risk_adjusted),
        ScoreComponent("operational_quality", operational_quality),
        ScoreComponent("transparency", transparency),
        ScoreComponent("team_experience", team_experience),
    )
    rationales = {
        "performance_consistency": (
            f"Workbook volatility/drawdown from {workbook_ref} "
            f"(n={metrics.observation_count}); evidence {_field_provenance(by_key['performance.net_return_1y'])}"
        ),
        "risk_adjusted_returns": (
            f"Sharpe/Sortino from {workbook_ref} blended with extracted net return; "
            f"evidence {_field_provenance(by_key['performance.net_return_1y'])}"
        ),
        "operational_quality": (
            f"AUM and fee scale; evidence {_field_provenance(by_key['operations.aum'])}; "
            f"{_field_provenance(by_key['terms.management_fee'])}"
        ),
        "transparency": (
            "Mean confidence of provenance-backed key fields; evidence "
            + "; ".join(_field_provenance(field) for field in key_fields)
        ),
        "team_experience": (
            f"Key-person risk reading; evidence {_field_provenance(by_key['team.key_person_risk'])}"
        ),
    }
    workbook_provenance = _workbook_component_provenance(workbook_ref)
    provenances = {
        "performance_consistency": (
            workbook_provenance,
            _field_component_provenance(by_key["performance.net_return_1y"]),
        ),
        "risk_adjusted_returns": (
            workbook_provenance,
            _field_component_provenance(by_key["performance.net_return_1y"]),
        ),
        "operational_quality": (
            _field_component_provenance(by_key["operations.aum"]),
            _field_component_provenance(by_key["terms.management_fee"]),
        ),
        "transparency": tuple(_field_component_provenance(field) for field in key_fields),
        "team_experience": (_field_component_provenance(by_key["team.key_person_risk"]),),
    }
    return _DerivedScoring(
        asset_class=asset_class,
        components=components,
        rationales=rationales,
        provenances=provenances,
    )


def _workbook_provenance_ref(
    *,
    repository: CoreRepository,
    record: Any,
    file_entries: list[dict[str, Any]],
) -> str:
    file_name = _performance_track_record_file_name(file_entries) or "submitted_workbook"
    document_id = _document_id_for_file_name(
        repository=repository, document_ids=record.document_ids, file_name=file_name
    )
    if document_id is not None:
        return f"{file_name}@{document_id}"
    return file_name


def _score_components(benchmark_correlation: float | None) -> tuple[ScoreComponent, ...]:
    assert benchmark_correlation is not None
    correlation_component = max(0.0, min(1.0, benchmark_correlation))
    return (
        ScoreComponent("performance_consistency", 0.80),
        ScoreComponent("risk_adjusted_returns", 0.78),
        ScoreComponent("operational_quality", 0.69),
        ScoreComponent("transparency", 0.74),
        ScoreComponent("team_experience", round(correlation_component, 6)),
    )


def _explainability_inputs(
    asset_class: str,
    components: tuple[ScoreComponent, ...],
    rationales: dict[str, str] | None = None,
    provenances: dict[str, tuple[ComponentProvenance, ...]] | None = None,
) -> tuple[ScoreComponentInput, ...]:
    weights = get_weight_set(asset_class).weights
    rationale_by_component = rationales or {
        "performance_consistency": "Normalized monthly track record is complete.",
        "risk_adjusted_returns": "Prioritized metrics include Sharpe and correlation evidence.",
        "operational_quality": "AUM field is present but below auto-accept confidence.",
        "transparency": "Provenance pointers tie extracted fields to source pages.",
        "team_experience": "Key-person note is routed for analyst review.",
    }
    # Smoke/demo components have no submitted-evidence derivation; attribute
    # them to the analyst queue assignee instead of a document page.
    # Production callers pass ``provenances`` explicitly: a missing entry is a
    # derivation bug, not analyst evidence, so fail instead of misattributing.
    analyst_provenance = (ComponentProvenance(source_kind="analyst", reference="analyst_001"),)
    return tuple(
        ScoreComponentInput(
            component=component.name,
            weight=weights[component.name],
            score=component.value,
            rationale=rationale_by_component[component.name],
            provenance=(
                provenances[component.name] if provenances is not None else analyst_provenance
            ),
        )
        for component in components
    )


def _start_event(sink: InMemoryTraceSink, name: str) -> TraceEvent:
    matches = [event for event in sink.events if event.name == name and event.ended_at is None]
    assert matches, f"missing trace start event {name}"
    return matches[0]


def _derive_document_types(
    *, repository: CoreRepository, document_ids: tuple[str, ...]
) -> tuple[str, ...]:
    types: list[str] = []
    for document_id in document_ids:
        document = repository.get_document(document_id)
        if document is None:
            types.append("unknown")
            continue
        suffix = Path(document.file_name).suffix.lstrip(".").lower()
        types.append(suffix or "unknown")
    return tuple(sorted(set(types)))


def _document_source_names(
    *, repository: CoreRepository, document_ids: tuple[str, ...]
) -> tuple[str, ...]:
    names: list[str] = []
    for document_id in document_ids:
        document = repository.get_document(document_id)
        names.append(document.file_name if document is not None else document_id)
    return tuple(names)


def _pipeline_latency_ms(*, sink: InMemoryTraceSink, root_span_name: str) -> int | None:
    start_event = _start_event(sink, root_span_name)
    end_matches = [
        event
        for event in sink.events
        if event.name == root_span_name
        and event.span_id == start_event.span_id
        and event.ended_at is not None
    ]
    if not end_matches:
        return None
    started_at = _parse_iso_timestamp(start_event.started_at)
    ended_at = _parse_iso_timestamp(str(end_matches[0].ended_at))
    duration_ms = int((ended_at - started_at).total_seconds() * 1000)
    return max(duration_ms, 0)


def _parse_iso_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _assert_registered_package_state(
    *,
    service: IngestionService,
    package_id: str,
    expected_document_ids: tuple[str, ...],
) -> IngestRecord:
    record = service.get_record(package_id)
    assert record.status == "received"
    assert record.document_ids == expected_document_ids, "document identifiers must remain stable"
    assert service.get_events(package_id)[0].to_status == "received"
    return record
