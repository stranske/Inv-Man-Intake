"""Acceptance tests for calendar-year C Fund net return facts from FRTIB December PDFs."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from inv_man_intake.docproc.review_returns import read_annual_return_table
from inv_man_intake.emit.fact_file import build_period_return_facts
from inv_man_intake.run import run_pipeline

_FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "real_documents" / "frtib_c_fund"
_SCHEMA_DIR = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "schemas"
_DICTIONARY_PATH = (
    Path(__file__).resolve().parents[2] / "docs" / "contracts" / "dictionary" / "terms.json"
)
_NEEDS_EXTRACTION = pytest.mark.usefixtures("production_extraction_extra")

_EXPECTED_ANNUAL_RETURNS: tuple[dict[str, int | float | str], ...] = (
    {
        "file": "frtib-ipr-2023-12.pdf",
        "page_index": 1,
        "period_end": "2023-12-31",
        "as_reported_value": 26.25,
        "value": 0.2625,
        "return_basis": "net",
        "currency": "USD",
    },
    {
        "file": "frtib-ipr-2024-12.pdf",
        "page_index": 1,
        "period_end": "2024-12-31",
        "as_reported_value": 24.96,
        "value": 0.2496,
        "return_basis": "net",
        "currency": "USD",
    },
    {
        "file": "frtib-ipr-2025-12.pdf",
        "page_index": 1,
        "period_end": "2025-12-31",
        "as_reported_value": 17.85,
        "value": 0.1785,
        "return_basis": "net",
        "currency": "USD",
    },
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _tracked_variable_validator() -> Draft202012Validator:
    tv_schema = json.loads((_SCHEMA_DIR / "tracked-variable-v1.schema.json").read_text("utf-8"))
    ev_schema = json.loads((_SCHEMA_DIR / "evidence-object-v1.schema.json").read_text("utf-8"))
    tv_schema["properties"]["evidence"] = ev_schema
    return Draft202012Validator(tv_schema)


def _dictionary_admits_annual_period_return() -> bool:
    dictionary = json.loads(_DICTIONARY_PATH.read_text(encoding="utf-8"))
    term = dictionary.get("terms", {}).get("perf.period_return", {})
    frequencies = term.get("frequencies")
    return isinstance(frequencies, list) and "A" in frequencies


def _emit_real_document_annual_returns_run(out_dir: Path) -> None:
    env = dict(os.environ)
    python_bin = str(Path(sys.executable).parent)
    env["PATH"] = f"{python_bin}{os.pathsep}{env.get('PATH', '')}"
    completed = subprocess.run(
        ["bash", "scripts/emit_real_document_annual_returns_run.sh", str(out_dir)],
        cwd=_repo_root(),
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)


@_NEEDS_EXTRACTION
def test_december_reports_give_three_calendar_year_net_returns(tmp_path: Path) -> None:
    out_dir = tmp_path / "run"
    _emit_real_document_annual_returns_run(out_dir)

    payload = json.loads((out_dir / "facts.json").read_text(encoding="utf-8"))
    assert payload["schema_version"] == "fact-set/v1"
    return_facts = [
        fact for fact in payload["facts"] if fact["ontology_key"] == "perf.period_return"
    ]
    assert len(return_facts) == 3

    sources = json.loads((_FIXTURE_ROOT / "SOURCES.json").read_text(encoding="utf-8"))
    sha_by_file = {entry["file"]: entry["sha256"] for entry in sources}
    facts_by_period = {fact["period_end"]: fact for fact in return_facts}
    assert set(facts_by_period) == {"2023-12-31", "2024-12-31", "2025-12-31"}

    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest_paths = {entry["path"] for entry in manifest["artifacts"]}
    validator = _tracked_variable_validator()

    for exp in _EXPECTED_ANNUAL_RETURNS:
        fact = facts_by_period[exp["period_end"]]
        expected_sha = sha_by_file[exp["file"]]
        validator.validate(fact)
        assert fact["entity_ref"] == "fund:tsp_c_fund"
        assert fact["frequency"] == "A"
        assert fact["unit"] == "ratio_per_period"
        assert fact["as_reported_unit"] == "percent_per_period"
        assert "as_of" not in fact
        assert fact["period_end"] == exp["period_end"]
        assert fact["value"] == pytest.approx(exp["value"], abs=1e-12)
        assert fact["as_reported_value"] == exp["as_reported_value"]
        assert fact["return_basis"] == exp["return_basis"]
        assert fact["currency"] == exp["currency"]
        assert fact["evidence"]["locator"] == {"page": exp["page_index"]}
        assert fact["document_id"] == f"document:{expected_sha}"
        assert fact["evidence"]["source_id"] == expected_sha
        assert fact["provenance"]["document"]["source_id"] == expected_sha
        assert fact["provenance"]["document"]["locator"] == {"page": exp["page_index"]}
        assert fact["provenance"]["mirror"] == {
            "mirror_root": ".",
            "blob_path": f"source/{exp['file']}",
            "page_anchor": f"#page={int(exp['page_index']) + 1}",
        }

        source_rel = f"source/{exp['file']}"
        assert source_rel in manifest_paths
        copied_pdf = out_dir / source_rel
        assert copied_pdf.is_file()
        assert hashlib.sha256(copied_pdf.read_bytes()).hexdigest() == expected_sha


@pytest.mark.skipif(
    not _dictionary_admits_annual_period_return(),
    reason="waits for stranske/Workflows#6018 (frequency A) to arrive by template sync",
)
@_NEEDS_EXTRACTION
def test_annual_returns_validate_with_the_dictionary(tmp_path: Path) -> None:
    out_dir = tmp_path / "run"
    _emit_real_document_annual_returns_run(out_dir)

    completed = subprocess.run(
        [
            sys.executable,
            "scripts/validate_run_contract.py",
            "--fact-set",
            str(out_dir / "facts.json"),
        ],
        cwd=_repo_root(),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)


@_NEEDS_EXTRACTION
def test_annual_returns_validate_when_dictionary_lists_frequency_a(tmp_path: Path) -> None:
    out_dir = tmp_path / "run"
    _emit_real_document_annual_returns_run(out_dir)

    dictionary = json.loads(_DICTIONARY_PATH.read_text(encoding="utf-8"))
    freqs = list(dictionary["terms"]["perf.period_return"].get("frequencies", []))
    if "A" not in freqs:
        freqs.append("A")
    dictionary["terms"]["perf.period_return"]["frequencies"] = freqs
    temp_dictionary = tmp_path / "terms.json"
    temp_dictionary.write_text(json.dumps(dictionary, indent=2) + "\n", encoding="utf-8")

    completed = subprocess.run(
        [
            sys.executable,
            "scripts/validate_run_contract.py",
            "--fact-set",
            str(out_dir / "facts.json"),
            "--dictionary",
            str(temp_dictionary),
        ],
        cwd=_repo_root(),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)


@_NEEDS_EXTRACTION
def test_emit_real_document_annual_returns_run_is_deterministic(tmp_path: Path) -> None:
    out_a = tmp_path / "run-a"
    out_b = tmp_path / "run-b"
    _emit_real_document_annual_returns_run(out_a)
    _emit_real_document_annual_returns_run(out_b)
    assert (out_a / "facts.json").read_bytes() == (out_b / "facts.json").read_bytes()


def test_read_annual_return_table_split_title_bare_header_and_edge_cases() -> None:
    prose_and_monthly_page = (
        "The tables below contain the monthly and 2025 annual returns and benchmark differences. "
        "December 2025 Returns and Benchmark Differences "
        "Fixed Income (F Fund) Large Cap (C Fund) "
        "TSP Fund (Net) -0.26% 0.06%"
    )
    annual_page_split_title = (
        "2025 Annu al Returns and Benchmark Differences "
        "Fixed Income (F Fund) Large Cap (C Fund) Small Mid Cap (S Fund) "
        "TSP Fund (Net) 7.21% 17.85% 11.38%"
    )
    obs = read_annual_return_table(
        [prose_and_monthly_page, annual_page_split_title],
        row_label="TSP Fund (Net)",
        column_label="C Fund",
    )
    assert obs is not None
    assert obs.page_index == 1
    assert obs.period_end == "2025-12-31"
    assert obs.as_reported_value == 17.85
    assert obs.return_basis == "net"
    assert obs.excerpt == "TSP Fund (Net) 7.21% 17.85% 11.38%"

    bare_percent_page = (
        "2023 Annual Returns and Benchmark Differences Return (%) "
        "Fixed Income (F Fund) Large Cap (C Fund) "
        "TSP Fund (Gross) 5.58 26.25"
    )
    bare_obs = read_annual_return_table(
        ["", bare_percent_page],
        row_label="TSP Fund (Gross)",
        column_label="C Fund",
    )
    assert bare_obs is not None
    assert bare_obs.page_index == 1
    assert bare_obs.period_end == "2023-12-31"
    assert bare_obs.as_reported_value == 26.25
    assert bare_obs.return_basis == "gross"

    assert (
        read_annual_return_table(
            [bare_percent_page],
            row_label="",
            column_label="C Fund",
        )
        is None
    )
    assert (
        read_annual_return_table(
            [bare_percent_page],
            row_label="TSP Fund",
            column_label="C Fund",
        )
        is None
    )
    assert (
        read_annual_return_table(
            [bare_percent_page],
            row_label="TSP Fund (Gross)",
            column_label="I Fund",
        )
        is None
    )
    assert (
        read_annual_return_table(
            [
                "2023 Annual Returns and Benchmark Differences "
                "Fixed Income (F Fund) Large Cap (C Fund) "
                "TSP Fund (Net) 5.58 26.25"
            ],
            row_label="TSP Fund (Net)",
            column_label="C Fund",
        )
        is None
    )


def test_build_period_return_facts_annual_frequency_and_mixed_rejection() -> None:
    file_hash = "c" * 64
    monthly = build_period_return_facts(
        points=[
            {
                "period_end": "2025-12-31",
                "frequency": "M",
                "as_reported_value": 0.06,
                "page": 0,
                "return_basis": "net",
                "currency": "USD",
            }
        ],
        entity_ref="fund:tsp_c_fund",
        file_hash=file_hash,
        file_name="frtib-ipr-2025-12.pdf",
    )
    annual = build_period_return_facts(
        points=[
            {
                "period_end": "2025-12-31",
                "frequency": "A",
                "as_reported_value": 17.85,
                "page": 1,
                "return_basis": "net",
                "currency": "USD",
            }
        ],
        entity_ref="fund:tsp_c_fund",
        file_hash=file_hash,
        file_name="frtib-ipr-2025-12.pdf",
    )
    assert len(monthly) == 1
    assert len(annual) == 1
    assert annual[0]["frequency"] == "A"
    assert annual[0]["value"] == pytest.approx(0.1785, abs=1e-12)
    assert annual[0]["variable_id"] != monthly[0]["variable_id"]

    with pytest.raises(ValueError, match="may not mix frequencies"):
        build_period_return_facts(
            points=[
                {
                    "period_end": "2024-12-31",
                    "frequency": "A",
                    "as_reported_value": 24.96,
                    "page": 1,
                    "return_basis": "net",
                    "currency": "USD",
                },
                {
                    "period_end": "2025-12-31",
                    "frequency": "M",
                    "as_reported_value": 0.06,
                    "page": 0,
                    "return_basis": "net",
                    "currency": "USD",
                },
            ],
            entity_ref="fund:tsp_c_fund",
            file_hash=file_hash,
            file_name="frtib-ipr-2025-12.pdf",
        )

    with pytest.raises(ValueError, match="frequency must be one of"):
        build_period_return_facts(
            points=[],
            entity_ref="fund:tsp_c_fund",
            file_hash=file_hash,
            file_name="frtib-ipr-2025-12.pdf",
            frequency="INVALID",
        )

    annual_with_default_and_override = build_period_return_facts(
        points=[
            {
                "period_end": "2024-12-31",
                "as_reported_value": 24.96,
                "page": 1,
                "return_basis": "net",
                "currency": "USD",
            },
            {
                "period_end": "2025-12-31",
                "frequency": "A",
                "as_reported_value": 17.85,
                "page": 1,
                "return_basis": "net",
                "currency": "USD",
            },
        ],
        entity_ref="fund:tsp_c_fund",
        file_hash=file_hash,
        file_name="frtib-ipr-2025-12.pdf",
        frequency="A",
    )
    assert len(annual_with_default_and_override) == 2
    assert annual_with_default_and_override[0]["frequency"] == "A"
    assert annual_with_default_and_override[1]["frequency"] == "A"
    assert (
        annual_with_default_and_override[0]["variable_id"]
        != annual_with_default_and_override[1]["variable_id"]
    )


@_NEEDS_EXTRACTION
def test_unconfigured_performance_report_skipped_in_annual_bundle(tmp_path: Path) -> None:
    bundle_root = tmp_path / "bundle"
    bundle_root.mkdir()
    shutil.copyfile(_FIXTURE_ROOT / "frtib-ipr-2024-12.pdf", bundle_root / "frtib-ipr-2024-12.pdf")
    shutil.copyfile(_FIXTURE_ROOT / "frtib-ipr-2025-12.pdf", bundle_root / "frtib-ipr-2025-12.pdf")
    bundle_payload = {
        "package_id": "pkg_unconfigured_skipped",
        "metadata": {
            "firm_name": "Federal Retirement Thrift Investment Board",
            "fund_name": "TSP C Fund",
            "received_at": "2026-12-23T00:00:00Z",
            "version_date": "2026-01-27",
            "source_channel": "other",
        },
        "files": [
            {
                "file_name": "frtib-ipr-2024-12.pdf",
                "role": "performance_report",
                "return_frequency": "A",
                "return_row": "TSP Fund (Net)",
                "return_column": "C Fund",
                "currency": "USD",
                "source_ref": "public:configured-a",
            },
            {
                "file_name": "frtib-ipr-2025-12.pdf",
                "role": "performance_report",
                "return_frequency": "A",
                "currency": "USD",
                "source_ref": "public:unconfigured-a",
            },
        ],
    }
    bundle_path = bundle_root / "bundle.json"
    bundle_path.write_text(json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8")

    result = run_pipeline(bundle_path, output_dir=tmp_path / "out")

    assert any(
        "facts:period_return:table_not_found:frtib-ipr-2025-12.pdf" in w for w in result.warnings
    )
    return_facts = [
        fact for fact in result.facts if fact.get("ontology_key") == "perf.period_return"
    ]
    assert len(return_facts) == 1
    assert return_facts[0]["frequency"] == "A"


@_NEEDS_EXTRACTION
def test_mixed_return_frequencies_in_bundle_rejected(tmp_path: Path) -> None:
    bundle_root = tmp_path / "bundle"
    bundle_root.mkdir()
    shutil.copyfile(_FIXTURE_ROOT / "frtib-ipr-2024-12.pdf", bundle_root / "frtib-ipr-2024-12.pdf")
    shutil.copyfile(_FIXTURE_ROOT / "frtib-ipr-2025-12.pdf", bundle_root / "frtib-ipr-2025-12.pdf")
    bundle_payload = {
        "package_id": "pkg_mixed_frequencies",
        "metadata": {
            "firm_name": "Federal Retirement Thrift Investment Board",
            "fund_name": "TSP C Fund",
            "received_at": "2026-12-23T00:00:00Z",
            "version_date": "2026-01-27",
            "source_channel": "other",
        },
        "files": [
            {
                "file_name": "frtib-ipr-2024-12.pdf",
                "role": "performance_report",
                "return_frequency": "A",
                "return_row": "TSP Fund (Net)",
                "return_column": "C Fund",
                "currency": "USD",
                "source_ref": "public:mixed-a",
            },
            {
                "file_name": "frtib-ipr-2025-12.pdf",
                "role": "performance_report",
                "return_frequency": "M",
                "return_row": "TSP Fund (Net)",
                "return_column": "C Fund",
                "currency": "USD",
                "source_ref": "public:mixed-m",
            },
        ],
    }
    bundle_path = bundle_root / "bundle.json"
    bundle_path.write_text(json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="may not mix return frequencies"):
        run_pipeline(bundle_path, output_dir=tmp_path / "out")
