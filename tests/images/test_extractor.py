"""Tests for PDF/PPTX visual artifact extraction."""

from __future__ import annotations

import io
import zipfile

import pytest

from inv_man_intake.images.extractor import UnsupportedVisualSourceError, extract_visual_artifacts


def _pdf_fixture_bytes() -> bytes:
    return (
        b"1 0 obj\n<< /Type /Page /Resources << /XObject << /Im0 5 0 R >> >> >>\nendobj\n"
        b"2 0 obj\n<< /Type /Page /Resources << /XObject << /Im1 6 0 R >> >> >>\nendobj\n"
        b"5 0 obj\n<< /Subtype /Image /Filter /DCTDecode /Length 3 >>\n"
        b"stream\nabc\nendstream\nendobj\n"
        b"6 0 obj\n<< /Subtype /Image /Filter /FlateDecode /Length 3 >>\n"
        b"stream\ndef\nendstream\nendobj\n"
    )


def _pptx_fixture_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w") as archive:
        archive.writestr(
            "ppt/slides/_rels/slide1.xml.rels",
            (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId2" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                'Target="../media/image1.png"/>'
                "</Relationships>"
            ),
        )
        archive.writestr(
            "ppt/slides/_rels/slide2.xml.rels",
            (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId9" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                'Target="../media/image2.jpg"/>'
                "</Relationships>"
            ),
        )
        archive.writestr("ppt/media/image1.png", b"png-payload")
        archive.writestr("ppt/media/image2.jpg", b"jpg-payload")
    return buffer.getvalue()


def test_extract_visual_artifacts_from_pdf_links_page_and_hash_metadata() -> None:
    artifacts = extract_visual_artifacts(
        source_doc_id="doc_pdf_1",
        file_name="manager_deck.pdf",
        content=_pdf_fixture_bytes(),
    )

    assert len(artifacts) == 2
    assert artifacts[0].source.page_number == 1
    assert artifacts[0].source.source_ref == "pdf-object-5"
    assert artifacts[0].mime_type == "image/jpeg"
    assert artifacts[0].sha256
    assert artifacts[0].artifact_id.startswith("va_")
    assert artifacts[1].source.page_number == 2
    assert artifacts[1].mime_type == "application/octet-stream"


def test_extract_visual_artifacts_from_pptx_links_slide_and_relationship_metadata() -> None:
    artifacts = extract_visual_artifacts(
        source_doc_id="doc_pptx_1",
        file_name="manager_update.pptx",
        content=_pptx_fixture_bytes(),
    )

    assert len(artifacts) == 2
    assert artifacts[0].source.slide_number == 1
    assert artifacts[0].source.source_ref == "rId2"
    assert artifacts[0].mime_type == "image/png"
    assert artifacts[1].source.slide_number == 2
    assert artifacts[1].source.source_ref == "rId9"
    assert artifacts[1].mime_type == "image/jpeg"


def test_visual_artifact_ids_are_stable_for_same_source_payload() -> None:
    first = extract_visual_artifacts(
        source_doc_id="doc_pdf_2",
        file_name="deck.pdf",
        content=_pdf_fixture_bytes(),
    )
    second = extract_visual_artifacts(
        source_doc_id="doc_pdf_2",
        file_name="deck.pdf",
        content=_pdf_fixture_bytes(),
    )

    assert [item.artifact_id for item in first] == [item.artifact_id for item in second]
    assert [item.sha256 for item in first] == [item.sha256 for item in second]


def test_extract_visual_artifacts_skips_pdf_image_objects_without_stream_bytes() -> None:
    content = (
        b"1 0 obj\n<< /Type /Page /Resources << /XObject << /Im0 5 0 R >> >> >>\nendobj\n"
        b"5 0 obj\n<< /Subtype /Image /Filter /DCTDecode /Length 0 >>\nendobj\n"
    )

    artifacts = extract_visual_artifacts(
        source_doc_id="doc_pdf_empty",
        file_name="manager_deck.pdf",
        content=content,
    )

    assert artifacts == ()


def test_extract_visual_artifacts_rejects_unsupported_extension() -> None:
    with pytest.raises(UnsupportedVisualSourceError, match="unsupported visual source type"):
        extract_visual_artifacts(source_doc_id="doc_1", file_name="notes.txt", content=b"x")


