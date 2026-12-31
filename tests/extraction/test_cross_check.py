"""Tests for cross-source extraction field cross-checking."""

from __future__ import annotations

import pytest

from inv_man_intake.extraction.cross_check import (
    FieldObservation,
    create_cross_check_queue_item,
    cross_check_extraction_results,
    cross_check_observations,
)
from inv_man_intake.extraction.providers.base import ExtractedDocumentResult, ExtractedField
from inv_man_intake.extraction.providers.primary import (
    ManagementFeeScheduleEntry,
    build_management_fee_schedule_fields,
)


def test_matching_stepped_management_fee_schedules_across_documents_do_not_escalate() -> None:
    schedule = (
        ManagementFeeScheduleEntry(
            step_index=0,
            step_label="during the Commitment Period",
            rate="1.75%",
            snippet="1.75% during the Commitment Period",
            char_start=0,
            char_end=4,
        ),
        ManagementFeeScheduleEntry(
            step_index=1,
            step_label="thereafter",
            rate="1.25%",
            snippet="1.25% thereafter",
            char_start=0,
            char_end=4,
        ),
    )
    pdf = ExtractedDocumentResult(
        source_doc_id="deck-a",
        provider_name="primary",
        fields=tuple(
            build_management_fee_schedule_fields(
                schedule, source_doc_id="deck-a", method="doc-lineage"
            )
        ),
    )
    deck = ExtractedDocumentResult(
        source_doc_id="deck-b",
        provider_name="primary",
        fields=tuple(
            build_management_fee_schedule_fields(
                schedule, source_doc_id="deck-b", method="pptx-primary"
            )
        ),
    )

    report = cross_check_extraction_results((pdf, deck))

    assert report.escalate is False
    assert len(report.fields) == 2
    assert all(not field.escalate for field in report.fields)


def test_conflicting_stepped_management_fee_step_escalates_once() -> None:
    base = (
        ManagementFeeScheduleEntry(
            step_index=0,
            step_label="during the Commitment Period",
            rate="1.75%",
            snippet="1.75% during the Commitment Period",
            char_start=0,
            char_end=4,
        ),
        ManagementFeeScheduleEntry(
            step_index=1,
            step_label="thereafter",
            rate="1.25%",
            snippet="1.25% thereafter",
            char_start=0,
            char_end=4,
        ),
    )
    conflict = (
        base[0],
        ManagementFeeScheduleEntry(
            step_index=1,
            step_label="thereafter",
            rate="2.00%",
            snippet="2.00% thereafter",
            char_start=0,
            char_end=4,
        ),
    )
    pdf = ExtractedDocumentResult(
        source_doc_id="deck-a",
        provider_name="primary",
        fields=tuple(
            build_management_fee_schedule_fields(base, source_doc_id="deck-a", method="doc-lineage")
        ),
    )
    deck = ExtractedDocumentResult(
        source_doc_id="deck-b",
        provider_name="primary",
        fields=tuple(
            build_management_fee_schedule_fields(
                conflict, source_doc_id="deck-b", method="pptx-primary"
            )
        ),
    )

    report = cross_check_extraction_results((pdf, deck))

    assert report.escalate is True
    escalated = [field for field in report.fields if field.escalate]
    assert len(escalated) == 1
    decision = escalated[0]
    assert decision.key == "terms.management_fee"
    assert decision.step == 1
    assert decision.reason is not None
    assert "deck-a" in decision.reason and "deck-b" in decision.reason
    assert decision.reason.startswith("cross_check_disagreement:terms.management_fee")


def test_same_document_cross_provider_flat_field_still_escalates() -> None:
    shared_doc = "manager-doc"
    report = cross_check_extraction_results(
        (
            _result(
                provider_name="primary",
                source_doc_id=shared_doc,
                fields=(
                    _field(
                        "operations.aum",
                        "$100.0M",
                        "primary-regex",
                        confidence=0.9,
                        source_doc_id=shared_doc,
                    ),
                ),
            ),
            _result(
                provider_name="docling",
                source_doc_id=shared_doc,
                fields=(
                    _field(
                        "operations.aum",
                        "$200.0M",
                        "docling",
                        confidence=0.85,
                        source_doc_id=shared_doc,
                    ),
                ),
            ),
        )
    )

    assert report.escalate is True
    aum = next(field for field in report.fields if field.key == "operations.aum")
    assert aum.escalate is True


