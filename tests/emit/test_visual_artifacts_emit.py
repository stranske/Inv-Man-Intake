"""Unit tests for visual-artifacts run.json and artifact file serialization."""

from __future__ import annotations

from inv_man_intake.emit.visual_artifacts import (
    VISUAL_ARTIFACTS_SCHEMA,
    build_visual_artifacts_file,
    build_visual_artifacts_run_section,
)
from inv_man_intake.images.classifier import (
    VisualArtifactClassification,
    VisualClassificationLabel,
)
from inv_man_intake.images.models import ArtifactSource, VisualArtifact
from inv_man_intake.images.service import ClassifiedVisualArtifact


def _classified(
    *,
    artifact_id: str,
    label: VisualClassificationLabel,
    page: int | None = None,
    slide: int | None = None,
) -> ClassifiedVisualArtifact:
    source = ArtifactSource(
        source_doc_id="doc_a",
        page_number=page,
        slide_number=slide,
        source_ref=None,
    )
    artifact = VisualArtifact(
        artifact_id=artifact_id,
        sha256="a" * 64,
        mime_type="image/png",
        byte_size=12,
        storage_path=f"artifacts/{artifact_id}.png",
        source=source,
        content=b"bytes",
    )
    classification = VisualArtifactClassification(
        artifact_id=artifact_id,
        label=label,
        confidence=0.91,
        reason_codes=("heuristic:content_panel",),
        rationale="content looks informative",
    )
    return ClassifiedVisualArtifact(artifact=artifact, classification=classification)


def test_build_visual_artifacts_run_section_serializes_labels_and_source_locations() -> None:
    classified = (
        _classified(artifact_id="art_b", label="boilerplate", slide=2),
        _classified(artifact_id="art_a", label="informative", page=3),
    )
    section = build_visual_artifacts_run_section(classified)
    assert section == {
        "count": 2,
        "items": [
            {
                "artifact_id": "art_a",
                "source_doc_id": "doc_a",
                "label": "informative",
                "confidence": 0.91,
                "source_page": 3,
            },
            {
                "artifact_id": "art_b",
                "source_doc_id": "doc_a",
                "label": "boilerplate",
                "confidence": 0.91,
                "source_slide": 2,
            },
        ],
    }


def test_build_visual_artifacts_run_section_emits_explicit_zero_when_empty() -> None:
    assert build_visual_artifacts_run_section(()) == {"count": 0, "items": []}


def test_build_visual_artifacts_file_wraps_deterministic_envelope() -> None:
    classified = (_classified(artifact_id="art_z", label="informative", slide=1),)
    payload = build_visual_artifacts_file(classified)
    assert payload["schema_version"] == VISUAL_ARTIFACTS_SCHEMA
    assert payload["count"] == 1
    artifact = payload["artifacts"][0]
    assert artifact["label"] == "informative"
    assert artifact["source_slide"] == 1
    assert artifact["sha256"] == "a" * 64