def _reordered_pptx_fixture_bytes() -> bytes:
    slide_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
    image_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
    presentation = (
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:sldIdLst><p:sldId id="256" r:id="rId7"/><p:sldId id="257" r:id="rId2"/>'
        "</p:sldIdLst></p:presentation>"
    )
    presentation_rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId2" Type="{slide_type}" Target="slides/slide2.xml"/>'
        f'<Relationship Id="rId7" Type="{slide_type}" Target="/ppt/slides/slide7.xml"/>'
        "</Relationships>"
    )
    empty_slide = '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>'

    def image_rels(rel_id: str, target: str) -> str:
        return (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="{rel_id}" Type="{image_type}" Target="{target}"/>'
            "</Relationships>"
        )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w") as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        archive.writestr("ppt/_rels/presentation.xml.rels", presentation_rels)
        # Unreferenced slide1 and slide9 parts must yield no visual artifacts.
        archive.writestr("ppt/slides/slide1.xml", empty_slide)
        archive.writestr(
            "ppt/slides/_rels/slide1.xml.rels", image_rels("rId1", "../media/orphan1.png")
        )
        archive.writestr("ppt/slides/slide2.xml", empty_slide)
        archive.writestr(
            "ppt/slides/_rels/slide2.xml.rels", image_rels("rIdImg2", "../media/image2.jpg")
        )
        archive.writestr("ppt/slides/slide7.xml", empty_slide)
        archive.writestr(
            "ppt/slides/_rels/slide7.xml.rels", image_rels("rIdImg7", "/ppt/media/image7.png")
        )
        archive.writestr("ppt/slides/slide9.xml", empty_slide)
        archive.writestr(
            "ppt/slides/_rels/slide9.xml.rels", image_rels("rId9", "../media/orphan9.png")
        )
        archive.writestr("ppt/media/orphan1.png", b"orphan-1")
        archive.writestr("ppt/media/image2.jpg", b"slide2-jpg")
        archive.writestr("ppt/media/image7.png", b"slide7-png")
        archive.writestr("ppt/media/orphan9.png", b"orphan-9")
    return buffer.getvalue()


def test_extract_visual_artifacts_from_pptx_follows_presentation_order_and_excludes_unreferenced_slides() -> (
    None
):
    from inv_man_intake.extraction.providers.pptx_primary import PptxPrimaryExtractionProvider

    content = _reordered_pptx_fixture_bytes()
    artifacts = extract_visual_artifacts(
        source_doc_id="doc_pptx_reordered",
        file_name="reordered_deck.pptx",
        content=content,
    )

    assert len(artifacts) == 2
    assert artifacts[0].source.slide_number == 1
    assert artifacts[0].source.source_ref == "rIdImg7"
    assert artifacts[0].mime_type == "image/png"
    assert artifacts[0].content == b"slide7-png"
    assert artifacts[0].storage_path == "artifacts/doc_pptx_reordered/pptx/slide-1/image7.png"

    assert artifacts[1].source.slide_number == 2
    assert artifacts[1].source.source_ref == "rIdImg2"
    assert artifacts[1].mime_type == "image/jpeg"
    assert artifacts[1].content == b"slide2-jpg"
    assert artifacts[1].storage_path == "artifacts/doc_pptx_reordered/pptx/slide-2/image2.jpg"

    ordered = PptxPrimaryExtractionProvider.ordered_slides(content)
    assert (
        extract_visual_artifacts(
            source_doc_id="doc_pptx_reordered",
            file_name="reordered_deck.pptx",
            content=content,
            ordered_slides=ordered,
        )
        == artifacts
    )


def test_extract_visual_artifacts_from_pptx_empty_presentation_slide_list_excludes_orphans() -> (
    None
):
    image_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w") as archive:
        archive.writestr(
            "ppt/presentation.xml",
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            "<p:sldIdLst/></p:presentation>",
        )
        archive.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>',
        )
        archive.writestr(
            "ppt/slides/_rels/slide1.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{image_type}" Target="../media/orphan.png"/>'
            "</Relationships>",
        )
        archive.writestr("ppt/media/orphan.png", b"orphan-png")

    artifacts = extract_visual_artifacts(
        source_doc_id="doc_pptx_empty",
        file_name="empty_deck.pptx",
        content=buffer.getvalue(),
    )

    assert artifacts == ()
