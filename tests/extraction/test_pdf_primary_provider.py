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


def test_pdf_primary_visible_text_ignores_comments_non_text_operands_and_metadata() -> None:
    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    base_bytes = (_FIXTURE_ROOT / "summit_arc_investment_update_conforming.pdf").read_bytes()
    base_visible = PdfPrimaryExtractionProvider.visible_text(base_bytes)
    assert classify_doc_type(base_visible) is DocumentType.UNKNOWN

    commented = base_bytes.replace(b"ET\n", b"ET\n% (ddq)\n", 1)
    assert PdfPrimaryExtractionProvider.visible_text(commented) == base_visible
    assert classify_doc_type(PdfPrimaryExtractionProvider.visible_text(commented)) is (
        DocumentType.UNKNOWN
    )

    invisible_tr = base_bytes.replace(b"ET\n", b"ET\nq BT /F1 12 Tf 3 Tr (ddq) Tj ET Q\n", 1)
    assert PdfPrimaryExtractionProvider.visible_text(invisible_tr) == base_visible

    bdc_dict = base_bytes.replace(b"ET\n", b"ET\n/Span << /ActualText (ddq) >> BDC EMC\n", 1)
    assert PdfPrimaryExtractionProvider.visible_text(bdc_dict) == base_visible

    with_metadata_stream = base_bytes.replace(
        b"xref\n",
        (
            b"99 0 obj\n<< /Type /Metadata /Subtype /XML /Length 26 >>\n"
            b"stream\nBT (ddq) Tj ET\nendstream\nendobj\nxref\n"
        ),
        1,
    )
    assert PdfPrimaryExtractionProvider.visible_text(with_metadata_stream) == base_visible


def test_pdf_primary_visible_text_decodes_compressed_page_streams() -> None:
    import io
    import zlib

    from reportlab.pdfgen import canvas

    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    stream = io.BytesIO()
    pdf = canvas.Canvas(stream, pageCompression=1, invariant=1)
    pdf.drawString(72, 720, "Due Diligence Questionnaire")
    pdf.drawString(72, 700, "Management Fee: 1.25%")
    pdf.save()
    reportlab_pdf = stream.getvalue()
    assert b"/FlateDecode" in reportlab_pdf

    visible = PdfPrimaryExtractionProvider.visible_text(reportlab_pdf)
    assert "Due Diligence Questionnaire" in visible
    assert classify_doc_type(visible) is DocumentType.DDQ

    raw_stream = b"BT /F1 12 Tf 72 720 Td [(Due ) -10 (Diligence) -200 (Questionnaire)] TJ ET"
    compressed = zlib.compress(raw_stream)
    flate_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Filter /FlateDecode /Length "
        + str(len(compressed)).encode("ascii")
        + b" >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    flate_visible = PdfPrimaryExtractionProvider.visible_text(flate_pdf)
    assert "Due Diligence Questionnaire" in flate_visible
    assert classify_doc_type(flate_visible) is DocumentType.DDQ


def test_pdf_primary_visible_text_handles_form_xobjects_hex_strings_quote_ops_and_objstm() -> None:
    import zlib

    # Multi-stream /Contents array + /ASCIIHexDecode + hex/UTF-16BE strings + ' and " ops + Form XObject
    utf16_hex = (b"\xfe\xff" + "Questionnaire".encode("utf-16-be")).hex().encode("ascii")
    s1 = b"BT /F1 12 Tf 72 720 Td <447565> Tj (Diligence) ' 0 0 <" + utf16_hex + b'> " ET'
    s1_hex = s1.hex().encode("ascii") + b">"
    s2 = b"/Fm1 Do"
    form_stream = b"BT /F1 12 Tf (Tear Sheet Appendix) Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents [4 0 R 5 0 R] "
        b"/Resources << /XObject << /Fm1 6 0 R >> >> >> endobj\n"
        b"4 0 obj << /Filter /ASCIIHexDecode /Length "
        + str(len(s1_hex)).encode("ascii")
        + b" >>\nstream\n"
        + s1_hex
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Length "
        + str(len(s2)).encode("ascii")
        + b" >>\nstream\n"
        + s2
        + b"\nendstream\nendobj\n"
        b"6 0 obj << /Type /XObject /Subtype /Form /Length "
        + str(len(form_stream)).encode("ascii")
        + b" >>\nstream\n"
        + form_stream
        + b"\nendstream\nendobj\n"
        b"%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(pdf)
    assert "Due" in visible
    assert "Diligence" in visible
    assert "Questionnaire" in visible
    assert "Tear Sheet Appendix" in visible

    # PDF 1.5+ /ObjStm carrying /Type /Page dictionary
    page_dict = b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"
    objstm_header = b"3 0 "
    objstm_raw = zlib.compress(objstm_header + page_dict)
    page_stream = b"BT /F1 12 Tf (Due Diligence Questionnaire) Tj ET"
    objstm_pdf = (
        b"%PDF-1.5\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(page_stream)).encode("ascii")
        + b" >>\nstream\n"
        + page_stream
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Type /ObjStm /N 1 /First "
        + str(len(objstm_header)).encode("ascii")
        + b" /Filter /FlateDecode /Length "
        + str(len(objstm_raw)).encode("ascii")
        + b" >>\nstream\n"
        + objstm_raw
        + b"\nendstream\nendobj\n"
        b"%%EOF\n"
    )
    assert PdfPrimaryExtractionProvider.visible_text(objstm_pdf) == "Due Diligence Questionnaire"
    assert PdfPrimaryExtractionProvider.visible_text(b"not-a-pdf") == ""


