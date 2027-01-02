"""Tests for real-byte PPTX primary extraction."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type
from inv_man_intake.extraction.providers.base import (
    ExtractedDocumentResult,
    ExtractionProvider,
    validate_extracted_document_result,
)
from inv_man_intake.extraction.providers.pdf_primary import UnsupportedDocumentFormatError
from inv_man_intake.extraction.providers.pptx_primary import (
    PptxPrimaryExtractionProvider,
    visible_text_from_pptx,
)
from inv_man_intake.extraction.providers.primary import management_fee_schedule_step
from inv_man_intake.extraction.service import (
    read_pptx_monthly_return_rows,
    read_pptx_ordered_slides,
)

_FIXTURE_ROOT = Path("tests/fixtures/extraction")
_STEPPED_MANAGEMENT_FEE_LINE = (
    "Management Fee: 1.75% during the Commitment Period and 1.25% thereafter"
)


def _harborline_pptx_with_management_fee_line(fee_line: str) -> bytes:
    deck = _FIXTURE_ROOT / "harborline_strategy_review.pptx"
    buffer = io.BytesIO()
    with zipfile.ZipFile(deck) as original, zipfile.ZipFile(buffer, "w") as updated:
        for member in original.infolist():
            data = original.read(member.filename)
            if member.filename == "ppt/slides/slide1.xml":
                slide1 = data.decode()
                slide1 = slide1.replace("Management fee: 1.25%", fee_line)
                data = slide1.encode()
            updated.writestr(member, data)
    return buffer.getvalue()


def test_pptx_primary_provider_satisfies_extraction_protocol() -> None:
    provider = PptxPrimaryExtractionProvider()
    assert isinstance(provider, ExtractionProvider)
    assert provider.name == "pptx-primary"


@pytest.mark.parametrize("net_return", ["8.40%", "-.5%"])
def test_pptx_primary_provider_extracts_real_pptx_bytes_with_provenance(net_return: str) -> None:
    provider = PptxPrimaryExtractionProvider()
    deck = _FIXTURE_ROOT / "harborline_strategy_review.pptx"
    buffer = io.BytesIO()
    with zipfile.ZipFile(deck) as original, zipfile.ZipFile(buffer, "w") as updated:
        for member in original.infolist():
            data = original.read(member)
            if member.filename == "ppt/slides/slide1.xml":
                data = data.replace(b"8.40%", net_return.encode())
            updated.writestr(member, data)

    result = provider.extract(
        source_doc_id="doc_pptx_1",
        content=buffer.getvalue(),
    )

    assert isinstance(result, ExtractedDocumentResult)
    assert result.provider_name == "pptx-primary"
    validate_extracted_document_result(result)
    fields = {field.key: field for field in result.fields}
    assert fields["strategy.asset_class"].value == "credit"
    assert fields["strategy.asset_class"].source_page == 1
    assert fields["terms.management_fee"].value == "1.25%"
    assert fields["performance.net_return_1y"].value == net_return
    assert fields["performance.net_return_1y"].source_page == 1
    assert fields["performance.net_return_1y"].confidence == 0.90
    assert fields["operations.aum"].value == "$750M"
    assert fields["operations.aum"].source_page == 2
    assert all(field.source_page >= 1 for field in result.fields)


def test_pptx_primary_provider_extracts_stepped_management_fee_on_one_slide() -> None:
    provider = PptxPrimaryExtractionProvider()
    result = provider.extract(
        source_doc_id="doc_pptx_stepped_fee",
        content=_harborline_pptx_with_management_fee_line(_STEPPED_MANAGEMENT_FEE_LINE),
    )

    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 2
    fee_fields.sort(key=lambda field: management_fee_schedule_step(field)[0])
    assert fee_fields[0].value == "1.75%"
    assert fee_fields[1].value == "1.25%"
    assert management_fee_schedule_step(fee_fields[0]) == (0, "during the Commitment Period")
    assert management_fee_schedule_step(fee_fields[1]) == (1, "thereafter")
    assert fee_fields[0].snippet == "1.75% during the Commitment Period"
    assert fee_fields[1].snippet == "1.25% thereafter"
    assert fee_fields[0].source_page == fee_fields[1].source_page == 1


def test_pptx_primary_provider_extracts_stepped_fee_when_label_splits_across_runs() -> None:
    from xml.sax.saxutils import escape

    line = _STEPPED_MANAGEMENT_FEE_LINE
    split_at = line.index(" Period and ")
    first_run = line[:split_at]
    second_run = line[split_at:]
    slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
        f"<a:p><a:r><a:t>{escape(first_run)}</a:t></a:r>"
        f"<a:r><a:t>{escape(second_run)}</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
        archive.writestr("ppt/slides/slide1.xml", slide)

    result = PptxPrimaryExtractionProvider().extract(
        source_doc_id="doc_pptx_split_runs",
        content=buffer.getvalue(),
    )
    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 2
    fee_fields.sort(key=lambda field: management_fee_schedule_step(field)[0])
    assert fee_fields[0].value == "1.75%"
    assert fee_fields[1].value == "1.25%"


def test_pptx_primary_provider_schedule_on_one_slide_suppresses_flat_fee_on_another() -> None:
    provider = PptxPrimaryExtractionProvider()
    slide_template = (
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody>{paragraphs}</p:txBody></p:sp></p:spTree></p:cSld>"
        "</p:sld>"
    )

    def slide_xml(*lines: str) -> str:
        paragraphs = "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in lines)
        return slide_template.format(paragraphs=paragraphs)

    presentation = (
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:sldIdLst><p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId1"/>'
        "</p:sldIdLst></p:presentation>"
    )
    slide_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{slide_type}" Target="slides/slide1.xml"/>'
        f'<Relationship Id="rId2" Type="{slide_type}" Target="slides/slide2.xml"/>'
        "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        archive.writestr("ppt/_rels/presentation.xml.rels", rels)
        archive.writestr(
            "ppt/slides/slide2.xml",
            slide_xml(_STEPPED_MANAGEMENT_FEE_LINE),
        )
        archive.writestr("ppt/slides/slide1.xml", slide_xml("Management fee: 1.25%"))

    result = provider.extract("doc_mixed_fee_slides", buffer.getvalue())
    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 2
    assert all(management_fee_schedule_step(field) is not None for field in fee_fields)


@pytest.mark.parametrize(
    ("fee_line", "expected_fee_count", "expected_rate"),
    [
        pytest.param("Management fee: 1.25%", 1, "1.25%", id="flat-fee"),
        pytest.param(
            "Management Fee: 1.75% during the Commitment Period and 20% of profits",
            1,
            "1.75%",
            id="unrelated-percentage",
        ),
    ],
)
def test_pptx_primary_provider_keeps_single_fee_for_flat_and_unrelated_controls(
    fee_line: str, expected_fee_count: int, expected_rate: str
) -> None:
    provider = PptxPrimaryExtractionProvider()
    result = provider.extract(
        source_doc_id="doc_pptx_fee_control",
        content=_harborline_pptx_with_management_fee_line(fee_line),
    )

    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == expected_fee_count
    if expected_fee_count == 1:
        assert management_fee_schedule_step(fee_fields[0]) is None
        assert fee_fields[0].value == expected_rate


def test_pptx_primary_provider_single_fee_when_partial_line_not_schedule_continuation() -> None:
    """A partial schedule opener followed by unrelated text must not suppress the flat fee."""

    slide_template = (
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody>{paragraphs}</p:txBody></p:sp></p:spTree></p:cSld>"
        "</p:sld>"
    )
    paragraphs = "".join(
        f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>"
        for line in (
            "Management Fee: 1.75% during the Commitment Period and",
            "20% of profits",
        )
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
        archive.writestr("ppt/slides/slide1.xml", slide_template.format(paragraphs=paragraphs))

    result = PptxPrimaryExtractionProvider().extract(
        source_doc_id="doc_partial_not_continuation",
        content=buffer.getvalue(),
    )
    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 1
    assert fee_fields[0].value == "1.75%"
    assert management_fee_schedule_step(fee_fields[0]) is None


def test_pptx_primary_provider_stepped_fee_via_line_break_before_schedule_continuation() -> None:
    """Combined schedule parsing joins logical lines split by ``<a:br/>`` in one paragraph."""

    from xml.sax.saxutils import escape

    slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
        "<a:p><a:r><a:t>Management Fee: 1.75% during the Commitment Period and </a:t></a:r>"
        f"<a:br/><a:r><a:t>{escape('1.25% thereafter')}</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
        archive.writestr("ppt/slides/slide1.xml", slide)

    result = PptxPrimaryExtractionProvider().extract(
        source_doc_id="doc_br_split_schedule",
        content=buffer.getvalue(),
    )
    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 2
    fee_fields.sort(key=lambda field: management_fee_schedule_step(field)[0])
    assert fee_fields[0].value == "1.75%"
    assert fee_fields[1].value == "1.25%"


def test_pptx_primary_provider_rejects_non_pptx_bytes() -> None:
    provider = PptxPrimaryExtractionProvider()

    with pytest.raises(UnsupportedDocumentFormatError, match="only supports PPTX bytes"):
        provider.extract(
            source_doc_id="doc_pdf",
            content=(_FIXTURE_ROOT / "summit_arc_investment_update.pdf").read_bytes(),
        )


def test_visible_text_from_pptx_warns_for_unreadable_bytes() -> None:
    with pytest.warns(UserWarning, match="classifier_visible_text:pptx:unreadable"):
        assert visible_text_from_pptx(b"PK\x03\x04garbage") == ""


def test_visible_text_joins_split_runs_for_classifier_cues() -> None:
    from xml.sax.saxutils import escape

    title = "Due Diligence Questionnaire"
    midpoint = len(title) // 2
    slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
        f"<a:p><a:r><a:t>{escape(title[:midpoint])}</a:t></a:r>"
        f"<a:r><a:t>{escape(title[midpoint:])}</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
        archive.writestr("ppt/slides/slide1.xml", slide)
    visible = visible_text_from_pptx(buffer.getvalue())
    assert classify_doc_type(visible) is DocumentType.DDQ


@pytest.mark.parametrize("show_attr", ['show="0"', 'show="false"'])
def test_visible_text_and_extract_ignore_hidden_slides(show_attr: str) -> None:
    from inv_man_intake.extraction.service import visible_text_from_pptx_slides

    hidden_slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sld {show_attr} xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
        "<a:p><a:r><a:t>Due Diligence Questionnaire</a:t></a:r></a:p>"
        "<a:p><a:r><a:t>Management Fee: 9.99%</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    visible_slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld show="1" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
        "<a:p><a:r><a:t>Portfolio Overview</a:t></a:r></a:p>"
        "<a:p><a:r><a:t>Management Fee: 1.25%</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    presentation = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:sldIdLst><p:sldId id="256" r:id="rId1"/><p:sldId id="257" r:id="rId2"/></p:sldIdLst>'
        "</p:presentation>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
        'Target="slides/slide1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
        'Target="slides/slide2.xml"/>'
        "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        archive.writestr("ppt/_rels/presentation.xml.rels", rels)
        archive.writestr("ppt/slides/slide1.xml", hidden_slide)
        archive.writestr("ppt/slides/slide2.xml", visible_slide)
    content = buffer.getvalue()

    ordered = PptxPrimaryExtractionProvider.ordered_slides(content)
    assert [(slide.position, slide.hidden) for slide in ordered] == [(1, True), (2, False)]

    visible = visible_text_from_pptx(content)
    assert visible == visible_text_from_pptx_slides(ordered)
    assert "Due Diligence Questionnaire" not in visible
    assert "Portfolio Overview" in visible
    assert classify_doc_type(visible) is DocumentType.UNKNOWN

    extracted = PptxPrimaryExtractionProvider().extract("doc_hidden_slide", content)
    fields = {field.key: field for field in extracted.fields}
    assert fields["terms.management_fee"].value == "1.25%"
    assert fields["terms.management_fee"].source_page == 2


@pytest.mark.parametrize("show_attr", ['show="0"', 'show="false"'])
def test_hidden_slide_excludes_monthly_returns_and_fee_schedule_suppression(show_attr: str) -> None:
    hidden_slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sld {show_attr} xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
        "<a:p><a:r><a:t>MONTHLY_RETURN as_of=2024-01-31 value=0.05 frequency=monthly</a:t></a:r></a:p>"
        "<a:p><a:r><a:t>MONTHLY_RETURN as_of=2024-01-31 value=2% frequency=monthly</a:t></a:r></a:p>"
        "<a:p><a:r><a:t>"
        "Management Fee: 2.00% during the Commitment Period and 1.50% thereafter"
        "</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    visible_slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
        "<a:p><a:r><a:t>MONTHLY_RETURN as_of=2024-02-29 value=0.01 frequency=monthly</a:t></a:r></a:p>"
        "<a:p><a:r><a:t>Management Fee: 1.25%</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    presentation = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:sldIdLst><p:sldId id="256" r:id="rId1"/><p:sldId id="257" r:id="rId2"/></p:sldIdLst>'
        "</p:presentation>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
        'Target="slides/slide1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
        'Target="slides/slide2.xml"/>'
        "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        archive.writestr("ppt/_rels/presentation.xml.rels", rels)
        archive.writestr("ppt/slides/slide1.xml", hidden_slide)
        archive.writestr("ppt/slides/slide2.xml", visible_slide)
    content = buffer.getvalue()

    provider = PptxPrimaryExtractionProvider()
    returns = read_pptx_monthly_return_rows("doc_hidden_returns", content)
    assert returns is not None
    assert [(row.as_of, row.value, row.source_page) for row in returns.rows] == [
        ("2024-02-29", 0.01, 2)
    ]
    assert returns.unsupported_lines == ()

    extracted = provider.extract("doc_hidden_returns", content)
    fee_fields = [field for field in extracted.fields if field.key == "terms.management_fee"]
    assert [(field.value, field.source_page) for field in fee_fields] == [("1.25%", 2)]


def test_pptx_primary_provider_rejects_bare_zip_without_presentation_part() -> None:
    provider = PptxPrimaryExtractionProvider()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("docProps/core.xml", "<core/>")
    bare_zip = buffer.getvalue()
    assert bare_zip.startswith(b"PK\x03\x04")

    with pytest.raises(UnsupportedDocumentFormatError, match="only supports PPTX bytes"):
        provider.extract(source_doc_id="doc_bare_zip", content=bare_zip)


def test_pptx_primary_provider_rejects_malformed_slide_xml() -> None:
    provider = PptxPrimaryExtractionProvider()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
        archive.writestr("ppt/slides/slide1.xml", "<broken")
    malformed = buffer.getvalue()

    with pytest.raises(UnsupportedDocumentFormatError, match="only supports PPTX bytes"):
        provider.extract(source_doc_id="doc_bad_slide_xml", content=malformed)


def test_pptx_primary_provider_ignores_zero_indexed_slide_for_one_based_provenance() -> None:
    provider = PptxPrimaryExtractionProvider()
    slide = (
        '<sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        "<a:t>strategy asset class: {value}</a:t></sld>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
        archive.writestr("ppt/slides/slide0.xml", slide.format(value="zero"))
        archive.writestr("ppt/slides/slide1.xml", slide.format(value="one"))
    content = buffer.getvalue()

    result = provider.extract(source_doc_id="doc_zero_slide", content=content)

    fields = {field.key: field for field in result.fields}
    assert fields["strategy.asset_class"].value == "one"
    assert fields["strategy.asset_class"].source_page == 1
    assert all(field.source_page >= 1 for field in result.fields)


def test_pptx_monthly_return_rows_follow_presentation_order_not_part_names() -> None:
    provider = PptxPrimaryExtractionProvider()
    slide = (
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>"
        "MONTHLY_RETURN as_of={as_of} value=0.01 frequency=monthly"
        "</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    presentation = (
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:sldIdLst><p:sldId id="256" r:id="rId7"/><p:sldId id="257" r:id="rId2"/>'
        "</p:sldIdLst></p:presentation>"
    )
    slide_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId2" Type="{slide_type}" Target="slides/slide2.xml"/>'
        f'<Relationship Id="rId7" Type="{slide_type}" Target="/ppt/slides/slide7.xml"/>'
        "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        archive.writestr("ppt/_rels/presentation.xml.rels", rels)
        archive.writestr("ppt/slides/slide2.xml", slide.format(as_of="2024-02-29"))
        archive.writestr("ppt/slides/slide7.xml", slide.format(as_of="2024-01-31"))
        archive.writestr("ppt/slides/slide9.xml", slide.format(as_of="2024-03-31"))

    result = provider.monthly_return_rows("doc_reordered", buffer.getvalue())

    pages = {row.as_of: row.source_page for row in result.rows}
    assert pages == {"2024-01-31": 1, "2024-02-29": 2}
    assert result.unsupported_lines == ()


_ORDERED_SLIDE = (
    '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
    "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>"
    "MONTHLY_RETURN as_of=2024-01-31 value=0.01 frequency=monthly"
    "</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
)
_ORDERED_PRESENTATION = (
    '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    '<p:sldIdLst><p:sldId id="256" r:id="{rel_id}"/></p:sldIdLst></p:presentation>'
)
_ORDERED_RELS = (
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
    'Target="slides/slide1.xml"/></Relationships>'
)
_RELS_PART = "ppt/_rels/presentation.xml.rels"


def _ordered_deck(
    *,
    presentation: str = _ORDERED_PRESENTATION.format(rel_id="rId1"),
    rels: str | None = _ORDERED_RELS,
    corrupt_member: str | None = None,
) -> bytes:
    """Build a one-slide ordered deck, optionally flipping a stored byte to break one CRC."""

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        if rels is not None:
            archive.writestr(_RELS_PART, rels)
        archive.writestr("ppt/slides/slide1.xml", _ORDERED_SLIDE)
    content = bytearray(buffer.getvalue())
    if corrupt_member is not None:
        with zipfile.ZipFile(io.BytesIO(bytes(content))) as archive:
            info = archive.getinfo(corrupt_member)
        header = info.header_offset
        name_length = int.from_bytes(content[header + 26 : header + 28], "little")
        extra_length = int.from_bytes(content[header + 28 : header + 30], "little")
        data_start = header + 30 + name_length + extra_length
        content[data_start] ^= 0x01
    return bytes(content)


def test_ordered_deck_fixture_is_readable_without_corruption() -> None:
    content = _ordered_deck()

    result = PptxPrimaryExtractionProvider().monthly_return_rows("doc_ok", content)
    via_service = read_pptx_monthly_return_rows("doc_ok", content)

    assert [(row.as_of, row.source_page) for row in result.rows] == [("2024-01-31", 1)]
    assert via_service == result


@pytest.mark.parametrize(
    "member",
    ["ppt/presentation.xml", _RELS_PART, "ppt/slides/slide1.xml"],
)
def test_pptx_monthly_return_rows_reject_bad_crc_member(member: str) -> None:
    content = _ordered_deck(corrupt_member=member)
    with (
        zipfile.ZipFile(io.BytesIO(content)) as archive,
        pytest.raises(zipfile.BadZipFile, match="CRC"),
    ):
        archive.read(member)

    with pytest.raises(UnsupportedDocumentFormatError, match="only supports PPTX bytes") as excinfo:
        PptxPrimaryExtractionProvider().monthly_return_rows("doc_bad_crc", content)

    assert isinstance(excinfo.value.__cause__, zipfile.BadZipFile)
    assert read_pptx_monthly_return_rows("doc_bad_crc", content) is None


@pytest.mark.parametrize(
    ("presentation", "rels"),
    [
        pytest.param(_ORDERED_PRESENTATION.format(rel_id="rId1"), None, id="missing-rels-part"),
        pytest.param(_ORDERED_PRESENTATION.format(rel_id="rId9"), _ORDERED_RELS, id="dangling-id"),
        pytest.param(_ORDERED_PRESENTATION.format(rel_id=""), _ORDERED_RELS, id="empty-id"),
        pytest.param(
            _ORDERED_PRESENTATION.format(rel_id="rId1"),
            _ORDERED_RELS.replace("slides/slide1.xml", "slides/slide4.xml"),
            id="target-part-absent",
        ),
        pytest.param("<p:presentation", _ORDERED_RELS, id="malformed-presentation-xml"),
        pytest.param(
            _ORDERED_PRESENTATION.format(rel_id="rId1"), "<Relationships", id="malformed-rels-xml"
        ),
    ],
)
def test_pptx_monthly_return_rows_reject_unresolvable_slide_order(
    presentation: str, rels: str | None
) -> None:
    content = _ordered_deck(presentation=presentation, rels=rels)

    with pytest.raises(UnsupportedDocumentFormatError, match="only supports PPTX bytes"):
        PptxPrimaryExtractionProvider().monthly_return_rows("doc_bad_order", content)

    assert read_pptx_monthly_return_rows("doc_bad_order", content) is None


def test_pptx_extract_follows_presentation_order_and_excludes_unreferenced_slides() -> None:
    provider = PptxPrimaryExtractionProvider()
    slide_template = (
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody>{paragraphs}</p:txBody></p:sp></p:spTree></p:cSld>"
        "</p:sld>"
    )

    def slide_xml(*lines: str) -> str:
        paragraphs = "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in lines)
        return slide_template.format(paragraphs=paragraphs)

    presentation = (
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:sldIdLst><p:sldId id="256" r:id="rId7"/><p:sldId id="257" r:id="rId2"/>'
        "</p:sldIdLst></p:presentation>"
    )
    slide_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId2" Type="{slide_type}" Target="slides/slide2.xml"/>'
        f'<Relationship Id="rId7" Type="{slide_type}" Target="/ppt/slides/slide7.xml"/>'
        "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        archive.writestr("ppt/_rels/presentation.xml.rels", rels)
        # Unreferenced slide1 sorts first by filename and must produce no facts or rows.
        archive.writestr(
            "ppt/slides/slide1.xml",
            slide_xml(
                "Strategy asset class: orphan-class",
                "Key person risk: orphan-risk",
                "MONTHLY_RETURN as_of=2024-03-31 value=0.99 frequency=monthly",
            ),
        )
        # Displayed slide 2 (lower filename index than slide7).
        archive.writestr(
            "ppt/slides/slide2.xml",
            slide_xml(
                "Strategy asset class: equity",
                "AUM: $750M",
                "MONTHLY_RETURN as_of=2024-02-29 value=0.02 frequency=monthly",
            ),
        )
        # Displayed slide 1 (higher filename index than slide2).
        archive.writestr(
            "ppt/slides/slide7.xml",
            slide_xml(
                "Strategy asset class: credit",
                "Management fee: 1.25%",
                "MONTHLY_RETURN as_of=2024-01-31 value=0.01 frequency=monthly",
            ),
        )
    content = buffer.getvalue()

    ordered = provider.ordered_slides(content)
    assert [(slide.position, slide.part_path, slide.rels_path) for slide in ordered] == [
        (1, "ppt/slides/slide7.xml", "ppt/slides/_rels/slide7.xml.rels"),
        (2, "ppt/slides/slide2.xml", "ppt/slides/_rels/slide2.xml.rels"),
    ]

    extracted = provider.extract("doc_reordered", content)
    fields = {field.key: field for field in extracted.fields}
    assert set(fields) == {"strategy.asset_class", "terms.management_fee", "operations.aum"}
    assert fields["strategy.asset_class"].value == "credit"
    assert fields["strategy.asset_class"].source_page == 1
    assert fields["strategy.asset_class"].location is not None
    assert fields["strategy.asset_class"].location.source_page == 1
    assert fields["terms.management_fee"].value == "1.25%"
    assert fields["terms.management_fee"].source_page == 1
    assert fields["operations.aum"].value == "$750M"
    assert fields["operations.aum"].source_page == 2
    assert provider.extract_from_slides("doc_reordered", ordered) == extracted

    returns = provider.monthly_return_rows("doc_reordered", content)
    assert [(row.as_of, row.source_page) for row in returns.rows] == [
        ("2024-01-31", 1),
        ("2024-02-29", 2),
    ]
    assert provider.monthly_return_rows_from_slides("doc_reordered", ordered) == returns


def test_pptx_empty_authoritative_slide_list_excludes_unreferenced_slides() -> None:
    provider = PptxPrimaryExtractionProvider()
    presentation = (
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:sldIdLst/></p:presentation>"
    )
    rels = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
    slide = (
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>"
        "Strategy asset class: orphan"
        "</a:t></a:r></a:p><a:p><a:r><a:t>"
        "MONTHLY_RETURN as_of=2024-01-31 value=0.01 frequency=monthly"
        "</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        archive.writestr("ppt/_rels/presentation.xml.rels", rels)
        archive.writestr("ppt/slides/slide1.xml", slide)
    content = buffer.getvalue()

    assert provider.ordered_slides(content) == ()
    assert provider.extract("doc_empty", content).fields == ()
    assert provider.monthly_return_rows("doc_empty", content).rows == ()


@pytest.mark.parametrize(
    "member",
    ["ppt/presentation.xml", _RELS_PART, "ppt/slides/slide1.xml"],
)
def test_pptx_extract_rejects_bad_crc_member(member: str) -> None:
    content = _ordered_deck(corrupt_member=member)

    with pytest.raises(UnsupportedDocumentFormatError, match="only supports PPTX bytes") as excinfo:
        PptxPrimaryExtractionProvider().extract("doc_bad_crc", content)

    assert isinstance(excinfo.value.__cause__, zipfile.BadZipFile)


def _set_zip_member_compression_method(content: bytes, member: str, method: int) -> bytes:
    """Patch one ZIP member's local and central-directory compression method."""
    raw = bytearray(content)
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        info = archive.getinfo(member)
    method_bytes = method.to_bytes(2, "little")
    raw[info.header_offset + 8 : info.header_offset + 10] = method_bytes
    member_bytes = member.encode("utf-8")
    search_from = 0
    while True:
        cd_pos = raw.find(b"PK\x01\x02", search_from)
        assert cd_pos != -1, f"central directory entry not found for {member}"
        name_len = int.from_bytes(raw[cd_pos + 28 : cd_pos + 30], "little")
        extra_len = int.from_bytes(raw[cd_pos + 30 : cd_pos + 32], "little")
        comment_len = int.from_bytes(raw[cd_pos + 32 : cd_pos + 34], "little")
        local_offset = int.from_bytes(raw[cd_pos + 42 : cd_pos + 46], "little")
        entry_name = bytes(raw[cd_pos + 46 : cd_pos + 46 + name_len])
        if local_offset == info.header_offset and entry_name == member_bytes:
            raw[cd_pos + 10 : cd_pos + 12] = method_bytes
            return bytes(raw)
        search_from = cd_pos + 46 + name_len + extra_len + comment_len


@pytest.mark.parametrize(
    "member",
    ["ppt/presentation.xml", _RELS_PART, "ppt/slides/slide1.xml"],
)
def test_pptx_rejects_unsupported_zip_compression_member(member: str) -> None:
    content = _set_zip_member_compression_method(_ordered_deck(), member, method=9)
    with zipfile.ZipFile(io.BytesIO(content)) as archive, pytest.raises(NotImplementedError):
        archive.read(member)

    with pytest.raises(UnsupportedDocumentFormatError, match="only supports PPTX bytes") as excinfo:
        PptxPrimaryExtractionProvider().extract("doc_unsupported_zip", content)

    assert isinstance(excinfo.value.__cause__, NotImplementedError)
    assert read_pptx_ordered_slides(content) is None
    assert read_pptx_monthly_return_rows("doc_unsupported_zip", content) is None
