"""Packet-level ingestion orchestration for multi-document manager profiles."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

from inv_man_intake.export.image_export import export_document_images, merge_manifests
from inv_man_intake.export.manifest import ExportArtifact, ExportManifest, ManifestSkip
from inv_man_intake.extraction.cross_check import (
    CrossCheckReport,
    cross_check_extraction_results,
)
from inv_man_intake.extraction.doc_type import (
    DocumentType,
    classify_doc_type,
    contains_delimited_term,
)
from inv_man_intake.extraction.management_fee_identity import (
    management_fee_dedup_key,
    management_fee_schedule_step,
)
from inv_man_intake.extraction.providers.base import (
    ExtractedDocumentResult,
    ExtractionProvider,
    validate_extracted_document_result,
)
from inv_man_intake.extraction.service import ExtractionService, ensure_extraction_service
from inv_man_intake.intake.standard_elements import (
    ElementCoverage,
    StandardElementLibrary,
)


@dataclass(frozen=True)
class PacketFile:
    """One source document in a packet."""

    document_id: str
    content: bytes
    filename: str | None = None


@dataclass(frozen=True)
class PacketDocumentProfile:
    """Per-document extraction, routing, coverage, and lineage."""

    document_id: str
    filename: str | None
    document_type: str
    extraction: ExtractedDocumentResult
    standard_element_coverage: tuple[ElementCoverage, ...]
    lineage_refs: tuple[str, ...]


@dataclass(frozen=True)
class ManagementFeeStep:
    """One tier of a document's stepped management fee, with its source evidence."""

    document_id: str
    step: int
    rate: str
    label: str
    source_page: int
    snippet: str | None


@dataclass(frozen=True)
class ManagerProfile:
    """Unified packet output consumed by the operator app and CLI."""

    packet_id: str
    documents: tuple[PacketDocumentProfile, ...]
    identity: Mapping[str, str]
    terms: Mapping[str, str]
    returns_metrics: Mapping[str, str]
    graphics_refs: tuple[str, ...]
    per_doc_standard_element_coverage: Mapping[str, tuple[ElementCoverage, ...]]
    flagged_non_standard_items: tuple[str, ...]
    scores: Mapping[str, float]
    lineage_refs: tuple[str, ...]
    reconciliation: CrossCheckReport
    graphics_artifacts: tuple[ExportArtifact, ...] = ()
    graphics_skipped: tuple[tuple[str, str], ...] = ()
    # Packet document order, then step order. Empty when every fee is a single rate,
    # which ``terms`` already carries in full.
    management_fee_steps: tuple[ManagementFeeStep, ...] = ()

    @property
    def escalations(self) -> tuple[str, ...]:
        """Field-level reconciliation reasons that need analyst triage."""

        return self.reconciliation.escalation_reasons