def test_pdf_primary_visible_text_ignores_commented_objects_and_dict_comments() -> None:
    import zlib

    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    base_bytes = (_FIXTURE_ROOT / "summit_arc_investment_update_conforming.pdf").read_bytes()
    base_visible = PdfPrimaryExtractionProvider.visible_text(base_bytes)

    unreferenced_stream = b"BT /F1 12 Tf (Due Diligence Questionnaire) Tj ET"
    injected_comment_pdf = base_bytes.replace(
        b"xref\n",
        (
            b"100 0 obj\n<< /Length "
            + str(len(unreferenced_stream)).encode("ascii")
            + b" >>\nstream\n"
            + unreferenced_stream
            + b"\nendstream\nendobj\n"
            b"% 3 0 obj << /Type /Page /Parent 10 0 R /Contents 100 0 R >> endobj\n"
            b"xref\n"
        ),
        1,
    )
    assert PdfPrimaryExtractionProvider.visible_text(injected_comment_pdf) == base_visible
    assert classify_doc_type(PdfPrimaryExtractionProvider.visible_text(injected_comment_pdf)) is (
        DocumentType.UNKNOWN
    )

    compressed = zlib.compress(b"BT /F1 12 Tf 72 720 Td (Due Diligence Questionnaire) Tj ET")
    commented_filter_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj <<\n"
        b"% /Filter /Unsupported\n"
        b"/Filter /FlateDecode /Length "
        + str(len(compressed)).encode("ascii")
        + b" >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(commented_filter_pdf)
    assert visible == "Due Diligence Questionnaire"
    assert classify_doc_type(visible) is DocumentType.DDQ


def test_pdf_primary_visible_text_preserves_word_breaks_on_horizontal_td_and_tm() -> None:
    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    for content_stream in (
        b"BT /F1 12 Tf 72 720 Td (Due) Tj 28 0 Td (Diligence) Tj 60 0 Td (Questionnaire) Tj ET",
        b"BT /F1 12 Tf 1 0 0 1 72 720 Tm (Due) Tj "
        b"1 0 0 1 110 720 Tm (Diligence) Tj "
        b"1 0 0 1 175 720 Tm (Questionnaire) Tj ET",
    ):
        pdf = (
            b"%PDF-1.4\n"
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
            b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
            b"4 0 obj << /Length "
            + str(len(content_stream)).encode("ascii")
            + b" >>\nstream\n"
            + content_stream
            + b"\nendstream\nendobj\n%%EOF\n"
        )
        visible = PdfPrimaryExtractionProvider.visible_text(pdf)
        assert visible == "Due Diligence Questionnaire"
        assert classify_doc_type(visible) is DocumentType.DDQ


def test_pdf_primary_visible_text_form_xobjects_inherit_resources_and_render_mode() -> None:
    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    invisible_form_page = b"q 3 Tr /FmHidden Do Q"
    hidden_form = b"BT /F1 12 Tf (Due Diligence Questionnaire) Tj ET"
    invisible_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 "
        b"/Resources << /XObject << /FmHidden 5 0 R >> >> >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(invisible_form_page)).encode("ascii")
        + b" >>\nstream\n"
        + invisible_form_page
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Type /XObject /Subtype /Form /Length "
        + str(len(hidden_form)).encode("ascii")
        + b" >>\nstream\n"
        + hidden_form
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    assert PdfPrimaryExtractionProvider.visible_text(invisible_pdf) == ""
    assert classify_doc_type(PdfPrimaryExtractionProvider.visible_text(invisible_pdf)) is (
        DocumentType.UNKNOWN
    )

    repeated_form_page = b"q 3 Tr /FmHidden Do Q q 0 Tr /FmHidden Do Q"
    repeated_pdf = invisible_pdf.replace(
        str(len(invisible_form_page)).encode("ascii") + b" >>\nstream\n" + invisible_form_page,
        str(len(repeated_form_page)).encode("ascii") + b" >>\nstream\n" + repeated_form_page,
        1,
    )
    visible = PdfPrimaryExtractionProvider.visible_text(repeated_pdf)
    assert visible == "Due Diligence Questionnaire"
    assert classify_doc_type(visible) is DocumentType.DDQ


