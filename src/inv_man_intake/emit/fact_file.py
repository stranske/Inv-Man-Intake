"""Emit deterministic ``fact-set/v1`` files containing typed ``tracked-variable/v1`` facts."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

FACT_SET_SCHEMA_VERSION = "fact-set/v1"
FACT_SET_PRODUCER = "stranske/Inv-Man-Intake"
FACT_SET_DICTIONARY_VERSION = "1"
TRACKED_VARIABLE_SCHEMA_VERSION = "tracked-variable/v1"
EVIDENCE_OBJECT_SCHEMA_VERSION = "evidence-object/v1"

MANAGEMENT_FEE_FIELD_KEY = "terms.management_fee"
MANAGEMENT_FEE_ONTOLOGY_KEY = "fees.management_fee_rate"
FeeEvidenceLookupKey = tuple[str, str, int | None, Any]
MANAGEMENT_FEE_UNIT = "ratio_per_year"
MANAGEMENT_FEE_REPORTED_UNIT = "percent_per_year"
MANAGEMENT_FEE_NO_PERCENT_WARNING = "facts:management_fee:no_percent_unit"

PERIOD_RETURN_ONTOLOGY_KEY = "perf.period_return"
PERIOD_RETURN_UNIT = "ratio_per_period"
PERIOD_RETURN_REPORTED_UNIT_PERCENT = "percent_per_period"
PERIOD_RETURN_BASIS_OR_CURRENCY_WARNING = "facts:period_return:basis_or_currency_unstated"

_EVIDENCE_ID_PREFIX = "evidence:sha256:"
EVIDENCE_EXCERPT_MAX_LENGTH = 2000
_PERCENT_RATE_RE = re.compile(r"^(?:\d+(?:\.\d+)?|\.\d+)%$")
_VALID_RETURN_BASES = frozenset({"net", "gross"})
_VALID_PERIOD_FREQUENCIES = frozenset({"D", "W", "M", "Q", "A"})
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def parse_percent_rate(text: str) -> tuple[float, float] | None:
    """Parse a decimal percent string like ``'1.25%'`` into ``(1.25, 0.0125)``.

    Accepts only a non-negative decimal number immediately followed by ``%``
    (with optional leading/trailing whitespace). Returns ``None`` for bare
    numbers, basis points, empty strings, or any other text without guessing a
    scale from magnitude.
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not _PERCENT_RATE_RE.fullmatch(stripped):
        return None
    try:
        as_reported = Decimal(stripped[:-1])
    except InvalidOperation:
        return None
    if not as_reported.is_finite():
        return None
    ratio = as_reported / Decimal("100")
    return (float(as_reported), float(ratio))


def build_management_fee_fact(
    *,
    field: Mapping[str, Any],
    evidence: Mapping[str, Any],
    entity_ref: str,
    as_of: str,
    file_hash: str,
    file_name: str,
    step: int | None = None,
    step_label: str | None = None,
) -> dict[str, Any] | None:
    """Build a ``tracked-variable/v1`` management-fee fact, or ``None`` if unparseable."""
    raw_value = field.get("value")
    if not isinstance(raw_value, str):
        return None
    parsed = parse_percent_rate(raw_value)
    if parsed is None:
        return None
    as_reported_value, value = parsed

    if not entity_ref.strip():
        raise ValueError("entity_ref must be a non-empty canonical entity reference")
    if not as_of.strip():
        raise ValueError("as_of must be a non-empty YYYY-MM-DD date string")
    if not file_hash.strip():
        raise ValueError("file_hash must be a non-empty SHA-256 hex digest")
    safe_file_name = Path(file_name).name
    if not safe_file_name:
        raise ValueError("file_name must be a non-empty file name")

    if step is None:
        step_value = field.get("step")
        step = (
            step_value
            if isinstance(step_value, int) and not isinstance(step_value, bool) and step_value >= 0
            else None
        )
    if step_label is None:
        raw_label = field.get("step_label")
        step_label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else None

    variable_id = _variable_id(
        entity_ref=entity_ref,
        ontology_key=MANAGEMENT_FEE_ONTOLOGY_KEY,
        file_hash=file_hash,
        step=step,
    )
    locator = _copy_locator(evidence.get("locator"))
    embedded_evidence = _build_embedded_evidence(
        variable_id=variable_id,
        file_hash=file_hash,
        evidence=evidence,
        locator=locator,
    )

    doc_provenance: dict[str, Any] = {"source_id": file_hash}
    if locator:
        doc_provenance["locator"] = dict(locator)

    mirror_provenance: dict[str, Any] = {
        "mirror_root": ".",
        "blob_path": f"source/{safe_file_name}",
    }
    page = locator.get("page")
    if isinstance(page, int) and not isinstance(page, bool) and page >= 0:
        mirror_provenance["page_anchor"] = f"#page={page + 1}"

    confidence = evidence.get("confidence")
    if confidence is None:
        confidence = field.get("confidence")

    fact: dict[str, Any] = {
        "schema_version": TRACKED_VARIABLE_SCHEMA_VERSION,
        "variable_id": variable_id,
        "ontology_key": MANAGEMENT_FEE_ONTOLOGY_KEY,
        "entity_ref": entity_ref,
        "document_id": f"document:{file_hash}",
        "status": "asserted",
        "value": value,
        "unit": MANAGEMENT_FEE_UNIT,
        "as_reported_value": as_reported_value,
        "as_reported_unit": MANAGEMENT_FEE_REPORTED_UNIT,
        "as_of": as_of,
        "text_basis": _text_basis(field.get("method"), evidence.get("method")),
        "value_text": raw_value.strip(),
        "confidence": float(confidence) if confidence is not None else None,
        "evidence": embedded_evidence,
        "provenance": {
            "document": doc_provenance,
            "mirror": mirror_provenance,
        },
    }
    if step is not None:
        fact["step"] = step
    if step_label is not None:
        fact["step_label"] = step_label
    return fact


