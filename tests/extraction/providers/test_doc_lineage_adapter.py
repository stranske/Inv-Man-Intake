"""Doc-Lineage adapter contract, including page provenance and unreadable pages."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import pytest

from inv_man_intake.extraction.providers.base import ExtractedField
from inv_man_intake.extraction.providers.doc_lineage_adapter import (
    DocLineageExtractionProvider,
    IncompleteExtractionError,
)
from inv_man_intake.extraction.providers.primary import management_fee_schedule_step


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


def test_adapter_cleans_temporary_pdf_after_upstream_failure() -> None:
    paths: list[Path] = []

    def extract(path: Path, **_kwargs: object) -> _Document:
        paths.append(path)
        raise ValueError("invalid PDF")

    provider = DocLineageExtractionProvider(extractor=extract, cache_factory=lambda: object())

    with pytest.raises(ValueError, match="invalid PDF"):
        provider.extract("doc-3", b"invalid")

    assert paths and not paths[0].exists()


def _fee_fields(spans: list[_Span]) -> list[ExtractedField]:
    document = _Document(spans=spans, coverage=_Coverage(1, 0, 0))
    provider = DocLineageExtractionProvider(
        extractor=lambda *_args, **_kwargs: document,
        cache_factory=lambda: object(),
    )
    result = provider.extract("doc-fee-schedule", b"%PDF-test")
    return [field for field in result.fields if field.key == "terms.management_fee"]


def test_adapter_preferred_return_clause_joined_by_and_stays_one_unstepped_fee() -> None:
    fee_fields = _fee_fields(
        [
            _Span(
                "Management Fee: 1.75% during the Commitment Period and 8% preferred return",
                1,
                (1, 2, 3, 4),
            )
        ]
    )

    assert [field.value for field in fee_fields] == ["1.75%"]
    assert management_fee_schedule_step(fee_fields[0]) is None
    assert fee_fields[0].snippet == "Management Fee: 1.75%"


@pytest.mark.parametrize(
    ("second_tier", "label"),
    [
        ("1.25% thereafter", "thereafter"),
        ("1.25% during the Extension Period", "during the Extension Period"),
    ],
)
def test_adapter_stops_second_tier_label_and_excerpt_before_net_return_field(
    second_tier: str, label: str
) -> None:
    fee_fields = _fee_fields(
        [
            _Span(
                f"Management Fee: 1.75% during the Commitment Period and {second_tier} "
                "Net return 1y: 8.4%",
                1,
                (1, 2, 3, 4),
            ),
        ]
    )

    assert [management_fee_schedule_step(field) for field in fee_fields] == [
        (0, "during the Commitment Period"),
        (1, label),
    ]
    assert [field.snippet for field in fee_fields] == [
        "1.75% during the Commitment Period",
        second_tier,
    ]


def test_adapter_keeps_split_fee_schedule_with_each_tier_span_page_and_bbox() -> None:
    first_span_text = "Management Fee: 1.75% during the Commitment Period"
    second_span_text = "and 1.25% thereafter Net return 1y: 8.4%"
    fee_fields = _fee_fields(
        [
            _Span("Strategy asset class: Equity", 1, (9, 9, 9, 9)),
            _Span(first_span_text, 2, (1, 2, 3, 4)),
            _Span(second_span_text, 3, (5, 6, 7, 8)),
        ]
    )

    assert [field.value for field in fee_fields] == ["1.75%", "1.25%"]
    assert [field.snippet for field in fee_fields] == [
        "1.75% during the Commitment Period",
        "1.25% thereafter",
    ]
    assert [management_fee_schedule_step(field) for field in fee_fields] == [
        (0, "during the Commitment Period"),
        (1, "thereafter"),
    ]
    assert [field.source_page for field in fee_fields] == [2, 3]
    assert [field.location.source_page for field in fee_fields] == [2, 3]
    assert [field.location.bbox for field in fee_fields] == [(1, 2, 3, 4), (5, 6, 7, 8)]
    offsets = [
        (field.snippet_metadata.char_start, field.snippet_metadata.char_end)
        for field in fee_fields
        if field.snippet_metadata is not None
    ]
    assert offsets == [(16, 50), (4, 20)]
    for field, source_text, (start, end) in zip(
        fee_fields, (first_span_text, second_span_text), offsets, strict=True
    ):
        assert source_text[start:end] == field.snippet


@pytest.mark.parametrize(
    "spans",
    [
        pytest.param(
            [
                _Span("Management Fee: 1.75% during the Commitment Period AUM: $42M", 2),
                _Span("and 1.25% thereafter", 3),
            ],
            id="field-after-first-tier",
        ),
        pytest.param(
            [
                _Span(
                    "Management Fee: 1.75% during the Commitment Period Net return: unavailable",
                    2,
                ),
                _Span("and 1.25% thereafter", 3),
            ],
            id="bare-net-return-after-first-tier",
        ),
        pytest.param(
            [
                _Span(
                    "Management Fee: 1.75% during the Commitment Period "
                    "Net return: unavailable and 1.25% thereafter",
                    2,
                ),
            ],
            id="bare-net-return-within-same-span",
        ),
        pytest.param(
            [
                _Span("Management Fee: 1.75% during the Commitment Period", 2),
                _Span("AUM: $42M and 1.25% thereafter", 3),
            ],
            id="field-before-continuation",
        ),
        pytest.param(
            [
                _Span("Management Fee: 1.75% during the Commitment Period", 2),
                _Span("and 1.25% thereafter", 4),
            ],
            id="non-adjacent-pages",
        ),
    ],
)
def test_adapter_does_not_continue_fee_schedule_across_a_boundary(spans: list[_Span]) -> None:
    fee_fields = _fee_fields(spans)

    assert [field.value for field in fee_fields] == ["1.75%"]
    assert management_fee_schedule_step(fee_fields[0]) is None