def test_same_document_stepped_fee_with_distinct_sources_does_not_escalate() -> None:
    report = cross_check_observations(
        (
            FieldObservation(
                key="terms.management_fee",
                value="1.25%",
                source="primary:doc-lineage:deck-a:p1:step0",
                step=0,
                source_doc_id="deck-a",
            ),
            FieldObservation(
                key="terms.management_fee",
                value="2.00%",
                source="primary:doc-lineage:deck-a:p2:step0",
                step=0,
                source_doc_id="deck-a",
            ),
        )
    )

    assert report.escalate is False
    assert report.fields == ()


def test_single_document_stepped_schedule_does_not_self_conflict() -> None:
    schedule = (
        ManagementFeeScheduleEntry(
            step_index=0,
            step_label="during the Commitment Period",
            rate="1.75%",
            snippet="1.75% during the Commitment Period",
            char_start=0,
            char_end=4,
        ),
        ManagementFeeScheduleEntry(
            step_index=1,
            step_label="thereafter",
            rate="1.25%",
            snippet="1.25% thereafter",
            char_start=0,
            char_end=4,
        ),
    )
    deck = ExtractedDocumentResult(
        source_doc_id="deck-a",
        provider_name="primary",
        fields=tuple(
            build_management_fee_schedule_fields(
                schedule, source_doc_id="deck-a", method="doc-lineage"
            )
        ),
    )

    report = cross_check_extraction_results((deck,))

    assert report.escalate is False
    assert report.fields == ()


def test_disagreeing_sources_escalate() -> None:
    report = cross_check_observations(
        (
            FieldObservation(
                key="operations.aum",
                value="$100.0M",
                source="pitchbook",
                confidence=0.91,
            ),
            FieldObservation(
                key="operations.aum",
                value="$89.0M",
                source="tear-sheet",
                confidence=0.89,
            ),
            FieldObservation(
                key="terms.management_fee",
                value="1.50%",
                source="pitchbook",
                confidence=0.88,
            ),
            FieldObservation(
                key="terms.management_fee",
                value="1.52 %",
                source="tear-sheet",
                confidence=0.86,
            ),
            FieldObservation(
                key="performance.net_return_1y",
                value="12.0%",
                source="pitchbook",
                confidence=0.87,
            ),
            FieldObservation(
                key="performance.net_return_1y",
                value="12.4%",
                source="tear-sheet",
                confidence=0.85,
            ),
        )
    )

    decisions = {field.key: field for field in report.fields}

    assert report.escalate is True
    assert decisions["operations.aum"].escalate is True
    assert decisions["operations.aum"].reason is not None
    assert decisions["operations.aum"].reason.startswith("cross_check_disagreement:operations.aum")
    assert decisions["operations.aum"].accepted_source == "pitchbook"
    assert decisions["terms.management_fee"].escalate is False
    assert decisions["performance.net_return_1y"].escalate is False


def test_cross_check_accepts_within_tolerance_and_supports_provider_results() -> None:
    primary = _result(
        provider_name="primary",
        source_doc_id="primary-doc",
        fields=(
            _field(
                "operations.aum",
                "$100,000,000",
                "primary-regex",
                confidence=0.87,
                source_doc_id="primary-doc",
            ),
            _field(
                "terms.management_fee",
                "1.25%",
                "primary-regex",
                confidence=0.92,
                source_doc_id="primary-doc",
            ),
        ),
    )
    secondary = _result(
        provider_name="docling",
        source_doc_id="secondary-doc",
        fields=(
            _field(
                "operations.aum",
                "$101.0M",
                "docling",
                confidence=0.82,
                source_doc_id="secondary-doc",
            ),
            _field(
                "terms.management_fee",
                "1.24%",
                "docling",
                confidence=0.81,
                source_doc_id="secondary-doc",
            ),
        ),
    )

    report = cross_check_extraction_results((primary, secondary))

    assert report.escalate is False
    assert report.escalation_reasons == ()
    assert {field.key for field in report.fields} == {"operations.aum", "terms.management_fee"}