def build_period_return_facts(
    *,
    points: Iterable[Mapping[str, Any]],
    entity_ref: str,
    file_hash: str | None = None,
    file_name: str | None = None,
    frequency: str = "M",
) -> list[dict[str, Any]]:
    """Build ``tracked-variable/v1`` return facts for a single period frequency."""
    if not entity_ref.strip():
        raise ValueError("entity_ref must be a non-empty canonical entity reference")
    default_frequency = frequency.strip().upper() if isinstance(frequency, str) else None
    if default_frequency not in _VALID_PERIOD_FREQUENCIES:
        raise ValueError(f"frequency must be one of {sorted(_VALID_PERIOD_FREQUENCIES)}")
    default_file_hash: str | None = None
    if file_hash is not None:
        if not file_hash.strip():
            raise ValueError("file_hash must be a non-empty SHA-256 hex digest")
        default_file_hash = file_hash.strip()
    default_file_name: str | None = None
    if file_name is not None:
        safe_default_name = Path(file_name).name
        if not safe_default_name:
            raise ValueError("file_name must be a non-empty file name")
        default_file_name = safe_default_name

    normalized_points: list[dict[str, Any]] = []
    selected_frequency: str | None = None
    for point in points:
        raw_frequency = point.get("frequency", default_frequency)
        point_frequency = raw_frequency.strip().upper() if isinstance(raw_frequency, str) else None
        if point_frequency not in _VALID_PERIOD_FREQUENCIES:
            return []
        if selected_frequency is not None and selected_frequency != point_frequency:
            raise ValueError("period return fact set may not mix frequencies")
        selected_frequency = point_frequency

        raw_point_hash = point.get("file_hash")
        point_hash = (
            raw_point_hash.strip()
            if isinstance(raw_point_hash, str) and raw_point_hash.strip()
            else default_file_hash
        )
        if not point_hash:
            raise ValueError("file_hash must be a non-empty SHA-256 hex digest")

        raw_point_name = point.get("file_name")
        point_name = (
            Path(raw_point_name).name
            if isinstance(raw_point_name, str) and Path(raw_point_name).name
            else default_file_name
        )
        if not point_name:
            raise ValueError("file_name must be a non-empty file name")

        period_end = point.get("period_end")
        if not isinstance(period_end, str) or not period_end.strip():
            return []
        clean_period_end = period_end.strip()

        basis = point.get("return_basis")
        currency = point.get("currency")
        if not isinstance(basis, str):
            return []
        normalized_basis = basis.strip().lower()
        if normalized_basis not in _VALID_RETURN_BASES:
            return []
        if not isinstance(currency, str):
            return []
        normalized_currency = currency.strip().upper()
        if not _CURRENCY_RE.fullmatch(normalized_currency):
            return []

        raw_page = point.get("page")
        sheet = point.get("sheet")
        row = point.get("row")
        if "page" in point and raw_page is not None:
            if sheet is not None or row is not None:
                return []
            if not isinstance(raw_page, int) or isinstance(raw_page, bool) or raw_page < 0:
                return []
            raw_reported = point.get("as_reported_value")
            if raw_reported is None:
                raw_reported = point.get("value")
            if not isinstance(raw_reported, (int, float)) or isinstance(raw_reported, bool):
                return []
            as_reported_value = float(raw_reported)
            if not math.isfinite(as_reported_value):
                return []
            canonical_value = float(Decimal(str(as_reported_value)) / Decimal("100"))
            locator: dict[str, Any] = {"page": raw_page}
            as_reported_unit = PERIOD_RETURN_REPORTED_UNIT_PERCENT
            raw_excerpt = point.get("excerpt")
            excerpt = (
                raw_excerpt.strip()
                if isinstance(raw_excerpt, str) and raw_excerpt.strip()
                else f"{clean_period_end} {as_reported_value}%"
            )
            raw_value_text = point.get("value_text")
            value_text = (
                raw_value_text.strip()
                if isinstance(raw_value_text, str) and raw_value_text.strip()
                else f"{as_reported_value}%"
            )
            page_anchor: str | None = f"#page={raw_page + 1}"
        else:
            value = point.get("value")
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return []
            if not isinstance(sheet, str) or not sheet.strip():
                return []
            if not isinstance(row, int) or isinstance(row, bool) or row < 1:
                return []
            canonical_value = float(value)
            as_reported_value = canonical_value
            locator = {"sheet": sheet.strip(), "row": row}
            as_reported_unit = PERIOD_RETURN_UNIT
            excerpt = f"{clean_period_end} {canonical_value}"
            value_text = str(canonical_value)
            page_anchor = None

        normalized_points.append(
            {
                "period_end": clean_period_end,
                "value": canonical_value,
                "as_reported_value": as_reported_value,
                "as_reported_unit": as_reported_unit,
                "locator": locator,
                "excerpt": excerpt,
                "value_text": value_text,
                "page_anchor": page_anchor,
                "return_basis": normalized_basis,
                "currency": normalized_currency,
                "file_hash": point_hash,
                "file_name": point_name,
            }
        )

    if selected_frequency is None:
        return []

    facts: list[dict[str, Any]] = []
    for point in normalized_points:
        period_end = point["period_end"]
        point_hash = point["file_hash"]
        point_name = point["file_name"]
        locator = point["locator"]
        variable_id = _period_return_variable_id(
            entity_ref=entity_ref,
            file_hash=point_hash,
            period_end=period_end,
            frequency=selected_frequency,
        )
        embedded_evidence = _build_embedded_evidence(
            variable_id=variable_id,
            file_hash=point_hash,
            evidence={
                "method": "table",
                "excerpt": point["excerpt"],
                "confidence": None,
            },
            locator=locator,
        )
        mirror_provenance: dict[str, Any] = {
            "mirror_root": ".",
            "blob_path": f"source/{point_name}",
        }
        if point["page_anchor"] is not None:
            mirror_provenance["page_anchor"] = point["page_anchor"]
        facts.append(
            {
                "schema_version": TRACKED_VARIABLE_SCHEMA_VERSION,
                "variable_id": variable_id,
                "ontology_key": PERIOD_RETURN_ONTOLOGY_KEY,
                "entity_ref": entity_ref,
                "document_id": f"document:{point_hash}",
                "status": "asserted",
                "value": point["value"],
                "unit": PERIOD_RETURN_UNIT,
                "as_reported_value": point["as_reported_value"],
                "as_reported_unit": point["as_reported_unit"],
                "period_end": period_end,
                "frequency": selected_frequency,
                "return_basis": point["return_basis"],
                "currency": point["currency"],
                "text_basis": "native",
                "value_text": point["value_text"],
                "confidence": None,
                "evidence": embedded_evidence,
                "provenance": {
                    "document": {
                        "source_id": point_hash,
                        "locator": dict(locator),
                    },
                    "mirror": mirror_provenance,
                },
            }
        )
    return facts