def test_pdf_primary_visible_text_ignores_commented_refs_and_spoofed_dict_strings() -> None:
    import zlib

    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    visible_stream = b"BT /F1 12 Tf 72 720 Td (Portfolio Overview) Tj ET"
    hidden_stream = b"BT /F1 12 Tf 72 720 Td (Due Diligence Questionnaire) Tj ET"
    compressed_visible = zlib.compress(visible_stream)

    pdf = (
        b"%PDF-1.4\n"
        b"10 0 obj << /Subject (/Type /Catalog) /Pages 97 0 R "
        b"/Title (/Type /Page) /Contents 99 0 R >> endobj\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R % 98 0 R\n] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents [4 0 R % 99 0 R\n] >> endobj\n"
        b"4 0 obj <<\n"
        b"% /Predictor 12\n"
        b"% /Length 1\n"
        b"/Filter /FlateDecode /Length "
        + str(len(compressed_visible)).encode("ascii")
        + b" >>\nstream\n"
        + compressed_visible
        + b"\nendstream\nendobj\n"
        b"97 0 obj << /Type /Pages /Kids [98 0 R] /Count 1 >> endobj\n"
        b"98 0 obj << /Type /Page /Parent 97 0 R /Contents 99 0 R >> endobj\n"
        b"99 0 obj << /Length "
        + str(len(hidden_stream)).encode("ascii")
        + b" >>\nstream\n"
        + hidden_stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(pdf)
    assert visible == "Portfolio Overview"
    assert classify_doc_type(visible) is DocumentType.UNKNOWN


def test_pdf_primary_visible_text_skips_inline_image_binary_payload() -> None:
    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    # Unmatched '(' and fake text ops inside BI ... ID ... EI must neither leak nor swallow text.
    content_stream = (
        b"q 10 0 0 10 0 0 cm\n"
        b"BI /W 2 /H 2 /CS /G /BPC 8 ID (\x00BT (ddq) Tj ET %\n"
        b"EI\n"
        b"Q\n"
        b"BT /F1 12 Tf 72 720 Td (Due Diligence Questionnaire) Tj ET\n"
    )
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(content_stream)).encode("ascii")
        + b" >>\nstream\n"
        + content_stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(pdf)
    assert visible == "Due Diligence Questionnaire"
    assert "ddq" not in visible.lower()
    assert classify_doc_type(visible) is DocumentType.DDQ

    # Single-pixel '%' byte followed by visible text on the same line after EI.
    same_line_stream = (
        b"BI /W 1 /H 1 /CS /G /BPC 8 ID % EI "
        b"BT /F1 12 Tf (Due Diligence Questionnaire) Tj 0 -14 Td (Management Fee: 1.25%) Tj ET"
    )
    same_line_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(same_line_stream)).encode("ascii")
        + b" >>\nstream\n"
        + same_line_stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    same_line_visible = PdfPrimaryExtractionProvider.visible_text(same_line_pdf)
    assert "Due Diligence Questionnaire" in same_line_visible
    assert classify_doc_type(same_line_visible) is DocumentType.DDQ
    extracted = PdfPrimaryExtractionProvider().extract("doc_inline_same_line", same_line_pdf)
    assert {field.key: field.value for field in extracted.fields}["terms.management_fee"] == "1.25%"

    # Exact-length uncompressed binary payload containing unbalanced (, [, <<, and ' EI '.
    binary_pixels = b"([<< EI \x00\xff"  # 10 bytes: 5x2 grayscale 8-bit image
    exact_len_stream = (
        b"BI /W 5 /H 2 /CS /G /BPC 8 ID "
        + binary_pixels
        + b" EI BT /F1 12 Tf (Due Diligence Questionnaire) Tj ET"
    )
    exact_len_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(exact_len_stream)).encode("ascii")
        + b" >>\nstream\n"
        + exact_len_stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    assert PdfPrimaryExtractionProvider.visible_text(exact_len_pdf) == "Due Diligence Questionnaire"


def test_pdf_primary_visible_text_follows_last_trailer_root_for_incremental_updates() -> None:
    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    stale_stream = b"BT /F1 12 Tf 72 720 Td (Due Diligence Questionnaire) Tj ET"
    active_stream = b"BT /F1 12 Tf 72 720 Td (Quarterly Portfolio Review) Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(stale_stream)).encode("ascii")
        + b" >>\nstream\n"
        + stale_stream
        + b"\nendstream\nendobj\n"
        b"trailer << /Root 1 0 R >>\n"
        b"%%EOF\n"
        b"10 0 obj << /Type /Catalog /Pages 11 0 R >> endobj\n"
        b"11 0 obj << /Type /Pages /Kids [12 0 R] /Count 1 >> endobj\n"
        b"12 0 obj << /Type /Page /Parent 11 0 R /Contents 13 0 R >> endobj\n"
        b"13 0 obj << /Length "
        + str(len(active_stream)).encode("ascii")
        + b" >>\nstream\n"
        + active_stream
        + b"\nendstream\nendobj\n"
        b"trailer << /Root 10 0 R >>\n"
        b"%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(pdf)
    assert visible == "Quarterly Portfolio Review"
    assert classify_doc_type(visible) is DocumentType.UNKNOWN

    # PDF 1.5+ /Type /XRef stream carrying updated /Root also supersedes an earlier catalog.
    xref_pdf = (
        b"%PDF-1.5\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(stale_stream)).encode("ascii")
        + b" >>\nstream\n"
        + stale_stream
        + b"\nendstream\nendobj\n"
        b"10 0 obj << /Type /Catalog /Pages 11 0 R >> endobj\n"
        b"11 0 obj << /Type /Pages /Kids [12 0 R] /Count 1 >> endobj\n"
        b"12 0 obj << /Type /Page /Parent 11 0 R /Contents 13 0 R >> endobj\n"
        b"13 0 obj << /Length "
        + str(len(active_stream)).encode("ascii")
        + b" >>\nstream\n"
        + active_stream
        + b"\nendstream\nendobj\n"
        b"14 0 obj << /Type /XRef /Root 10 0 R /Length 0 >>\nstream\n\nendstream\nendobj\n"
        b"%%EOF\n"
    )
    assert PdfPrimaryExtractionProvider.visible_text(xref_pdf) == "Quarterly Portfolio Review"


def test_pdf_primary_visible_text_decodes_hex_escaped_names_and_per_filter_decode_parms() -> None:
    import base64
    import zlib

    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    compressed = zlib.compress(b"BT /F1 12 Tf 72 720 Td (Due Diligence Questionnaire) Tj ET")
    escaped_name_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Ty#70e /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Pa#67e /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Fil#74er /Flate#44ecode /Length "
        + str(len(compressed)).encode("ascii")
        + b" >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(escaped_name_pdf)
    assert visible == "Due Diligence Questionnaire"
    assert classify_doc_type(visible) is DocumentType.DDQ

    # Per-filter /DecodeParms array with unsupported PNG predictor must return empty, not garbage.
    predicted_payload = base64.a85encode(zlib.compress(b"\x02BT /F1 12 Tf (ddq) Tj ET"), adobe=True)
    predicted_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Filter [/ASCII85Decode /FlateDecode] "
        b"/DecodeParms [null << /Predictor 12 /Columns 4 >>] /Length "
        + str(len(predicted_payload)).encode("ascii")
        + b" >>\nstream\n"
        + predicted_payload
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    with pytest.warns(
        UserWarning, match=r"^pdf_primary:stream_decode_failed:unsupported_predictor$"
    ):
        assert PdfPrimaryExtractionProvider.visible_text(predicted_pdf) == ""


