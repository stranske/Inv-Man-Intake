"""Headless intake run entry point: ``package -> run.json + named artifacts``.

This module exposes :func:`run_pipeline`, the reusable core that executes the
deterministic intake -> extraction -> thresholds -> performance -> queue ->
scoring path for an arbitrary intake bundle. It writes ``run.json``,
``metadata.json``, ``threshold-summary.json``, ``explainability.json``,
``validation-queue.json``, ``facts.json``, ``visual-artifacts.json``, standalone
``evidence-<sha256>.json`` files (``evidence-object/v1``), the primary document at
``source/<primary_file_name>``, and ``manifest.json`` into an operator-supplied output directory.

The orchestration itself lives in :func:`inv_man_intake.v1_smoke._run_pipeline_core`,
which the acceptance smoke (``run_v1_smoke_pipeline``) also delegates to, so the
operator CLI and the smoke test share one code path.

Privacy / data-zone note: the deterministic core (intake,
``PdfPrimaryExtractionProvider``, thresholds, scoring) has zero data egress and
may run on real proprietary packages locally. ``run.json`` is a full per-run
artifact carrying field values, so it is written only to the operator-supplied
``output_dir`` and is never emitted to the fleet telemetry NDJSON sink, which
enforces its own redaction denylist.
"""

from __future__ import annotations

import hashlib
import json
import platform
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, cast

from inv_man_intake.data.models import Document
from inv_man_intake.docproc.review_returns import (
    extract_pdf_page_texts,
    read_annual_return_table,
    read_monthly_return_table,
)
from inv_man_intake.emit.evidence_objects import (
    build_evidence_objects,
    evidence_object_filename,
)
from inv_man_intake.emit.fact_file import (
    MANAGEMENT_FEE_FIELD_KEY,
    MANAGEMENT_FEE_NO_PERCENT_WARNING,
    PERIOD_RETURN_BASIS_OR_CURRENCY_WARNING,
    PERIOD_RETURN_ONTOLOGY_KEY,
    FeeEvidenceLookupKey,
    build_fact_file,
    build_management_fee_fact,
    build_period_return_facts,
    fee_evidence_lookup_key,
    management_fee_variable_id,
    normalize_evidence_excerpt,
    parse_percent_rate,
)
from inv_man_intake.emit.identity_map import IdentityResolver, filter_identity_map_to_native_id
from inv_man_intake.emit.identity_refs import entity_identity_refs
from inv_man_intake.extraction.confidence import ThresholdDecision, load_threshold_config
from inv_man_intake.extraction.providers.base import ExtractedField, SnippetMetadata, SourceLocation
from inv_man_intake.extraction.providers.primary import management_fee_schedule_step
from inv_man_intake.images.service import ClassifiedVisualArtifact
from inv_man_intake.intake.integration import IntakeRegistrationResult
from inv_man_intake.intake.models import IngestRecord
from inv_man_intake.observability.tracing import TraceContext
from inv_man_intake.run_manifest import MANIFEST_NAME, build_manifest
from inv_man_intake.scoring.contracts import ScoreResult
from inv_man_intake.scoring.weights import normalize_asset_class
from inv_man_intake.storage.document_store import DocumentStore
from inv_man_intake.v1_smoke import V1SmokeArtifacts, _pipeline_latency_ms, _run_pipeline_core
from inv_man_intake.workflow_validation import load_validation_queue, write_validation_queue

_ROOT_SPAN_NAME = "v1_acceptance.intake_register"

ARTIFACT_RUN = "run.json"
ARTIFACT_METADATA = "metadata.json"
ARTIFACT_THRESHOLD = "threshold-summary.json"
ARTIFACT_EXPLAINABILITY = "explainability.json"
ARTIFACT_QUEUE = "validation-queue.json"
ARTIFACT_FACTS = "facts.json"
ARTIFACT_VISUALS = "visual-artifacts.json"
ARTIFACT_IDENTITY_MAP_MANAGER = "identity-map-manager.json"
ARTIFACT_IDENTITY_MAP_FUND = "identity-map-fund.json"
NAMED_JSON_ARTIFACTS: tuple[str, ...] = (
    ARTIFACT_RUN,
    ARTIFACT_METADATA,
    ARTIFACT_THRESHOLD,
    ARTIFACT_EXPLAINABILITY,
    ARTIFACT_QUEUE,
    ARTIFACT_FACTS,
    ARTIFACT_VISUALS,
)
SOURCE_DIR_NAME = "source"
ARTIFACT_MANIFEST = MANIFEST_NAME
_PERFORMANCE_REPORT_ROLE = "performance_report"
PERIOD_RETURN_TABLE_NOT_FOUND_WARNING = "facts:period_return:table_not_found"
DEFAULT_THRESHOLD_CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "extraction_thresholds.yaml"
)


