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
    ManagementFeeScheduleEntry,
    PrimaryRegexExtractionProvider,
    cap_categorical_field_value,
    management_fee_dedup_key,
    management_fee_schedule_field,
    management_fee_schedule_step,
    parse_split_management_fee_schedule,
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

    def extract(self, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        """Extract PDF bytes; never persist source bytes or extracted text to a home cache."""
        with tempfile.TemporaryDirectory(prefix="imi-doc-lineage-") as directory:
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".pdf", delete=False) as stream:
                stream.write(content)
                path = Path(stream.name)
            document = self._extractor(path, ocr_enabled=True, cache=self._cache_factory())

        fields: list[ExtractedField] = []
        seen_keys: set[str] = set()
        for span in document.spans:
            if not isinstance(span.page, int) or isinstance(span.page, bool) or span.page < 1:
                raise ValueError("Doc-Lineage returned an invalid PDF page pointer")
        spans = sorted(document.spans, key=lambda item: item.page)
        # Upstream normalizes a page into one line. Restore boundaries before
        # the existing field parser so free-text values stop at the next label.
        delimited_spans = [_FIELD_BOUNDARY.sub("\n", span.text) for span in spans]
        for index, span in enumerate(spans):
            parsed = self._field_extractor.extract(
                source_doc_id, delimited_spans[index].encode("utf-8")
            )
            split = _split_fee_schedule(spans, delimited_spans, index)
            located: list[tuple[ExtractedField, Any]] = []
            for field in parsed.fields:
                if split is not None and _is_anchor_fee_field(field, split[0]):
                    located.extend(
                        (management_fee_schedule_field(entry, source_doc_id), tier_span)
                        for entry, tier_span in zip(split, (span, spans[index + 1]), strict=True)
                    )
                else:
                    located.append((field, span))
            for field, field_span in located:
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
                        source_page=field_span.page,
                        method=f"{self.name}:{field_span.source}",
                        location=SourceLocation(
                            source_doc_id=source_doc_id,
                            source_page=field_span.page,
                            bbox=field_span.bbox,
                        ),
                        snippet=field.snippet,
                        snippet_metadata=field.snippet_metadata,
                    )
                )

        result = ExtractedDocumentResult(
            source_doc_id=source_doc_id,
            provider_name=self.name,
            fields=tuple(fields),
        )
        validate_extracted_document_result(result)
        if document.coverage.pages_unreadable:
            raise IncompleteExtractionError(coverage=document.coverage, partial_result=result)
        return result


def _split_fee_schedule(
    spans: list[Any], texts: list[str], index: int
) -> tuple[ManagementFeeScheduleEntry, ManagementFeeScheduleEntry] | None:
    """Return the tiers when span ``index`` ends a fee clause that the next page span continues."""

    if index + 1 >= len(spans) or spans[index + 1].page - spans[index].page > 1:
        return None
    return parse_split_management_fee_schedule(texts[index], texts[index + 1])


def _is_anchor_fee_field(field: ExtractedField, first_tier: ManagementFeeScheduleEntry) -> bool:
    """True for the flat management-fee match that covers a split schedule's first tier."""

    metadata = field.snippet_metadata
    return (
        field.key == "terms.management_fee"
        and management_fee_schedule_step(field) is None
        and metadata is not None
        and metadata.char_end == first_tier.char_start + len(first_tier.rate)
    )


__all__ = ["DocLineageExtractionProvider", "IncompleteExtractionError"]