def build_fact_file(facts: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Wrap typed facts in a deterministic ``fact-set/v1`` envelope."""
    ordered = [dict(fact) for fact in sorted(facts, key=_fact_sort_key)]
    return {
        "schema_version": FACT_SET_SCHEMA_VERSION,
        "producer": FACT_SET_PRODUCER,
        "dictionary_version": FACT_SET_DICTIONARY_VERSION,
        "facts": ordered,
    }


def fee_evidence_lookup_key(field: Mapping[str, Any]) -> FeeEvidenceLookupKey | None:
    """Stable key for binding a fee field to its exported evidence identifiers."""
    if field.get("key") != MANAGEMENT_FEE_FIELD_KEY:
        return None
    location = field.get("location")
    location_map = location if isinstance(location, Mapping) else {}
    source_doc_id = field.get("source_doc_id") or location_map.get("source_doc_id")
    if not isinstance(source_doc_id, str) or not source_doc_id.strip():
        raise ValueError("management fee field has no non-empty source document id")
    step_value = field.get("step")
    step = (
        step_value
        if isinstance(step_value, int) and not isinstance(step_value, bool) and step_value >= 0
        else None
    )
    return (MANAGEMENT_FEE_FIELD_KEY, source_doc_id, step, field.get("snippet"))


def management_fee_variable_id(
    *,
    entity_ref: str,
    file_hash: str,
    step: int | None,
) -> str:
    """Return the canonical ``var:`` identifier for a management-fee fact."""
    return _variable_id(
        entity_ref=entity_ref,
        ontology_key=MANAGEMENT_FEE_ONTOLOGY_KEY,
        file_hash=file_hash,
        step=step,
    )


def _variable_id(
    *,
    entity_ref: str,
    ontology_key: str,
    file_hash: str,
    step: Any,
) -> str:
    canonical = json.dumps(
        [entity_ref, ontology_key, file_hash, step],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return f"var:{hashlib.sha256(canonical).hexdigest()}"


def _period_return_variable_id(
    *,
    entity_ref: str,
    file_hash: str,
    period_end: str,
    frequency: str,
) -> str:
    canonical = json.dumps(
        [entity_ref, PERIOD_RETURN_ONTOLOGY_KEY, file_hash, period_end, frequency],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return f"var:{hashlib.sha256(canonical).hexdigest()}"


def _copy_locator(raw_locator: Any) -> dict[str, Any]:
    if not isinstance(raw_locator, Mapping):
        return {}
    locator: dict[str, Any] = {}
    page = raw_locator.get("page")
    if isinstance(page, int) and not isinstance(page, bool) and page >= 0:
        locator["page"] = page
    table_index = raw_locator.get("table_index")
    if isinstance(table_index, int) and not isinstance(table_index, bool) and table_index >= 0:
        locator["table_index"] = table_index
    bbox = raw_locator.get("bbox")
    if isinstance(bbox, (list, tuple)):
        locator["bbox"] = [float(coord) for coord in bbox]
    return locator


def normalize_evidence_excerpt(value: Any) -> str | None:
    """Return the schema-bounded ``evidence-object/v1`` excerpt string or ``None``."""
    if value is None:
        return None
    return str(value)[:EVIDENCE_EXCERPT_MAX_LENGTH]


def evidence_object_id(payload: Mapping[str, Any]) -> str:
    """Return the deterministic content-hash ``evidence:sha256:`` identifier."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return f"{_EVIDENCE_ID_PREFIX}{digest}"


def _build_embedded_evidence(
    *,
    variable_id: str,
    file_hash: str,
    evidence: Mapping[str, Any],
    locator: Mapping[str, Any],
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": EVIDENCE_OBJECT_SCHEMA_VERSION,
        "fact_ref": variable_id,
        "source_id": file_hash,
        "method": str(evidence.get("method") or "parser"),
        "excerpt": normalize_evidence_excerpt(evidence.get("excerpt")),
        "confidence": evidence.get("confidence"),
    }
    if locator:
        payload["locator"] = dict(locator)
    return {"evidence_id": evidence_object_id(payload), **payload}


def _text_basis(field_method: Any, evidence_method: Any) -> str:
    raw = str(field_method or "").strip().lower()
    ev = str(evidence_method or "").strip().lower()
    if "ocr" in raw or "image" in raw or ev == "ocr":
        return "ocr"
    return "native"


def _fact_sort_key(fact: Mapping[str, Any]) -> tuple[str, str, str, str, int, str]:
    step = fact.get("step")
    period_end = fact.get("period_end")
    return (
        str(fact.get("entity_ref", "")),
        str(fact.get("ontology_key", "")),
        str(fact.get("document_id", "")),
        "" if period_end is None else str(period_end),
        0 if step is None else 1,
        "" if step is None else str(step),
    )


__all__ = [
    "EVIDENCE_EXCERPT_MAX_LENGTH",
    "FACT_SET_DICTIONARY_VERSION",
    "FACT_SET_PRODUCER",
    "FACT_SET_SCHEMA_VERSION",
    "MANAGEMENT_FEE_FIELD_KEY",
    "MANAGEMENT_FEE_NO_PERCENT_WARNING",
    "MANAGEMENT_FEE_ONTOLOGY_KEY",
    "MANAGEMENT_FEE_REPORTED_UNIT",
    "MANAGEMENT_FEE_UNIT",
    "PERIOD_RETURN_BASIS_OR_CURRENCY_WARNING",
    "PERIOD_RETURN_ONTOLOGY_KEY",
    "PERIOD_RETURN_REPORTED_UNIT_PERCENT",
    "PERIOD_RETURN_UNIT",
    "TRACKED_VARIABLE_SCHEMA_VERSION",
    "build_fact_file",
    "build_management_fee_fact",
    "build_period_return_facts",
    "evidence_object_id",
    "normalize_evidence_excerpt",
    "parse_percent_rate",
]