@dataclass(frozen=True)
class RunResult:
    """Replayable per-run record produced by :func:`run_pipeline`.

    Every field is concretely typed (no bare ``object``) and JSON-serializable.
    :meth:`to_json` returns a plain ``dict`` whose deterministic on-disk form is
    produced with ``json.dumps(..., sort_keys=True)``.
    """

    run_id: str
    inputs: dict[str, Any]
    fields: list[dict[str, Any]]
    confidence_state: dict[str, Any]
    escalation_state: dict[str, Any]
    final_score: float | None
    explainability: dict[str, Any]
    warnings: list[str]
    latency_ms: int | None
    provenance: dict[str, Any]
    trace_refs: list[str]
    artifact_refs: list[str]
    manifest: str
    evidence_objects: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    facts: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    performance: dict[str, Any] = field(default_factory=dict)
    documents: list[dict[str, Any]] = field(default_factory=list)
    reconciliation: dict[str, Any] = field(default_factory=dict)
    visual_artifacts: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    manager_identity_ref: str = ""
    fund_identity_ref: str = ""
    identity_maps: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def visual_artifacts_payload(self) -> dict[str, Any]:
        return {"count": len(self.visual_artifacts), "artifacts": list(self.visual_artifacts)}

    def to_json(self) -> dict[str, Any]:
        """Return the run record as a JSON-serializable dictionary."""

        firm_id = self.inputs["firm_id"]
        fund_id = self.inputs["fund_id"]
        if self.manager_identity_ref and self.fund_identity_ref:
            identity_refs = [self.manager_identity_ref, self.fund_identity_ref]
        elif len(self.identity_maps) == 2:
            resolver = IdentityResolver.from_maps(self.identity_maps[0], self.identity_maps[1])
            identity_refs = list(entity_identity_refs(firm_id, fund_id, resolver=resolver))
        else:
            identity_refs = list(entity_identity_refs(firm_id, fund_id))
        asset_class = next(
            (field["value"] for field in self.fields if field["key"] == "strategy.asset_class"),
            None,
        )
        if isinstance(asset_class, str):
            try:
                strategy = normalize_asset_class(asset_class)
            except ValueError:
                pass  # Only registry-backed strategies are canonical.
            else:
                identity_refs.append(f"strategy:{strategy}")

        return {
            "schema_version": "run-contract/v1",
            "repo": "stranske/Inv-Man-Intake",
            "tool": "inv-man-ingest",
            "run_id": self.run_id,
            "status": "partial" if self.final_score is None else "success",
            "github_issue": "stranske/Inv-Man-Intake#474",
            "actor": {
                "kind": "ci",
                "id": "inv-man-ingest-reference-run",
                "intent": "headless intake-to-score run",
            },
            "inputs": {
                **self.inputs,
                "validated": True,
                "refs": [f"ref:package:{self.inputs['package_id']}"],
            },
            "outputs": {
                "manifest_ref": self.manifest,
                "artifact_ids": [Path(ref).as_posix() for ref in self.artifact_refs],
                "summary": {
                    "final_score": self.final_score,
                    "escalation_reason": self.escalation_state["reason"],
                    "field_count": len(self.fields),
                },
            },
            "performance": self.performance,
            "documents": self.documents,
            "reconciliation": self.reconciliation,
            "visual_artifacts": self.visual_artifacts_payload(),
            "fields": self.fields,
            "confidence_state": self.confidence_state,
            "escalation_state": self.escalation_state,
            "final_score": self.final_score,
            "explainability": self.explainability,
            "warnings": [
                {"code": warning, "severity": "warning", "message": warning}
                for warning in self.warnings
            ],
            "evidence_refs": sorted(
                str(evidence["evidence_id"]) for evidence in self.evidence_objects
            ),
            "identity_refs": identity_refs,
            "latency_ms": self.latency_ms,
            "latency": {"wall_ms": self.latency_ms or 0},
            "provenance": self.provenance,
            "trace_refs": self.trace_refs,
            "artifact_refs": self.artifact_refs,
            "manifest": self.manifest,
        }


