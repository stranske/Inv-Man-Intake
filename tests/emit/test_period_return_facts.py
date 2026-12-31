"""Acceptance tests for ``perf.period_return`` facts in the returns reference run."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Literal

import pytest
from jsonschema import Draft202012Validator

from inv_man_intake.emit.fact_file import PERIOD_RETURN_BASIS_OR_CURRENCY_WARNING
from inv_man_intake.run import run_pipeline

_NEEDS_EXTRACTION = pytest.mark.usefixtures("production_extraction_extra")

_EXTRACTION_ROOT = Path("tests/fixtures/extraction")
_RETURNS_BUNDLE = Path("tests/fixtures/intake/returns_reference_bundle.json")
_SCHEMA_DIR = Path("docs/contracts/schemas")

_PERIOD_ENDS = [
    "2024-01-31",
    "2024-02-29",
    "2024-03-31",
    "2024-04-30",
    "2024-05-31",
    "2024-06-30",
    "2024-07-31",
    "2024-08-31",
    "2024-09-30",
    "2024-10-31",
    "2024-11-30",
    "2024-12-31",
    "2025-01-31",
    "2025-02-28",
    "2025-03-31",
    "2025-04-30",
    "2025-05-31",
    "2025-06-30",
    "2025-07-31",
    "2025-08-31",
    "2025-09-30",
    "2025-10-31",
    "2025-11-30",
    "2025-12-31",
]
_PERIOD_VALUES = [
    0.0123,
    -0.0045,
    0.0210,
    0.0087,
    -0.0132,
    0.0156,
    0.0034,
    -0.0078,
    0.0191,
    0.0062,
    -0.0021,
    0.0144,
    0.0098,
    -0.0167,
    0.0075,
    0.0119,
    0.0043,
    -0.0059,
    0.0182,
    0.0027,
    -0.0094,
    0.0136,
    0.0051,
    0.0108,
]
_WORKBOOK_NAME = "summit_arc_track_record_returns.xlsx"


def _tracked_variable_validator() -> Draft202012Validator:
    tv_schema = json.loads((_SCHEMA_DIR / "tracked-variable-v1.schema.json").read_text("utf-8"))
    ev_schema = json.loads((_SCHEMA_DIR / "evidence-object-v1.schema.json").read_text("utf-8"))
    tv_schema["properties"]["evidence"] = ev_schema
    return Draft202012Validator(tv_schema)


def _stage_returns_reference_bundle(tmp_path: Path) -> Path:
    bundle_root = tmp_path / "bundle-root"
    bundle_root.mkdir(parents=True, exist_ok=True)
    payload = json.loads(_RETURNS_BUNDLE.read_text(encoding="utf-8"))
    shutil.copyfile(
        _EXTRACTION_ROOT / "summit_arc_investment_update_conforming.pdf",
        bundle_root / "summit_arc_investment_update.pdf",
    )
    shutil.copyfile(_EXTRACTION_ROOT / _WORKBOOK_NAME, bundle_root / _WORKBOOK_NAME)
    bundle_path = bundle_root / "returns_reference_bundle.json"
    bundle_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return bundle_path


def _run_returns_reference(tmp_path: Path) -> Path:
    bundle_path = _stage_returns_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)
    return output_dir


def _assert_returns_reference_monthly_facts(output_dir: Path) -> None:
    payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    fee_facts = [
        fact for fact in payload["facts"] if fact["ontology_key"] == "fees.management_fee_rate"
    ]
    return_facts = [
        fact for fact in payload["facts"] if fact["ontology_key"] == "perf.period_return"
    ]
    assert len(fee_facts) == 1
    assert len(return_facts) == 24

    validator = _tracked_variable_validator()
    for fact, period_end, value in zip(return_facts, _PERIOD_ENDS, _PERIOD_VALUES, strict=True):
        assert fact["entity_ref"] == "fund:summit_arc_special_situations"
        assert fact["unit"] == "ratio_per_period"
        assert fact["as_reported_unit"] == "ratio_per_period"
        assert fact["frequency"] == "M"
        assert fact["return_basis"] == "net"
        assert fact["currency"] == "USD"
        assert "as_of" not in fact
        assert fact["period_end"] == period_end
        assert fact["value"] == value
        assert fact["evidence"]["method"] == "table"
        validator.validate(fact)


@_NEEDS_EXTRACTION
def test_returns_reference_run_writes_24_monthly_return_facts(tmp_path: Path) -> None:
    _assert_returns_reference_monthly_facts(_run_returns_reference(tmp_path))


def _stage_mid_month_observation_bundle(tmp_path: Path) -> tuple[Path, str]:
    from openpyxl import Workbook

    bundle_root = tmp_path / "mid-month-bundle"
    bundle_root.mkdir(parents=True, exist_ok=True)
    payload = json.loads(_RETURNS_BUNDLE.read_text(encoding="utf-8"))
    shutil.copyfile(
        _EXTRACTION_ROOT / "summit_arc_investment_update_conforming.pdf",
        bundle_root / "summit_arc_investment_update.pdf",
    )
    workbook_name = "mid_month_returns.xlsx"
    workbook_path = bundle_root / workbook_name
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "returns"
    sheet.append(("as_of", "value", "frequency", "return_basis", "currency"))
    sheet.append(("2024-01-15", 0.0123, "monthly", "net", "USD"))
    workbook.save(workbook_path)
    workbook.close()
    payload["files"] = [
        {
            "file_name": "summit_arc_investment_update.pdf",
            "role": "investment_deck",
            "source_ref": "email:fwd-7421",
        },
        {
            "file_name": workbook_name,
            "role": "performance_track_record",
            "source_ref": "email:fwd-7421",
        },
    ]
    bundle_path = bundle_root / "mid_month_bundle.json"
    bundle_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return bundle_path, workbook_name


@_NEEDS_EXTRACTION
def test_weekly_review_retain_original_workbook_row_evidence_after_month_end_normalization(
    tmp_path: Path,
) -> None:
    bundle_path, workbook_name = _stage_mid_month_observation_bundle(tmp_path)
    workbook_bytes = (bundle_path.parent / workbook_name).read_bytes()
    expected_hash = hashlib.sha256(workbook_bytes).hexdigest()
    submitted_value = 0.0123
    submitted_row = 2

    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)
    payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    return_facts = [
        fact for fact in payload["facts"] if fact["ontology_key"] == "perf.period_return"
    ]
    assert len(return_facts) == 1
    fact = return_facts[0]
    assert fact["period_end"] == "2024-01-31"
    assert fact["value"] == submitted_value
    assert fact["document_id"] == f"document:{expected_hash}"
    assert fact["evidence"]["source_id"] == expected_hash
    assert fact["evidence"]["locator"] == {"sheet": "returns", "row": submitted_row}

    copied_workbook = output_dir / "source" / workbook_name
    assert copied_workbook.is_file()
    assert hashlib.sha256(copied_workbook.read_bytes()).hexdigest() == expected_hash


@_NEEDS_EXTRACTION
def test_period_return_facts_cite_the_workbook(tmp_path: Path) -> None:
    bundle_path = _stage_returns_reference_bundle(tmp_path)
    workbook_bytes = (bundle_path.parent / _WORKBOOK_NAME).read_bytes()
    expected_hash = hashlib.sha256(workbook_bytes).hexdigest()

    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)
    payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    return_facts = [
        fact for fact in payload["facts"] if fact["ontology_key"] == "perf.period_return"
    ]
    assert len(return_facts) == 24

    variable_ids = {fact["variable_id"] for fact in return_facts}
    assert len(variable_ids) == 24

    for index, fact in enumerate(return_facts):
        expected_row = index + 2
        assert fact["document_id"] == f"document:{expected_hash}"
        assert fact["evidence"]["source_id"] == expected_hash
        assert fact["evidence"]["fact_ref"] == fact["variable_id"]
        assert fact["evidence"]["locator"] == {"sheet": "returns", "row": expected_row}

    copied_workbook = output_dir / "source" / _WORKBOOK_NAME
    assert copied_workbook.is_file()
    assert hashlib.sha256(copied_workbook.read_bytes()).hexdigest() == expected_hash


def _build_duplicate_metadata_workbook(
    path: Path,
    *,
    duplicate_field: Literal["currency", "return_basis"],
    column_order: Literal["basis_currency", "currency_basis"],
    duplicate_header: str,
) -> None:
    """Write the returns reference grid with a conflicting duplicate metadata header."""
    from openpyxl import Workbook

    if column_order == "basis_currency":
        base_headers = ("as_of", "value", "frequency", "return_basis", "currency")
    else:
        base_headers = ("as_of", "value", "frequency", "currency", "return_basis")
    headers = (*base_headers, duplicate_header)
    conflicting_value = "EUR" if duplicate_field == "currency" else "gross"

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "returns"
    sheet.append(headers)
    for period_end, value in zip(_PERIOD_ENDS, _PERIOD_VALUES, strict=True):
        row_by_name = {
            "as_of": period_end,
            "value": value,
            "frequency": "monthly",
            "return_basis": "net",
            "currency": "USD",
            duplicate_header: conflicting_value,
        }
        sheet.append(tuple(row_by_name[name] for name in headers))
    workbook.save(path)
    workbook.close()


_DUPLICATE_METADATA_CASES = (
    pytest.param("currency", "basis_currency", " Currency ", id="currency-basis-first-spaced"),
    pytest.param("currency", "currency_basis", "CURRENCY", id="currency-currency-first-cased"),
    pytest.param(
        "return_basis",
        "basis_currency",
        "RETURN_BASIS",
        id="return-basis-basis-first-cased",
    ),
    pytest.param(
        "return_basis",
        "currency_basis",
        " return_basis ",
        id="return-basis-currency-first-spaced",
    ),
)


@_NEEDS_EXTRACTION
@pytest.mark.parametrize(
    ("duplicate_field", "column_order", "duplicate_header"),
    _DUPLICATE_METADATA_CASES,
)
def test_duplicate_metadata_workbook_headers_emit_no_return_facts(
    tmp_path: Path,
    duplicate_field: Literal["currency", "return_basis"],
    column_order: Literal["basis_currency", "currency_basis"],
    duplicate_header: str,
) -> None:
    bundle_path = _stage_returns_reference_bundle(tmp_path)
    workbook_path = bundle_path.parent / _WORKBOOK_NAME
    _build_duplicate_metadata_workbook(
        workbook_path,
        duplicate_field=duplicate_field,
        column_order=column_order,
        duplicate_header=duplicate_header,
    )

    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)
    payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    fee_facts = [
        fact for fact in payload["facts"] if fact["ontology_key"] == "fees.management_fee_rate"
    ]
    return_facts = [
        fact for fact in payload["facts"] if fact["ontology_key"] == "perf.period_return"
    ]
    assert len(fee_facts) == 1
    assert return_facts == []


@_NEEDS_EXTRACTION
def test_series_without_basis_gives_no_return_facts(tmp_path: Path) -> None:
    from openpyxl import Workbook

    bundle_root = tmp_path / "minimal-bundle"
    bundle_root.mkdir(parents=True, exist_ok=True)
    payload = json.loads(_RETURNS_BUNDLE.read_text(encoding="utf-8"))
    shutil.copyfile(
        _EXTRACTION_ROOT / "summit_arc_investment_update_conforming.pdf",
        bundle_root / "summit_arc_investment_update.pdf",
    )
    workbook_path = bundle_root / "minimal_returns.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "returns"
    sheet.append(("as_of", "value"))
    sheet.append(("2024-01-31", 0.01))
    sheet.append(("2024-02-29", 0.02))
    workbook.save(workbook_path)
    workbook.close()
    payload["files"] = [
        {
            "file_name": "summit_arc_investment_update.pdf",
            "role": "investment_deck",
            "source_ref": "email:fwd-7421",
        },
        {
            "file_name": "minimal_returns.xlsx",
            "role": "performance_track_record",
            "source_ref": "email:fwd-7421",
        },
    ]
    bundle_path = bundle_root / "bundle.json"
    bundle_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    output_dir = tmp_path / "out"
    result = run_pipeline(bundle_path, output_dir=output_dir)
    facts_payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    return_facts = [
        fact for fact in facts_payload["facts"] if fact["ontology_key"] == "perf.period_return"
    ]
    assert return_facts == []
    assert result.warnings.count(PERIOD_RETURN_BASIS_OR_CURRENCY_WARNING) == 1


@_NEEDS_EXTRACTION
def test_returns_reference_run_is_byte_identical_on_rerun(tmp_path: Path) -> None:
    bundle_path = _stage_returns_reference_bundle(tmp_path)
    out_a = tmp_path / "run-a"
    out_b = tmp_path / "run-b"
    run_pipeline(bundle_path, output_dir=out_a)
    run_pipeline(bundle_path, output_dir=out_b)
    assert (out_a / "facts.json").read_bytes() == (out_b / "facts.json").read_bytes()


@_NEEDS_EXTRACTION
def test_period_return_facts_deliberate_break_scaled_value_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #1162 gate: decimal workbook returns must not be rescaled in ``build_period_return_facts``."""

    import inv_man_intake.run as run_module

    baseline = _run_returns_reference(tmp_path / "baseline")
    _assert_returns_reference_monthly_facts(baseline)

    original_builder = run_module.build_period_return_facts

    def scaled_builder(*args: object, **kwargs: object) -> list[dict[str, object]]:
        facts = original_builder(*args, **kwargs)  # type: ignore[arg-type]
        return [{**fact, "value": float(fact["value"]) * 100} for fact in facts]

    monkeypatch.setattr(run_module, "build_period_return_facts", scaled_builder)
    broken = _run_returns_reference(tmp_path / "broken")
    with pytest.raises(AssertionError):
        _assert_returns_reference_monthly_facts(broken)

    monkeypatch.undo()
    restored = _run_returns_reference(tmp_path / "restored")
    _assert_returns_reference_monthly_facts(restored)
