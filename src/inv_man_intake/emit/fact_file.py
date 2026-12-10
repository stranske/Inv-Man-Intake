"""Emit deterministic ``fact-set/v1`` files containing typed ``tracked-variable/v1`` facts."""

from __future__ import annotations

import hashlib
import json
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
MANAGEMENT_FEE_UNIT = "ratio_per_year"
MANAGEMENT_FEE_REPORTED_UNIT = "percent_per_year"
MANAGEMENT_FEE_NO_PERCENT_WARNING = "facts:management_fee:no_percent_unit"

PERIOD_RETURN_ONTOLOGY_KEY = "perf.period_return"
PERIOD_RETURN_UNIT = "ratio_per_period"
PERIOD_RETURN_BASIS_OR_CURRENCY_WARNING = "facts:period_return:basis_or_currency_unstated"

_EVIDENCE_ID_PREFIX = "evidence:sha256:"
_PERCENT_RATE_RE = re.compile(r"^(?:\d+(?:\.\d+)?|\.\d+)%$")
_VALID_RETURN_BASES = frozenset({"net", "gross"})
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

    variable_id = _variable_id(
        entity_ref=entity_ref,
        ontology_key=MANAGEMENT_FEE_ONTOLOGY_KEY,
        file_hash=file_hash,
        step=None,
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

    return {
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


def build_period_return_facts(
    *,
    points: Iterable[Mapping[str, Any]],
    entity_ref: str,
    file_hash: str,
    file_name: str,
) -> list[dict[str, Any]]:
    """Build ``tracked-variable/v1`` period-return facts from resolved monthly points."""
    if not entity_ref.strip():
        raise ValueError("entity_ref must be a non-empty canonical entity reference")
    if not file_hash.strip():
        raise ValueError("file_hash must be a non-empty SHA-256 hex digest")
    safe_file_name = Path(file_name).name
    if not safe_file_name:
        raise ValueError("file_name must be a non-empty file name")

    normalized_points: list[dict[str, Any]] = []
    for point in points:
        period_end = point.get("period_end")
        if not isinstance(period_end, str) or not period_end.strip():
            return []
        value = point.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return []
        sheet = point.get("sheet")
        row = point.get("row")
        if not isinstance(sheet, str) or not sheet.strip():
            return []
        if not isinstance(row, int) or isinstance(row, bool) or row < 1:
            return []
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
        normalized_points.append(
            {
                "period_end": period_end.strip(),
                "value": float(value),
                "sheet": sheet.strip(),
                "row": row,
                "return_basis": normalized_basis,
                "currency": normalized_currency,
            }
        )

    if not normalized_points:
        return []

    facts: list[dict[str, Any]] = []
    for point in normalized_points:
        period_end = point["period_end"]
        value = point["value"]
        locator = {"sheet": point["sheet"], "row": point["row"]}
        variable_id = _period_return_variable_id(
            entity_ref=entity_ref,
            file_hash=file_hash,
            period_end=period_end,
        )
        embedded_evidence = _build_embedded_evidence(
            variable_id=variable_id,
            file_hash=file_hash,
            evidence={
                "method": "workbook",
                "excerpt": f"{period_end} {value}",
                "confidence": None,
            },
            locator=locator,
        )
        facts.append(
            {
                "schema_version": TRACKED_VARIABLE_SCHEMA_VERSION,
                "variable_id": variable_id,
                "ontology_key": PERIOD_RETURN_ONTOLOGY_KEY,
                "entity_ref": entity_ref,
                "document_id": f"document:{file_hash}",
                "status": "asserted",
                "value": value,
                "unit": PERIOD_RETURN_UNIT,
                "as_reported_value": value,
                "as_reported_unit": PERIOD_RETURN_UNIT,
                "period_end": period_end,
                "frequency": "M",
                "return_basis": point["return_basis"],
                "currency": point["currency"],
                "text_basis": "native",
                "value_text": str(value),
                "confidence": None,
                "evidence": embedded_evidence,
                "provenance": {
                    "document": {
                        "source_id": file_hash,
                        "locator": dict(locator),
                    },
                    "mirror": {
                        "mirror_root": ".",
                        "blob_path": f"source/{safe_file_name}",
                    },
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
) -> str:
    canonical = json.dumps(
        [entity_ref, PERIOD_RETURN_ONTOLOGY_KEY, file_hash, period_end, "M"],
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
        "excerpt": evidence.get("excerpt"),
        "confidence": evidence.get("confidence"),
    }
    if locator:
        payload["locator"] = dict(locator)
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return {"evidence_id": f"{_EVIDENCE_ID_PREFIX}{digest}", **payload}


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
    "PERIOD_RETURN_UNIT",
    "TRACKED_VARIABLE_SCHEMA_VERSION",
    "build_fact_file",
    "build_management_fee_fact",
    "build_period_return_facts",
    "parse_percent_rate",
]
