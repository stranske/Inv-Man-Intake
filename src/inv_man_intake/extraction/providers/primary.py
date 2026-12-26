"""Primary extraction provider implementation (regex/text heuristic baseline)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from inv_man_intake.extraction.providers.base import (
    ExtractedDocumentResult,
    ExtractedField,
    SnippetMetadata,
    SourceLocation,
)
from inv_man_intake.scoring.weights import normalize_asset_class

MANAGEMENT_FEE_STEP_KIND_PREFIX = "management-fee-schedule-step:"


@dataclass(frozen=True)
class ManagementFeeScheduleEntry:
    """One explicit management-fee tier from a labeled schedule in source text."""

    step_index: int
    step_label: str
    rate: str
    snippet: str
    char_start: int
    char_end: int


_CATEGORICAL_FIELD_KEYS = frozenset({"strategy.asset_class"})

_RATE = r"[0-9]+(?:\.[0-9]+)?%"
_FEE_FIELD_BOUNDARY = (
    r"\b(?:manager|strategy\s+asset\s+class|management\s+fee|performance\s+fee"
    r"|net\s+return(?:\s+1y)?|aum|key\s+person\s+risk|strategy|benchmark)[ \t]*[:\-]"
)
# A tier-one label is an explicit fee period that never crosses a percentage, field, or line.
_TIER_ONE_LABEL = rf"during\s+the\s+(?:(?!%|{_FEE_FIELD_BOUNDARY})[^\n])+?"
# A tier-two label must be explicit fee-period language and ends at its clause or a field.
_TIER_TWO_LABEL = (
    r"(?:thereafter\b"
    r"|(?:during|after|following)[ \t]+the"
    rf"(?:[ \t]+(?!{_FEE_FIELD_BOUNDARY})[A-Za-z]+)+)"
)

_MANAGEMENT_FEE_SCHEDULE_RE = re.compile(
    rf"management\s+fee\s*[:\-]?\s*(?P<rate1>{_RATE})\s+"
    rf"(?P<label1>{_TIER_ONE_LABEL})\s+"
    rf"and\s+(?P<rate2>{_RATE})\s+"
    rf"(?P<label2>{_TIER_TWO_LABEL})",
    re.IGNORECASE,
)
# First tier of a schedule whose second tier continues in the next text span.
_MANAGEMENT_FEE_ANCHOR_RE = re.compile(
    rf"management\s+fee\s*[:\-]?\s*(?P<rate1>{_RATE})\s+"
    rf"(?P<label1>{_TIER_ONE_LABEL})[ \t]*[.;,]?\s*$",
    re.IGNORECASE,
)
_MANAGEMENT_FEE_CONTINUATION_RE = re.compile(
    rf"\s*and\s+(?P<rate2>{_RATE})\s+(?P<label2>{_TIER_TWO_LABEL})",
    re.IGNORECASE,
)


def cap_categorical_field_value(field_key: str, raw_value: str) -> str:
    """Trim categorical extractions before trailing free prose on the same line."""

    if field_key not in _CATEGORICAL_FIELD_KEYS:
        return raw_value
    return cap_strategy_asset_class_value(raw_value)


def cap_strategy_asset_class_value(raw_value: str) -> str:
    """Keep the launch-class label prefix and drop sentence-level prose."""

    text = raw_value.strip()
    if not text:
        return text
    semi = text.find(";")
    if semi >= 0:
        text = text[:semi].strip()
    sentence_break = re.search(r"[.!?]\s+", text)
    if sentence_break is not None:
        text = text[: sentence_break.start()].strip()
    tokens = text.split()
    if not tokens:
        return text
    for end in range(len(tokens), 0, -1):
        candidate = " ".join(tokens[:end])
        try:
            normalize_asset_class(candidate)
        except ValueError:
            continue
        return candidate
    return tokens[0]


class PrimaryRegexExtractionProvider:
    """Primary provider that extracts baseline fields from decoded text."""

    _PATTERNS: tuple[tuple[str, str], ...] = (
        ("manager.name", r"manager\s*[:\-]?\s*([A-Za-z0-9 &/\-]+)"),
        ("strategy.asset_class", r"strategy asset class\s*[:\-]?\s*([^;\n]+)"),
        ("terms.management_fee", r"management fee\s*[:\-]?\s*([0-9]+(?:\.[0-9]+)?%)"),
        ("terms.performance_fee", r"performance fee\s*[:\-]?\s*([0-9]+(?:\.[0-9]+)?%)"),
        ("performance.net_return_1y", r"net return 1y\s*[:\-]?\s*([0-9.-]+%)"),
        ("operations.aum", r"aum\s*[:\-]\s*([^\r\n]+)"),
        ("team.key_person_risk", r"key person risk\s*[:\-]?\s*([^;\n]+)"),
        (
            "strategy.name",
            r"strategy\s*(?!\s*asset\s+class\b)[:\-]?\s*([A-Za-z0-9 /\-]+)",
        ),
        ("benchmark.name", r"benchmark\s*[:\-]?\s*([A-Za-z0-9 &\-/]+)"),
    )

    @property
    def name(self) -> str:
        return "primary-regex"

    def extract(self, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        decoded = content.decode("utf-8", errors="ignore")

        fields: list[ExtractedField] = []
        schedule_fields = _management_fee_schedule_fields(decoded, source_doc_id)
        schedule_emitted = schedule_fields is not None
        if schedule_fields is not None:
            fields.extend(schedule_fields)

        for key, pattern in self._PATTERNS:
            if key == "terms.management_fee" and schedule_emitted:
                continue
            match = re.search(pattern, decoded, flags=re.IGNORECASE)
            if not match:
                continue
            raw_value = cap_categorical_field_value(key, match.group(1).strip())
            fields.append(
                ExtractedField(
                    key=key,
                    value=raw_value,
                    confidence=0.82,
                    source_doc_id=source_doc_id,
                    source_page=1,
                    method=self.name,
                    location=SourceLocation(source_doc_id=source_doc_id, source_page=1),
                    snippet=match.group(0).strip(),
                    snippet_metadata=SnippetMetadata(
                        kind="regex-match",
                        char_start=match.start(),
                        char_end=match.end(),
                    ),
                )
            )

        return ExtractedDocumentResult(
            source_doc_id=source_doc_id,
            fields=tuple(fields),
            provider_name=self.name,
        )


def parse_management_fee_schedule(text: str) -> tuple[ManagementFeeScheduleEntry, ...] | None:
    """Parse an explicit two-tier management-fee schedule, or return ``None``."""

    match = _MANAGEMENT_FEE_SCHEDULE_RE.search(text)
    if match is None:
        return None
    return (
        _schedule_entry(text, 0, match, "rate1", "label1"),
        _schedule_entry(text, 1, match, "rate2", "label2"),
    )


def parse_split_management_fee_schedule(
    first_text: str, second_text: str
) -> tuple[ManagementFeeScheduleEntry, ManagementFeeScheduleEntry] | None:
    """Parse a schedule whose second tier directly continues the first span's clause.

    The first tier must be the last thing in ``first_text`` and the second tier must open
    ``second_text``; any field in between breaks the continuation. Offsets stay relative
    to the span each tier came from.
    """

    first = _MANAGEMENT_FEE_ANCHOR_RE.search(first_text)
    second = _MANAGEMENT_FEE_CONTINUATION_RE.match(second_text)
    if first is None or second is None:
        return None
    return (
        _schedule_entry(first_text, 0, first, "rate1", "label1"),
        _schedule_entry(second_text, 1, second, "rate2", "label2"),
    )


def _schedule_entry(
    text: str, step_index: int, match: re.Match[str], rate_group: str, label_group: str
) -> ManagementFeeScheduleEntry:
    start = match.start(rate_group)
    end = match.end(label_group)
    return ManagementFeeScheduleEntry(
        step_index=step_index,
        step_label=match.group(label_group).strip(),
        rate=match.group(rate_group).strip(),
        snippet=text[start:end].strip(),
        char_start=start,
        char_end=end,
    )


def management_fee_schedule_step(field: ExtractedField) -> tuple[int, str] | None:
    """Return ``(step_index, step_label)`` when ``field`` carries schedule metadata."""

    metadata = field.snippet_metadata
    if metadata is None or not metadata.kind.startswith(MANAGEMENT_FEE_STEP_KIND_PREFIX):
        return None
    payload = json.loads(metadata.kind.removeprefix(MANAGEMENT_FEE_STEP_KIND_PREFIX))
    step = payload.get("step")
    label = payload.get("label")
    if not isinstance(step, int) or step < 0 or not isinstance(label, str) or not label.strip():
        return None
    return step, label.strip()


def management_fee_dedup_key(field: ExtractedField) -> str:
    """Stable deduplication key that keeps each schedule step distinct."""

    step = management_fee_schedule_step(field)
    if step is not None:
        return f"{field.key}:{step[0]}"
    return str(field.key)


def _management_fee_schedule_fields(
    decoded: str, source_doc_id: str
) -> list[ExtractedField] | None:
    entries = parse_management_fee_schedule(decoded)
    if entries is None:
        return None
    return [management_fee_schedule_field(entry, source_doc_id) for entry in entries]


def management_fee_schedule_field(
    entry: ManagementFeeScheduleEntry, source_doc_id: str
) -> ExtractedField:
    """Build the field for one schedule tier; callers may relocate it to its source span."""

    return ExtractedField(
        key="terms.management_fee",
        value=entry.rate,
        confidence=0.82,
        source_doc_id=source_doc_id,
        source_page=1,
        method=PrimaryRegexExtractionProvider().name,
        location=SourceLocation(source_doc_id=source_doc_id, source_page=1),
        snippet=entry.snippet,
        snippet_metadata=SnippetMetadata(
            kind=MANAGEMENT_FEE_STEP_KIND_PREFIX
            + json.dumps(
                {"step": entry.step_index, "label": entry.step_label},
                separators=(",", ":"),
                ensure_ascii=False,
            ),
            char_start=entry.char_start,
            char_end=entry.char_end,
        ),
    )
