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

_FIELD_BOUNDARY_LABELS = (
    "manager",
    "strategy asset class",
    "management fee",
    "performance fee",
    "net return 1y",
    "aum",
    "inception date",
    "market update",
    "market commentary",
    "key person risk",
    "strategy",
    "benchmark",
)
_FIELD_BOUNDARY = re.compile(
    r"\s+(?=(?:" + "|".join(re.escape(label) for label in _FIELD_BOUNDARY_LABELS) + r")\s*[:\-])",
    re.IGNORECASE,
)

_MANAGEMENT_FEE_PERIOD_LABEL2 = (
    r"thereafter" r"|(?:during|after|following)\s+the\s+(?:[A-Za-z]+(?:\s+[A-Za-z]+)*)"
)

_MANAGEMENT_FEE_SCHEDULE_RE = re.compile(
    r"management\s+fee\s*[:\-]?\s*"
    r"(?P<rate1>[0-9]+(?:\.[0-9]+)?%)\s+"
    r"(?P<label1>during\s+the\s+(?:[^%\r\n]+?))\s+"
    r"and\s+"
    r"(?P<rate2>[0-9]+(?:\.[0-9]+)?%)\s+"
    r"(?P<label2>" + _MANAGEMENT_FEE_PERIOD_LABEL2 + r")(?![A-Za-z])",
    re.IGNORECASE,
)

# Staff-memo bullet: basis before ``during the investment period``, then ``Thereafter,`` tier-two.
_MANAGEMENT_FEE_SCHEDULE_BASIS_TRANSITION_RE = re.compile(
    r"management\s+fee\s*[:\-]?\s*"
    r"(?P<rate1>[0-9]+(?:\.[0-9]+)?%)\s+"
    r"of\s+capital\s+commitments\s+"
    r"during\s+the\s+investment\s+period"
    r"(?:\s*\([^)]*\))?\s+"
    r"(?P<label2>thereafter|afterward),?\s+"
    r"(?P<rate2>[0-9]+(?:\.[0-9]+)?%)\s+"
    r"of\s+(?P<basis2>capital\s+contributions\s+[^.\r\n]+?)(?=\.)",
    re.IGNORECASE,
)

_MANAGEMENT_FEE_SCHEDULE_PARTIAL_RE = re.compile(
    r"management\s+fee\s*[:\-]?\s*"
    r"[0-9]+(?:\.[0-9]+)?%\s+"
    r"during\s+the\s+(?:[^%\r\n]+?)\s+"
    r"and\s*$",
    re.IGNORECASE | re.MULTILINE,
)

_MANAGEMENT_FEE_SCHEDULE_CONTINUATION_RE = re.compile(
    r"^(?P<conjunction>and\s+)?(?P<rate2>[0-9]+(?:\.[0-9]+)?%)\s+"
    rf"(?P<label2>{_MANAGEMENT_FEE_PERIOD_LABEL2})(?![A-Za-z])",
    re.IGNORECASE,
)


