"""Doc-Lineage adapter contract, including page provenance and unreadable pages."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import pytest

from inv_man_intake.extraction.providers.doc_lineage_adapter import (
    DocLineageExtractionProvider,
    DocumentTextCoverage,
    IncompleteExtractionError,
    document_text_coverage_from_upstream,
    visible_text_from_pdf,
)


@dataclass(frozen=True)
class _Span:
    text: str
    page: int | None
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


def _synthetic_pdf() -> bytes:
    from reportlab.pdfgen import canvas

    stream = BytesIO()
    pdf = canvas.Canvas(stream)
    pdf.drawString(72, 720, "Strategy asset class: Equity page 99")
    pdf.showPage()
    pdf.drawString(72, 720, "AUM: $42M")
    pdf.save()
    return stream.getvalue()


def _mixed_pdf() -> bytes:
    from reportlab.pdfgen import canvas

    stream = BytesIO()
    pdf = canvas.Canvas(stream)
    pdf.drawString(72, 720, "Strategy asset class: Equity")
    pdf.showPage()
    pdf.showPage()
    pdf.save()
    return stream.getvalue()


def test_document_text_coverage_from_upstream_no_readable_pages() -> None:
    class _UpstreamCoverage:
        pages_with_text_layer = 0
        pages_recognized = 0
        pages_unreadable = 3

    assert document_text_coverage_from_upstream(_UpstreamCoverage()) == DocumentTextCoverage(
        pages_with_text=0,
        text_basis=None,
        pages_with_text_layer=0,
        pages_recognized=0,
        pages_unreadable=3,
    )


def test_document_text_coverage_from_upstream_ocr_only() -> None:
    class _UpstreamCoverage:
        pages_with_text_layer = 0
        pages_recognized = 2
        pages_unreadable = 0

    assert document_text_coverage_from_upstream(_UpstreamCoverage()) == DocumentTextCoverage(
        pages_with_text=2,
        text_basis="ocr",
        pages_with_text_layer=0,
        pages_recognized=2,
        pages_unreadable=0,
    )


def test_adapter_reports_native_only_coverage() -> None:
    document = _Document(
        spans=[_Span("Strategy asset class: Equity", 1)],
        coverage=_Coverage(1, 0, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    result = provider.extract("doc-native", b"%PDF-test")

    assert result.coverage == DocumentTextCoverage(
        pages_with_text=1,
        text_basis="native",
        pages_with_text_layer=1,
        pages_recognized=0,
        pages_unreadable=0,
    )


def test_adapter_reports_mixed_text_basis_coverage() -> None:
    document = _Document(
        spans=[
            _Span("Strategy asset class: Equity", 1),
            _Span("Supplementary disclosure only", 2, source="ocr"),
        ],
        coverage=_Coverage(1, 1, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    result = provider.extract("doc-mixed", b"%PDF-test")

    assert len(result.fields) == 1
    assert result.coverage == DocumentTextCoverage(
        pages_with_text=2,
        text_basis="mixed",
        pages_with_text_layer=1,
        pages_recognized=1,
        pages_unreadable=0,
    )


def test_adapter_excludes_unreadable_pages_from_measurable_text() -> None:
    document = _Document(
        spans=[_Span("AUM: $42M", 1)],
        coverage=_Coverage(1, 0, 1),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    with pytest.raises(IncompleteExtractionError) as caught:
        provider.extract("doc-partial", b"%PDF-test")

    partial = caught.value.partial_result
    assert partial.coverage == DocumentTextCoverage(
        pages_with_text=1,
        text_basis="native",
        pages_with_text_layer=1,
        pages_recognized=0,
        pages_unreadable=1,
    )


def test_adapter_emits_page_pointers(monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = pytest.importorskip("doc_lineage.extract")
    monkeypatch.setattr(upstream, "default_ocr_backend", lambda: None)
    provider = DocLineageExtractionProvider()

    result = provider.extract("intake-123", _synthetic_pdf())

    assert result.source_doc_id == "intake-123"
    fields = {field.key: field for field in result.fields}
    assert fields["strategy.asset_class"].source_page == 1
    assert fields["strategy.asset_class"].value == "Equity"
    assert fields["strategy.asset_class"].location.source_page == 1
    assert fields["operations.aum"].source_page == 2
    assert fields["operations.aum"].location.source_page == 2
    assert all(field.method == "doc-lineage:text_layer" for field in fields.values())


def test_adapter_rejects_missing_page_pointer() -> None:
    document = _Document(
        spans=[_Span("AUM: $42M", None)],
        coverage=_Coverage(1, 0, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    with pytest.raises(ValueError, match="invalid PDF page pointer"):
        provider.extract("doc-null-page", b"%PDF-test")


def test_adapter_uses_upstream_ocr_for_one_scanned_page() -> None:
    upstream = pytest.importorskip("doc_lineage.extract")
    pytest.importorskip("pypdfium2")

    class Recognizer:
        def recognize(self, _image: object, *, rotation: int) -> str:
            assert rotation == 0
            return "AUM: $42M"

    def extract(path: Path, **kwargs: object) -> object:
        return upstream.extract(path, ocr_backend=Recognizer(), **kwargs)

    provider = DocLineageExtractionProvider(
        extractor=extract,
        cache_factory=upstream.ExtractCache,
    )

    result = provider.extract("mixed-pdf", _mixed_pdf())

    fields = {field.key: field for field in result.fields}
    assert fields["strategy.asset_class"].source_page == 1
    assert fields["strategy.asset_class"].method == "doc-lineage:text_layer"
    assert fields["operations.aum"].source_page == 2
    assert fields["operations.aum"].method == "doc-lineage:ocr"


def test_adapter_preserves_stepped_management_fee_schedule() -> None:
    document = _Document(
        spans=[
            _Span(
                "Management Fee: 1.75% during the Commitment Period and 1.25% thereafter",
                1,
                (1, 2, 3, 4),
            ),
        ],
        coverage=_Coverage(1, 0, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    result = provider.extract("doc-schedule", b"%PDF-test")

    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 2
    assert [field.value for field in fee_fields] == ["1.75%", "1.25%"]
    assert [field.snippet for field in fee_fields] == [
        "1.75% during the Commitment Period",
        "1.25% thereafter",
    ]
    assert all(field.source_page == 1 for field in fee_fields)
    assert fee_fields[0].location.bbox == (1, 2, 3, 4)


def test_adapter_stepped_management_fee_rejects_preferred_return_as_second_tier() -> None:
    """Regression: label2 must not treat unrelated ``and <rate>`` prose as a fee tier."""

    from inv_man_intake.extraction.providers.primary import (
        management_fee_schedule_step,
        parse_management_fee_schedule,
    )

    span_text = (
        "Management Fee: 1.25% during the life of the fund and "
        "8.5% preferred return applies to distributions."
    )
    assert parse_management_fee_schedule(span_text) is None

    document = _Document(
        spans=[_Span(span_text, 1, (1, 2, 3, 4))],
        coverage=_Coverage(1, 0, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )
    result = provider.extract("doc-preferred-return", b"%PDF-test")
    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    steps = [management_fee_schedule_step(field) for field in fee_fields]
    assert steps.count((1, "preferred return applies to distributions")) == 0
    assert all(step is None or step[0] != 1 for step in steps)


def test_adapter_stepped_management_fee_label_and_snippet_stop_at_tier() -> None:
    document = _Document(
        spans=[
            _Span(
                "Management Fee: 1.25% during the life of the fund and 1.25% thereafter\n"
                "Net return 1y: 8.5%",
                1,
                (1, 2, 3, 4),
            ),
        ],
        coverage=_Coverage(1, 0, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )
    result = provider.extract("doc-tier-label-cap", b"%PDF-test")
    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 2
    by_snippet = {field.snippet: field for field in fee_fields}
    tier_two = by_snippet["1.25% thereafter"]
    from inv_man_intake.extraction.providers.primary import management_fee_schedule_step

    assert management_fee_schedule_step(tier_two) == (1, "thereafter")


def test_split_fee_schedule_keeps_other_fields_on_both_pages() -> None:
    document = _Document(
        spans=[
            _Span(
                "Performance fee: 20% Management Fee: 1.75% during the Commitment Period and",
                1,
                (1, 2, 3, 4),
            ),
            _Span("1.25% thereafter Net return 1y: 8.5%", 2, (5, 6, 7, 8)),
        ],
        coverage=_Coverage(2, 0, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    result = provider.extract("doc-split-other-fields", b"%PDF-test")

    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 2
    assert {field.value for field in fee_fields} == {"1.75%", "1.25%"}
    by_page_fee = {field.source_page: field for field in fee_fields}
    assert by_page_fee[1].value == "1.75%"
    assert by_page_fee[2].value == "1.25%"

    fields = {field.key: field for field in result.fields}
    performance_fee = fields["terms.performance_fee"]
    assert performance_fee.value == "20%"
    assert performance_fee.source_page == 1
    assert performance_fee.location.source_page == 1
    assert performance_fee.location.bbox == (1, 2, 3, 4)

    net_return = fields["performance.net_return_1y"]
    assert net_return.value == "8.5%"
    assert net_return.source_page == 2
    assert net_return.location.source_page == 2
    assert net_return.location.bbox == (5, 6, 7, 8)


@pytest.mark.parametrize(
    ("first_span_ending", "second_span_opening"),
    [
        pytest.param("", "and ", id="before-and"),
        pytest.param(" and", "", id="after-and"),
    ],
)
@pytest.mark.parametrize(
    "span_sources",
    [
        pytest.param(("text_layer", "text_layer"), id="native-native"),
        pytest.param(("text_layer", "ocr"), id="native-then-ocr"),
        pytest.param(("ocr", "text_layer"), id="ocr-then-native"),
    ],
)
def test_adapter_split_span_stepped_management_fee_emits_per_span_provenance(
    first_span_ending: str,
    second_span_opening: str,
    span_sources: tuple[str, str],
) -> None:
    first_source, second_source = span_sources
    document = _Document(
        spans=[
            _Span(
                f"Management Fee: 1.75% during the Commitment Period{first_span_ending}",
                1,
                (1, 2, 3, 4),
                source=first_source,
            ),
            _Span(
                f"{second_span_opening}1.25% thereafter",
                2,
                (5, 6, 7, 8),
                source=second_source,
            ),
        ],
        coverage=_Coverage(2, 0, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )
    result = provider.extract("doc-split-span", b"%PDF-test")
    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 2
    by_page = {field.source_page: field for field in fee_fields}
    assert by_page[1].value == "1.75%"
    assert by_page[1].location.bbox == (1, 2, 3, 4)
    assert by_page[1].method == f"doc-lineage:{first_source}"
    assert by_page[2].value == "1.25%"
    assert by_page[2].location.bbox == (5, 6, 7, 8)
    assert by_page[2].method == f"doc-lineage:{second_source}"


def test_adapter_ignores_unrelated_percentages_near_fee_text() -> None:
    document = _Document(
        spans=[
            _Span(
                "Management Fee: 1.75% during the Commitment Period and 1.25% thereafter "
                "Net return 1y: 8.5%",
                1,
            ),
        ],
        coverage=_Coverage(1, 0, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    result = provider.extract("doc-unrelated", b"%PDF-test")

    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 2
    assert "8.5%" not in fee_fields[0].value
    assert "8.5%" not in fee_fields[1].value


@pytest.mark.parametrize(
    ("span_text", "expected"),
    [
        ("Strategy asset class: macro We trade global rates across G10", "macro"),
        ("Strategy asset class: macro; We trade global rates across G10", "macro"),
        ("Strategy asset class: Equity page 99", "Equity"),
    ],
)
def test_adapter_caps_strategy_asset_class_before_inline_prose(
    span_text: str, expected: str
) -> None:
    document = _Document(
        spans=[_Span(span_text, 1, (1, 2, 3, 4))],
        coverage=_Coverage(1, 0, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    result = provider.extract("doc-asset-class-cap", b"%PDF-test")

    fields = {field.key: field for field in result.fields}
    assert fields["strategy.asset_class"].value == expected


def test_adapter_maps_collapsed_labels_without_cross_page_values() -> None:
    document = _Document(
        spans=[
            _Span("Strategy asset class: Equity Management fee: 2%", 1, (1, 2, 3, 4)),
            _Span("AUM: $42M", 2, source="ocr"),
        ],
        coverage=_Coverage(1, 1, 0),
    )
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )

    result = provider.extract("doc-1", b"%PDF-test")

    fields = {field.key: field for field in result.fields}
    assert fields["strategy.asset_class"].value == "Equity"
    assert fields["terms.management_fee"].value == "2%"
    assert fields["strategy.asset_class"].location.bbox == (1, 2, 3, 4)
    assert fields["operations.aum"].source_page == 2
    assert fields["operations.aum"].method == "doc-lineage:ocr"


def test_adapter_reports_unreadable_pages_and_cleans_temporary_pdf() -> None:
    paths: list[Path] = []

    def extract(path: Path, **kwargs: object) -> _Document:
        assert path.suffix == ".pdf"
        assert path.read_bytes() == b"sensitive PDF bytes"
        assert kwargs["ocr_enabled"] is True
        paths.append(path)
        return _Document(
            spans=[_Span("AUM: $42M", 1)],
            coverage=_Coverage(1, 0, 1),
        )

    provider = DocLineageExtractionProvider(extractor=extract, cache_factory=lambda: object())

    with pytest.raises(IncompleteExtractionError) as caught:
        provider.extract("doc-2", b"sensitive PDF bytes")

    assert caught.value.coverage.pages_unreadable == 1
    assert caught.value.partial_result.fields[0].source_page == 1
    assert paths and not paths[0].exists()


def test_visible_text_from_pdf_warns_on_extraction_failure() -> None:
    with pytest.warns(UserWarning, match="classifier_visible_text:pdf:extraction_failed"):
        assert visible_text_from_pdf(b"not-a-valid-pdf") == ""


def test_visible_text_reuses_pdf_loaded_during_extract() -> None:
    document = _Document(
        spans=[_Span("Strategy asset class: Equity", 1)],
        coverage=_Coverage(1, 0, 0),
    )
    loads = 0

    def extract(_path: Path, **_kwargs: object) -> _Document:
        nonlocal loads
        loads += 1
        return document

    provider = DocLineageExtractionProvider(extractor=extract, cache_factory=lambda: object())
    provider.extract("doc-cache", b"%PDF-test")
    assert loads == 1
    assert visible_text_from_pdf(b"%PDF-test") == "Strategy asset class: Equity"
    assert loads == 1


def test_adapter_cleans_temporary_pdf_after_upstream_failure() -> None:
    paths: list[Path] = []

    def extract(path: Path, **_kwargs: object) -> _Document:
        paths.append(path)
        raise ValueError("invalid PDF")

    provider = DocLineageExtractionProvider(extractor=extract, cache_factory=lambda: object())

    with pytest.raises(ValueError, match="invalid PDF"):
        provider.extract("doc-3", b"invalid")

    assert paths and not paths[0].exists()
