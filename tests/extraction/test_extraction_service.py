"""Tests for the ExtractionService port and transport boundary."""

from __future__ import annotations

from pathlib import Path

import pytest

from inv_man_intake.extraction.providers.base import ExtractedDocumentResult, ExtractedField
from inv_man_intake.extraction.service import (
    DefaultExtractionService,
    MissingExtractionDependencyError,
    ProviderTransportBackend,
    PyodideLightTransportBackend,
    build_docling_service,
    build_future_localhost_service,
    build_future_remote_service,
    build_pyodide_light_service,
    extraction_service_extractor,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_backend_is_swappable() -> None:
    content = b"Manager: Summit Arc\nAUM: $42M"
    source_doc_id = "sample-manager.pdf"
    pyodide_service = DefaultExtractionService(
        backend=PyodideLightTransportBackend(_StaticProvider())
    )
    service_backend = DefaultExtractionService(
        backend=ProviderTransportBackend(
            provider=_StaticProvider(),
            transport_name="localhost-service-fake",
        )
    )

    pyodide_result = pyodide_service.extract(source_doc_id=source_doc_id, content=content)
    service_result = service_backend.extract(source_doc_id=source_doc_id, content=content)

    assert pyodide_result == service_result
    assert pyodide_service.backend_name == "pyodide-light"
    assert service_backend.backend_name == "localhost-service-fake"


def test_orchestrator_adapter_uses_service_api() -> None:
    service = DefaultExtractionService(backend=PyodideLightTransportBackend(_StaticProvider()))
    extractor = extraction_service_extractor(service)

    payload = extractor({"document_id": "doc-1", "content": b"AUM: $42M"})

    assert payload["result"].source_doc_id == "doc-1"
    assert payload["result"].fields[0].value == "$42M"


def test_future_service_backends_are_documented_stubs() -> None:
    localhost = build_future_localhost_service("http://127.0.0.1:8765/extract")
    remote = build_future_remote_service("https://extract.example.test")

    with pytest.raises(NotImplementedError, match="localhost-service"):
        localhost.extract("doc", b"payload")
    with pytest.raises(NotImplementedError, match="remote-service"):
        remote.extract("doc", b"payload")


def test_pyodide_light_prefers_doc_lineage_when_installed() -> None:
    pytest.importorskip("doc_lineage.extract")

    pdf_service = build_pyodide_light_service("manager.pdf")
    pptx_service = build_pyodide_light_service("manager.pptx")

    assert isinstance(pdf_service.backend, PyodideLightTransportBackend)
    assert pdf_service.backend.provider.name == "doc-lineage"
    assert pptx_service.backend.provider.name == "pptx-primary"
    assert build_docling_service().backend_name == "doc-lineage-local"


def test_pyodide_light_uses_legacy_pdf_only_when_doc_lineage_absent(monkeypatch) -> None:
    from inv_man_intake.extraction.providers import doc_lineage_adapter

    class _Unavailable:
        def __init__(self) -> None:
            raise ModuleNotFoundError("No module named 'doc_lineage'", name="doc_lineage")

    monkeypatch.setattr(doc_lineage_adapter, "DocLineageExtractionProvider", _Unavailable)

    service = build_pyodide_light_service("manager.pdf")

    assert service.backend.provider.name == "pdf-primary"


def test_pyodide_light_propagates_broken_doc_lineage_install(monkeypatch) -> None:
    from inv_man_intake.extraction.providers import doc_lineage_adapter

    class _Broken:
        def __init__(self) -> None:
            raise ModuleNotFoundError("No module named 'pypdf'", name="pypdf")

    monkeypatch.setattr(doc_lineage_adapter, "DocLineageExtractionProvider", _Broken)

    with pytest.raises(ModuleNotFoundError, match="pypdf"):
        build_pyodide_light_service("manager.pdf")


def test_required_doc_lineage_raises_explicit_missing_dependency(monkeypatch) -> None:
    from inv_man_intake.extraction.providers import doc_lineage_adapter

    class _Unavailable:
        def __init__(self) -> None:
            raise ModuleNotFoundError("No module named 'doc_lineage'", name="doc_lineage")

    monkeypatch.setattr(doc_lineage_adapter, "DocLineageExtractionProvider", _Unavailable)

    with pytest.raises(MissingExtractionDependencyError, match="extraction-doc-lineage") as info:
        build_pyodide_light_service("manager.pdf", require_doc_lineage=True)

    assert info.value.package == "doc_lineage"
    assert info.value.extra == "extraction-doc-lineage"
    assert info.value.file_name == "manager.pdf"
    assert isinstance(info.value.__cause__, ModuleNotFoundError)


def test_required_doc_lineage_still_propagates_broken_install(monkeypatch) -> None:
    from inv_man_intake.extraction.providers import doc_lineage_adapter

    class _Broken:
        def __init__(self) -> None:
            raise ModuleNotFoundError("No module named 'pypdf'", name="pypdf")

    monkeypatch.setattr(doc_lineage_adapter, "DocLineageExtractionProvider", _Broken)

    with pytest.raises(ModuleNotFoundError, match="pypdf") as info:
        build_pyodide_light_service("manager.pdf", require_doc_lineage=True)

    assert not isinstance(info.value, MissingExtractionDependencyError)


def test_required_doc_lineage_does_not_affect_pptx(monkeypatch) -> None:
    from inv_man_intake.extraction.providers import doc_lineage_adapter

    class _Unavailable:
        def __init__(self) -> None:
            raise ModuleNotFoundError("No module named 'doc_lineage'", name="doc_lineage")

    monkeypatch.setattr(doc_lineage_adapter, "DocLineageExtractionProvider", _Unavailable)

    service = build_pyodide_light_service("manager.pptx", require_doc_lineage=True)

    assert service.backend.provider.name == "pptx-primary"


def test_required_doc_lineage_selects_doc_lineage_when_installed() -> None:
    pytest.importorskip("doc_lineage.extract")

    service = build_pyodide_light_service("manager.pdf", require_doc_lineage=True)

    assert service.backend.provider.name == "doc-lineage"


def test_consumers_do_not_import_concrete_extractors_directly() -> None:
    consumer_sources = (
        _REPO_ROOT / "src/inv_man_intake/packet.py",
        _REPO_ROOT / "src/inv_man_intake/v1_smoke.py",
    )
    banned_tokens = (
        "PdfPrimaryExtractionProvider",
        "PptxPrimaryExtractionProvider",
        "PrimaryRegexExtractionProvider",
        "DoclingPrimaryExtractionProvider",
        "from inv_man_intake.extraction.providers.pdf_primary",
        "from inv_man_intake.extraction.providers.pptx_primary",
        "from inv_man_intake.extraction.providers.primary",
        "from inv_man_intake.extraction.providers.docling_primary",
    )

    for source_path in consumer_sources:
        source = source_path.read_text()
        assert not any(token in source for token in banned_tokens), source_path


def test_visible_text_from_pdf_falls_back_to_pdf_primary_without_doc_lineage(monkeypatch) -> None:
    from inv_man_intake.extraction import service as extraction_service
    from inv_man_intake.extraction.providers import doc_lineage_adapter

    class _Unavailable:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise ModuleNotFoundError("No module named 'doc_lineage'", name="doc_lineage")

    monkeypatch.setattr(doc_lineage_adapter, "DocLineageExtractionProvider", _Unavailable)

    fixture = _REPO_ROOT / "tests" / "fixtures" / "extraction" / "summit_arc_investment_update.pdf"
    visible = extraction_service.visible_text_from_pdf(fixture.read_bytes())
    assert "strategy asset class" in visible.casefold()


def test_visible_text_from_pdf_fallback_ignores_comment_and_decodes_compressed_stream(
    monkeypatch,
) -> None:
    import io

    from reportlab.pdfgen import canvas

    from inv_man_intake.extraction import service as extraction_service
    from inv_man_intake.extraction.doc_type import DocumentType, classify_doc_type
    from inv_man_intake.extraction.providers import doc_lineage_adapter

    class _Unavailable:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise ModuleNotFoundError("No module named 'doc_lineage'", name="doc_lineage")

    monkeypatch.setattr(doc_lineage_adapter, "DocLineageExtractionProvider", _Unavailable)

    conforming = (
        _REPO_ROOT
        / "tests"
        / "fixtures"
        / "extraction"
        / "summit_arc_investment_update_conforming.pdf"
    ).read_bytes()
    commented = conforming.replace(b"ET\n", b"ET\n% (ddq)\n", 1)
    baseline_visible = extraction_service.visible_text_from_pdf(conforming)
    commented_visible = extraction_service.visible_text_from_pdf(commented)
    assert commented_visible == baseline_visible
    assert classify_doc_type(commented_visible) is DocumentType.UNKNOWN

    stream = io.BytesIO()
    pdf = canvas.Canvas(stream, pageCompression=1, invariant=1)
    pdf.drawString(72, 720, "Due Diligence Questionnaire")
    pdf.drawString(72, 700, "Management Fee: 1.25%")
    pdf.save()
    compressed_bytes = stream.getvalue()
    assert b"/FlateDecode" in compressed_bytes
    compressed_visible = extraction_service.visible_text_from_pdf(compressed_bytes)
    assert "Due Diligence Questionnaire" in compressed_visible
    assert classify_doc_type(compressed_visible) is DocumentType.DDQ


class _StaticProvider:
    def __init__(self, name: str = "static-provider") -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def extract(self, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        _ = content
        return ExtractedDocumentResult(
            source_doc_id=source_doc_id,
            provider_name=self.name,
            fields=(
                ExtractedField(
                    key="operations.aum",
                    value="$42M",
                    confidence=0.91,
                    source_doc_id=source_doc_id,
                    source_page=1,
                    method=self.name,
                ),
            ),
        )
