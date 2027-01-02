"""Dependency-free PPTX bytes provider for deterministic v1 smoke fixtures."""

from __future__ import annotations

import hashlib
import io
import math
import posixpath
import re
import warnings
import zipfile
import zlib
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from inv_man_intake.extraction.providers.base import (
    ExtractedDocumentResult,
    ExtractedField,
    SnippetMetadata,
    SourceLocation,
    validate_extracted_document_result,
)
from inv_man_intake.extraction.providers.pdf_primary import UnsupportedDocumentFormatError
from inv_man_intake.extraction.providers.primary import (
    _MANAGEMENT_FEE_SCHEDULE_CONTINUATION_RE,
    ManagementFeeScheduleEntry,
    build_management_fee_schedule_fields,
    management_fee_dedup_key,
    management_fee_schedule_is_partial,
    parse_management_fee_schedule,
)

_DRAWINGML_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_TEXT_TAG = f"{{{_DRAWINGML_NS}}}t"
_PARAGRAPH_TAG = f"{{{_DRAWINGML_NS}}}p"
_RUN_TAG = f"{{{_DRAWINGML_NS}}}r"
_FIELD_TAG = f"{{{_DRAWINGML_NS}}}fld"
_BREAK_TAG = f"{{{_DRAWINGML_NS}}}br"
_PRESENTATIONML_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_SLIDE_ID_LIST_TAG = f"{{{_PRESENTATIONML_NS}}}sldIdLst"
_SLIDE_ID_TAG = f"{{{_PRESENTATIONML_NS}}}sldId"
_RELATIONSHIP_ID_ATTR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_PACKAGE_RELATIONSHIP_TAG = (
    "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
)
_PRESENTATION_RELS_PART = "ppt/_rels/presentation.xml.rels"
_SLIDE_NAME_PATTERN = re.compile(r"^ppt/slides/slide(?P<index>[1-9][0-9]*)\.xml$")
_MONTHLY_RETURN_PREFIX = "MONTHLY_RETURN"
_MONTHLY_RETURN_PATTERN = re.compile(
    r"^MONTHLY_RETURN as_of=(?P<as_of>[0-9]{4}-[0-9]{2}-[0-9]{2})"
    r" value=(?P<value>[-+]?[0-9]+(?:\.[0-9]+)?) frequency=monthly$"
)
_CLASSIFIER_VISIBLE_BY_DIGEST: OrderedDict[str, str] = OrderedDict()
_CLASSIFIER_VISIBLE_MAX = 16


def _pptx_content_digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _classifier_visible_from_slides(slides: Sequence[OrderedPptxSlide]) -> str:
    return "\n".join(
        line for slide in slides if not slide.hidden for line in slide.logical_lines if line.strip()
    )


def _management_fee_schedule_from_slide(
    slide: OrderedPptxSlide,
) -> tuple[ManagementFeeScheduleEntry, ...] | None:
    """Parse a schedule from paragraph-joined lines, not run-newline ``slide.text``."""

    for line in slide.logical_lines:
        entries = parse_management_fee_schedule(line)
        if entries is not None:
            return entries
    combined = " ".join(part.strip() for part in slide.logical_lines if part.strip())
    if combined:
        return parse_management_fee_schedule(combined)
    return None


def _deck_suppresses_single_management_fee(slides: Sequence[OrderedPptxSlide]) -> bool:
    """True when any slide carries a complete schedule or a partial line with schedule continuation."""

    for slide in slides:
        if _management_fee_schedule_from_slide(slide) is not None:
            return True
    for slide in slides:
        lines = slide.logical_lines
        for index, line in enumerate(lines):
            if not management_fee_schedule_is_partial(line):
                continue
            if index + 1 >= len(lines):
                continue
            if _MANAGEMENT_FEE_SCHEDULE_CONTINUATION_RE.match(lines[index + 1].lstrip()):
                return True
    return False


def remember_classifier_visible_pptx_text(content: bytes, text: str) -> None:
    digest = _pptx_content_digest(content)
    _CLASSIFIER_VISIBLE_BY_DIGEST[digest] = text
    _CLASSIFIER_VISIBLE_BY_DIGEST.move_to_end(digest)
    while len(_CLASSIFIER_VISIBLE_BY_DIGEST) > _CLASSIFIER_VISIBLE_MAX:
        _CLASSIFIER_VISIBLE_BY_DIGEST.popitem(last=False)


def classifier_visible_pptx_text_if_cached(content: bytes) -> str | None:
    return _CLASSIFIER_VISIBLE_BY_DIGEST.get(_pptx_content_digest(content))