def run_pipeline(
    bundle_path: Path,
    *,
    output_dir: Path,
    threshold_config_path: Path | None = None,
    operator_confirmation_path: Path | None = None,
    registry_db: Path | None = None,
    document_store_root: Path | None = None,
) -> RunResult:
    """Run the intake pipeline for ``bundle_path`` and write artifacts to ``output_dir``.

    Returns the :class:`RunResult` and writes the artifacts listed in the module
    docstring to ``output_dir`` (created if missing). Reusing an output directory
    with saved queue review progress is rejected before any artifacts are changed.

    ``registry_db`` and ``document_store_root`` select durable mode and must be
    given together: the run registers documents in that on-disk SQLite registry
    and filesystem document store, and writes every extracted field to its
    ``extracted_fields`` table, so document versions and field provenance
    accumulate across runs. Without them the run uses an in-memory registry.

    Raises:
        ValueError: The bundle is malformed, declares no usable ``package_id``,
            or is rejected by intake validation.
        OSError: The bundle or output artifact paths cannot be read or written.
    """

    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    if not isinstance(bundle, dict):
        raise ValueError("intake bundle root must be a JSON object")
    package_id = bundle.get("package_id")
    if not isinstance(package_id, str) or not package_id.strip():
        raise ValueError("intake bundle must declare a non-empty string package_id")

    queue_path = output_dir / ARTIFACT_QUEUE
    if queue_path.exists() and any(
        item.state != "pending_triage" or item.owner_id is not None or item.events
        for item in load_validation_queue(queue_path)
    ):
        raise ValueError(
            "output directory contains saved queue review progress; use a new --out directory"
        )

    if (registry_db is None) != (document_store_root is None):
        raise ValueError("registry_db and document_store_root must be supplied together")

    resolved_threshold_path = threshold_config_path or DEFAULT_THRESHOLD_CONFIG_PATH
    bundle_bytes = bundle_path.read_bytes()
    file_bytes = _bundle_file_bytes(bundle=bundle, bundle_root=bundle_path.parent)
    _validate_distinct_bundle_basenames(file_bytes)
    operator_confirmation_bytes: bytes | None = None
    if operator_confirmation_path is not None:
        if not operator_confirmation_path.is_file():
            raise FileNotFoundError(
                f"operator confirmation not found: {operator_confirmation_path}"
            )
        operator_confirmation_bytes = operator_confirmation_path.read_bytes()
    derived_run_id = derive_run_id(
        bundle_bytes=bundle_bytes,
        file_bytes=file_bytes,
        threshold_config_bytes=resolved_threshold_path.read_bytes(),
        package_id=package_id,
        operator_decision_bytes=operator_confirmation_bytes,
    )

    threshold_config = load_threshold_config(resolved_threshold_path)
    artifacts = _run_pipeline_core(
        fixture_root=bundle_path.parent,
        intake_bundle_file=bundle_path.name,
        package_id=package_id,
        threshold_config=threshold_config,
        content_root=bundle_path.parent,
        allow_remote_tracing=False,
        operator_confirmation_path=operator_confirmation_path,
        operator_confirmation_bytes=operator_confirmation_bytes,
        registry_db=registry_db,
        document_store_root=document_store_root,
    )
    raw_files = bundle.get("files")
    bundle_files = (
        [entry for entry in raw_files if isinstance(entry, dict)]
        if isinstance(raw_files, list)
        else []
    )
    try:
        result = _build_run_result(artifacts, run_id=derived_run_id)
        result = _with_performance_report_return_facts(
            result=result,
            artifacts=artifacts,
            bundle_files=bundle_files,
        )
        _write_run_artifacts(
            result=result,
            artifacts=artifacts,
            output_dir=output_dir,
            bundle_files=bundle_files,
        )
    finally:
        if artifacts.registry_connection is not None:
            artifacts.registry_connection.close()
    return result


def _length_prefixed_digest_part(hasher: hashlib._Hash, data: bytes) -> None:
    hasher.update(struct.pack(">Q", len(data)))
    hasher.update(data)


def derive_run_id(
    *,
    bundle_bytes: bytes,
    file_bytes: list[tuple[str, bytes]],
    threshold_config_bytes: bytes,
    package_id: str,
    operator_decision_bytes: bytes | None = None,
) -> str:
    """Return a deterministic ``run_`` id from intake inputs (never filesystem paths)."""

    hasher = hashlib.sha256()
    _length_prefixed_digest_part(hasher, package_id.encode("utf-8"))
    _length_prefixed_digest_part(hasher, bundle_bytes)
    for name, content in sorted(file_bytes, key=lambda item: item[0]):
        _length_prefixed_digest_part(hasher, name.encode("utf-8"))
        _length_prefixed_digest_part(hasher, content)
    _length_prefixed_digest_part(hasher, threshold_config_bytes)
    if operator_decision_bytes is not None:
        _length_prefixed_digest_part(hasher, operator_decision_bytes)
    return f"run_{hasher.hexdigest()[:32]}"


def _bundle_file_bytes(*, bundle: dict[str, Any], bundle_root: Path) -> list[tuple[str, bytes]]:
    files_field = bundle.get("files")
    if not isinstance(files_field, list):
        return []
    file_bytes: list[tuple[str, bytes]] = []
    for entry in files_field:
        if not isinstance(entry, dict):
            continue
        file_name = entry.get("file_name")
        if not isinstance(file_name, str) or not file_name:
            continue
        file_bytes.append((file_name, (bundle_root / file_name).read_bytes()))
    return file_bytes


def _validate_distinct_bundle_basenames(file_bytes: Sequence[tuple[str, bytes]]) -> None:
    seen_by_basename: dict[str, tuple[str, str]] = {}
    for file_name, content in file_bytes:
        basename = Path(file_name.strip()).name
        if not basename:
            continue
        digest = hashlib.sha256(content).hexdigest()
        existing = seen_by_basename.get(basename.casefold())
        if existing is not None and existing[1] != digest:
            raise ValueError(
                f"bundle contains distinct documents sharing source basename {basename!r}: "
                f"{existing[0]!r} and {file_name!r}"
            )
        seen_by_basename.setdefault(basename.casefold(), (file_name, digest))