def ingest_packet(
    files: Sequence[PacketFile],
    *,
    extraction_service: ExtractionService | None = None,
    provider: ExtractionProvider | ExtractionService | None = None,
    standard_library: StandardElementLibrary,
    packet_id: str = "packet",
    tolerance_percent: float = 5.0,
) -> ManagerProfile:
    """Extract a packet of documents and assemble one reconciled manager profile."""

    if not files:
        raise ValueError("packet must contain at least one file")
    _validate_unique_document_ids(files)
    if extraction_service is not None and provider is not None:
        raise TypeError("ingest_packet accepts extraction_service or provider, not both")
    service_source = extraction_service if extraction_service is not None else provider
    if service_source is None:
        raise TypeError("ingest_packet requires extraction_service or provider")
    service = ensure_extraction_service(service_source)

    document_profiles: list[PacketDocumentProfile] = []
    for packet_file in files:
        extraction = service.extract(packet_file.document_id, packet_file.content)
        validate_extracted_document_result(extraction)
        document_type = _classify_packet_document(
            packet_file=packet_file,
            extraction=extraction,
            standard_library=standard_library,
        )
        coverage = _evaluate_coverage(
            document_type=document_type,
            extraction=extraction,
            standard_library=standard_library,
        )
        document_profiles.append(
            PacketDocumentProfile(
                document_id=packet_file.document_id,
                filename=packet_file.filename,
                document_type=document_type,
                extraction=extraction,
                standard_element_coverage=coverage,
                lineage_refs=_lineage_refs(extraction),
            )
        )

    extractions = tuple(document.extraction for document in document_profiles)
    reconciliation = cross_check_extraction_results(
        extractions,
        tolerance_percent=tolerance_percent,
    )
    graphics = _graphics_manifest(files)
    return ManagerProfile(
        packet_id=packet_id,
        documents=tuple(document_profiles),
        identity=MappingProxyType(_collect_fields(extractions, prefix="identity.")),
        terms=MappingProxyType(_collect_fields(extractions, prefix="terms.")),
        returns_metrics=MappingProxyType(_collect_fields(extractions, prefix="performance.")),
        graphics_refs=tuple(entry.item_ref for entry in graphics.artifacts),
        per_doc_standard_element_coverage=MappingProxyType(
            {
                document.document_id: document.standard_element_coverage
                for document in document_profiles
            }
        ),
        flagged_non_standard_items=_flagged_non_standard_items(document_profiles),
        scores=MappingProxyType(_scores(extractions)),
        lineage_refs=tuple(
            lineage_ref for document in document_profiles for lineage_ref in document.lineage_refs
        ),
        reconciliation=reconciliation,
        graphics_artifacts=tuple(entry.artifact for entry in graphics.artifacts),
        graphics_skipped=tuple((entry.item_ref, entry.reason_code) for entry in graphics.skipped),
        management_fee_steps=_collect_management_fee_steps(extractions),
    )


def _classify_packet_document(
    *,
    packet_file: PacketFile,
    extraction: ExtractedDocumentResult,
    standard_library: StandardElementLibrary,
) -> str:
    content = _classification_content(packet_file=packet_file, extraction=extraction)
    document_type = classify_doc_type(content, standard_library=standard_library)
    if document_type is DocumentType.UNKNOWN:
        return _library_doc_type_from_content(content, standard_library=standard_library)
    return document_type.value


def _classification_content(
    *,
    packet_file: PacketFile,
    extraction: ExtractedDocumentResult,
) -> tuple[str, ...]:
    field_values = tuple(str(field.value) for field in extraction.fields)
    filename = (packet_file.filename,) if packet_file.filename else ()
    visible = _visible_packet_text(packet_file)
    if visible is not None:
        # PDF/PPTX: use extractor-visible text only; never raw bytes (hidden metadata).
        return (visible, *field_values, *filename)
    content = packet_file.content.decode("utf-8", errors="ignore")
    return (content, *field_values, *filename)


def _visible_packet_text(packet_file: PacketFile) -> str | None:
    filename = (packet_file.filename or "").casefold()
    if filename.endswith(".pdf"):
        from inv_man_intake.extraction.service import visible_text_from_pdf

        return visible_text_from_pdf(packet_file.content)
    if filename.endswith(".pptx"):
        from inv_man_intake.extraction.service import visible_text_from_pptx

        return visible_text_from_pptx(packet_file.content)
    return None


def _library_doc_type_from_content(
    content: Sequence[str],
    *,
    standard_library: StandardElementLibrary,
) -> str:
    normalized = "\n".join(content).casefold()
    for doc_type in standard_library.doc_types():
        variants = {
            doc_type.casefold(),
            doc_type.casefold().replace("_", " "),
            doc_type.casefold().replace("_", "-"),
        }
        if any(contains_delimited_term(normalized, variant) for variant in variants):
            return doc_type
    return DocumentType.UNKNOWN.value


def _evaluate_coverage(
    *,
    document_type: str,
    extraction: ExtractedDocumentResult,
    standard_library: StandardElementLibrary,
) -> tuple[ElementCoverage, ...]:
    if document_type not in standard_library.doc_types():
        return ()
    extracted = {
        "fields": {field.key for field in extraction.fields},
        "values": {field.key: _coverage_value(field.value) for field in extraction.fields},
    }
    return standard_library.evaluate_coverage(document_type, extracted)


