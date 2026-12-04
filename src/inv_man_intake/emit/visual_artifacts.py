"""Build headless run payloads for classified visual artifacts."""

from __future__ import annotations

from typing import Any

from inv_man_intake.images.service import ClassifiedVisualArtifact

VISUAL_ARTIFACTS_SCHEMA = "visual-artifacts/v1"


def build_visual_artifacts_run_section(
    classified: tuple[ClassifiedVisualArtifact, ...],
) -> dict[str, Any]:
    """Serialize the run.json ``visual_artifacts`` block (count always present)."""

    items = [_run_item(entry) for entry in classified]
    items.sort(key=lambda item: str(item["artifact_id"]))
    return {"count": len(items), "items": items}


def build_visual_artifacts_file(
    classified: tuple[ClassifiedVisualArtifact, ...],
) -> dict[str, Any]:
    """Wrap classified artifacts in a deterministic ``visual-artifacts/v1`` envelope."""

    artifacts = [_file_item(entry) for entry in classified]
    artifacts.sort(key=lambda item: str(item["artifact_id"]))
    return {
        "schema_version": VISUAL_ARTIFACTS_SCHEMA,
        "count": len(artifacts),
        "artifacts": artifacts,
    }


def _run_item(entry: ClassifiedVisualArtifact) -> dict[str, Any]:
    source = entry.artifact.source
    payload: dict[str, Any] = {
        "artifact_id": entry.artifact.artifact_id,
        "source_doc_id": source.source_doc_id,
        "label": entry.classification.label,
        "confidence": entry.classification.confidence,
    }
    if source.page_number is not None:
        payload["source_page"] = source.page_number
    if source.slide_number is not None:
        payload["source_slide"] = source.slide_number
    return payload


def _file_item(entry: ClassifiedVisualArtifact) -> dict[str, Any]:
    item = _run_item(entry)
    item.update(
        {
            "reason_codes": list(entry.classification.reason_codes),
            "rationale": entry.classification.rationale,
            "sha256": entry.artifact.sha256,
            "mime_type": entry.artifact.mime_type,
            "byte_size": entry.artifact.byte_size,
            "storage_path": entry.artifact.storage_path,
        }
    )
    source_ref = entry.artifact.source.source_ref
    if source_ref is not None:
        item["source_ref"] = source_ref
    return item