def _document_content_hashes(
    repository: Any,
    fields: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for extracted_field in fields:
        source_doc_id = extracted_field.get("source_doc_id")
        if not isinstance(source_doc_id, str) or not source_doc_id.strip():
            continue
        if source_doc_id in hashes:
            continue
        document = repository.get_document(source_doc_id)
        if document is None:
            raise ValueError(f"extracted field references unknown document {source_doc_id!r}")
        hashes[source_doc_id] = document.file_hash
    return hashes


def _management_fee_variable_ids(
    *,
    fee_fields: Sequence[Mapping[str, Any]],
    repository: Any,
    entity_ref: str,
) -> dict[FeeEvidenceLookupKey, str]:
    variable_ids: dict[FeeEvidenceLookupKey, str] = {}
    for fee_field in fee_fields:
        raw_value = fee_field.get("value")
        if not isinstance(raw_value, str) or parse_percent_rate(raw_value) is None:
            continue
        lookup_key = fee_evidence_lookup_key(fee_field)
        if lookup_key is None:
            continue
        fee_doc = repository.get_document(fee_field["source_doc_id"])
        if fee_doc is None:
            continue
        step_value = fee_field.get("step")
        step = (
            step_value
            if isinstance(step_value, int) and not isinstance(step_value, bool) and step_value >= 0
            else None
        )
        variable_ids[lookup_key] = management_fee_variable_id(
            entity_ref=entity_ref,
            file_hash=fee_doc.file_hash,
            step=step,
        )
    return variable_ids


def _build_run_result(artifacts: V1SmokeArtifacts, *, run_id: str) -> RunResult:
    record = cast(IngestRecord, artifacts.record)
    identity_resolver, manager_map, fund_map = IdentityResolver.from_repository(
        artifacts.core_repository,
        published_at=record.created_at,
    )
    manager_identity_ref, fund_identity_ref = identity_resolver.entity_refs(
        record.firm_id,
        record.fund_id,
    )
    scoped_manager_map = filter_identity_map_to_native_id(
        manager_map,
        native_key="firm_id",
        native_id=record.firm_id,
    )
    scoped_fund_map = filter_identity_map_to_native_id(
        fund_map,
        native_key="fund_id",
        native_id=record.fund_id,
    )
    score = cast(ScoreResult | None, artifacts.score)
    decision = cast(ThresholdDecision, artifacts.threshold_decision)
    trace_context = cast(TraceContext, artifacts.trace_context)
    registration = cast(IntakeRegistrationResult, artifacts.registration)
    extraction = artifacts.extraction_with_thresholds

    fields = [_extracted_field_dict(field) for field in extraction.fields]
    evidence_field_sources = [
        *fields,
        *(
            _extracted_field_dict(field)
            for result in artifacts.primary_extractions[1:]
            for field in result.fields
        ),
    ]
    fee_fields = [item for item in fields if item["key"] == MANAGEMENT_FEE_FIELD_KEY]
    fee_variable_ids = _management_fee_variable_ids(
        fee_fields=fee_fields,
        repository=artifacts.core_repository,
        entity_ref=fund_identity_ref,
    )
    document_hashes = _document_content_hashes(
        artifacts.core_repository,
        evidence_field_sources,
    )
    evidence = {
        field["key"]: {
            "source_doc_id": field["source_doc_id"],
            "source_page": field["source_page"],
            "confidence": field["confidence"],
            "method": field["method"],
            "location": field.get("location"),
            "snippet": field.get("snippet"),
            "snippet_metadata": field.get("snippet_metadata"),
        }
        for field in fields
    }
    # Evidence objects cover every extracted primary, not only the scoring anchor.
    evidence_objects = tuple(
        build_evidence_objects(
            evidence_field_sources,
            document_hashes=document_hashes,
            fee_variable_ids=fee_variable_ids or None,
        )
    )
    evidence_files = [evidence_object_filename(item) for item in evidence_objects]
    explainability: dict[str, Any] = dict(artifacts.formatted_explainability)
    if score is not None and artifacts.operator_confirmation is not None:
        confirmation = artifacts.operator_confirmation
        confirmation_payload: dict[str, Any] = {
            "reviewer": confirmation.reviewer,
            "decided_at": confirmation.decided_at,
            "evidence_hash": confirmation.evidence_hash,
            "source_path": confirmation.source_path,
        }
        if confirmation.note is not None:
            confirmation_payload["note"] = confirmation.note
        explainability["operator_confirmation"] = confirmation_payload
        if artifacts.normalized is not None and artifacts.normalized.missing_months:
            confirmed_missing = [month.isoformat() for month in artifacts.normalized.missing_months]
            explainability["confirmed_missing_months"] = confirmed_missing

    performance = dict(artifacts.performance)
    if artifacts.normalized is not None and artifacts.performance_workbook is not None:
        for series in (artifacts.normalized.quarterly, artifacts.normalized.annual):
            if series is not None:
                performance[series.frequency] = [
                    {
                        "as_of": point.as_of.isoformat(),
                        "value": point.value,
                        "source_file_name": artifacts.performance_workbook.file_name,
                    }
                    for point in series.points
                ]
    warnings = (
        _collect_warnings(registration=registration, decision=decision)
        + list(artifacts.visual_warnings)
        + (["performance:unavailable"] if performance["monthly"] is None else [])
        + (["scoring:unavailable", "run:final_score:missing"] if score is None else [])
    )
    if artifacts.operator_confirmation_rejection is not None:
        warnings.append(
            f"operator_confirmation:rejected:{artifacts.operator_confirmation_rejection}"
        )
    if (
        score is not None
        and artifacts.operator_confirmation is not None
        and artifacts.normalized is not None
        and artifacts.normalized.missing_months
    ):
        warnings.append(
            "performance:confirmed_missing_months:"
            + ",".join(month.isoformat() for month in artifacts.normalized.missing_months)
        )

    facts: list[dict[str, Any]] = []
    if fee_fields:
        primary_doc = artifacts.core_repository.get_document(extraction.source_doc_id)
        if primary_doc is not None:
            fund_entity_ref = fund_identity_ref
            for fee_field in sorted(
                fee_fields,
                key=lambda item: (
                    item.get("step") is None,
                    -1 if item.get("step") is None else int(item["step"]),
                ),
            ):
                lookup_key = fee_evidence_lookup_key(fee_field)
                evidence_fact_ref = fee_field["key"]
                if lookup_key is not None:
                    bound_variable_id = fee_variable_ids.get(lookup_key)
                    if bound_variable_id is not None:
                        evidence_fact_ref = bound_variable_id
                fee_excerpt = normalize_evidence_excerpt(fee_field.get("snippet"))
                fee_evidence = next(
                    (
                        item
                        for item in evidence_objects
                        if item.get("fact_ref") == evidence_fact_ref
                        and item.get("source_id") == primary_doc.file_hash
                        and item.get("excerpt") == fee_excerpt
                    ),
                    None,
                )
                if fee_evidence is None:
                    continue
                fee_fact = build_management_fee_fact(
                    field=fee_field,
                    evidence=fee_evidence,
                    entity_ref=fund_entity_ref,
                    as_of=primary_doc.version_date,
                    file_hash=primary_doc.file_hash,
                    file_name=primary_doc.file_name,
                )
                if fee_fact is None:
                    warnings.append(MANAGEMENT_FEE_NO_PERCENT_WARNING)
                else:
                    facts.append(fee_fact)

    if (
        performance.get("monthly") is not None
        and artifacts.performance_workbook is not None
        and artifacts.normalized is not None
    ):
        metadata = artifacts.performance_workbook_monthly_metadata or {}
        period_points = []
        for point in artifacts.normalized.monthly.points:
            row_meta = metadata.get(point.as_of.isoformat(), {})
            period_points.append(
                {
                    "period_end": point.as_of.isoformat(),
                    "value": point.value,
                    "sheet": row_meta.get("sheet"),
                    "row": row_meta.get("row"),
                    "return_basis": row_meta.get("return_basis"),
                    "currency": row_meta.get("currency"),
                }
            )
        fund_entity_ref = fund_identity_ref
        workbook_doc = artifacts.performance_workbook
        return_facts = build_period_return_facts(
            points=period_points,
            entity_ref=fund_entity_ref,
            file_hash=workbook_doc.file_hash,
            file_name=workbook_doc.file_name,
        )
        if period_points and not return_facts:
            warnings.append(PERIOD_RETURN_BASIS_OR_CURRENCY_WARNING)
        facts.extend(return_facts)

    # Mirror every hashed on-disk artifact in manifest.json (facts, source copy,
    # etc.) except manifest.json itself; see docs/contracts/run-contract-v1.md.
    late_artifact_refs = [
        ARTIFACT_FACTS,
        ARTIFACT_VISUALS,
        ARTIFACT_IDENTITY_MAP_MANAGER,
        ARTIFACT_IDENTITY_MAP_FUND,
    ]
    primary_doc = artifacts.core_repository.get_document(extraction.source_doc_id)
    if primary_doc is not None:
        late_artifact_refs.append(f"{SOURCE_DIR_NAME}/{Path(primary_doc.file_name).name}")
    performance_workbook_doc = artifacts.performance_workbook
    if performance_workbook_doc is not None and any(
        fact.get("ontology_key") == PERIOD_RETURN_ONTOLOGY_KEY for fact in facts
    ):
        workbook_ref = f"{SOURCE_DIR_NAME}/{Path(performance_workbook_doc.file_name).name}"
        # A case-variant of the primary doc is not written separately.
        if workbook_ref.casefold() not in {ref.casefold() for ref in late_artifact_refs}:
            late_artifact_refs.append(workbook_ref)

    return RunResult(
        run_id=run_id,
        inputs={
            "package_id": record.package_id,
            "firm_id": record.firm_id,
            "fund_id": record.fund_id,
            "file_count": record.file_count,
            "status": record.status,
            "document_ids": list(record.document_ids),
        },
        fields=fields,
        confidence_state={
            "key_field_coverage_ratio": decision.key_field_coverage_ratio,
            "auto_pass_document": decision.auto_pass_document,
            "auto_accept_fields": list(decision.auto_accept_fields),
        },
        escalation_state={
            "escalate": decision.escalate,
            "reason": decision.escalation_reason or "none",
            "auto_pass_document": decision.auto_pass_document,
        },
        final_score=score.final_score if score is not None else None,
        explainability=explainability,
        warnings=warnings,
        latency_ms=_pipeline_latency_ms(sink=artifacts.sink, root_span_name=_ROOT_SPAN_NAME),
        provenance={
            "tool_version": _tool_version(),
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "tool": "inv-man-ingest",
            "provider": extraction.provider_name,
            "evidence": evidence,
        },
        trace_refs=[f"trace:{trace_context.trace_id}"],
        artifact_refs=[
            ARTIFACT_RUN,
            ARTIFACT_METADATA,
            ARTIFACT_THRESHOLD,
            ARTIFACT_EXPLAINABILITY,
            ARTIFACT_QUEUE,
            *evidence_files,
            *late_artifact_refs,
        ],
        manifest=f"artifact:{ARTIFACT_MANIFEST}",
        evidence_objects=evidence_objects,
        facts=tuple(facts),
        performance=performance,
        documents=[
            {
                "document_id": disposition.document_id,
                "file_name": disposition.file_name,
                "disposition": disposition.to_json(),
            }
            for disposition in artifacts.document_dispositions
        ],
        reconciliation=dict(artifacts.reconciliation or {}),
        visual_artifacts=tuple(
            _visual_artifact_payload(item) for item in artifacts.visual_artifacts
        ),
        manager_identity_ref=manager_identity_ref,
        fund_identity_ref=fund_identity_ref,
        identity_maps=(scoped_manager_map, scoped_fund_map),
    )


def _with_performance_report_return_facts(
    *,
    result: RunResult,
    artifacts: V1SmokeArtifacts,
    bundle_files: Sequence[dict[str, Any]],
) -> RunResult:
    if any(fact.get("ontology_key") == PERIOD_RETURN_ONTOLOGY_KEY for fact in result.facts):
        return result

    report_entries = _performance_report_pdf_entries(
        artifacts=artifacts,
        bundle_files=bundle_files,
    )
    if not report_entries:
        return result

    record = cast(IngestRecord, artifacts.record)
    if result.fund_identity_ref:
        fund_entity_ref = result.fund_identity_ref
    elif len(result.identity_maps) == 2:
        fund_entity_ref = IdentityResolver.from_maps(
            result.identity_maps[0],
            result.identity_maps[1],
        ).fund_ref(record.fund_id)
    else:
        fund_entity_ref = entity_identity_refs(record.firm_id, record.fund_id)[1]
    pdf_return_points: list[dict[str, Any]] = []
    pdf_warnings: list[str] = []
    # Only the first case-variant spelling is written to disk (see
    # _copy_source_document), so record only that spelling in artifact_refs.
    seen_refs = {ref.casefold() for ref in result.artifact_refs}
    added_source_refs: list[str] = []
    configured_reports: list[tuple[Document, str, str, Any]] = []
    selected_frequency: str | None = None

    for report_doc, entry in report_entries:
        source_ref = f"{SOURCE_DIR_NAME}/{Path(report_doc.file_name).name}"
        if source_ref.casefold() not in seen_refs:
            seen_refs.add(source_ref.casefold())
            added_source_refs.append(source_ref)

        return_row = entry.get("return_row")
        return_column = entry.get("return_column")
        if (
            not isinstance(return_row, str)
            or not return_row.strip()
            or not isinstance(return_column, str)
            or not return_column.strip()
        ):
            pdf_warnings.append(f"{PERIOD_RETURN_TABLE_NOT_FOUND_WARNING}:{report_doc.file_name}")
            continue

        raw_frequency = entry.get("return_frequency", "M")
        frequency = raw_frequency.strip().upper() if isinstance(raw_frequency, str) else None
        if frequency not in ("M", "A"):
            raise ValueError(
                f"unsupported return_frequency {raw_frequency!r} for {report_doc.file_name}"
            )
        if selected_frequency is not None and frequency != selected_frequency:
            raise ValueError("performance_report bundle may not mix return frequencies")
        selected_frequency = frequency
        configured_reports.append((report_doc, return_row, return_column, entry.get("currency")))

    read_return_table = (
        read_annual_return_table if selected_frequency == "A" else read_monthly_return_table
    )
    for report_doc, return_row, return_column, currency in configured_reports:
        pdf_bytes = _primary_document_bytes(
            document=report_doc,
            document_store=artifacts.document_store,
        )
        page_texts = extract_pdf_page_texts(pdf_bytes)
        observation = read_return_table(
            page_texts,
            row_label=return_row,
            column_label=return_column,
        )
        if observation is None:
            pdf_warnings.append(f"{PERIOD_RETURN_TABLE_NOT_FOUND_WARNING}:{report_doc.file_name}")
            continue
        pdf_return_points.append(
            {
                "period_end": observation.period_end,
                "as_reported_value": observation.as_reported_value,
                "page": observation.page_index,
                "return_basis": observation.return_basis,
                "currency": currency,
                "excerpt": observation.excerpt,
                "file_hash": report_doc.file_hash,
                "file_name": report_doc.file_name,
            }
        )

    pdf_return_facts: list[dict[str, Any]] = []
    if pdf_return_points and selected_frequency is not None:
        pdf_return_facts = build_period_return_facts(
            points=pdf_return_points,
            entity_ref=fund_entity_ref,
            frequency=selected_frequency,
        )
        if not pdf_return_facts:
            pdf_warnings.append(PERIOD_RETURN_BASIS_OR_CURRENCY_WARNING)

    return replace(
        result,
        facts=(*result.facts, *pdf_return_facts),
        warnings=[*result.warnings, *pdf_warnings],
        artifact_refs=[*result.artifact_refs, *added_source_refs],
    )


def _visual_artifact_payload(item: ClassifiedVisualArtifact) -> dict[str, Any]:
    artifact = item.artifact
    classification = item.classification
    return {
        "artifact_id": artifact.artifact_id,
        "source_doc_id": artifact.source.source_doc_id,
        "source_page": artifact.source.page_number,
        "source_slide": artifact.source.slide_number,
        "source_ref": artifact.source.source_ref,
        "sha256": artifact.sha256,
        "mime_type": artifact.mime_type,
        "byte_size": artifact.byte_size,
        "unsupported_reason": artifact.unsupported_reason,
        "label": classification.label,
        "confidence": classification.confidence,
        "reason_codes": list(classification.reason_codes),
        "rationale": classification.rationale,
    }


def _extracted_field_dict(field: ExtractedField) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "key": field.key,
        "value": field.value,
        "confidence": field.confidence,
        "source_doc_id": field.source_doc_id,
        "source_page": field.source_page,
        "method": field.method,
        "location": _source_location_payload(field.location),
        "snippet": field.snippet,
        "snippet_metadata": _snippet_metadata_payload(field.snippet_metadata),
    }
    step_info = management_fee_schedule_step(field)
    if step_info is not None:
        payload["step"] = step_info[0]
        payload["step_label"] = step_info[1]
    return payload


