"""Tests for packet-level manager profile assembly."""

from __future__ import annotations

import io
import sqlite3
from dataclasses import replace
from pathlib import Path
from zipfile import ZipFile

import pytest

import inv_man_intake.packet
from inv_man_intake.data.repository import FieldProvenanceRepository
from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type
from inv_man_intake.extraction.providers.base import ExtractedDocumentResult, ExtractedField
from inv_man_intake.extraction.service import DefaultExtractionService, ProviderTransportBackend
from inv_man_intake.intake.standard_elements import load_standard_element_library
from inv_man_intake.packet import ManagerProfile, PacketFile, ingest_packet
from inv_man_intake.run import run_pipeline
from tests.conftest import ensure_extraction_doc_lineage, stage_headless_reference_bundle


def test_multi_doc_packet_assembles_profile_and_reconciles() -> None:
    library = load_standard_element_library(
        {
            "version": "packet-test",
            "non_authoritative": True,
            "doc_types": {
                "deck": [
                    {
                        "key": "operations.aum",
                        "detector_name": "field_present",
                        "mandatory": True,
                    }
                ],
                "track_record": [
                    {
                        "key": "performance.net_return_1y",
                        "detector_name": "field_present",
                        "mandatory": True,
                    }
                ],
            },
        }
    )
    provider = _PacketProvider(
        {
            "deck": _result(
                source_doc_id="deck",
                provider_name="deck-provider",
                fields=(
                    _field("operations.aum", "$100.0M", "deck-regex", 0.91),
                    _field("terms.management_fee", "1.25%", "deck-regex", 0.88),
                ),
            ),
            "track": _result(
                source_doc_id="track",
                provider_name="track-provider",
                fields=(
                    _field("operations.aum", "$89.0M", "track-regex", 0.89),
                    _field("performance.net_return_1y", "12.5%", "track-regex", 0.87),
                ),
            ),
        }
    )

    profile = ingest_packet(
        (
            PacketFile(document_id="deck", content=b"deck packet", filename="deck.txt"),
            PacketFile(
                document_id="track",
                content=b"track_record packet",
                filename="track-record.txt",
            ),
        ),
        provider=provider,
        standard_library=library,
        packet_id="manager-packet",
    )

    assert profile.packet_id == "manager-packet"
    assert {document.document_id for document in profile.documents} == {"deck", "track"}
    assert profile.terms["terms.management_fee"] == "1.25%"
    assert profile.returns_metrics["performance.net_return_1y"] == "12.5%"
    assert profile.per_doc_standard_element_coverage["deck"][0].detected is True
    assert profile.per_doc_standard_element_coverage["track"][0].detected is True
    assert profile.escalations
    assert profile.escalations[0].startswith("cross_check_disagreement:operations.aum")
    assert profile.lineage_refs
    assert profile.scores["extraction_confidence"] > 0


def test_packet_rejects_duplicate_document_ids() -> None:
    provider = _PacketProvider(
        {
            "duplicate": _result(
                source_doc_id="duplicate",
                provider_name="provider",
                fields=(),
            )
        }
    )

    try:
        ingest_packet(
            (
                PacketFile(document_id="duplicate", content=b"left"),
                PacketFile(document_id="duplicate", content=b"right"),
            ),
            provider=provider,
            standard_library=_library_for_doc_type("duplicate"),
        )
    except ValueError as exc:
        assert "document_id values must be unique" in str(exc)
    else:  # pragma: no cover - assertion branch
        raise AssertionError("duplicate document ids should fail fast")


def test_packet_requires_one_extraction_source() -> None:
    with pytest.raises(TypeError, match="extraction_service or provider"):
        ingest_packet(
            (PacketFile(document_id="deck", content=b"deck"),),
            standard_library=_library_for_doc_type("deck"),
        )


