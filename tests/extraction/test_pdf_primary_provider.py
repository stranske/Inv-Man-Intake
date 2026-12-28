"""Tests for PDF primary extraction and fee schedules split across page spans."""

from __future__ import annotations

from pathlib import Path

import pytest

from inv_man_intake.extraction.providers.base import (
    ExtractedDocumentResult,
    ExtractionProvider,
    validate_extracted_document_result,
)
from inv_man_intake.extraction.providers.pdf_primary import (
    PdfPrimaryExtractionProvider,
    UnsupportedDocumentFormatError,
)
from inv_man_intake.extraction.providers.primary import (
    PrimaryRegexExtractionProvider,
    management_fee_schedule_is_partial,
    management_fee_schedule_step,
    parse_management_fee_schedule_across_spans,
)

_FIXTURE_ROOT = Path("tests/fixtures/extraction")
_FIRST_FEE_TIER = "Management Fee: 1.75% during the Commitment Period"


def test_pdf_primary_provider_extracts_real_pdf_bytes_with_provenance() -> None:
    provider = PdfPrimaryExtractionProvider()
    assert isinstance(provider, ExtractionProvider)

    result = provider.extract(
        source_doc_id="doc_pdf_1",
        content=(_FIXTURE_ROOT / "summit_arc_investment_update.pdf").read_bytes(),
    )

    assert isinstance(result, ExtractedDocumentResult)
    assert result.provider_name == "pdf-primary"
    validate_extracted_document_result(result)
    fields = {field.key: field for field in result.fields}
    assert fields["strategy.asset_class"].value == "credit"
    assert fields["strategy.asset_class"].source_page == 2
    assert fields["terms.management_fee"].value == "1.25%"
    assert any(field.source_page > 0 for field in result.fields)


def test_pdf_primary_provider_returns_empty_result_for_no_match_pdf() -> None:
    provider = PdfPrimaryExtractionProvider()

    result = provider.extract(
        source_doc_id="doc_pdf_empty",
        content=(_FIXTURE_ROOT / "empty_text_only.pdf").read_bytes(),
    )

    assert result.fields == ()
    validate_extracted_document_result(result)


def test_pdf_primary_provider_rejects_non_pdf_bytes() -> None:
    provider = PdfPrimaryExtractionProvider()

    with pytest.raises(UnsupportedDocumentFormatError, match="only supports PDF bytes"):
        provider.extract(
            source_doc_id="doc_xlsx",
            content=(_FIXTURE_ROOT / "summit_arc_track_record.xlsx").read_bytes(),
        )


def test_pdf_primary_provider_rejects_pdf_without_eof_marker() -> None:
    provider = PdfPrimaryExtractionProvider()
    broken_pdf = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"

    with pytest.raises(UnsupportedDocumentFormatError, match="only supports PDF bytes"):
        provider.extract(source_doc_id="doc_pdf_broken", content=broken_pdf)


def test_pdf_primary_provider_uses_literals_from_stream_blocks_only() -> None:
    provider = PdfPrimaryExtractionProvider()
    content = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Length 40 >>\nstream\n"
        b"(Page 2) (Management fee: 2.00%) Tj\n"
        b"endstream\n"
        b"endobj\n"
        b"(Management fee: 9.99%)\n"
        b"%%EOF"
    )

    result = provider.extract(source_doc_id="doc_pdf_stream_only", content=content)
    fields = {field.key: field for field in result.fields}
    assert fields["terms.management_fee"].value == "2.00%"


def test_pdf_primary_provider_decodes_octal_escapes_before_field_matching() -> None:
    provider = PdfPrimaryExtractionProvider()
    content = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Length 45 >>\nstream\n"
        b"(Page 3) (Management fee: 1\\05625%) Tj\n"
        b"endstream\n"
        b"endobj\n"
        b"%%EOF"
    )

    result = provider.extract(source_doc_id="doc_pdf_octal_escape", content=content)

    fields = {field.key: field for field in result.fields}
    management_fee = fields["terms.management_fee"]
    assert management_fee.value == "1.25%"
    assert management_fee.source_page == 3
    assert management_fee.snippet == "Management fee: 1.25%"


@pytest.mark.parametrize(
    ("first_page", "second_page", "is_schedule"),
    [
        pytest.param(_FIRST_FEE_TIER, "and 1.25% thereafter", True, id="before-and"),
        pytest.param(_FIRST_FEE_TIER + " and", "1.25% thereafter", True, id="after-and"),
        pytest.param(_FIRST_FEE_TIER, "and 20% of profits", False, id="profits"),
        pytest.param(
            _FIRST_FEE_TIER,
            "The fee is 1.25% thereafter.",
            False,
            id="unrelated-sentence",
        ),
        pytest.param(_FIRST_FEE_TIER, "1.25% thereafter", False, id="missing-and"),
        pytest.param(_FIRST_FEE_TIER + " and", "and 1.25% thereafter", False, id="repeated-and"),
        pytest.param(
            _FIRST_FEE_TIER + " Benchmark: Equity",
            "and 1.25% thereafter",
            False,
            id="intervening-field",
        ),
        pytest.param(
            _FIRST_FEE_TIER + " and 1.25% thereafter",
            "and 1.25% thereafter",
            False,
            id="already-complete-schedule",
        ),
    ],
)
def test_fee_schedule_split_before_and_keeps_both_tiers(
    first_page: str, second_page: str, is_schedule: bool
) -> None:
    schedule = parse_management_fee_schedule_across_spans(first_page, second_page)

    if not is_schedule:
        assert schedule is None
        return

    assert schedule is not None
    assert [(entry.step_index, entry.rate, entry.step_label) for entry in schedule] == [
        (0, "1.75%", "during the Commitment Period"),
        (1, "1.25%", "thereafter"),
    ]


@pytest.mark.parametrize(
    ("text", "is_partial"),
    [
        pytest.param(_FIRST_FEE_TIER, False, id="complete-tier"),
        pytest.param(_FIRST_FEE_TIER + " and", True, id="dangling-and"),
    ],
)
def test_single_text_preserves_partial_fee_detection(text: str, is_partial: bool) -> None:
    assert management_fee_schedule_is_partial(text) is is_partial

    result = PrimaryRegexExtractionProvider().extract("one-tier", text.encode())

    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert [field.value for field in fee_fields] == ([] if is_partial else ["1.75%"])
    assert all(management_fee_schedule_step(field) is None for field in fee_fields)