def _source_location_payload(location: SourceLocation | None) -> dict[str, object] | None:
    if location is None:
        return None
    return {
        "source_doc_id": location.source_doc_id,
        "source_page": location.source_page,
        "bbox": list(location.bbox) if location.bbox is not None else None,
        "table_index": location.table_index,
        "image_index": location.image_index,
    }


def _snippet_metadata_payload(metadata: SnippetMetadata | None) -> dict[str, object] | None:
    if metadata is None:
        return None
    return {
        "kind": metadata.kind,
        "char_start": metadata.char_start,
        "char_end": metadata.char_end,
    }


def _collect_warnings(
    *,
    registration: IntakeRegistrationResult,
    decision: ThresholdDecision,
) -> list[str]:
    warnings = [f"intake:{issue.code}" for issue in registration.warnings]
    if decision.escalate and decision.escalation_reason:
        warnings.append(f"threshold:{decision.escalation_reason}")
    return sorted(warnings)


def _tool_version() -> str:
    try:
        return version("inv-man-intake")
    except PackageNotFoundError:
        return "0.0+local"


def _build_metadata(artifacts: V1SmokeArtifacts) -> dict[str, Any]:
    record = cast(IngestRecord, artifacts.record)
    repository = artifacts.core_repository
    dispositions = {
        disposition.document_id: disposition.to_json()
        for disposition in artifacts.document_dispositions
    }
    documents: list[dict[str, Any]] = []
    for document_id in record.document_ids:
        document = repository.get_document(document_id)
        if document is None:
            documents.append(
                {"document_id": document_id, "disposition": dispositions.get(document_id)}
            )
            continue
        entry: dict[str, Any] = {
            "document_id": document_id,
            "file_name": document.file_name,
            "file_hash": document.file_hash,
            "fund_id": document.fund_id,
            "received_at": document.received_at,
            "source_channel": document.source_channel,
            "disposition": dispositions.get(document_id),
        }
        if document.source_ref is not None:
            entry["source_ref"] = document.source_ref
        if document.received_page_hint is not None:
            entry["received_page_hint"] = document.received_page_hint
        documents.append(entry)
    return {
        "package_id": record.package_id,
        "firm_id": record.firm_id,
        "fund_id": record.fund_id,
        "file_count": record.file_count,
        "status": record.status,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "documents": documents,
    }