def test_packet_rejects_ambiguous_extraction_sources() -> None:
    provider = _PacketProvider(
        {
            "deck": _result(
                source_doc_id="deck",
                provider_name="deck-provider",
                fields=(),
            )
        }
    )

    with pytest.raises(TypeError, match="not both"):
        ingest_packet(
            (PacketFile(document_id="deck", content=b"deck"),),
            extraction_service=provider,
            provider=provider,
            standard_library=_library_for_doc_type("deck"),
        )


def test_manager_profile_mappings_are_read_only() -> None:
    profile = ingest_packet(
        (PacketFile(document_id="deck", content=b"deck"),),
        provider=_PacketProvider(
            {
                "deck": _result(
                    source_doc_id="deck",
                    provider_name="deck-provider",
                    fields=(_field("identity.manager", "Alpha", "deck", 0.9),),
                )
            }
        ),
        standard_library=_library_for_doc_type("deck"),
    )

    for mapping in (
        profile.identity,
        profile.terms,
        profile.returns_metrics,
        profile.per_doc_standard_element_coverage,
        profile.scores,
    ):
        assert type(mapping).__name__ == "mappingproxy"


def test_multi_doc_packet_fails_without_reconciliation() -> None:
    profile = ingest_packet(
        (
            PacketFile(document_id="left", content=b"left"),
            PacketFile(document_id="right", content=b"right"),
        ),
        provider=_PacketProvider(
            {
                "left": _result(
                    source_doc_id="left",
                    provider_name="left-provider",
                    fields=(_field("operations.aum", "$100M", "left", 0.9),),
                ),
                "right": _result(
                    source_doc_id="right",
                    provider_name="right-provider",
                    fields=(_field("operations.aum", "$80M", "right", 0.8),),
                ),
            }
        ),
        standard_library=load_standard_element_library(
            {
                "version": "packet-test",
                "non_authoritative": True,
                "doc_types": {
                    "left": [
                        {
                            "key": "operations.aum",
                            "detector_name": "field_present",
                            "mandatory": True,
                        }
                    ]
                },
            },
        ),
    )

    assert profile.escalations, "disabling cross-document reconciliation must fail this gate"


def test_packet_routes_throwaway_doc_type_through_library_data() -> None:
    throwaway_doc_type = "library_added_packet_type"
    library = load_standard_element_library(
        {
            "version": "packet-test",
            "non_authoritative": True,
            "doc_types": {
                throwaway_doc_type: [
                    {
                        "key": "custom.metric",
                        "detector_name": "field_present",
                        "mandatory": False,
                    }
                ]
            },
        }
    )

    profile = ingest_packet(
        (PacketFile(document_id="custom", content=throwaway_doc_type.encode()),),
        provider=_PacketProvider(
            {
                "custom": _result(
                    source_doc_id="custom",
                    provider_name="custom-provider",
                    fields=(_field("custom.metric", "present", "custom", 0.8),),
                )
            }
        ),
        standard_library=library,
    )

    assert profile.documents[0].document_type == throwaway_doc_type
    assert profile.per_doc_standard_element_coverage["custom"][0].detected is True
    packet_source = Path(inv_man_intake.packet.__file__).read_text()
    assert throwaway_doc_type not in packet_source
    assert "custom.metric" not in packet_source


def test_packet_library_doc_type_fallback_is_delimiter_aware() -> None:
    library = load_standard_element_library(
        {
            "version": "packet-test",
            "non_authoritative": True,
            "doc_types": {
                "deck": [
                    {
                        "key": "operations.aum",
                        "detector_name": "field_present",
                        "mandatory": True,
                    }
                ]
            },
        }
    )

    profile = ingest_packet(
        (PacketFile(document_id="feedback", content=b"customer feedback"),),
        provider=_PacketProvider(
            {
                "feedback": _result(
                    source_doc_id="feedback",
                    provider_name="feedback-provider",
                    fields=(_field("operations.aum", "$100M", "feedback", 0.8),),
                )
            }
        ),
        standard_library=library,
    )

    assert profile.documents[0].document_type == "unknown"
    assert profile.per_doc_standard_element_coverage["feedback"] == ()