def test_pdf_primary_visible_text_handles_indirect_length_with_literal_endstream_and_forward_objstm() -> (
    None
):
    import zlib

    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    # Stream has indirect /Length and literal text containing "endstream" before real endstream.
    stream_body = (
        b"BT /F1 12 Tf (Note endstream token) Tj 0 -14 Td (Due Diligence Questionnaire) Tj ET"
    )
    indirect_len_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length 5 0 R >>\nstream\n" + stream_body + b"\nendstream\nendobj\n"
        b"5 0 obj\n" + str(len(stream_body)).encode("ascii") + b"\nendobj\n%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(indirect_len_pdf)
    assert "Due Diligence Questionnaire" in visible
    assert classify_doc_type(visible) is DocumentType.DDQ

    # ObjStm referencing a /Filter object declared later in the file, without clobbering updates.
    page_dict = b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"
    objstm_header = b"3 0 "
    objstm_raw = zlib.compress(objstm_header + page_dict)
    page_stream = b"BT /F1 12 Tf (Due Diligence Questionnaire) Tj ET"
    forward_objstm_pdf = (
        b"%PDF-1.5\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(page_stream)).encode("ascii")
        + b" >>\nstream\n"
        + page_stream
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Type /ObjStm /N 1 /First "
        + str(len(objstm_header)).encode("ascii")
        + b" /Filter 6 0 R /Length "
        + str(len(objstm_raw)).encode("ascii")
        + b" >>\nstream\n"
        + objstm_raw
        + b"\nendstream\nendobj\n"
        b"6 0 obj /FlateDecode endobj\n"
        b"%%EOF\n"
    )
    assert (
        PdfPrimaryExtractionProvider.visible_text(forward_objstm_pdf)
        == "Due Diligence Questionnaire"
    )

    # A later incremental update to object 3 must not be overwritten by the earlier ObjStm.
    updated_stream = b"BT /F1 12 Tf (Quarterly Portfolio Review) Tj ET"
    overridden_objstm_pdf = forward_objstm_pdf.replace(
        b"%%EOF\n",
        (
            b"7 0 obj << /Length "
            + str(len(updated_stream)).encode("ascii")
            + b" >>\nstream\n"
            + updated_stream
            + b"\nendstream\nendobj\n"
            b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 7 0 R >> endobj\n"
            b"%%EOF\n"
        ),
        1,
    )
    assert (
        PdfPrimaryExtractionProvider.visible_text(overridden_objstm_pdf)
        == "Quarterly Portfolio Review"
    )


def test_pdf_primary_visible_text_decodes_tounicode_cmap_fonts_and_real_cid_pdfs() -> None:
    import zlib

    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    # Synthetic Type0/CID font with bfchar + scalar bfrange + array bfrange + q/Tf/Q + Form XObject
    cmap_stream = (
        b"/CIDInit /ProcSet findresource begin\n"
        b"12 dict begin\n"
        b"begincmap\n"
        b"1 begincodespacerange\n"
        b"<0000> <FFFF>\n"
        b"endcodespacerange\n"
        b"2 beginbfchar\n"
        b"<0001> <0020>\n"
        b"<0002> <0044>\n"
        b"endbfchar\n"
        b"2 beginbfrange\n"
        b"<0010> <0012> [<0075> <0065> <0069>]\n"
        b"<0020> <0039> <0061>\n"
        b"endbfrange\n"
        b"1 beginbfchar\n"
        b"<0040> <0051>\n"
        b"endbfchar\n"
        b"endcmap\n"
        b"end\nend\n"
    )
    cmap_compressed = zlib.compress(cmap_stream)
    # Encode "Due Diligence Questionnaire" using the synthetic CMap codes:
    # D=0002, u=0010, e=0011, ' '=0001, D=0002, i=0012, l=002B, i=0012, g=0026, e=0011,
    # n=002D, c=0022, e=0011, ' '=0001, Q=0040, u=0010, e=0011, s=0032, t=0033, i=0012,
    # o=002E, n=002D, n=002D, a=0020, i=0012, r=0031, e=0011
    cid_title = (
        b"<000200100011000100020012002B001200260011002D002200110001"
        b"004000100011003200330012002E002D002D0020001200310011>"
    )
    page_stream = zlib.compress(
        b"BT /F0 12 Tf 72 720 Td [" + cid_title + b"] TJ ET\n"
        b"q /F0 12 Tf /Fm1 Do Q\n"
        b"BT /F1 12 Tf 72 680 Td (Management Fee: 1.25%) Tj ET\n"
    )
    form_stream = b"BT 72 700 Td <000200100011> Tj ET"
    cid_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R "
        b"/Resources << /Font << /F0 5 0 R /F1 7 0 R >> /XObject << /Fm1 8 0 R >> >> >> endobj\n"
        b"4 0 obj << /Filter /FlateDecode /Length "
        + str(len(page_stream)).encode("ascii")
        + b" >>\nstream\n"
        + page_stream
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Type /Font /Subtype /Type0 /ToUnicode 6 0 R >> endobj\n"
        b"6 0 obj << /Filter /FlateDecode /Length "
        + str(len(cmap_compressed)).encode("ascii")
        + b" >>\nstream\n"
        + cmap_compressed
        + b"\nendstream\nendobj\n"
        b"7 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
        b"8 0 obj << /Type /XObject /Subtype /Form /Length "
        + str(len(form_stream)).encode("ascii")
        + b" >>\nstream\n"
        + form_stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(cid_pdf)
    assert "Due Diligence Questionnaire" in visible
    assert "Management Fee: 1.25%" in visible
    assert "\x00" not in visible
    assert classify_doc_type(visible) is DocumentType.DDQ

    # Real committed CID/Type0 PDFs must decode cleanly via /ToUnicode instead of null-byte CIDs.
    frtib_pdf = Path(
        "tests/fixtures/real_documents/frtib_c_fund/frtib-ipr-2025-12.pdf"
    ).read_bytes()
    frtib_visible = PdfPrimaryExtractionProvider.visible_text(frtib_pdf)
    assert "FEDERAL RETIREMENT THRIFT INVESTMENT BOARD" in frtib_visible
    assert "MEMORANDUM FOR BOARD MEMBERS" in frtib_visible
    assert "\x00" not in frtib_visible

    nj_pdf = Path("tests/fixtures/real_documents/nj-doi-2025-01-23-bpea-ix.pdf").read_bytes()
    nj_visible = PdfPrimaryExtractionProvider.visible_text(nj_pdf)
    assert "New Jersey Is an Equal Opportunity Employer" in nj_visible
    assert "DEPARTMENT OF THE TREASURY" in nj_visible
    assert "\x00" not in nj_visible