def _build_threshold_summary(artifacts: V1SmokeArtifacts) -> dict[str, Any]:
    decision = cast(ThresholdDecision, artifacts.threshold_decision)
    extraction = artifacts.extraction_with_thresholds
    document_fields = {
        field.key: field.value
        for field in extraction.fields
        if field.key.startswith("confidence.document.")
    }
    return {
        "document": document_fields,
        "key_field_coverage_ratio": decision.key_field_coverage_ratio,
        "auto_pass_document": decision.auto_pass_document,
        "escalate": decision.escalate,
        "escalation_reason": decision.escalation_reason or "none",
        "auto_accept_fields": list(decision.auto_accept_fields),
    }


def _source_documents_to_copy(
    *,
    result: RunResult,
    artifacts: V1SmokeArtifacts,
    bundle_files: Sequence[dict[str, Any]] | None,
) -> list[Document]:
    documents: list[Document] = []
    primary_doc = artifacts.core_repository.get_document(
        artifacts.extraction_with_thresholds.source_doc_id
    )
    if primary_doc is not None:
        documents.append(primary_doc)

    workbook_doc = artifacts.performance_workbook
    has_workbook_return_facts = workbook_doc is not None and any(
        fact.get("ontology_key") == PERIOD_RETURN_ONTOLOGY_KEY
        and fact.get("document_id") == f"document:{workbook_doc.file_hash}"
        for fact in result.facts
    )
    if workbook_doc is not None and has_workbook_return_facts:
        documents.append(workbook_doc)

    if not has_workbook_return_facts:
        for report_doc, _ in _performance_report_pdf_entries(
            artifacts=artifacts,
            bundle_files=bundle_files,
        ):
            documents.append(report_doc)
    return documents