def test_unparseable_numeric_key_fails_closed() -> None:
    report = cross_check_observations(
        (
            FieldObservation(
                key="operations.aum",
                value="about a lot",
                source="memo",
                confidence=0.99,
            ),
            FieldObservation(
                key="operations.aum",
                value="$100M",
                source="tear-sheet",
                confidence=0.81,
            ),
        )
    )

    decision = report.fields[0]
    assert report.escalate is True
    assert decision.accepted_value == "$100M"
    assert decision.accepted_source == "tear-sheet"
    assert report.escalation_reasons == ("cross_check_unparseable:operations.aum:memo",)


def test_cross_check_queue_item_uses_existing_validation_queue_contract() -> None:
    report = cross_check_observations(
        (
            FieldObservation(key="operations.aum", value="$100.0M", source="memo"),
            FieldObservation(key="operations.aum", value="$89.0M", source="tear-sheet"),
        )
    )

    item = create_cross_check_queue_item(package_id="pkg-715", report=report)

    assert item is not None
    assert item.item_id == "pkg-715:validation:extraction_cross_check"
    assert item.package_id == "pkg-715"
    assert item.state == "pending_triage"
    assert item.escalation_reason.startswith("cross_check_disagreement:operations.aum")


def test_cross_check_queue_item_is_not_created_without_escalation() -> None:
    report = cross_check_observations(
        (
            FieldObservation(key="operations.aum", value="$100.0M", source="memo"),
            FieldObservation(key="operations.aum", value="$101.0M", source="tear-sheet"),
        )
    )

    assert create_cross_check_queue_item(package_id="pkg-715", report=report) is None


def test_deliberate_break_switch_suppresses_disagreement_escalation() -> None:
    report = cross_check_observations(
        (
            FieldObservation(key="operations.aum", value="$100.0M", source="memo"),
            FieldObservation(key="operations.aum", value="$1.0M", source="tear-sheet"),
        ),
        disable_discrepancy_check=True,
    )

    assert report.escalate is False
    assert report.escalation_reasons == ()


def test_invalid_tolerance_is_rejected() -> None:
    with pytest.raises(ValueError, match="tolerance_percent"):
        cross_check_observations((), tolerance_percent=float("inf"))


def _result(
    *,
    provider_name: str,
    fields: tuple[ExtractedField, ...],
    source_doc_id: str = "manager-doc",
) -> ExtractedDocumentResult:
    return ExtractedDocumentResult(
        source_doc_id=source_doc_id,
        provider_name=provider_name,
        fields=fields,
    )


def _field(
    key: str,
    value: str,
    method: str,
    *,
    confidence: float,
    source_doc_id: str = "manager-doc",
) -> ExtractedField:
    return ExtractedField(
        key=key,
        value=value,
        confidence=confidence,
        source_doc_id=source_doc_id,
        source_page=1,
        method=method,
    )


@pytest.mark.parametrize("threshold", (float("nan"), float("inf"), float("-inf")))
@pytest.mark.parametrize("disable", (False, True))
def test_cross_check_rejects_nan_tolerance(threshold: float, disable: bool) -> None:
    observations = (
        FieldObservation(key="operations.aum", value="$100M", source="memo"),
        FieldObservation(key="operations.aum", value="$50M", source="tear-sheet"),
    )
    with pytest.raises(ValueError, match="tolerance_percent must be finite"):
        cross_check_observations(
            observations, tolerance_percent=threshold, disable_discrepancy_check=disable
        )


@pytest.mark.parametrize("threshold", (float("nan"), float("inf"), float("-inf")))
def test_cross_check_rejects_non_finite_tolerance_without_comparisons(threshold: float) -> None:
    with pytest.raises(ValueError, match="tolerance_percent must be finite"):
        cross_check_extraction_results((), tolerance_percent=threshold)


@pytest.mark.parametrize("threshold,escalate", ((0.0, True), (100.0, False)))
def test_cross_check_tolerance_inclusive_endpoints(threshold: float, escalate: bool) -> None:
    report = cross_check_observations(
        (
            FieldObservation(key="operations.aum", value="$100M", source="memo"),
            FieldObservation(key="operations.aum", value="$50M", source="tear-sheet"),
        ),
        tolerance_percent=threshold,
    )
    assert report.escalate is escalate