def test_pdf_primary_visible_text_respects_empty_catalog_page_tree_without_resurrecting_pages() -> (
    None
):
    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    stale_stream = b"BT /F1 12 Tf 72 720 Td (Due Diligence Questionnaire) Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(stale_stream)).encode("ascii")
        + b" >>\nstream\n"
        + stale_stream
        + b"\nendstream\nendobj\n"
        b"trailer << /Root 1 0 R >>\n"
        b"%%EOF\n"
        b"10 0 obj << /Type /Catalog /Pages 11 0 R >> endobj\n"
        b"11 0 obj << /Type /Pages /Kids [] /Count 0 >> endobj\n"
        b"trailer << /Root 10 0 R >>\n"
        b"%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(pdf)
    assert visible == ""
    assert classify_doc_type(visible) is DocumentType.UNKNOWN


def test_pdf_primary_resolves_comment_separated_indirect_references() -> None:
    page_stream = b"BT /F1 12 Tf (Due Diligence Questionnaire) Tj 0 -14 Td (Management Fee: 1.25%) Tj ET\n/Fm1 Do"
    form_stream = b"BT /F1 12 Tf (Appendix Note) Tj ET"
    plain_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R "
        b"/Resources << /XObject << /Fm1 5 0 R >> >> >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(page_stream)).encode("ascii")
        + b" >>\nstream\n"
        + page_stream
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Type /XObject /Subtype /Form /Length "
        + str(len(form_stream)).encode("ascii")
        + b" >>\nstream\n"
        + form_stream
        + b"\nendstream\nendobj\n"
        b"trailer << /Root 1 0 R >>\n%%EOF\n"
    )
    commented_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 % pages ref\n0 % gen\nR >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 % kid ref\n0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 % parent\n0 R /Contents 4 % stream\n0 R "
        b"/Resources << /XObject << /Fm1 5 % form\n0 R >> >> >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(page_stream)).encode("ascii")
        + b" >>\nstream\n"
        + page_stream
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Type /XObject /Subtype /Form /Length "
        + str(len(form_stream)).encode("ascii")
        + b" >>\nstream\n"
        + form_stream
        + b"\nendstream\nendobj\n"
        b"trailer << /Root 1 % root\n0 R >>\n%%EOF\n"
    )

    plain_visible = PdfPrimaryExtractionProvider.visible_text(plain_pdf)
    commented_visible = PdfPrimaryExtractionProvider.visible_text(commented_pdf)
    assert commented_visible == plain_visible
    assert "Due Diligence Questionnaire" in commented_visible
    assert "Appendix Note" in commented_visible

    provider = PdfPrimaryExtractionProvider()
    plain_fields = {f.key: f.value for f in provider.extract("doc_plain_ref", plain_pdf).fields}
    commented_fields = {
        f.key: f.value for f in provider.extract("doc_comment_ref", commented_pdf).fields
    }
    assert commented_fields == plain_fields
    assert commented_fields["terms.management_fee"] == "1.25%"