def _validate_source_document_basenames(documents: Sequence[Document]) -> None:
    seen_by_basename: dict[str, Document] = {}
    for doc in documents:
        safe_name = Path(doc.file_name).name
        if not safe_name:
            continue
        existing = seen_by_basename.get(safe_name.casefold())
        if existing is not None and existing.file_hash != doc.file_hash:
            raise ValueError(
                f"distinct source documents share basename {safe_name!r}: "
                f"{existing.file_name!r} and {doc.file_name!r}"
            )
        seen_by_basename.setdefault(safe_name.casefold(), doc)


def _write_run_artifacts(
    *,
    result: RunResult,
    artifacts: V1SmokeArtifacts,
    output_dir: Path,
    bundle_files: Sequence[dict[str, Any]] | None = None,
) -> None:
    source_documents = _source_documents_to_copy(
        result=result,
        artifacts=artifacts,
        bundle_files=bundle_files,
    )
    _validate_source_document_basenames(source_documents)

    output_dir.mkdir(parents=True, exist_ok=True)
    named_json_payloads: dict[str, dict[str, Any]] = {
        ARTIFACT_RUN: result.to_json(),
        ARTIFACT_METADATA: _build_metadata(artifacts),
        ARTIFACT_THRESHOLD: _build_threshold_summary(artifacts),
        ARTIFACT_EXPLAINABILITY: result.explainability,
        ARTIFACT_FACTS: build_fact_file(result.facts),
        ARTIFACT_VISUALS: result.visual_artifacts_payload(),
    }
    if result.identity_maps:
        manager_map, fund_map = result.identity_maps
        named_json_payloads[ARTIFACT_IDENTITY_MAP_MANAGER] = manager_map
        named_json_payloads[ARTIFACT_IDENTITY_MAP_FUND] = fund_map
    written: list[Path] = []
    artifact_names = [*NAMED_JSON_ARTIFACTS]
    if result.identity_maps:
        artifact_names.extend((ARTIFACT_IDENTITY_MAP_MANAGER, ARTIFACT_IDENTITY_MAP_FUND))
    for name in artifact_names:
        path = output_dir / name
        if name == ARTIFACT_QUEUE:
            write_validation_queue(path, artifacts.queue_items)
        else:
            _write_json(path, named_json_payloads[name])
        written.append(path)

    for evidence in result.evidence_objects:
        evidence_path = output_dir / evidence_object_filename(evidence)
        _write_json(evidence_path, evidence)
        written.append(evidence_path)

    written_source_hashes: dict[str, str] = {}

    def _copy_source_document(doc: Document) -> None:
        safe_name = Path(doc.file_name).name
        if not safe_name:
            return
        existing_hash = written_source_hashes.get(safe_name.casefold())
        if existing_hash is not None:
            if existing_hash != doc.file_hash:
                raise ValueError(
                    f"distinct source documents share basename {safe_name!r}: {doc.file_name!r}"
                )
            return
        doc_bytes = _primary_document_bytes(
            document=doc,
            document_store=artifacts.document_store,
        )
        doc_source_path = output_dir / SOURCE_DIR_NAME / safe_name
        doc_source_path.parent.mkdir(parents=True, exist_ok=True)
        doc_source_path.write_bytes(doc_bytes)
        written.append(doc_source_path)
        written_source_hashes[safe_name.casefold()] = doc.file_hash

    for source_doc in source_documents:
        _copy_source_document(source_doc)

    # Hash the artifacts as actually written (run.json already carries its
    # ``manifest`` pointer), then record them in a deterministic manifest.json.
    trace_context = cast(TraceContext, artifacts.trace_context)
    manifest = build_manifest(
        run_id=result.run_id,
        trace_id=trace_context.trace_id,
        artifacts=written,
        root_dir=output_dir,
    )
    _write_json(output_dir / ARTIFACT_MANIFEST, manifest)