def test_packet_numeric_detector_uses_field_values_payload() -> None:
    library = load_standard_element_library(
        {
            "version": "packet-test",
            "non_authoritative": True,
            "doc_types": {
                "deck": [
                    {
                        "key": "operations.aum",
                        "detector_name": "numeric_field_present",
                        "mandatory": True,
                    }
                ]
            },
        }
    )

    profile = ingest_packet(
        (PacketFile(document_id="deck", content=b"deck"),),
        provider=_PacketProvider(
            {
                "deck": _result(
                    source_doc_id="deck",
                    provider_name="deck-provider",
                    fields=(_field("operations.aum", "$100.0M", "deck", 0.8),),
                )
            }
        ),
        standard_library=library,
    )

    assert profile.per_doc_standard_element_coverage["deck"][0].detected is True


def test_packet_flags_missing_mandatory_elements() -> None:
    profile = ingest_packet(
        (PacketFile(document_id="deck", content=b"deck"),),
        provider=_PacketProvider(
            {
                "deck": _result(
                    source_doc_id="deck",
                    provider_name="deck-provider",
                    fields=(),
                )
            }
        ),
        standard_library=_library_for_doc_type("deck"),
    )

    assert profile.flagged_non_standard_items == ("deck:operations.aum:missing_mandatory",)


