"""Read monthly and annual return tables from investment program review PDFs."""

from __future__ import annotations

import calendar
import re
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_MONTH_NAMES: dict[str, int] = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

_MONTHLY_TITLE_RE = re.compile(
    r"\b(?P<month>" + "|".join(_MONTH_NAMES) + r")\s+(?P<year>\d{4})"
    r"\s+Returns\s+and\s+Benchmark\s+Differences\b",
    re.IGNORECASE,
)
_ANNUAL_TITLE_RE = re.compile(
    r"\b(?P<year>\d{4})\s+Annu\s*al\s+Returns\s+and\s+Benchmark\s+Differences\b",
    re.IGNORECASE,
)
_ANY_TABLE_TITLE_RE = re.compile(
    r"\bReturns\s+and\s+Benchmark\s+Differences\b",
    re.IGNORECASE,
)
_COLUMN_HEADER_RE = re.compile(r"\(([^()]*?\bFund)\)", re.IGNORECASE)
_PERCENT_HEADER_RE = re.compile(r"\(\s*%\s*\)")
_PERCENT_CELL_RE = re.compile(r"\s*([+\-\u2212]?(?:\d+(?:\.\d+)?|\.\d+))%")
_BARE_OR_PERCENT_CELL_RE = re.compile(r"\s*([+\-\u2212]?(?:\d+(?:\.\d+)?|\.\d+))%?(?=\s|$|[,;])")


@dataclass(frozen=True)
class ReturnObservation:
    """One period return extracted from a review PDF table with page provenance."""

    page_index: int
    period_end: str
    as_reported_value: float
    return_basis: str
    excerpt: str


MonthlyReturnObservation = ReturnObservation


def extract_pdf_page_texts(
    content: bytes,
    *,
    extractor: Callable[..., Any] | None = None,
    cache_factory: Callable[[], Any] | None = None,
) -> list[str]:
    """Return zero-based per-page text strings for ``content`` via ``doc_lineage.extract``."""
    if extractor is None or cache_factory is None:
        from doc_lineage.extract import ExtractCache, extract

        extractor = extractor or extract
        cache_factory = cache_factory or ExtractCache

    with tempfile.TemporaryDirectory(prefix="imi-review-returns-") as directory:
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".pdf", delete=False) as stream:
            stream.write(content)
            path = Path(stream.name)
        document = extractor(path, ocr_enabled=False, cache=cache_factory())
        if not document.spans:
            document = extractor(path, ocr_enabled=True, cache=cache_factory())

    max_page = 0
    for span in document.spans:
        if not isinstance(span.page, int) or isinstance(span.page, bool) or span.page < 1:
            raise ValueError("Doc-Lineage returned an invalid PDF page pointer")
        if span.page > max_page:
            max_page = span.page

    if max_page == 0:
        return []

    by_page: list[list[str]] = [[] for _ in range(max_page)]
    for span in document.spans:
        text = str(span.text or "").strip()
        if text:
            by_page[span.page - 1].append(text)
    return [" ".join(parts) for parts in by_page]


def read_monthly_return_table(
    page_texts: Sequence[str],
    *,
    row_label: str,
    column_label: str,
) -> ReturnObservation | None:
    """Read one monthly return cell from ``<Month> <Year> Returns and Benchmark Differences``.

    Returns the zero-based page index, the ISO ``YYYY-MM-DD`` period end (last
    calendar day of the title's month), the printed percent value as a float,
    the return basis derived from ``row_label`` (``net`` or ``gross``), and the
    matched row text as the excerpt; or ``None`` when no matching table, row,
    or column is found.
    """
    return _read_return_table(page_texts, row_label, column_label, _MONTHLY_TITLE_RE)


def read_annual_return_table(
    page_texts: Sequence[str],
    *,
    row_label: str,
    column_label: str,
) -> ReturnObservation | None:
    """Read a calendar-year return from the annual table, with a December 31 period end."""
    return _read_return_table(page_texts, row_label, column_label, _ANNUAL_TITLE_RE)


def _read_return_table(
    page_texts: Sequence[str],
    row_label: str,
    column_label: str,
    title_pattern: re.Pattern[str],
) -> ReturnObservation | None:
    normalized_row = " ".join(row_label.split())
    normalized_column = " ".join(column_label.split()).casefold()
    if not normalized_row or not normalized_column:
        return None

    return_basis = _parse_return_basis(normalized_row)
    if return_basis is None:
        return None

    row_pattern = _row_label_pattern(normalized_row)

    for page_index, page_text in enumerate(page_texts):
        if not page_text:
            continue
        for title_match in title_pattern.finditer(page_text):
            next_title = _ANY_TABLE_TITLE_RE.search(page_text, title_match.end())
            table_end = next_title.start() if next_title is not None else len(page_text)
            table_text = page_text[title_match.end() : table_end]

            row_match = row_pattern.search(table_text)
            if row_match is None:
                continue

            header_region = table_text[: row_match.start()]
            columns = [
                " ".join(match.group(1).split()).casefold()
                for match in _COLUMN_HEADER_RE.finditer(header_region)
            ]
            if not columns or normalized_column not in columns:
                continue
            column_index = columns.index(normalized_column)

            has_percent_header = _PERCENT_HEADER_RE.search(header_region) is not None
            cell_pattern = _BARE_OR_PERCENT_CELL_RE if has_percent_header else _PERCENT_CELL_RE

            values: list[float] = []
            cursor = row_match.end()
            for _ in range(len(columns)):
                cell_match = cell_pattern.match(table_text, cursor)
                if cell_match is None:
                    break
                raw_number = cell_match.group(1).replace("\u2212", "-")
                values.append(float(raw_number))
                cursor = cell_match.end()

            if len(values) <= column_index:
                continue

            month_name = title_match.groupdict().get("month")
            month = _MONTH_NAMES[month_name.casefold()] if month_name is not None else 12
            year = int(title_match["year"])
            last_day = calendar.monthrange(year, month)[1]
            period_end = f"{year:04d}-{month:02d}-{last_day:02d}"
            excerpt = " ".join(table_text[row_match.start() : cursor].split())

            return ReturnObservation(
                page_index=page_index,
                period_end=period_end,
                as_reported_value=values[column_index],
                return_basis=return_basis,
                excerpt=excerpt,
            )

    return None


def _parse_return_basis(row_label: str) -> str | None:
    lowered = row_label.casefold()
    has_net = "(net)" in lowered
    has_gross = "(gross)" in lowered
    if has_net and not has_gross:
        return "net"
    if has_gross and not has_net:
        return "gross"
    return None


def _row_label_pattern(row_label: str) -> re.Pattern[str]:
    tokens = row_label.split()
    joined = r"\s+".join(re.escape(token) for token in tokens)
    prefix = r"(?<!\w)" if tokens[0][0].isalnum() else ""
    suffix = r"(?!\w)" if tokens[-1][-1].isalnum() else ""
    return re.compile(prefix + joined + suffix, re.IGNORECASE)


__all__ = [
    "MonthlyReturnObservation",
    "ReturnObservation",
    "extract_pdf_page_texts",
    "read_annual_return_table",
    "read_monthly_return_table",
]