@dataclass(frozen=True)
class OrderedPptxSlide:
    """One PowerPoint slide resolved in displayed presentation order."""

    position: int
    part_path: str
    rels_path: str
    text: str
    logical_lines: tuple[str, ...]
    hidden: bool = False


def slide_rels_path(part_path: str) -> str:
    """Return the OPC relationship part path for a slide XML member."""

    directory, filename = posixpath.split(part_path)
    if directory:
        return f"{directory}/_rels/{filename}.rels"
    return f"_rels/{filename}.rels"


@dataclass(frozen=True)
class MonthlyReturnRow:
    """One canonical ``MONTHLY_RETURN`` slide row with its document evidence."""

    as_of: str
    value: float
    source_doc_id: str
    source_page: int
    snippet: str

    def as_timeseries_row(self) -> dict[str, object]:
        """Return the row shape accepted by ``load_document_timeseries``."""

        return {"frequency": "monthly", "as_of": self.as_of, "value": self.value}


@dataclass(frozen=True)
class MonthlyReturnRows:
    """Canonical monthly-return rows plus ``MONTHLY_RETURN`` lines that did not match."""

    rows: tuple[MonthlyReturnRow, ...]
    unsupported_lines: tuple[str, ...]


class PptxPrimaryExtractionProvider:
    """Extract canonical v1 fields from small text-bearing PPTX bytes.

    Like the PDF provider this is intentionally narrow: it validates Open
    Packaging Convention framing and reads DrawingML ``<a:t>`` text runs from
    each slide. DrawingML text is explicit structured content rather than
    reconstructed content-stream literals, so matched fields carry higher
    confidence than the PDF provider's stream-parsed equivalents.
    """

    _PATTERNS: tuple[tuple[str, str, float], ...] = (
        ("strategy.asset_class", r"strategy asset class\s*[:\-]\s*([^;\n]+)", 0.95),
        ("terms.management_fee", r"management fee\s*[:\-]\s*([0-9]+(?:\.[0-9]+)?%)", 0.93),
        ("performance.net_return_1y", r"net return 1y\s*[:\-]\s*([0-9.-]+%)", 0.90),
        ("operations.aum", r"aum\s*[:\-]\s*([^\r\n]+)", 0.82),
        (
            "operations.inception_date",
            r"\b(?:(?:fund|strategy)\s+)?inception\s+date\s*[:\-][ \t]*([^\s;][^;\r\n]*)",
            0.85,
        ),
        (
            "commentary.market_update",
            r"\bmarket\s+(?:update|commentary)\s*[:\-][ \t]*(\S[^\r\n]*)",
            0.82,
        ),
        ("team.key_person_risk", r"key person risk\s*[:\-]\s*([^;\n]+)", 0.80),
    )

    @property
    def name(self) -> str:
        return "pptx-primary"

    def extract(self, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        slides = self.ordered_slides(content)
        remember_classifier_visible_pptx_text(
            content,
            _classifier_visible_from_slides(slides),
        )
        return self.extract_from_slides(source_doc_id, slides)

    def extract_from_slides(
        self, source_doc_id: str, slides: Sequence[OrderedPptxSlide]
    ) -> ExtractedDocumentResult:
        """Extract canonical v1 fields from pre-resolved presentation-ordered slides."""

        fields: list[ExtractedField] = []
        seen_keys: set[str] = set()
        visible_slides = tuple(slide for slide in slides if not slide.hidden)
        suppress_single_management_fee = _deck_suppresses_single_management_fee(visible_slides)
        for slide in visible_slides:
            schedule_entries = _management_fee_schedule_from_slide(slide)
            if schedule_entries is not None:
                location = SourceLocation(
                    source_doc_id=source_doc_id,
                    source_page=slide.position,
                )
                for schedule_field in build_management_fee_schedule_fields(
                    schedule_entries,
                    source_doc_id=source_doc_id,
                    method=self.name,
                    pages=tuple(slide.position for _ in schedule_entries),
                    locations=tuple(location for _ in schedule_entries),
                ):
                    dedup_key = management_fee_dedup_key(schedule_field)
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                    fields.append(schedule_field)

            for key, pattern, confidence in self._PATTERNS:
                if key == "terms.management_fee" and suppress_single_management_fee:
                    continue
                if key != "terms.management_fee" and key in seen_keys:
                    continue
                match = re.search(pattern, slide.text, flags=re.IGNORECASE)
                if not match:
                    continue
                field = ExtractedField(
                    key=key,
                    value=match.group(1).strip().rstrip("."),
                    confidence=confidence,
                    source_doc_id=source_doc_id,
                    source_page=slide.position,
                    method=self.name,
                    location=SourceLocation(
                        source_doc_id=source_doc_id,
                        source_page=slide.position,
                    ),
                    snippet=match.group(0).strip(),
                    snippet_metadata=SnippetMetadata(
                        kind="regex-match",
                        char_start=match.start(),
                        char_end=match.end(),
                    ),
                )
                if key == "terms.management_fee":
                    dedup_key = management_fee_dedup_key(field)
                    if dedup_key in seen_keys:
                        continue
                    seen_keys.add(dedup_key)
                else:
                    seen_keys.add(key)
                fields.append(field)

        result = ExtractedDocumentResult(
            source_doc_id=source_doc_id,
            fields=tuple(fields),
            provider_name=self.name,
        )
        validate_extracted_document_result(result)
        return result

    def monthly_return_rows(self, source_doc_id: str, content: bytes) -> MonthlyReturnRows:
        """Read explicit ``MONTHLY_RETURN as_of=YYYY-MM-DD value=<decimal> frequency=monthly`` rows.

        Only whole slide text lines in exactly that form are rows. Any other line
        starting with ``MONTHLY_RETURN`` is reported as unsupported rather than
        guessed at; values are decimal returns, never percentages.
        """

        return self.monthly_return_rows_from_slides(source_doc_id, self.ordered_slides(content))

    def monthly_return_rows_from_slides(
        self, source_doc_id: str, slides: Sequence[OrderedPptxSlide]
    ) -> MonthlyReturnRows:
        """Read explicit ``MONTHLY_RETURN`` rows from presentation-ordered slides."""

        rows: list[MonthlyReturnRow] = []
        unsupported: list[str] = []
        for slide in slides:
            if slide.hidden:
                continue
            for raw_line in slide.logical_lines:
                line = raw_line.strip()
                if not line.startswith(_MONTHLY_RETURN_PREFIX):
                    continue
                match = _MONTHLY_RETURN_PATTERN.match(line)
                value = float(match.group("value")) if match else math.nan
                if match is None or not math.isfinite(value):
                    unsupported.append(line)
                    continue
                rows.append(
                    MonthlyReturnRow(
                        as_of=match.group("as_of"),
                        value=value,
                        source_doc_id=source_doc_id,
                        source_page=slide.position,
                        snippet=line,
                    )
                )
        return MonthlyReturnRows(rows=tuple(rows), unsupported_lines=tuple(unsupported))

    @classmethod
    def _logical_lines_from_root(cls, root: ET.Element) -> list[str]:
        """Join runs and fields, using ``<a:br/>`` and paragraph boundaries as line breaks."""

        lines: list[str] = []
        for paragraph in root.iter(_PARAGRAPH_TAG):
            buffer: list[str] = []
            for child in paragraph:
                if child.tag in {_RUN_TAG, _FIELD_TAG}:
                    for text_node in child.iter(_TEXT_TAG):
                        buffer.append(text_node.text or "")
                elif child.tag == _BREAK_TAG:
                    lines.append("".join(buffer))
                    buffer = []
            lines.append("".join(buffer))
        return lines

    @classmethod
    def visible_text(cls, content: bytes) -> str:
        """Return slide text used for field parsing without persisting deck bytes or text."""

        cached = classifier_visible_pptx_text_if_cached(content)
        if cached is not None:
            return cached
        try:
            slides = cls.ordered_slides(content)
        except UnsupportedDocumentFormatError:
            warnings.warn(
                "classifier_visible_text:pptx:unreadable",
                UserWarning,
                stacklevel=2,
            )
            return ""
        text = _classifier_visible_from_slides(slides)
        remember_classifier_visible_pptx_text(content, text)
        return text

    @staticmethod
    def _is_hidden_slide(root: ET.Element) -> bool:
        """Return True when Open XML ``<p:sld show="...">`` marks the slide hidden."""

        show = root.get("show")
        if show is None:
            return False
        return show.strip().lower() in {"0", "false"}

    @classmethod
    def ordered_slides(cls, content: bytes) -> tuple[OrderedPptxSlide, ...]:
        """Read PowerPoint slides once in displayed presentation order."""

        if not content.startswith(b"PK\x03\x04"):
            raise UnsupportedDocumentFormatError("pptx-primary only supports PPTX bytes")
        try:
            archive = zipfile.ZipFile(io.BytesIO(content))
        except zipfile.BadZipFile as exc:
            raise UnsupportedDocumentFormatError("pptx-primary only supports PPTX bytes") from exc
        with archive as zf:
            names = zf.namelist()
            if "ppt/presentation.xml" not in names:
                raise UnsupportedDocumentFormatError("pptx-primary only supports PPTX bytes")
            slides: list[OrderedPptxSlide] = []
            for position, part_path in cls._presentation_ordered_slides(zf, names):
                root = cls._read_xml_member(zf, part_path)
                runs = [node.text or "" for node in root.iter(_TEXT_TAG)]
                slides.append(
                    OrderedPptxSlide(
                        position=position,
                        part_path=part_path,
                        rels_path=slide_rels_path(part_path),
                        text="\n".join(run for run in runs if run.strip()),
                        logical_lines=tuple(cls._logical_lines_from_root(root)),
                        hidden=cls._is_hidden_slide(root),
                    )
                )
        return tuple(slides)

    @staticmethod
    def _read_xml_member(zf: zipfile.ZipFile, name: str) -> ET.Element:
        """Parse one package member, rejecting corrupt members as unsupported PPTX bytes.

        ``namelist`` comes from the central directory, so a listed member can still
        fail its CRC, decompression, or encryption checks on read; those failures
        and malformed XML all mean the deck is unreadable rather than an
        ingest-aborting crash.
        """

        try:
            return ET.fromstring(zf.read(name))
        except (
            zipfile.BadZipFile,
            zlib.error,
            EOFError,
            NotImplementedError,
            RuntimeError,
            OSError,
            ET.ParseError,
            UnicodeDecodeError,
        ) as exc:
            raise UnsupportedDocumentFormatError("pptx-primary only supports PPTX bytes") from exc

    @classmethod
    def _presentation_ordered_slides(
        cls, zf: zipfile.ZipFile, names: list[str]
    ) -> list[tuple[int, str]]:
        """Return ``(1-based presentation position, slide part)`` pairs.

        Order comes from ``p:sldIdLst`` resolved through ``presentation.xml.rels``;
        unreferenced slide parts are excluded. Only when ``p:sldIdLst`` is absent
        does the numeric part filename stand in for the slide position.
        """

        presentation = cls._read_xml_member(zf, "ppt/presentation.xml")
        slide_id_list = presentation.find(_SLIDE_ID_LIST_TAG)
        if slide_id_list is None:
            fallback: list[tuple[int, str]] = []
            for name in names:
                slide_match = _SLIDE_NAME_PATTERN.match(name)
                if slide_match is not None:
                    fallback.append((int(slide_match.group("index")), name))
            fallback.sort(key=lambda item: item[0])
            return fallback
        names_set = set(names)
        if _PRESENTATION_RELS_PART not in names_set:
            raise UnsupportedDocumentFormatError("pptx-primary only supports PPTX bytes")
        relationships = cls._read_xml_member(zf, _PRESENTATION_RELS_PART)
        targets: dict[str, str] = {}
        for relationship in relationships.iter(_PACKAGE_RELATIONSHIP_TAG):
            rel_id = relationship.get("Id")
            target = relationship.get("Target")
            if not rel_id or not target:
                continue
            if relationship.get("TargetMode", "").lower() == "external":
                continue
            rel_type = relationship.get("Type")
            if rel_type is not None and not rel_type.endswith("/slide"):
                continue
            normalized_target = target.replace("\\", "/")
            if normalized_target.startswith("/"):
                part = posixpath.normpath(normalized_target.lstrip("/"))
            else:
                part = posixpath.normpath(posixpath.join("ppt", normalized_target))
            targets[rel_id] = part
        ordered: list[tuple[int, str]] = []
        for position, slide_id in enumerate(slide_id_list.iter(_SLIDE_ID_TAG), start=1):
            slide_part = targets.get(slide_id.get(_RELATIONSHIP_ID_ATTR, ""))
            if slide_part is None or slide_part not in names_set:
                raise UnsupportedDocumentFormatError("pptx-primary only supports PPTX bytes")
            ordered.append((position, slide_part))
        return ordered


def resolve_pptx_slide_parts(archive: zipfile.ZipFile) -> tuple[tuple[int, str, str], ...]:
    """Return ``(position, part_path, rels_path)`` records in presentation order."""

    ordered = PptxPrimaryExtractionProvider._presentation_ordered_slides(
        archive, archive.namelist()
    )
    return tuple(
        (position, part_path, slide_rels_path(part_path)) for position, part_path in ordered
    )


def read_ordered_pptx_slides(content: bytes) -> tuple[OrderedPptxSlide, ...]:
    """Read PowerPoint slides in displayed presentation order."""

    return PptxPrimaryExtractionProvider.ordered_slides(content)


def visible_text_from_pptx(content: bytes) -> str:
    """Return slide text used for field parsing without persisting deck bytes or text."""

    return PptxPrimaryExtractionProvider.visible_text(content)


def visible_text_from_pptx_slides(slides: Sequence[OrderedPptxSlide]) -> str:
    """Return visible slide text from pre-resolved ordered slides, skipping hidden slides."""

    return _classifier_visible_from_slides(slides)