def _trim_schedule_label_end(text: str, label_start: int, label_end: int) -> int:
    """Stop schedule labels at the next field boundary or line break."""

    boundary = _FIELD_BOUNDARY.search(text, label_start)
    if boundary is not None and boundary.start() < label_end:
        label_end = boundary.start()
    for index in range(label_start, label_end):
        if text[index] in "\r\n":
            return index
    return label_end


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
    # Lazy import: the static SPA bundle loads this module in Pyodide, where
    # executing scoring/weights.py (DEFAULT_CONFIG_DIR) at import time fails.
    from inv_man_intake.scoring.weights import normalize_asset_class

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
        (
            "operations.inception_date",
            r"\b(?:(?:fund|strategy)\s+)?inception\s+date\s*[:\-][ \t]*([^\s;][^;\r\n]*)",
        ),
        (
            "commentary.market_update",
            r"\bmarket\s+(?:update|commentary)\s*[:\-][ \t]*(\S[^\r\n]*)",
        ),
        ("team.key_person_risk", r"key person risk\s*[:\-]?\s*([^;\n]+)"),
        (
            "strategy.name",
            r"strategy\s*(?!\s*(?:asset\s+class|inception\s+date)\b)[:\-]?\s*([A-Za-z0-9 /\-]+)",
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
        schedule_partial = management_fee_schedule_is_partial(decoded)
        if schedule_fields is not None:
            fields.extend(schedule_fields)

        for key, pattern in self._PATTERNS:
            if key == "terms.management_fee" and (schedule_emitted or schedule_partial):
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


def management_fee_schedule_is_partial(text: str) -> bool:
    """True when text ends a first schedule tier with ``and`` but no second tier."""

    return _MANAGEMENT_FEE_SCHEDULE_PARTIAL_RE.search(text) is not None


def parse_management_fee_schedule_across_spans(
    first_span_text: str, continuation_span_text: str
) -> tuple[ManagementFeeScheduleEntry, ...] | None:
    """Parse a schedule split so the first tier ends in one span and the second opens the next."""

    first_span = first_span_text.rstrip()
    second_span = continuation_span_text.lstrip()
    continuation = _MANAGEMENT_FEE_SCHEDULE_CONTINUATION_RE.match(second_span)
    if continuation is None:
        return None

    # Exactly one span must supply the conjunction between tiers.
    starts_with_and = continuation.group("conjunction") is not None
    if starts_with_and == management_fee_schedule_is_partial(first_span):
        return None

    entries = parse_management_fee_schedule(f"{first_span} {second_span}")
    # The shared parser can also find a schedule already complete in the first span.
    continuation_rate_start = len(first_span) + 1 + continuation.start("rate2")
    if entries is None or entries[1].char_start != continuation_rate_start:
        return None
    if starts_with_and and entries[0].char_end != len(first_span):
        return None
    return entries


def _schedule_entries_from_match(
    text: str, match: re.Match[str], *, label1_key: str, label2_key: str
) -> tuple[ManagementFeeScheduleEntry, ...]:
    rate1 = match.group("rate1").strip()
    rate2 = match.group("rate2").strip()
    rate1_start = match.start("rate1")
    rate1_end = _trim_schedule_label_end(text, match.start(label1_key), match.end(label1_key))
    rate2_start = match.start("rate2")
    rate2_end = _trim_schedule_label_end(text, match.start(label2_key), match.end(label2_key))
    label1 = text[match.start(label1_key) : rate1_end].strip()
    label2 = text[match.start(label2_key) : rate2_end].strip()

    return (
        ManagementFeeScheduleEntry(
            step_index=0,
            step_label=label1,
            rate=rate1,
            snippet=text[rate1_start:rate1_end].strip(),
            char_start=rate1_start,
            char_end=rate1_end,
        ),
        ManagementFeeScheduleEntry(
            step_index=1,
            step_label=label2,
            rate=rate2,
            snippet=text[rate2_start:rate2_end].strip(),
            char_start=rate2_start,
            char_end=rate2_end,
        ),
    )


def parse_management_fee_schedule(text: str) -> tuple[ManagementFeeScheduleEntry, ...] | None:
    """Parse an explicit two-tier management-fee schedule, or return ``None``."""

    match = _MANAGEMENT_FEE_SCHEDULE_RE.search(text)
    if match is not None:
        return _schedule_entries_from_match(text, match, label1_key="label1", label2_key="label2")

    basis_match = _MANAGEMENT_FEE_SCHEDULE_BASIS_TRANSITION_RE.search(text)
    if basis_match is None:
        return None

    rate1_start = basis_match.start("rate1")
    transition_start = basis_match.start("label2")
    rate1_end = transition_start
    while rate1_end > rate1_start and text[rate1_end - 1].isspace():
        rate1_end -= 1
    rate2_start = basis_match.start("rate2")
    rate2_end = basis_match.end("basis2")
    label1 = "during the investment period"
    label2 = basis_match.group("label2").strip().rstrip(",").lower()

    return (
        ManagementFeeScheduleEntry(
            step_index=0,
            step_label=label1,
            rate=basis_match.group("rate1").strip(),
            snippet=text[rate1_start:rate1_end].strip(),
            char_start=rate1_start,
            char_end=rate1_end,
        ),
        ManagementFeeScheduleEntry(
            step_index=1,
            step_label=label2,
            rate=basis_match.group("rate2").strip(),
            snippet=text[rate2_start:rate2_end].strip(),
            char_start=rate2_start,
            char_end=rate2_end,
        ),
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


def build_management_fee_schedule_fields(
    entries: tuple[ManagementFeeScheduleEntry, ...],
    *,
    source_doc_id: str,
    method: str,
    pages: tuple[int, ...] | None = None,
    locations: tuple[SourceLocation, ...] | None = None,
) -> list[ExtractedField]:
    fields: list[ExtractedField] = []
    for index, entry in enumerate(entries):
        page = pages[index] if pages is not None else 1
        location = (
            locations[index]
            if locations is not None
            else SourceLocation(source_doc_id=source_doc_id, source_page=page)
        )
        fields.append(
            ExtractedField(
                key="terms.management_fee",
                value=entry.rate,
                confidence=0.82,
                source_doc_id=source_doc_id,
                source_page=page,
                method=method,
                location=location,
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
        )
    return fields


def _management_fee_schedule_fields(
    decoded: str, source_doc_id: str
) -> list[ExtractedField] | None:
    entries = parse_management_fee_schedule(decoded)
    if entries is None:
        return None

    provider = PrimaryRegexExtractionProvider()
    return build_management_fee_schedule_fields(
        entries,
        source_doc_id=source_doc_id,
        method=provider.name,
    )