@pytest.mark.parametrize("confidence", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("invalid_document", ["first", "second"])
@pytest.mark.parametrize("use_service", [False, True])
def test_packet_rejects_non_finite_provider_confidence(
    confidence: float, invalid_document: str, use_service: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = {
        document_id: _result(
            source_doc_id=document_id,
            provider_name="swappable-provider",
            fields=(
                _field(
                    "operations.aum",
                    "$100.0M",
                    "provider",
                    confidence if document_id == invalid_document else 0.9,
                ),
            ),
        )
        for document_id in ("first", "second")
    }
    provider = _PacketProvider(results)
    source = (
        {"extraction_service": DefaultExtractionService(ProviderTransportBackend(provider))}
        if use_service
        else {"provider": provider}
    )
    classified: list[str] = []
    classify = inv_man_intake.packet._classify_packet_document

    def record_classification(**kwargs):
        classified.append(kwargs["packet_file"].document_id)
        return classify(**kwargs)

    monkeypatch.setattr(inv_man_intake.packet, "_classify_packet_document", record_classification)
    with pytest.raises(ValueError, match="confidence"):
        ingest_packet(
            tuple(PacketFile(document_id=key, content=b"deck") for key in results),
            standard_library=_library_for_doc_type("deck"),
            **source,
        )
    assert classified == ([] if invalid_document == "first" else ["first"])


@pytest.mark.parametrize("confidence", [0.0, 1.0])
def test_packet_accepts_provider_confidence_boundaries(confidence: float) -> None:
    profile = ingest_packet(
        (PacketFile(document_id="deck", content=b"deck"),),
        provider=_PacketProvider(
            {
                "deck": _result(
                    source_doc_id="deck",
                    provider_name="provider",
                    fields=(_field("operations.aum", "$100.0M", "provider", confidence),),
                )
            }
        ),
        standard_library=_library_for_doc_type("deck"),
    )
    assert profile.scores["extraction_confidence"] == confidence


def test_packet_classification_content_pdf_visible_without_doc_lineage_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    from inv_man_intake.packet import PacketFile, _classification_content

    real_import = builtins.__import__

    def guarded_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "inv_man_intake.extraction.providers.doc_lineage_adapter":
            raise ModuleNotFoundError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)

    fixture = Path("tests/fixtures/extraction/summit_arc_investment_update.pdf")
    extraction = ExtractedDocumentResult(
        source_doc_id="deck",
        provider_name="packet-test",
        fields=(),
    )
    content = _classification_content(
        packet_file=PacketFile(
            document_id="deck",
            content=fixture.read_bytes(),
            filename="deck.pdf",
        ),
        extraction=extraction,
    )
    classifier_text = "\n".join(content).casefold()
    assert "strategy asset class" in classifier_text


def test_packet_classification_content_uses_visible_pdf_text(tmp_path: Path) -> None:
    ensure_extraction_doc_lineage()
    from pypdf import PdfReader, PdfWriter

    from inv_man_intake.packet import PacketFile, _classification_content

    fixture = Path("tests/fixtures/extraction/summit_arc_investment_update_conforming.pdf")
    base_bytes = fixture.read_bytes()
    reader = PdfReader(io.BytesIO(base_bytes))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.add_metadata({"/Subject": "hidden ddq routing marker"})
    marked = io.BytesIO()
    writer.write(marked)
    extraction = ExtractedDocumentResult(
        source_doc_id="deck",
        provider_name="packet-test",
        fields=(),
    )
    baseline = _classification_content(
        packet_file=PacketFile(document_id="deck", content=base_bytes, filename="deck.pdf"),
        extraction=extraction,
    )
    hidden = _classification_content(
        packet_file=PacketFile(
            document_id="deck",
            content=marked.getvalue(),
            filename="deck.pdf",
        ),
        extraction=extraction,
    )
    classifier_text = "\n".join(baseline).casefold()
    assert "strategy asset class" in classifier_text
    assert classifier_text == "\n".join(hidden).casefold()
    assert baseline == hidden
    assert "ddq" not in "\n".join(hidden).casefold()


def test_packet_classification_content_classifies_visible_pptx_title(tmp_path: Path) -> None:
    from xml.sax.saxutils import escape

    from inv_man_intake.packet import PacketFile, _classification_content

    source = Path("tests/fixtures/extraction/harborline_strategy_review.pptx")
    target = tmp_path / "ddq-title.pptx"
    slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
        "<a:p><a:r><a:t>Due Diligence Questionnaire</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    metadata_slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
        f"<a:p><a:r><a:t>{escape('fund addqm routing')}</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    with ZipFile(source) as original, ZipFile(target, "w") as updated:
        for info in original.infolist():
            data = original.read(info.filename)
            if info.filename == "ppt/presentation.xml":
                data = data.replace(
                    b"</p:sldIdLst>",
                    b'<p:sldId id="258" r:id="rId3"/><p:sldId id="259" r:id="rId4"/></p:sldIdLst>',
                )
            elif info.filename == "ppt/_rels/presentation.xml.rels":
                data = data.replace(
                    b"</Relationships>",
                    b'<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
                    b'Target="slides/slide3.xml"/>'
                    b'<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
                    b'Target="slides/slide4.xml"/></Relationships>',
                )
            updated.writestr(info, data)
        updated.writestr("ppt/slides/slide3.xml", slide)
        updated.writestr("ppt/slides/slide4.xml", metadata_slide)

    extraction = ExtractedDocumentResult(
        source_doc_id="deck",
        provider_name="packet-test",
        fields=(),
    )
    titled = _classification_content(
        packet_file=PacketFile(
            document_id="deck",
            content=target.read_bytes(),
            filename="manager-deck.pptx",
        ),
        extraction=extraction,
    )
    assert classify_doc_type(titled) is DocumentType.DDQ
    assert classify_doc_type(("fund addqm routing",)) is DocumentType.UNKNOWN


def _disable_doc_lineage_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def guarded_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "inv_man_intake.extraction.providers.doc_lineage_adapter":
            raise ModuleNotFoundError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)


