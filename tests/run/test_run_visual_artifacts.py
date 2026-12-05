"""Run envelope visual-artifacts serialization (#1149)."""

from __future__ import annotations

from inv_man_intake.images.classifier import VisualArtifactClassification, VisualClassificationLabel
from inv_man_intake.images.models import ArtifactSource, VisualArtifact
from inv_man_intake.images.service import ClassifiedVisualArtifact
from inv_man_intake.run import RunResult, _visual_artifact_payload


def _classified(
    *,
    page_number: int | None = None,
    slide_number: int | None = None,
    label: VisualClassificationLabel = "informative",
) -> ClassifiedVisualArtifact:
    artifact = VisualArtifact(
        artifact_id="va_doc_img1",
        source=ArtifactSource(
            source_doc_id="doc_primary",
            page_number=page_number,
            slide_number=slide_number,
            source_ref="pdf-object-7",
        ),
        mime_type="image/png",
        sha256="deadbeef",
        byte_size=128,
        storage_path="artifacts/doc_primary/img1.png",
        content=b"chart Q1 2026 return 9.1%",
    )
    classification = VisualArtifactClassification(
        artifact_id=artifact.artifact_id,
        label=label,
        confidence=0.82,
        reason_codes=("informative_terms",),
        rationale="Performance chart language in preview text.",
    )
    return ClassifiedVisualArtifact(artifact=artifact, classification=classification)


def test_visual_artifact_payload_includes_label_confidence_and_pdf_page() -> None:
    payload = _visual_artifact_payload(_classified(page_number=3, slide_number=None))

    assert payload["label"] == "informative"
    assert 0.0 < payload["confidence"] <= 1.0
    assert payload["source_page"] == 3
    assert payload["source_slide"] is None
    assert payload["source_doc_id"] == "doc_primary"


def test_visual_artifact_payload_includes_pptx_slide() -> None:
    payload = _visual_artifact_payload(
        _classified(page_number=None, slide_number=2, label="boilerplate")
    )

    assert payload["label"] == "boilerplate"
    assert payload["source_page"] is None
    assert payload["source_slide"] == 2


def test_run_result_visual_artifacts_payload_uses_explicit_zero_count() -> None:
    result = RunResult(
        run_id="run_test",
        inputs={"package_id": "pkg", "firm_id": "firm", "fund_id": "fund"},
        fields=[],
        confidence_state={},
        escalation_state={"reason": "none"},
        final_score=None,
        explainability={},
        warnings=[],
        latency_ms=0,
        provenance={},
        trace_refs=[],
        artifact_refs=[],
        manifest="artifact:manifest.json",
    )

    envelope = result.to_json()["visual_artifacts"]

    assert envelope == {"count": 0, "artifacts": []}