def _performance_report_pdf_entries(
    *,
    artifacts: V1SmokeArtifacts,
    bundle_files: Sequence[dict[str, Any]] | None,
) -> list[tuple[Document, dict[str, Any]]]:
    if not bundle_files:
        return []
    record = cast(IngestRecord, artifacts.record)
    docs_by_name: dict[str, Document] = {}
    indexed_docs: list[Document | None] = []
    for document_id in record.document_ids:
        doc = artifacts.core_repository.get_document(document_id)
        indexed_docs.append(doc)
        if doc is not None:
            docs_by_name.setdefault(doc.file_name, doc)

    selected: list[tuple[Document, dict[str, Any]]] = []
    for index, entry in enumerate(bundle_files):
        role = entry.get("role")
        file_name = entry.get("file_name")
        if not isinstance(role, str) or role.strip() != _PERFORMANCE_REPORT_ROLE:
            continue
        if not isinstance(file_name, str) or Path(file_name).suffix.lower() != ".pdf":
            continue
        clean_name = file_name.strip()
        doc = indexed_docs[index] if index < len(indexed_docs) else None
        if doc is None or doc.file_name != clean_name:
            doc = docs_by_name.get(clean_name)
        if doc is not None:
            selected.append((doc, entry))
    return selected


def _primary_document_bytes(
    *,
    document: Document,
    document_store: DocumentStore,
) -> bytes:
    document_key = f"{document.fund_id}/{document.document_id}"
    versions = document_store.list_versions(document_key)
    if not versions:
        raise ValueError(f"no persisted document bytes for {document.document_id}")
    matching = [item for item in versions if item.file_hash == document.file_hash]
    selected = matching[-1] if matching else versions[-1]
    return document_store.get(document_key, selected.version_id)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
