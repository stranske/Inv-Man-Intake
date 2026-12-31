"""Optional Doc-Lineage PDF extraction behind the existing intake provider port."""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from inv_man_intake.extraction.providers.base import (
    ExtractedDocumentResult,
    ExtractedField,
    SourceLocation,
    validate_extracted_document_result,
)
from inv_man_intake.extraction.providers.primary import (
    PrimaryRegexExtractionProvider,
    build_management_fee_schedule_fields,
    cap_categorical_field_value,
    management_fee_dedup_key,
    parse_management_fee_schedule_across_spans,
)

_FIELD_LABELS = (
    "manager",
    "strategy asset class",
    "management fee",
    "performance fee",
    "net return 1y",
    "aum",
    "key person risk",
    "strategy",
    "benchmark",
)
_FIELD_BOUNDARY = re.compile(
    r"\s+(?=(?:" + "|".join(re.escape(label) for label in _FIELD_LABELS) + r")\s*[:\-])",
    re.IGNORECASE,
)


class IncompleteExtractionError(RuntimeError):
    """A PDF has unreadable pages; preserve counts and readable partial output."""

    def __init__(self, *, coverage: Any, partial_result: ExtractedDocumentResult) -> None:
        self.coverage = coverage
        self.partial_result = partial_result
        super().__init__(
            "Doc-Lineage left unreadable PDF pages "
            f"(text_layer={coverage.pages_with_text_layer}, "
            f"recognized={coverage.pages_recognized}, "
            f"unreadable={coverage.pages_unreadable})"
        )


class DocLineageExtractionProvider:
    """Map Doc-Lineage spans to canonical intake fields without losing page provenance."""

    def __init__(
        self,
        *,
        extractor: Callable[..., Any] | None = None,
        cache_factory: Callable[[], Any] | None = None,
    ) -> None:
        if extractor is None or cache_factory is None:
            from doc_lineage.extract import ExtractCache, extract

            extractor = extractor or extract
            cache_factory = cache_factory or ExtractCache
        self._extractor = extractor
        self._cache_factory = cache_factory
        self._field_extractor = PrimaryRegexExtractionProvider()

    @property
    def name(self) -> str:
        return "doc-lineage"

    def _load_document(self, content: bytes) -> Any:
        with tempfile.TemporaryDirectory(prefix="imi-doc-lineage-") as directory:
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".pdf", delete=False) as stream:
                stream.write(content)
                path = Path(stream.name)
            return self._extractor(path, ocr_enabled=True, cache=self._cache_factory())

    def extract(self, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        """Extract PDF bytes; never persist source bytes or extracted text to a home cache."""
        document = self._load_document(content)

        fields: list[ExtractedField] = []
        seen_keys: set[str] = set()
        for span in document.spans:
            if not isinstance(span.page, int) or isinstance(span.page, bool) or span.page < 1:
                raise ValueError("Doc-Lineage returned an invalid PDF page pointer")
        ordered_spans = sorted(document.spans, key=lambda item: item.page)
        span_index = 0
        while span_index < len(ordered_spans):
            span = ordered_spans[span_index]
            location = SourceLocation(
                source_doc_id=source_doc_id,
                source_page=span.page,
                bbox=span.bbox,
            )
            # Upstream normalizes a page into one line. Restore boundaries before
            # the existing field parser so free-text values stop at the next label.
            delimited = _FIELD_BOUNDARY.sub("\n", span.text)
            if span_index + 1 < len(ordered_spans):
                next_span = ordered_spans[span_index + 1]
                next_delimited = _FIELD_BOUNDARY.sub("\n", next_span.text)
                schedule_entries = parse_management_fee_schedule_across_spans(
                    delimited, next_delimited
                )
                if schedule_entries is not None:
                    next_location = SourceLocation(
                        source_doc_id=source_doc_id,
                        source_page=next_span.page,
                        bbox=next_span.bbox,
                    )
                    for schedule_field in build_management_fee_schedule_fields(
                        schedule_entries,
                        source_doc_id=source_doc_id,
                        method=f"{self.name}:{span.source}",
                        pages=(span.page, next_span.page),
                        locations=(location, next_location),
                    ):
                        dedup_key = management_fee_dedup_key(schedule_field)
                        if dedup_key in seen_keys:
                            continue
                        seen_keys.add(dedup_key)
                        fields.append(
                            ExtractedField(
                                key=schedule_field.key,
                                value=cap_categorical_field_value(
                                    schedule_field.key, schedule_field.value
                                ),
                                confidence=schedule_field.confidence,
                                source_doc_id=source_doc_id,
                                source_page=schedule_field.source_page,
                                method=schedule_field.method,
                                location=schedule_field.location,
                                snippet=schedule_field.snippet,
                                snippet_metadata=schedule_field.snippet_metadata,
                            )
                        )
                    for page_span, page_text, page_location in (
                        (span, delimited, location),
                        (next_span, next_delimited, next_location),
                    ):
                        parsed = self._field_extractor.extract(
                            source_doc_id, page_text.encode("utf-8")
                        )
                        for field in parsed.fields:
                            if field.key == "terms.management_fee":
                                continue
                            dedup_key = management_fee_dedup_key(field)
                            if dedup_key in seen_keys:
                                continue
                            seen_keys.add(dedup_key)
                            fields.append(
                                ExtractedField(
                                    key=field.key,
                                    value=cap_categorical_field_value(field.key, field.value),
                                    confidence=field.confidence,
                                    source_doc_id=source_doc_id,
                                    source_page=page_span.page,
                                    method=f"{self.name}:{page_span.source}",
                                    location=page_location,
                                    snippet=field.snippet,
                                    snippet_metadata=field.snippet_metadata,
                                )
                            )
                    span_index += 2
                    continue

            parsed = self._field_extractor.extract(source_doc_id, delimited.encode("utf-8"))
            for field in parsed.fields:
                dedup_key = management_fee_dedup_key(field)
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                fields.append(
                    ExtractedField(
                        key=field.key,
                        value=cap_categorical_field_value(field.key, field.value),
                        confidence=field.confidence,
                        source_doc_id=source_doc_id,
                        source_page=span.page,
                        method=f"{self.name}:{span.source}",
                        location=location,
                        snippet=field.snippet,
                        snippet_metadata=field.snippet_metadata,
                    )
                )
            span_index += 1

        result = ExtractedDocumentResult(
            source_doc_id=source_doc_id,
            provider_name=self.name,
            fields=tuple(fields),
        )
        validate_extracted_document_result(result)
        if document.coverage.pages_unreadable:
            raise IncompleteExtractionError(coverage=document.coverage, partial_result=result)
        return result


def visible_text_from_pdf(content: bytes) -> str:
    """Return page text used for field parsing without persisting source bytes or text."""

    try:
        provider = DocLineageExtractionProvider()
        document = provider._load_document(content)
    except Exception:
        return ""
    spans = sorted(
        (
            span
            for span in document.spans
            if isinstance(span.page, int) and not isinstance(span.page, bool) and span.page >= 1
        ),
        key=lambda item: item.page,
    )
    return "\n".join(span.text for span in spans if span.text)


__all__ = ["DocLineageExtractionProvider", "IncompleteExtractionError", "visible_text_from_pdf"]