def test_pdf_primary_emits_content_free_diagnostics_for_rejected_streams_and_objects() -> None:
    def _wrap_stream(dict_extra: bytes, payload: bytes) -> bytes:
        return (
            b"%PDF-1.4\n"
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
            b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
            b"4 0 obj << "
            + dict_extra
            + b" /Length "
            + str(len(payload)).encode("ascii")
            + b" >>\nstream\n"
            + payload
            + b"\nendstream\nendobj\n%%EOF\n"
        )

    with pytest.warns(UserWarning, match=r"^pdf_primary:stream_decode_failed:flate$"):
        assert (
            PdfPrimaryExtractionProvider.visible_text(
                _wrap_stream(b"/Filter /FlateDecode", b"not-valid-zlib-SECRET_TEXT")
            )
            == ""
        )

    with pytest.warns(UserWarning, match=r"^pdf_primary:stream_decode_failed:ascii85$"):
        assert (
            PdfPrimaryExtractionProvider.visible_text(
                _wrap_stream(b"/Filter /ASCII85Decode", b"!!!invalid-a85!!!")
            )
            == ""
        )

    with pytest.warns(UserWarning, match=r"^pdf_primary:stream_decode_failed:asciihex$"):
        assert (
            PdfPrimaryExtractionProvider.visible_text(
                _wrap_stream(b"/Filter /ASCIIHexDecode", b"ZZZZ>")
            )
            == ""
        )

    with pytest.warns(UserWarning, match=r"^pdf_primary:stream_decode_failed:unsupported_filter$"):
        assert (
            PdfPrimaryExtractionProvider.visible_text(
                _wrap_stream(b"/Filter /LZWDecode", b"\x80\x00")
            )
            == ""
        )

    bad_objstm_body = b"bad offset << /Type /Page >>"
    bad_objstm_pdf = (
        b"%PDF-1.5\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"5 0 obj << /Type /ObjStm /N 1 /First 10 /Length "
        + str(len(bad_objstm_body)).encode("ascii")
        + b" >>\nstream\n"
        + bad_objstm_body
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    with pytest.warns(UserWarning, match=r"^pdf_primary:objstm_parse_failed$"):
        assert PdfPrimaryExtractionProvider.visible_text(bad_objstm_pdf) == ""

    bad_hex_stream = b"BT /F1 12 Tf <ZZZZ> Tj (Portfolio Overview) Tj ET"
    with pytest.warns(UserWarning, match=r"^pdf_primary:hex_string_decode_failed$"):
        assert (
            PdfPrimaryExtractionProvider.visible_text(_wrap_stream(b"", bad_hex_stream))
            == "Portfolio Overview"
        )


@pytest.mark.parametrize(
    "bad_mode",
    [b"nan", b"inf", b"-inf", b"1e500", b"3.5", b"99", b"-1"],
)
def test_pdf_primary_validates_render_mode_operands_without_crashing(bad_mode: bytes) -> None:
    content_stream = (
        b"BT /F1 12 Tf "
        + bad_mode
        + b" Tr (Portfolio Overview) Tj 0 -14 Td (Management Fee: 1.25%) Tj ET"
    )
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(content_stream)).encode("ascii")
        + b" >>\nstream\n"
        + content_stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )

    with pytest.warns(UserWarning, match=r"^pdf_primary:invalid_render_mode$"):
        visible = PdfPrimaryExtractionProvider.visible_text(pdf)
    assert "Portfolio Overview" in visible

    with pytest.warns(UserWarning, match=r"^pdf_primary:invalid_render_mode$"):
        extracted = PdfPrimaryExtractionProvider().extract("doc_bad_tr", pdf)
    assert {f.key: f.value for f in extracted.fields}["terms.management_fee"] == "1.25%"

    # Control: valid invisible rendering modes (3 and 7) suppress text with no warning.
    import warnings

    for invisible_mode in (b"3", b"7"):
        invisible_stream = (
            b"BT /F1 12 Tf " + invisible_mode + b" Tr (ddq) Tj 0 Tr (Portfolio Overview) Tj ET"
        )
        invisible_pdf = (
            b"%PDF-1.4\n"
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
            b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
            b"4 0 obj << /Length "
            + str(len(invisible_stream)).encode("ascii")
            + b" >>\nstream\n"
            + invisible_stream
            + b"\nendstream\nendobj\n%%EOF\n"
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            assert PdfPrimaryExtractionProvider.visible_text(invisible_pdf) == "Portfolio Overview"
        assert caught == []


def test_pdf_primary_bounds_form_xobject_dag_expansion_and_depth() -> None:
    # 25-level Form XObject DAG where each form invokes the next twice (2^24 theoretical leaves).
    num_forms = 25
    parts: list[bytes] = [
        b"%PDF-1.4\n",
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R "
        b"/Resources << /XObject << /F0 10 0 R >> >> >> endobj\n",
        b"4 0 obj << /Length 6 >>\nstream\n/F0 Do\nendstream\nendobj\n",
    ]
    for idx in range(num_forms):
        obj_num = 10 + idx
        if idx + 1 < num_forms:
            next_name = f"/F{idx + 1}".encode("ascii")
            next_obj = 10 + idx + 1
            body = next_name + b" Do " + next_name + b" Do"
            res = f"/Resources << /XObject << /F{idx + 1} {next_obj} 0 R >> >>".encode("ascii")
        else:
            body = b"BT /F1 12 Tf (Leaf) Tj ET"
            res = b""
        parts.append(
            f"{obj_num} 0 obj << /Type /XObject /Subtype /Form ".encode("ascii")
            + res
            + f" /Length {len(body)} >>\nstream\n".encode("ascii")
            + body
            + b"\nendstream\nendobj\n"
        )
    parts.append(b"%%EOF\n")
    dag_pdf = b"".join(parts)

    with pytest.warns(UserWarning, match=r"^pdf_primary:form_xobject_expansion_limit$"):
        visible = PdfPrimaryExtractionProvider.visible_text(dag_pdf)
    assert len(visible) < 100_000

    # 36-level linear Form XObject chain exceeds _MAX_FORM_XOBJECT_DEPTH (32).
    depth_parts: list[bytes] = [
        b"%PDF-1.4\n",
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R "
        b"/Resources << /XObject << /F0 10 0 R >> >> >> endobj\n",
        b"4 0 obj << /Length 6 >>\nstream\n/F0 Do\nendstream\nendobj\n",
    ]
    for idx in range(36):
        obj_num = 10 + idx
        if idx + 1 < 36:
            body = f"BT (L{idx}) Tj ET /F{idx + 1} Do".encode("ascii")
            res = f"/Resources << /XObject << /F{idx + 1} {obj_num + 1} 0 R >> >>".encode("ascii")
        else:
            body = b"BT (TooDeep) Tj ET"
            res = b""
        depth_parts.append(
            f"{obj_num} 0 obj << /Type /XObject /Subtype /Form ".encode("ascii")
            + res
            + f" /Length {len(body)} >>\nstream\n".encode("ascii")
            + body
            + b"\nendstream\nendobj\n"
        )
    depth_parts.append(b"%%EOF\n")
    deep_form_pdf = b"".join(depth_parts)

    with pytest.warns(UserWarning, match=r"^pdf_primary:form_xobject_depth_limit$"):
        deep_visible = PdfPrimaryExtractionProvider.visible_text(deep_form_pdf)
    assert "L0" in deep_visible
    assert "TooDeep" not in deep_visible


def test_pdf_primary_traverses_deep_page_tree_iteratively_and_preserves_order() -> None:
    depth = 1200
    parts: list[bytes] = [
        b"%PDF-1.4\n",
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
    ]
    for level in range(depth):
        node_num = 2 + level
        child_num = node_num + 1
        parts.append(
            f"{node_num} 0 obj << /Type /Pages /Kids [{child_num} 0 R] /Count 1 >> endobj\n".encode(
                "ascii"
            )
        )
    page_num = 2 + depth
    stream_num = page_num + 1
    page_stream = b"BT /F1 12 Tf (Page 1) Tj 0 -14 Td (Management Fee: 1.25%) Tj ET"
    parts.append(
        f"{page_num} 0 obj << /Type /Page /Parent {page_num - 1} 0 R "
        f"/Contents {stream_num} 0 R >> endobj\n".encode("ascii")
    )
    parts.append(
        f"{stream_num} 0 obj << /Length {len(page_stream)} >>\nstream\n".encode("ascii")
        + page_stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    deep_pdf = b"".join(parts)

    visible = PdfPrimaryExtractionProvider.visible_text(deep_pdf)
    assert "Management Fee: 1.25%" in visible
    extracted = PdfPrimaryExtractionProvider().extract("doc_deep_tree", deep_pdf)
    assert {f.key: f.value for f in extracted.fields}["terms.management_fee"] == "1.25%"

    # Normal multi-branch page tree control preserving left-to-right order and handling cycles.
    s1 = b"BT (First Page) Tj ET"
    s2 = b"BT (Second Page) Tj ET"
    s3 = b"BT (Third Page) Tj ET"
    tree_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R 4 0 R 2 0 R] /Count 3 >> endobj\n"
        b"3 0 obj << /Type /Pages /Kids [5 0 R 6 0 R] /Count 2 >> endobj\n"
        b"4 0 obj << /Type /Page /Parent 2 0 R /Contents 9 0 R >> endobj\n"
        b"5 0 obj << /Type /Page /Parent 3 0 R /Contents 7 0 R >> endobj\n"
        b"6 0 obj << /Type /Page /Parent 3 0 R /Contents 8 0 R >> endobj\n"
        b"7 0 obj << /Length "
        + str(len(s1)).encode("ascii")
        + b" >>\nstream\n"
        + s1
        + b"\nendstream\nendobj\n"
        b"8 0 obj << /Length "
        + str(len(s2)).encode("ascii")
        + b" >>\nstream\n"
        + s2
        + b"\nendstream\nendobj\n"
        b"9 0 obj << /Length "
        + str(len(s3)).encode("ascii")
        + b" >>\nstream\n"
        + s3
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    assert PdfPrimaryExtractionProvider.visible_text(tree_pdf) == (
        "First Page\nSecond Page\nThird Page"
    )


def test_pdf_primary_bounds_deeply_nested_content_arrays_and_keeps_normal_tj() -> None:
    nested = b"[" * 1200 + b"]" * 1200
    content_stream = (
        nested + b" pop\nBT /F1 12 Tf [(Due ) -10 (Diligence) -200 (Questionnaire)] TJ "
        b"0 -14 Td (Management Fee: 1.25%) Tj ET"
    )
    nested_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(content_stream)).encode("ascii")
        + b" >>\nstream\n"
        + content_stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )

    with pytest.warns(UserWarning, match=r"^pdf_primary:array_depth_limit$"):
        visible = PdfPrimaryExtractionProvider.visible_text(nested_pdf)
    assert "Due Diligence Questionnaire" in visible

    with pytest.warns(UserWarning, match=r"^pdf_primary:array_depth_limit$"):
        extracted = PdfPrimaryExtractionProvider().extract("doc_nested_array", nested_pdf)
    assert {f.key: f.value for f in extracted.fields}["terms.management_fee"] == "1.25%"

    # Normal TJ array control emits no diagnostics.
    normal_stream = b"BT /F1 12 Tf [(Due ) -10 (Diligence) -200 (Questionnaire)] TJ ET"
    normal_pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(normal_stream)).encode("ascii")
        + b" >>\nstream\n"
        + normal_stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    assert PdfPrimaryExtractionProvider.visible_text(normal_pdf) == "Due Diligence Questionnaire"