_NUMERIC_VALUE_RE = re.compile(
    r"^\s*[$€£]?\s*([+-]?(?:\d+(?:,\d{3})*|\d*)(?:\.\d+)?)\s*([%kmb])?\s*$",
    re.IGNORECASE,
)


def _coverage_value(value: str) -> str | float:
    match = _NUMERIC_VALUE_RE.match(value)
    if match is None:
        return value
    number_text = match.group(1)
    if not number_text or number_text in {"+", "-", "."}:
        return value
    numeric = float(number_text.replace(",", ""))
    suffix = (match.group(2) or "").casefold()
    multipliers = {"k": 1_000.0, "m": 1_000_000.0, "b": 1_000_000_000.0}
    if suffix in multipliers:
        numeric *= multipliers[suffix]
    return numeric


def _collect_fields(
    results: Sequence[ExtractedDocumentResult],
    *,
    prefix: str,
) -> dict[str, str]:
    collected: dict[str, str] = {}
    for result in results:
        for field in result.fields:
            if field.key.startswith(prefix):
                collected.setdefault(field.key, field.value)
    return collected


def _collect_management_fee_steps(
    results: Sequence[ExtractedDocumentResult],
) -> tuple[ManagementFeeStep, ...]:
    collected: list[ManagementFeeStep] = []
    for result in results:
        steps: dict[str, ManagementFeeStep] = {}
        for field in result.fields:
            schedule_step = management_fee_schedule_step(field)
            if schedule_step is None:
                continue
            step, label = schedule_step
            steps.setdefault(
                management_fee_dedup_key(field),
                ManagementFeeStep(
                    document_id=field.source_doc_id,
                    step=step,
                    rate=field.value,
                    label=label,
                    source_page=field.source_page,
                    snippet=field.snippet,
                ),
            )
        collected.extend(sorted(steps.values(), key=lambda item: item.step))
    return tuple(collected)


def _graphics_manifest(files: Sequence[PacketFile]) -> ExportManifest:
    """Export real image bytes for the packet instead of placeholder ref strings.

    Isolate each document so one decode/export failure cannot abort the whole packet.
    """

    manifests: list[ExportManifest] = []
    for packet_file in files:
        try:
            manifests.append(
                export_document_images(
                    source_doc_id=packet_file.document_id,
                    file_name=packet_file.filename,
                    content=packet_file.content,
                )
            )
        except Exception:
            manifests.append(
                ExportManifest(
                    artifacts=(),
                    skipped=(
                        ManifestSkip(
                            item_ref=f"{packet_file.document_id}:image:0",
                            reason_code="unsupported_encoding",
                        ),
                    ),
                )
            )
    return merge_manifests(manifests)


def _flagged_non_standard_items(
    documents: Sequence[PacketDocumentProfile],
) -> tuple[str, ...]:
    flags: list[str] = []
    for document in documents:
        for coverage in document.standard_element_coverage:
            if coverage.mandatory and not coverage.detected:
                flags.append(f"{document.document_id}:{coverage.key}:missing_mandatory")
            if coverage.standardness != "unknown":
                flags.append(f"{document.document_id}:{coverage.key}:{coverage.standardness}")
    return tuple(flags)


def _scores(results: Sequence[ExtractedDocumentResult]) -> dict[str, float]:
    fields = [field for result in results for field in result.fields]
    if not fields:
        return {"extraction_confidence": 0.0}
    return {
        "extraction_confidence": sum(field.confidence for field in fields) / len(fields),
    }


def _lineage_refs(extraction: ExtractedDocumentResult) -> tuple[str, ...]:
    return tuple(
        f"{field.source_doc_id}:{field.key}:p{field.source_page}:{field.method}"
        for field in extraction.fields
    )


def _validate_unique_document_ids(files: Sequence[PacketFile]) -> None:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for packet_file in files:
        if packet_file.document_id in seen:
            duplicates.add(packet_file.document_id)
        seen.add(packet_file.document_id)
    if duplicates:
        raise ValueError(
            "packet document_id values must be unique: " + ", ".join(sorted(duplicates))
        )
