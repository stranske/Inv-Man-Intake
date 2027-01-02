"""Extraction service port and swappable transport adapters."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, cast, runtime_checkable

from inv_man_intake.extraction.providers.base import (
    ExtractedDocumentResult,
    ExtractionProvider,
)

if TYPE_CHECKING:
    from inv_man_intake.extraction.providers.pptx_primary import (
        MonthlyReturnRows,
    )
    from inv_man_intake.extraction.providers.pptx_primary import (
        OrderedPptxSlide as OrderedPptxSlide,
    )


@runtime_checkable
class TransportBackend(Protocol):
    """Backend capable of resolving one document through the service port."""

    @property
    def name(self) -> str: ...

    def extract_document(self, *, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        """Extract fields from document bytes."""


@runtime_checkable
class ExtractionService(Protocol):
    """Stable extraction port used by packet and app consumers."""

    @property
    def backend_name(self) -> str: ...

    def extract(self, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        """Extract one document through the selected backend transport."""


@dataclass(frozen=True)
class ProviderTransportBackend:
    """Adapt an in-process provider to the transport backend seam."""

    provider: ExtractionProvider
    transport_name: str | None = None

    @property
    def name(self) -> str:
        return self.transport_name or self.provider.name

    def extract_document(self, *, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        return self.provider.extract(source_doc_id=source_doc_id, content=content)


class PyodideLightTransportBackend(ProviderTransportBackend):
    """Current Tier-A backend: in-process, no egress, browser-bundle viable."""

    def __init__(self, provider: ExtractionProvider) -> None:
        super().__init__(provider=provider, transport_name="pyodide-light")


@dataclass(frozen=True)
class StubServiceTransportBackend:
    """Documented future service/server backend shape without network behavior."""

    name: str
    endpoint: str

    def extract_document(self, *, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        _ = source_doc_id, content
        raise NotImplementedError(
            f"{self.name} transport is a documented future adapter for {self.endpoint}"
        )


@dataclass(frozen=True)
class DefaultExtractionService:
    """Concrete service port that delegates to a selected backend transport."""

    backend: TransportBackend

    @property
    def backend_name(self) -> str:
        return self.backend.name

    def extract(self, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        return self.backend.extract_document(source_doc_id=source_doc_id, content=content)


def ensure_extraction_service(candidate: object) -> ExtractionService:
    """Accept a service, or adapt a legacy provider into the service port."""

    if isinstance(candidate, ExtractionService):
        return candidate
    if isinstance(candidate, ExtractionProvider):
        return DefaultExtractionService(backend=ProviderTransportBackend(candidate))
    if callable(getattr(candidate, "extract", None)):
        return DefaultExtractionService(
            backend=ProviderTransportBackend(
                cast(ExtractionProvider, candidate),
                transport_name=type(candidate).__name__,
            )
        )
    raise TypeError("expected an ExtractionService or legacy ExtractionProvider")


class MissingExtractionDependencyError(RuntimeError):
    """A required optional extraction package is not installed.

    Raised only for the top-level package being absent. A ``ModuleNotFoundError``
    for any other module (a transitive import inside an installed package) is a
    broken install and propagates unchanged.
    """

    def __init__(self, *, package: str, extra: str, file_name: str) -> None:
        self.package = package
        self.extra = extra
        self.file_name = file_name
        super().__init__(
            f"{package} is required to extract {file_name!r}; "
            f"install the {extra!r} extra (pip install 'inv-man-intake[{extra}]')"
        )


def build_pyodide_light_service(
    file_name: str, *, require_doc_lineage: bool = False
) -> ExtractionService:
    """Create the default no-egress extraction service for current app paths.

    With ``require_doc_lineage=False`` (default callers), a missing Doc-Lineage
    package falls back to the ``pdf-primary`` compatibility parser. Production
    callers pass ``require_doc_lineage=True`` so a missing extra raises
    :class:`MissingExtractionDependencyError` instead of silently downgrading.
    """

    from inv_man_intake.extraction.providers.pptx_primary import PptxPrimaryExtractionProvider

    provider: ExtractionProvider
    if file_name.lower().endswith(".pptx"):
        provider = PptxPrimaryExtractionProvider()
    else:
        from inv_man_intake.extraction.providers.doc_lineage_adapter import (
            DocLineageExtractionProvider,
        )

        try:
            provider = DocLineageExtractionProvider()
        except ModuleNotFoundError as exc:
            if exc.name != "doc_lineage":
                raise
            if require_doc_lineage:
                raise MissingExtractionDependencyError(
                    package="doc_lineage",
                    extra="extraction-doc-lineage",
                    file_name=file_name,
                ) from exc
            # Temporary compatibility path for deployments without the optional extra.
            from inv_man_intake.extraction.providers.pdf_primary import PdfPrimaryExtractionProvider

            provider = PdfPrimaryExtractionProvider()
    return DefaultExtractionService(backend=PyodideLightTransportBackend(provider))


def read_pptx_ordered_slides(content: bytes) -> tuple[OrderedPptxSlide, ...] | None:
    """Read presentation-ordered PPTX slide records; ``None`` when the deck is unreadable."""

    from inv_man_intake.extraction.providers.pdf_primary import UnsupportedDocumentFormatError
    from inv_man_intake.extraction.providers.pptx_primary import PptxPrimaryExtractionProvider

    try:
        return PptxPrimaryExtractionProvider.ordered_slides(content)
    except UnsupportedDocumentFormatError:
        return None


def read_pptx_monthly_return_rows(
    source_doc_id: str,
    content: bytes,
    *,
    ordered_slides: Sequence[OrderedPptxSlide] | None = None,
) -> MonthlyReturnRows | None:
    """Read explicit ``MONTHLY_RETURN`` slide rows; ``None`` when the deck is unreadable."""

    from inv_man_intake.extraction.providers.pdf_primary import UnsupportedDocumentFormatError
    from inv_man_intake.extraction.providers.pptx_primary import PptxPrimaryExtractionProvider

    provider = PptxPrimaryExtractionProvider()
    if ordered_slides is not None:
        return provider.monthly_return_rows_from_slides(source_doc_id, ordered_slides)
    try:
        return provider.monthly_return_rows(source_doc_id, content)
    except UnsupportedDocumentFormatError:
        return None


def build_legacy_pdf_fixture_service() -> ExtractionService:
    """Read the nonconforming historical PDF smoke fixture through its original parser."""

    from inv_man_intake.extraction.providers.pdf_primary import PdfPrimaryExtractionProvider

    return DefaultExtractionService(
        backend=PyodideLightTransportBackend(PdfPrimaryExtractionProvider())
    )


def build_docling_service(*, do_ocr: bool = False) -> ExtractionService:
    """Preserve the historical factory while sharing Doc-Lineage PDF/OCR extraction."""

    from inv_man_intake.extraction.providers.doc_lineage_adapter import DocLineageExtractionProvider

    _ = do_ocr  # OCR fallback is mandatory on this shared extraction path.
    return DefaultExtractionService(
        backend=ProviderTransportBackend(
            provider=DocLineageExtractionProvider(),
            transport_name="doc-lineage-local",
        )
    )


def build_future_localhost_service(endpoint: str) -> ExtractionService:
    return DefaultExtractionService(
        backend=StubServiceTransportBackend(name="localhost-service", endpoint=endpoint)
    )


def build_future_remote_service(endpoint: str) -> ExtractionService:
    return DefaultExtractionService(
        backend=StubServiceTransportBackend(name="remote-service", endpoint=endpoint)
    )


def visible_text_from_pdf(content: bytes) -> str:
    """Visible PDF text for document classification (not persisted)."""

    try:
        from inv_man_intake.extraction.providers.doc_lineage_adapter import (
            classifier_visible_pdf_text_if_cached,
        )
        from inv_man_intake.extraction.providers.doc_lineage_adapter import (
            visible_text_from_pdf as _doc_lineage_visible_text_from_pdf,
        )
    except (ImportError, ModuleNotFoundError):
        # Browser bundle ships pdf-primary, not Doc-Lineage.
        return _pdf_primary_visible_text(content)

    cached = classifier_visible_pdf_text_if_cached(content)
    if cached:
        return cached
    visible = _doc_lineage_visible_text_from_pdf(content)
    if visible.strip():
        return visible
    return _pdf_primary_visible_text(content)


def _pdf_primary_visible_text(content: bytes) -> str:
    from inv_man_intake.extraction.providers.pdf_primary import PdfPrimaryExtractionProvider

    return PdfPrimaryExtractionProvider.visible_text(content)


def visible_text_from_pptx(content: bytes) -> str:
    """Visible PPTX text for document classification (not persisted)."""

    from inv_man_intake.extraction.providers.pptx_primary import (
        visible_text_from_pptx as _visible_text_from_pptx,
    )

    return _visible_text_from_pptx(content)


def visible_text_from_pptx_slides(slides: Sequence[OrderedPptxSlide]) -> str:
    """Visible PPTX text from pre-resolved ordered slides (excluding hidden slides)."""

    from inv_man_intake.extraction.providers.pptx_primary import (
        visible_text_from_pptx_slides as _visible_text_from_pptx_slides,
    )

    return _visible_text_from_pptx_slides(slides)


def extraction_service_extractor(
    service: ExtractionService,
) -> Callable[[dict[str, object]], dict[str, ExtractedDocumentResult]]:
    """Adapt the service port to the existing orchestrator callable shape."""

    def extract(payload: dict[str, object]) -> dict[str, ExtractedDocumentResult]:
        content = payload["content"]
        if not isinstance(content, (bytes, bytearray)):
            raise TypeError("document content must be bytes")
        ordered_slides = payload.get("ordered_slides")
        if ordered_slides is not None and isinstance(service, DefaultExtractionService):
            backend = service.backend
            if isinstance(backend, ProviderTransportBackend):
                extract_from_slides = getattr(backend.provider, "extract_from_slides", None)
                if callable(extract_from_slides):
                    return {
                        "result": cast(
                            ExtractedDocumentResult,
                            extract_from_slides(
                                source_doc_id=str(payload["document_id"]),
                                slides=ordered_slides,
                            ),
                        )
                    }
        return {
            "result": service.extract(
                source_doc_id=str(payload["document_id"]),
                content=bytes(content),
            )
        }

    return extract


__all__ = [
    "DefaultExtractionService",
    "ExtractionService",
    "MissingExtractionDependencyError",
    "ProviderTransportBackend",
    "PyodideLightTransportBackend",
    "StubServiceTransportBackend",
    "TransportBackend",
    "build_docling_service",
    "build_future_localhost_service",
    "build_future_remote_service",
    "build_legacy_pdf_fixture_service",
    "build_pyodide_light_service",
    "ensure_extraction_service",
    "extraction_service_extractor",
    "read_pptx_monthly_return_rows",
    "read_pptx_ordered_slides",
    "visible_text_from_pdf",
    "visible_text_from_pptx",
    "visible_text_from_pptx_slides",
]
