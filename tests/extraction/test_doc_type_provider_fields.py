"""Focused provider tests for document-type profile fields.

Covers ``operations.inception_date`` (DDQ profile) and ``commentary.market_update``
(monthly letter profile) across the Doc-Lineage PDF adapter and PPTX primary provider.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from inv_man_intake.extraction.confidence import (
    evaluate_thresholds,
    load_threshold_config,
    select_threshold_profile,
)
from inv_man_intake.extraction.doc_type import DocumentType
from inv_man_intake.extraction.providers.base import validate_extracted_document_result
from inv_man_intake.extraction.providers.doc_lineage_adapter import DocLineageExtractionProvider
from inv_man_intake.extraction.providers.pptx_primary import PptxPrimaryExtractionProvider

_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "extraction_thresholds.yaml"
_GLOBAL_KEY_FIELDS = (
    "terms.management_fee",
    "performance.net_return_1y",
    "operations.aum",
)


@dataclass(frozen=True)
class _Span:
    text: str
    page: int
    bbox: tuple[float, float, float, float] | None = None
    source: str = "text_layer"


@dataclass(frozen=True)
class _Coverage:
    pages_with_text_layer: int
    pages_recognized: int
    pages_unreadable: int


@dataclass(frozen=True)
class _Document:
    spans: list[_Span]
    coverage: _Coverage


def _build_pptx(slides: list[tuple[str, ...]]) -> bytes:
    """Build an in-memory OOXML PPTX with explicit slide order relationships."""

    slide_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
    slide_ids: list[str] = []
    rels: list[str] = []
    slide_xmls: list[tuple[str, str]] = []

    for index, lines in enumerate(slides, start=1):
        rel_id = f"rId{index}"
        slide_ids.append(f'<p:sldId id="{255 + index}" r:id="{rel_id}"/>')
        rels.append(
            f'<Relationship Id="{rel_id}" Type="{slide_type}" Target="slides/slide{index}.xml"/>'
        )
        paragraphs = "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in lines)
        slide_xmls.append(
            (
                f"ppt/slides/slide{index}.xml",
                '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                f"<p:cSld><p:spTree><p:sp><p:txBody>{paragraphs}</p:txBody></p:sp>"
                "</p:spTree></p:cSld></p:sld>",
            )
        )

    presentation = (
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<p:sldIdLst>{''.join(slide_ids)}</p:sldIdLst></p:presentation>"
    )
    rels_xml = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{''.join(rels)}</Relationships>"
    )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        archive.writestr("ppt/_rels/presentation.xml.rels", rels_xml)
        for path, xml in slide_xmls:
            archive.writestr(path, xml)
    return buffer.getvalue()


def _build_pdf(pages: list[tuple[str, ...]]) -> bytes:
    """Build an in-memory multi-page PDF via ReportLab."""

    from reportlab.pdfgen import canvas

    stream = io.BytesIO()
    pdf = canvas.Canvas(stream)
    for page_index, lines in enumerate(pages):
        if page_index > 0:
            pdf.showPage()
        y = 720
        for line in lines:
            pdf.drawString(72, y, line)
            y -= 24
    pdf.save()
    return stream.getvalue()


def test_doc_lineage_extracts_inception_date_and_market_update_with_page_provenance() -> None:
    document = _Document(
        spans=[
            _Span(
                "Due Diligence Questionnaire Management Fee: 1.50% "
                "AUM: $420M Inception Date: 2019-06-01 Key person risk: Low",
                page=1,
                bbox=(10.0, 20.0, 300.0, 40.0),
            ),
            _Span(
                "Monthly Investor Letter Net return 1y: 8.40% "
                "Market update: Credit spreads tightened across IG issuers in Q1. "
                "Benchmark: Bloomberg US Aggregate",
                page=2,
                bbox=(12.0, 24.0, 420.0, 48.0),
            ),
        ],
        coverage=_Coverage(pages_with_text_layer=2, pages_recognized=0, pages_unreadable=0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    result = provider.extract("doc-pdf-profile-fields", b"%PDF-synthetic")
    validate_extracted_document_result(result)
    fields = {field.key: field for field in result.fields}

    inception = fields["operations.inception_date"]
    assert inception.value == "2019-06-01"
    assert inception.source_page == 1
    assert inception.location is not None
    assert inception.location.source_doc_id == "doc-pdf-profile-fields"
    assert inception.location.source_page == 1
    assert inception.location.bbox == (10.0, 20.0, 300.0, 40.0)
    assert inception.method == "doc-lineage:text_layer"
    assert inception.snippet == "Inception Date: 2019-06-01"
    assert inception.snippet_metadata is not None
    assert inception.snippet_metadata.kind == "regex-match"

    market_update = fields["commentary.market_update"]
    assert market_update.value == "Credit spreads tightened across IG issuers in Q1."
    assert market_update.source_page == 2
    assert market_update.location is not None
    assert market_update.location.source_doc_id == "doc-pdf-profile-fields"
    assert market_update.location.source_page == 2
    assert market_update.location.bbox == (12.0, 24.0, 420.0, 48.0)
    assert market_update.method == "doc-lineage:text_layer"
    assert (
        market_update.snippet == "Market update: Credit spreads tightened across IG issuers in Q1."
    )
    assert market_update.snippet_metadata is not None
    assert market_update.snippet_metadata.kind == "regex-match"

    assert fields["operations.aum"].value == "$420M"
    assert fields["team.key_person_risk"].value == "Low"
    assert fields["benchmark.name"].value == "Bloomberg US Aggregate"


def test_doc_lineage_extracts_both_fields_from_real_pdf_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = pytest.importorskip("doc_lineage.extract")
    monkeypatch.setattr(upstream, "default_ocr_backend", lambda: None)

    pdf_bytes = _build_pdf(
        [
            (
                "Due Diligence Questionnaire",
                "Management Fee: 1.50%",
                "AUM: $420M",
                "Inception Date: January 15, 2019",
            ),
            (
                "Monthly Investor Letter",
                "Net return 1y: 9.10%",
                "Market update: Sovereign yields stabilized as inflation cooled.",
            ),
        ]
    )

    provider = DocLineageExtractionProvider()
    result = provider.extract("real-pdf-profile-fields", pdf_bytes)
    validate_extracted_document_result(result)
    fields = {field.key: field for field in result.fields}

    assert fields["operations.inception_date"].value == "January 15, 2019"
    assert fields["operations.inception_date"].source_page == 1
    assert fields["operations.inception_date"].location is not None
    assert fields["operations.inception_date"].location.source_page == 1
    assert fields["operations.inception_date"].method == "doc-lineage:text_layer"

    assert (
        fields["commentary.market_update"].value
        == "Sovereign yields stabilized as inflation cooled."
    )
    assert fields["commentary.market_update"].source_page == 2
    assert fields["commentary.market_update"].location is not None
    assert fields["commentary.market_update"].location.source_page == 2
    assert fields["commentary.market_update"].method == "doc-lineage:text_layer"


def test_pptx_primary_extracts_inception_date_and_market_update_with_slide_provenance() -> None:
    pptx_bytes = _build_pptx(
        [
            (
                "Harborline Credit Fund - Due Diligence Summary",
                "Management fee: 1.25%",
                "AUM: $750M",
                "Inception date: 2018-03-01",
            ),
            (
                "Monthly Investor Update",
                "Net return 1y: 8.40%",
                "Market update: Investment-grade spreads narrowed 15 bps in Q1.",
            ),
        ]
    )

    provider = PptxPrimaryExtractionProvider()
    result = provider.extract("doc-pptx-profile-fields", pptx_bytes)
    validate_extracted_document_result(result)
    fields = {field.key: field for field in result.fields}

    inception = fields["operations.inception_date"]
    assert inception.value == "2018-03-01"
    assert inception.source_page == 1
    assert inception.location is not None
    assert inception.location.source_doc_id == "doc-pptx-profile-fields"
    assert inception.location.source_page == 1
    assert inception.method == "pptx-primary"
    assert inception.snippet == "Inception date: 2018-03-01"
    assert inception.snippet_metadata is not None
    assert inception.snippet_metadata.kind == "regex-match"

    market_update = fields["commentary.market_update"]
    assert market_update.value == "Investment-grade spreads narrowed 15 bps in Q1"
    assert market_update.source_page == 2
    assert market_update.location is not None
    assert market_update.location.source_doc_id == "doc-pptx-profile-fields"
    assert market_update.location.source_page == 2
    assert market_update.method == "pptx-primary"
    assert market_update.snippet == "Market update: Investment-grade spreads narrowed 15 bps in Q1."
    assert market_update.snippet_metadata is not None
    assert market_update.snippet_metadata.kind == "regex-match"


def test_label_variants_and_boundary_guards_do_not_misextract() -> None:
    document = _Document(
        spans=[
            _Span(
                "Strategy Inception Date: 2021-01-15 "
                "Market commentary: Equity volatility remained muted; financials led gains.",
                page=1,
            ),
        ],
        coverage=_Coverage(pages_with_text_layer=1, pages_recognized=0, pages_unreadable=0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    result = provider.extract("doc-variants", b"%PDF-variants")
    fields = {field.key: field for field in result.fields}
    assert fields["operations.inception_date"].value == "2021-01-15"
    assert (
        fields["commentary.market_update"].value
        == "Equity volatility remained muted; financials led gains."
    )
    assert "strategy.name" not in fields

    negative_doc = _Document(
        spans=[
            _Span(
                "Inception Date 1-Year 3-Year 5-Year 10-Year\n"
                "Inception Date:\n"
                "AUM: $500M\n"
                "Market update:\n"
                "Net return 1y: 6.20%",
                page=1,
            ),
        ],
        coverage=_Coverage(pages_with_text_layer=1, pages_recognized=0, pages_unreadable=0),
    )
    negative_provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: negative_doc,
        cache_factory=lambda: object(),
    )
    negative_result = negative_provider.extract("doc-negative", b"%PDF-negative")
    negative_keys = {field.key for field in negative_result.fields}
    assert "operations.inception_date" not in negative_keys
    assert "commentary.market_update" not in negative_keys
    assert "operations.aum" in negative_keys
    assert "performance.net_return_1y" in negative_keys


def test_extracted_profile_fields_satisfy_ddq_and_monthly_letter_thresholds() -> None:
    config = load_threshold_config(_CONFIG_PATH)

    ddq_doc = _Document(
        spans=[
            _Span(
                "Due Diligence Questionnaire Management Fee: 1.50% "
                "AUM: $420M Inception Date: 2019-06-01",
                page=1,
            ),
        ],
        coverage=_Coverage(pages_with_text_layer=1, pages_recognized=0, pages_unreadable=0),
    )
    ddq_result = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: ddq_doc,
        cache_factory=lambda: object(),
    ).extract("doc-ddq", b"%PDF-ddq")

    ddq_key_fields, ddq_config = select_threshold_profile(
        document_type=DocumentType.DDQ,
        key_fields=_GLOBAL_KEY_FIELDS,
        config=config,
    )
    ddq_decision = evaluate_thresholds(
        result=ddq_result,
        key_fields=ddq_key_fields,
        config=ddq_config,
    )
    assert ddq_decision.key_field_coverage_ratio == 1.0
    assert ddq_decision.auto_pass_document is True
    assert ddq_decision.escalate is False

    monthly_pptx = _build_pptx(
        [
            (
                "Monthly Commentary",
                "Net return 1y: 7.25%",
                "Market update: Rates rallied after benign CPI prints.",
            ),
        ]
    )
    monthly_result = PptxPrimaryExtractionProvider().extract("doc-monthly-pptx", monthly_pptx)
    monthly_key_fields, monthly_config = select_threshold_profile(
        document_type=DocumentType.MONTHLY_LETTER,
        key_fields=_GLOBAL_KEY_FIELDS,
        config=config,
    )
    monthly_decision = evaluate_thresholds(
        result=monthly_result,
        key_fields=monthly_key_fields,
        config=monthly_config,
    )
    assert monthly_decision.key_field_coverage_ratio == 1.0
    assert monthly_decision.auto_pass_document is True
    assert monthly_decision.escalate is False