def test_pdf_primary_parses_same_line_objects_after_percent_in_string_and_skips_trailer_strings() -> (
    None
):
    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    page_stream = b"BT /F1 12 Tf (Due Diligence Questionnaire) Tj ET"
    spoof_stream = b"BT /F1 12 Tf (Portfolio Overview) Tj ET"
    # Object 10 contains '%' inside a literal string on the SAME line before object 1 (Catalog)
    # and object 3 (Page), while a same-line '% 99 0 obj' comment and a fake '3 0 obj' inside a
    # trailer string must still be ignored.
    pdf = (
        b"%PDF-1.4\n"
        b"10 0 obj << /Title (Management Fee: 1.25%) >> endobj "
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj % 99 0 obj << /Type /Page >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"11 0 obj (50% target) endobj "
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(page_stream)).encode("ascii")
        + b" >>\nstream\n"
        + page_stream
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Length "
        + str(len(spoof_stream)).encode("ascii")
        + b" >>\nstream\n"
        + spoof_stream
        + b"\nendstream\nendobj\n"
        b"trailer << /Note (fake 3 0 obj << /Type /Page /Contents 5 0 R >> endobj) "
        b"/Root 1 0 R >>\n%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(pdf)
    assert visible == "Due Diligence Questionnaire"
    assert classify_doc_type(visible) is DocumentType.DDQ