def test_packet_classification_pdf_fallback_ignores_unrendered_stream_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reportlab.pdfgen import canvas

    from inv_man_intake.packet import PacketFile, _classification_content

    def build_pdf(comment: str = "") -> bytes:
        stream = io.BytesIO()
        pdf = canvas.Canvas(stream, pageCompression=0, invariant=1)
        pdf.drawString(72, 720, "Quarterly strategy review")
        pdf.addLiteral(comment)
        pdf.save()
        return stream.getvalue()

    _disable_doc_lineage_adapter(monkeypatch)
    extraction = ExtractedDocumentResult(
        source_doc_id="deck",
        provider_name="packet-test",
        fields=(),
    )
    baseline = _classification_content(
        packet_file=PacketFile(document_id="deck", content=build_pdf(), filename="deck.pdf"),
        extraction=extraction,
    )
    commented = _classification_content(
        packet_file=PacketFile(
            document_id="deck", content=build_pdf("% (ddq)"), filename="deck.pdf"
        ),
        extraction=extraction,
    )
    assert "Quarterly strategy review" in baseline[0]
    assert commented == baseline
    assert classify_doc_type(baseline) is DocumentType.UNKNOWN
    assert classify_doc_type(commented) is DocumentType.UNKNOWN


def test_packet_classification_pdf_fallback_reads_compressed_visible_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reportlab.pdfgen import canvas

    from inv_man_intake.packet import PacketFile, _classification_content

    _disable_doc_lineage_adapter(monkeypatch)
    stream = io.BytesIO()
    pdf = canvas.Canvas(stream, pageCompression=1, invariant=1)
    pdf.drawString(72, 720, "Due Diligence Questionnaire")
    pdf.drawString(72, 700, "Management Fee: 1.25%")
    pdf.save()
    compressed_bytes = stream.getvalue()
    assert b"/FlateDecode" in compressed_bytes

    extraction = ExtractedDocumentResult(
        source_doc_id="deck",
        provider_name="packet-test",
        fields=(),
    )
    compressed = _classification_content(
        packet_file=PacketFile(document_id="deck", content=compressed_bytes, filename="deck.pdf"),
        extraction=extraction,
    )
    assert classify_doc_type(compressed) is DocumentType.DDQ


def test_packet_classification_ignores_hidden_pptx_slide(tmp_path: Path) -> None:
    from inv_man_intake.packet import PacketFile, _classification_content

    source = Path("tests/fixtures/extraction/harborline_strategy_review.pptx")
    hidden_target = tmp_path / "hidden-ddq-title.pptx"
    hidden_slide = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld show="0" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
        "<a:p><a:r><a:t>Due Diligence Questionnaire</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    with ZipFile(source) as original, ZipFile(hidden_target, "w") as updated:
        for info in original.infolist():
            data = original.read(info.filename)
            if info.filename == "ppt/presentation.xml":
                data = data.replace(
                    b"</p:sldIdLst>",
                    b'<p:sldId id="258" r:id="rId3"/></p:sldIdLst>',
                )
            elif info.filename == "ppt/_rels/presentation.xml.rels":
                data = data.replace(
                    b"</Relationships>",
                    b'<Relationship Id="rId3" '
                    b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
                    b'Target="slides/slide3.xml"/></Relationships>',
                )
            updated.writestr(info, data)
        updated.writestr("ppt/slides/slide3.xml", hidden_slide)

    extraction = ExtractedDocumentResult(
        source_doc_id="deck",
        provider_name="packet-test",
        fields=(),
    )
    baseline = _classification_content(
        packet_file=PacketFile(
            document_id="deck",
            content=source.read_bytes(),
            filename="manager-deck.pptx",
        ),
        extraction=extraction,
    )
    hidden = _classification_content(
        packet_file=PacketFile(
            document_id="deck",
            content=hidden_target.read_bytes(),
            filename="manager-deck.pptx",
        ),
        extraction=extraction,
    )
    assert hidden == baseline
    assert classify_doc_type(hidden) is DocumentType.UNKNOWN


