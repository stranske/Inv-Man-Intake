"""Unit coverage for PDF text basis fields on document dispositions (#1259)."""

from __future__ import annotations

from inv_man_intake.data.models import Document
from inv_man_intake.extraction.providers.base import ExtractedField
from inv_man_intake.extraction.providers.doc_lineage_adapter import (
    DocLineageExtractedDocumentResult,
    DocumentTextCoverage,
)
from inv_man_intake.v1_smoke import (
    INCOMPLETE_EXTRACTION_DISPOSITION,
    ROLE_PRIMARY,
    STATUS_REVIEW_REQUIRED,
    ExtractionReviewRequiredError,
    _document_dispositions,
)
from inv_man_intake.workflow_validation import create_queue_item


def test_document_dispositions_carry_review_coverage_from_failure() -> None:
    plan = type(
        "Plan",
        (),
        {
            "document": Document(
                document_id="doc:1",
                file_name="partial.pdf",
                file_hash="abc",
                fund_id="fund",
                received_at="2026-01-01T00:00:00+00:00",
                version_date="2026-01-01",
                source_channel="email",
                created_at="2026-01-01T00:00:00+00:00",
            ),
            "role": ROLE_PRIMARY,
            "reason": "primary",
        },
    )()
    failure = ExtractionReviewRequiredError(
        file_name="partial.pdf",
        escalation_route="ops_review",
        escalation_reason=INCOMPLETE_EXTRACTION_DISPOSITION,
        errors=("incomplete",),
        text_coverage=DocumentTextCoverage(
            pages_with_text=1,
            text_basis="native",
            pages_with_text_layer=1,
            pages_recognized=0,
            pages_unreadable=1,
        ),
    )
    queue_item = create_queue_item(
        item_id="queue:1",
        package_id="pkg:1",
        escalation_reason=INCOMPLETE_EXTRACTION_DISPOSITION,
        details=None,
        document_id="doc:1",
    )
    dispositions = _document_dispositions(
        document_plans=(plan,),  # type: ignore[arg-type]
        primary_runs=[],
        primary_failures=[(plan, failure)],  # type: ignore[list-item]
        boundary_results={},
        performance_available=False,
        queue_items=(queue_item,),
    )
    payload = dispositions[0].to_json()
    assert payload["status"] == STATUS_REVIEW_REQUIRED
    assert payload["pages_with_text"] == 1
    assert payload["pages_unreadable"] == 1
    assert payload["text_basis"] == "native"


def test_document_dispositions_omit_text_basis_when_no_readable_pages() -> None:
    plan = type(
        "Plan",
        (),
        {
            "document": Document(
                document_id="doc:0",
                file_name="unreadable.pdf",
                file_hash="ghi",
                fund_id="fund",
                received_at="2026-01-01T00:00:00+00:00",
                version_date="2026-01-01",
                source_channel="email",
                created_at="2026-01-01T00:00:00+00:00",
            ),
            "role": ROLE_PRIMARY,
            "reason": "primary",
        },
    )()
    failure = ExtractionReviewRequiredError(
        file_name="unreadable.pdf",
        escalation_route="ops_review",
        escalation_reason=INCOMPLETE_EXTRACTION_DISPOSITION,
        errors=("incomplete",),
        text_coverage=DocumentTextCoverage(
            pages_with_text=0,
            text_basis=None,
            pages_with_text_layer=0,
            pages_recognized=0,
            pages_unreadable=2,
        ),
    )
    dispositions = _document_dispositions(
        document_plans=(plan,),  # type: ignore[arg-type]
        primary_runs=[],
        primary_failures=[(plan, failure)],  # type: ignore[list-item]
        boundary_results={},
        performance_available=False,
        queue_items=(),
    )
    payload = dispositions[0].to_json()
    assert payload["pages_with_text"] == 0
    assert payload["text_basis"] is None
    assert payload["pages_unreadable"] == 2


def test_document_dispositions_carry_extracted_coverage() -> None:
    plan = type(
        "Plan",
        (),
        {
            "document": Document(
                document_id="doc:2",
                file_name="full.pdf",
                file_hash="def",
                fund_id="fund",
                received_at="2026-01-01T00:00:00+00:00",
                version_date="2026-01-01",
                source_channel="email",
                created_at="2026-01-01T00:00:00+00:00",
            ),
            "role": ROLE_PRIMARY,
            "reason": "primary",
        },
    )()
    result = DocLineageExtractedDocumentResult(
        source_doc_id="doc:2",
        provider_name="doc-lineage",
        fields=(
            ExtractedField(
                key="strategy.asset_class",
                value="Equity",
                confidence=0.9,
                source_doc_id="doc:2",
                source_page=1,
                method="doc-lineage:text_layer",
            ),
        ),
        coverage=DocumentTextCoverage(
            pages_with_text=2,
            text_basis="mixed",
            pages_with_text_layer=1,
            pages_recognized=1,
            pages_unreadable=0,
        ),
    )
    dispositions = _document_dispositions(
        document_plans=(plan,),  # type: ignore[arg-type]
        primary_runs=[(plan, b"pdf", result)],  # type: ignore[list-item]
        primary_failures=[],
        boundary_results={},
        performance_available=False,
        queue_items=(),
    )
    payload = dispositions[0].to_json()
    assert payload["field_count"] == 1
    assert payload["pages_with_text"] == 2
    assert payload["text_basis"] == "mixed"