def test_pdf_primary_form_xobject_inherits_resolved_font_cmap_across_own_resources() -> None:
    import zlib

    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    cmap_stream = (
        b"begincmap\n"
        b"1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        b"3 beginbfchar\n<0002> <0044>\n<0010> <0075>\n<0011> <0065>\nendbfchar\n"
        b"endcmap\n"
    )
    cmap_compressed = zlib.compress(cmap_stream)
    # Page binds /F0 to the CID ToUnicode font and /F1 to plain Helvetica.
    # /FmOwnRes has its own /Resources (without /Font) and relies on the inherited /F0 CMap.
    # /FmShadow shadows /F0 with a CID font in its own /Resources, but draws ASCII text using
    # the caller's inherited Helvetica font without calling Tf.
    page_stream = b"q /F0 12 Tf /FmOwnRes Do Q\n" b"q /F1 12 Tf /FmShadow Do Q\n"
    own_res_form = b"BT 72 720 Td <000200100011> Tj ET"
    shadow_form = b"BT 72 700 Td (Diligence Questionnaire) Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R "
        b"/Resources << /Font << /F0 5 0 R /F1 7 0 R >> "
        b"/XObject << /FmOwnRes 8 0 R /FmShadow 9 0 R >> >> >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(page_stream)).encode("ascii")
        + b" >>\nstream\n"
        + page_stream
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Type /Font /Subtype /Type0 /ToUnicode 6 0 R >> endobj\n"
        b"6 0 obj << /Filter /FlateDecode /Length "
        + str(len(cmap_compressed)).encode("ascii")
        + b" >>\nstream\n"
        + cmap_compressed
        + b"\nendstream\nendobj\n"
        b"7 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
        b"8 0 obj << /Type /XObject /Subtype /Form /Resources << /ProcSet [/PDF /Text] >> "
        b"/Length "
        + str(len(own_res_form)).encode("ascii")
        + b" >>\nstream\n"
        + own_res_form
        + b"\nendstream\nendobj\n"
        b"9 0 obj << /Type /XObject /Subtype /Form /Resources << /Font << /F1 5 0 R >> >> "
        b"/Length "
        + str(len(shadow_form)).encode("ascii")
        + b" >>\nstream\n"
        + shadow_form
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(pdf)
    assert visible == "Due\nDiligence Questionnaire"
    assert classify_doc_type(visible) is DocumentType.DDQ


def test_pdf_primary_tounicode_cmap_matches_codespace_ranges_per_byte() -> None:
    cmap_stream = (
        b"begincmap\n"
        b"2 begincodespacerange\n"
        b"<00> <7F>\n"
        b"<8140> <9FFC>\n"
        b"endcodespacerange\n"
        b"2 beginbfchar\n"
        b"<30> <0051>\n"
        b"<8140> <0041>\n"
        b"endbfchar\n"
        b"endcmap\n"
    )
    # 0x8230 lies numerically between 0x8140 and 0x9FFC, but its second byte 0x30 < 0x40 is
    # outside the 2-byte codespace range; only 0x82 is invalid and 0x30 must decode to "Q".
    page_stream = b"BT /F0 12 Tf <81408230> Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R "
        b"/Resources << /Font << /F0 5 0 R >> >> >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(page_stream)).encode("ascii")
        + b" >>\nstream\n"
        + page_stream
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Type /Font /Subtype /Type0 /ToUnicode 6 0 R >> endobj\n"
        b"6 0 obj << /Length "
        + str(len(cmap_stream)).encode("ascii")
        + b" >>\nstream\n"
        + cmap_stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    assert PdfPrimaryExtractionProvider.visible_text(pdf) == "AQ"


def test_pdf_primary_ignores_superseded_objstm_on_incremental_update() -> None:
    import zlib

    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type

    stale_page = b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"
    old_objstm_header = b"3 0 "
    old_objstm_raw = zlib.compress(old_objstm_header + stale_page)

    replacement_obj = b"<< /Info (empty) >>"
    new_objstm_header = b"99 0 "
    new_objstm_raw = zlib.compress(new_objstm_header + replacement_obj)

    stale_stream = b"BT /F1 12 Tf (Due Diligence Questionnaire) Tj ET"
    active_stream = b"BT /F1 12 Tf (Quarterly Portfolio Review) Tj ET"
    pdf = (
        b"%PDF-1.5\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R 6 0 R] /Count 2 >> endobj\n"
        b"4 0 obj << /Length "
        + str(len(stale_stream)).encode("ascii")
        + b" >>\nstream\n"
        + stale_stream
        + b"\nendstream\nendobj\n"
        b"5 0 obj << /Type /ObjStm /N 1 /First "
        + str(len(old_objstm_header)).encode("ascii")
        + b" /Filter /FlateDecode /Length "
        + str(len(old_objstm_raw)).encode("ascii")
        + b" >>\nstream\n"
        + old_objstm_raw
        + b"\nendstream\nendobj\n"
        b"6 0 obj << /Type /Page /Parent 2 0 R /Contents 7 0 R >> endobj\n"
        b"7 0 obj << /Length "
        + str(len(active_stream)).encode("ascii")
        + b" >>\nstream\n"
        + active_stream
        + b"\nendstream\nendobj\n"
        b"%%EOF\n"
        b"5 0 obj << /Type /ObjStm /N 1 /First "
        + str(len(new_objstm_header)).encode("ascii")
        + b" /Filter /FlateDecode /Length "
        + str(len(new_objstm_raw)).encode("ascii")
        + b" >>\nstream\n"
        + new_objstm_raw
        + b"\nendstream\nendobj\n"
        b"%%EOF\n"
    )
    visible = PdfPrimaryExtractionProvider.visible_text(pdf)
    assert visible == "Quarterly Portfolio Review"
    assert classify_doc_type(visible) is DocumentType.UNKNOWN