def test_split_page_management_fee_tiers() -> None:
    from tests.emit.test_real_document_run import _stepped_fee_split_page_pdf_bytes

    profile = _ingest_pdf_with_doc_lineage(_stepped_fee_split_page_pdf_bytes())

    assert [
        (step.document_id, step.step, step.rate, step.label, step.source_page, step.snippet)
        for step in profile.management_fee_steps
    ] == [
        (
            "deck",
            0,
            "1.75%",
            "during the Commitment Period",
            1,
            "1.75% during the Commitment Period",
        ),
        ("deck", 1, "1.25%", "thereafter", 2, "1.25% thereafter"),
    ]
    # The scalar summary keeps its existing first-rate meaning.
    assert profile.terms["terms.management_fee"] == "1.75%"


def test_flat_pdf_management_fee_control(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    content = (bundle_path.parent / "summit_arc_investment_update.pdf").read_bytes()
    profile = _ingest_pdf_with_doc_lineage(content)

    assert profile.terms["terms.management_fee"] == "1.25%"
    assert profile.management_fee_steps == ()
    (field,) = (
        field
        for field in profile.documents[0].extraction.fields
        if field.key == "terms.management_fee"
    )
    assert (field.value, field.source_doc_id, field.source_page) == ("1.25%", "deck", 3)
    assert field.snippet is not None and "1.25%" in field.snippet
    assert f"deck:terms.management_fee:p3:{field.method}" in profile.lineage_refs

    registry_db = tmp_path / "registry.sqlite"
    run_pipeline(
        bundle_path,
        output_dir=tmp_path / "out",
        registry_db=registry_db,
        document_store_root=tmp_path / "document-store",
    )
    connection = sqlite3.connect(registry_db)
    try:
        ((document_id,),) = connection.execute(
            "SELECT document_id FROM extracted_fields WHERE field_key = ?",
            ("terms.management_fee",),
        ).fetchall()
        (row,) = (
            row
            for row in FieldProvenanceRepository(connection).list_extracted_fields(document_id)
            if row.field_key == "terms.management_fee"
        )
    finally:
        connection.close()
    assert row.field_id == f"{document_id}:terms.management_fee"
    assert (row.value, row.source_page, row.source_snippet) == (
        field.value,
        field.source_page,
        field.snippet,
    )


def _ingest_pdf_with_doc_lineage(content: bytes) -> ManagerProfile:
    ensure_extraction_doc_lineage()
    from inv_man_intake.extraction.providers.doc_lineage_adapter import (
        DocLineageExtractionProvider,
    )

    return ingest_packet(
        (PacketFile(document_id="deck", content=content, filename="deck.pdf"),),
        provider=DocLineageExtractionProvider(),
        standard_library=_library_for_doc_type("deck"),
    )


class _PacketProvider:
    name = "packet-test"

    def __init__(self, results: dict[str, ExtractedDocumentResult]) -> None:
        self._results = results

    def extract(self, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        _ = content
        result = self._results[source_doc_id]
        return replace(result, source_doc_id=source_doc_id)


def _result(
    *,
    source_doc_id: str,
    provider_name: str,
    fields: tuple[ExtractedField, ...],
) -> ExtractedDocumentResult:
    return ExtractedDocumentResult(
        source_doc_id=source_doc_id,
        provider_name=provider_name,
        fields=tuple(replace(field, source_doc_id=source_doc_id) for field in fields),
    )


def _field(
    key: str,
    value: str,
    method: str,
    confidence: float,
) -> ExtractedField:
    return ExtractedField(
        key=key,
        value=value,
        confidence=confidence,
        source_doc_id="source",
        source_page=1,
        method=method,
    )


def _library_for_doc_type(doc_type: str):
    return load_standard_element_library(
        {
            "version": "packet-test",
            "non_authoritative": True,
            "doc_types": {
                doc_type: [
                    {
                        "key": "operations.aum",
                        "detector_name": "field_present",
                        "mandatory": True,
                    }
                ]
            },
        }
    )
