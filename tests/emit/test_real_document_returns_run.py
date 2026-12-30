"""Acceptance tests for monthly return facts read from 12 public FRTIB review PDFs."""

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

from inv_man_intake.data.models import Document
from inv_man_intake.docproc.review_returns import read_monthly_return_table
from inv_man_intake.emit.fact_file import build_period_return_facts
from inv_man_intake.run import (
    PERIOD_RETURN_TABLE_NOT_FOUND_WARNING,
    _validate_source_document_basenames,
    run_pipeline,
)

_FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "real_documents" / "frtib_c_fund"
_SCHEMA_DIR = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "schemas"
_NEEDS_EXTRACTION = pytest.mark.usefixtures("production_extraction_extra")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _tracked_variable_validator() -> Draft202012Validator:
    tv_schema = json.loads((_SCHEMA_DIR / "tracked-variable-v1.schema.json").read_text("utf-8"))
    ev_schema = json.loads((_SCHEMA_DIR / "evidence-object-v1.schema.json").read_text("utf-8"))
    tv_schema["properties"]["evidence"] = ev_schema
    return Draft202012Validator(tv_schema)


def _emit_real_document_returns_run(out_dir: Path) -> None:
    env = dict(os.environ)
    python_bin = str(Path(sys.executable).parent)
    env["PATH"] = f"{python_bin}{os.pathsep}{env.get('PATH', '')}"
    completed = subprocess.run(
        ["bash", "scripts/emit_real_document_returns_run.sh", str(out_dir)],
        cwd=_repo_root(),
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)


@_NEEDS_EXTRACTION
def test_frtib_reviews_give_twelve_c_fund_monthly_returns(tmp_path: Path) -> None:
    out_dir = tmp_path / "run"
    _emit_real_document_returns_run(out_dir)

    payload = json.loads((out_dir / "facts.json").read_text(encoding="utf-8"))
    return_facts = [
        fact for fact in payload["facts"] if fact["ontology_key"] == "perf.period_return"
    ]
    assert len(return_facts) == 12

    entity_refs = {fact["entity_ref"] for fact in return_facts}
    assert len(entity_refs) == 1

    sources = json.loads((_FIXTURE_ROOT / "SOURCES.json").read_text(encoding="utf-8"))
    sha_by_file = {entry["file"]: entry["sha256"] for entry in sources}
    expected = json.loads((_FIXTURE_ROOT / "expected_facts.json").read_text(encoding="utf-8"))
    facts_by_period = {fact["period_end"]: fact for fact in return_facts}
    assert len(facts_by_period) == 12

    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest_paths = {entry["path"] for entry in manifest["artifacts"]}

    for exp in expected:
        fact = facts_by_period[exp["period_end"]]
        expected_sha = sha_by_file[exp["file"]]
        assert fact["frequency"] == "M"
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
            "page_anchor": f"#page={exp['page_index'] + 1}",
        }

        source_rel = f"source/{exp['file']}"
        assert source_rel in manifest_paths
        copied_pdf = out_dir / source_rel
        assert copied_pdf.is_file()
        assert hashlib.sha256(copied_pdf.read_bytes()).hexdigest() == expected_sha


@_NEEDS_EXTRACTION
def test_frtib_return_facts_validate_against_the_tracked_variable_schema(tmp_path: Path) -> None:
    out_dir = tmp_path / "schema-check"
    _emit_real_document_returns_run(out_dir)

    payload = json.loads((out_dir / "facts.json").read_text(encoding="utf-8"))
    assert len(payload["facts"]) == 12

    validator = _tracked_variable_validator()
    for fact in payload["facts"]:
        validator.validate(fact)


def test_committed_frtib_documents_match_sources() -> None:
    sources = json.loads((_FIXTURE_ROOT / "SOURCES.json").read_text(encoding="utf-8"))
    assert len(sources) == 14

    for source in sources:
        pdf_path = _FIXTURE_ROOT / source["file"]
        assert pdf_path.is_file(), f"missing committed PDF: {source['file']}"
        content = pdf_path.read_bytes()
        assert len(content) == source["bytes"], source["file"]
        assert hashlib.sha256(content).hexdigest() == source["sha256"], source["file"]
        assert source["terms"] == "US federal government work, public domain (17 U.S.C. 105)"


@_NEEDS_EXTRACTION
def test_emit_real_document_returns_run_is_deterministic(tmp_path: Path) -> None:
    out_a = tmp_path / "run-a"
    out_b = tmp_path / "run-b"
    _emit_real_document_returns_run(out_a)
    _emit_real_document_returns_run(out_b)
    assert (out_a / "facts.json").read_bytes() == (out_b / "facts.json").read_bytes()


def test_read_monthly_return_table_bare_percent_header_and_edge_cases() -> None:
    page_with_bare_values = (
        "February 2024 Returns and Benchmark Differences (%) "
        "Fixed Income (F Fund) Large Cap (C Fund) Small Mid Cap (S Fund) "
        "TSP Fund (Gross) -1.25 5.34 4.10"
    )
    obs = read_monthly_return_table(
        ["Cover slide", page_with_bare_values],
        row_label="TSP Fund (Gross)",
        column_label="C Fund",
    )
    assert obs is not None
    assert obs.page_index == 1
    assert obs.period_end == "2024-02-29"
    assert obs.as_reported_value == 5.34
    assert obs.return_basis == "gross"
    assert obs.excerpt == "TSP Fund (Gross) -1.25 5.34 4.10"

    # Bare values without a (%) header must not be guessed.
    page_without_percent = (
        "February 2024 Returns and Benchmark Differences "
        "Fixed Income (F Fund) Large Cap (C Fund) "
        "TSP Fund (Net) -1.25 5.34"
    )
    assert (
        read_monthly_return_table(
            [page_without_percent],
            row_label="TSP Fund (Net)",
            column_label="C Fund",
        )
        is None
    )

    # Missing column or missing basis returns None.
    assert (
        read_monthly_return_table(
            [page_with_bare_values],
            row_label="TSP Fund (Gross)",
            column_label="I Fund",
        )
        is None
    )
    assert (
        read_monthly_return_table(
            [page_with_bare_values],
            row_label="TSP Fund",
            column_label="C Fund",
        )
        is None
    )

    # An unavailable trailing fund value must not reject an earlier requested column.
    page_with_trailing_unavailable = (
        "February 2024 Returns and Benchmark Differences (%) "
        "Fixed Income (F Fund) Large Cap (C Fund) Small Mid Cap (S Fund) "
        "TSP Fund (Gross) -1.25 5.34 -"
    )
    trailing_obs = read_monthly_return_table(
        [page_with_trailing_unavailable],
        row_label="TSP Fund (Gross)",
        column_label="C Fund",
    )
    assert trailing_obs is not None
    assert trailing_obs.period_end == "2024-02-29"
    assert trailing_obs.as_reported_value == 5.34
    assert trailing_obs.return_basis == "gross"
    assert trailing_obs.excerpt == "TSP Fund (Gross) -1.25 5.34"
    assert (
        read_monthly_return_table(
            [page_with_trailing_unavailable],
            row_label="TSP Fund (Gross)",
            column_label="S Fund",
        )
        is None
    )

    # An unavailable preceding cell must not shift later values into the requested column.
    page_with_leading_unavailable = (
        "February 2024 Returns and Benchmark Differences (%) "
        "Fixed Income (F Fund) Large Cap (C Fund) Small Mid Cap (S Fund) "
        "TSP Fund (Gross) - 5.34 4.10"
    )
    assert (
        read_monthly_return_table(
            [page_with_leading_unavailable],
            row_label="TSP Fund (Gross)",
            column_label="C Fund",
        )
        is None
    )


def test_build_period_return_facts_multi_document_page_points() -> None:
    hash_a = "a" * 64
    hash_b = "b" * 64
    default_hash = "d" * 64
    facts = build_period_return_facts(
        points=[
            {
                "period_end": "2025-05-31",
                "as_reported_value": 6.29,
                "page": 0,
                "return_basis": "net",
                "currency": "USD",
                "excerpt": "TSP Fund (Net) -0.71% 6.29% 7.21% 4.97%",
                "file_hash": hash_a,
                "file_name": "frtib-ipr-2025-05.pdf",
            },
            {
                "period_end": "2026-04-30",
                "as_reported_value": 10.49,
                "page": 5,
                "return_basis": "net",
                "currency": "USD",
                "excerpt": "TSP Fund (Net) 0.12% 10.49% 9.96% 9.11%",
                "file_hash": hash_b,
                "file_name": "frtib-ipr-2026-04.pdf",
            },
            {
                "period_end": "2026-05-31",
                "as_reported_value": 1.5,
                "page": 2,
                "return_basis": "net",
                "currency": "USD",
            },
        ],
        entity_ref="fund:tsp_c_fund",
        file_hash=default_hash,
        file_name="default-report.pdf",
    )
    assert len(facts) == 3
    assert facts[0]["document_id"] == f"document:{hash_a}"
    assert facts[0]["provenance"]["document"]["source_id"] == hash_a
    assert facts[0]["provenance"]["mirror"]["blob_path"] == "source/frtib-ipr-2025-05.pdf"
    assert facts[0]["evidence"]["locator"] == {"page": 0}
    assert facts[0]["as_reported_value"] == 6.29
    assert facts[0]["as_reported_unit"] == "percent_per_period"
    assert facts[0]["value"] == pytest.approx(0.0629, abs=1e-12)
    assert facts[1]["document_id"] == f"document:{hash_b}"
    assert facts[1]["provenance"]["document"]["source_id"] == hash_b
    assert facts[1]["provenance"]["mirror"]["blob_path"] == "source/frtib-ipr-2026-04.pdf"
    assert facts[1]["evidence"]["locator"] == {"page": 5}
    assert facts[1]["value"] == pytest.approx(0.1049, abs=1e-12)
    assert facts[2]["document_id"] == f"document:{default_hash}"
    assert facts[2]["provenance"]["document"]["source_id"] == default_hash
    assert facts[2]["provenance"]["mirror"]["blob_path"] == "source/default-report.pdf"
    assert facts[2]["evidence"]["locator"] == {"page": 2}
    assert facts[2]["value"] == pytest.approx(0.015, abs=1e-12)


@pytest.mark.parametrize(
    "overrides",
    [
        {"page": -1},
        {"page": True},
        {"page": False},
        {"as_reported_value": float("nan")},
        {"as_reported_value": float("inf")},
        {"as_reported_value": float("-inf")},
        {"page": 0, "sheet": "Monthly"},
        {"page": 0, "row": 2},
        {"page": 0, "sheet": "Monthly", "row": 2},
    ],
)
def test_build_period_return_facts_rejects_invalid_page_points(
    overrides: dict[str, object],
) -> None:
    point: dict[str, object] = {
        "period_end": "2025-05-31",
        "as_reported_value": 6.29,
        "page": 0,
        "return_basis": "net",
        "currency": "USD",
    }
    point.update(overrides)
    assert (
        build_period_return_facts(
            points=[point],
            entity_ref="fund:tsp_c_fund",
            file_hash="a" * 64,
            file_name="frtib-ipr-2025-05.pdf",
        )
        == []
    )


@_NEEDS_EXTRACTION
def test_missing_table_in_performance_report_warns_and_emits_no_fact(tmp_path: Path) -> None:
    bundle_root = tmp_path / "bundle"
    bundle_root.mkdir()
    sample_pdf = Path("tests/fixtures/extraction/summit_arc_investment_update_conforming.pdf")
    target_name = "no_return_table.pdf"
    shutil.copyfile(sample_pdf, bundle_root / target_name)
    bundle_payload = {
        "package_id": "pkg_missing_return_table",
        "metadata": {
            "firm_name": "Federal Retirement Thrift Investment Board",
            "fund_name": "TSP C Fund",
            "received_at": "2026-12-12T00:00:00Z",
            "version_date": "2026-05-28",
            "source_channel": "other",
        },
        "files": [
            {
                "file_name": target_name,
                "role": "performance_report",
                "return_row": "TSP Fund (Net)",
                "return_column": "C Fund",
                "currency": "USD",
                "source_ref": "public:missing-table",
            }
        ],
    }
    bundle_path = bundle_root / "bundle.json"
    bundle_path.write_text(json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8")

    output_dir = tmp_path / "out"
    result = run_pipeline(bundle_path, output_dir=output_dir)
    facts_payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    return_facts = [
        fact for fact in facts_payload["facts"] if fact["ontology_key"] == "perf.period_return"
    ]
    assert return_facts == []
    assert any(
        warning.startswith(PERIOD_RETURN_TABLE_NOT_FOUND_WARNING) and target_name in warning
        for warning in result.warnings
    )


def test_same_basename_distinct_performance_reports_rejected_before_writing(
    tmp_path: Path,
) -> None:
    bundle_root = tmp_path / "bundle"
    (bundle_root / "a").mkdir(parents=True)
    (bundle_root / "b").mkdir(parents=True)
    shutil.copyfile(_FIXTURE_ROOT / "frtib-ipr-2025-05.pdf", bundle_root / "a" / "report.pdf")
    shutil.copyfile(_FIXTURE_ROOT / "frtib-ipr-2025-06.pdf", bundle_root / "b" / "report.pdf")
    bundle_payload = {
        "package_id": "pkg_duplicate_source_basename",
        "metadata": {
            "firm_name": "Federal Retirement Thrift Investment Board",
            "fund_name": "TSP C Fund",
            "received_at": "2026-12-12T00:00:00Z",
            "version_date": "2026-05-28",
            "source_channel": "other",
        },
        "files": [
            {
                "file_name": "a/report.pdf",
                "role": "performance_report",
                "return_row": "TSP Fund (Net)",
                "return_column": "C Fund",
                "currency": "USD",
                "source_ref": "public:dup-a",
            },
            {
                "file_name": "b/report.pdf",
                "role": "performance_report",
                "return_row": "TSP Fund (Net)",
                "return_column": "C Fund",
                "currency": "USD",
                "source_ref": "public:dup-b",
            },
        ],
    }
    bundle_path = bundle_root / "bundle.json"
    bundle_path.write_text(json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8")

    output_dir = tmp_path / "out"
    with pytest.raises(ValueError, match=r"report\.pdf"):
        run_pipeline(bundle_path, output_dir=output_dir)
    assert not output_dir.exists()


def test_validate_source_document_basenames_allows_same_hash_and_rejects_distinct() -> None:
    doc_a = Document(
        document_id="pkg:doc:0",
        fund_id="fund_1",
        file_name="a/report.pdf",
        file_hash="a" * 64,
        received_at="2026-12-12T00:00:00Z",
        version_date="2026-05-28",
        source_channel="other",
        created_at="2026-12-12T00:00:00Z",
    )
    same_bytes = Document(
        document_id="pkg:doc:1",
        fund_id="fund_1",
        file_name="b/report.pdf",
        file_hash="a" * 64,
        received_at="2026-12-12T00:00:00Z",
        version_date="2026-05-28",
        source_channel="other",
        created_at="2026-12-12T00:00:00Z",
    )
    distinct_bytes = Document(
        document_id="pkg:doc:2",
        fund_id="fund_1",
        file_name="b/report.pdf",
        file_hash="b" * 64,
        received_at="2026-12-12T00:00:00Z",
        version_date="2026-05-28",
        source_channel="other",
        created_at="2026-12-12T00:00:00Z",
    )

    _validate_source_document_basenames([doc_a, same_bytes])
    with pytest.raises(ValueError, match=r"report\.pdf"):
        _validate_source_document_basenames([doc_a, distinct_bytes])


def test_case_variant_basename_distinct_performance_reports_rejected_before_writing(
    tmp_path: Path,
) -> None:
    bundle_root = tmp_path / "bundle"
    (bundle_root / "a").mkdir(parents=True)
    (bundle_root / "b").mkdir(parents=True)
    shutil.copyfile(_FIXTURE_ROOT / "frtib-ipr-2025-05.pdf", bundle_root / "a" / "report.pdf")
    shutil.copyfile(_FIXTURE_ROOT / "frtib-ipr-2025-06.pdf", bundle_root / "b" / "REPORT.PDF")
    bundle_payload = {
        "package_id": "pkg_case_variant_source_basename",
        "metadata": {
            "firm_name": "Federal Retirement Thrift Investment Board",
            "fund_name": "TSP C Fund",
            "received_at": "2026-12-12T00:00:00Z",
            "version_date": "2026-05-28",
            "source_channel": "other",
        },
        "files": [
            {
                "file_name": "a/report.pdf",
                "role": "performance_report",
                "return_row": "TSP Fund (Net)",
                "return_column": "C Fund",
                "currency": "USD",
                "source_ref": "public:case-a",
            },
            {
                "file_name": "b/REPORT.PDF",
                "role": "performance_report",
                "return_row": "TSP Fund (Net)",
                "return_column": "C Fund",
                "currency": "USD",
                "source_ref": "public:case-b",
            },
        ],
    }
    bundle_path = bundle_root / "bundle.json"
    bundle_path.write_text(json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8")

    output_dir = tmp_path / "out"
    with pytest.raises(ValueError, match=r"REPORT\.PDF|report\.pdf"):
        run_pipeline(bundle_path, output_dir=output_dir)
    assert not output_dir.exists()


def test_validate_source_document_basenames_case_variant() -> None:
    doc_a = Document(
        document_id="pkg:doc:0",
        fund_id="fund_1",
        file_name="a/report.pdf",
        file_hash="a" * 64,
        received_at="2026-12-12T00:00:00Z",
        version_date="2026-05-28",
        source_channel="other",
        created_at="2026-12-12T00:00:00Z",
    )
    same_bytes = Document(
        document_id="pkg:doc:1",
        fund_id="fund_1",
        file_name="b/REPORT.PDF",
        file_hash="a" * 64,
        received_at="2026-12-12T00:00:00Z",
        version_date="2026-05-28",
        source_channel="other",
        created_at="2026-12-12T00:00:00Z",
    )
    distinct_bytes = Document(
        document_id="pkg:doc:2",
        fund_id="fund_1",
        file_name="b/REPORT.PDF",
        file_hash="b" * 64,
        received_at="2026-12-12T00:00:00Z",
        version_date="2026-05-28",
        source_channel="other",
        created_at="2026-12-12T00:00:00Z",
    )

    _validate_source_document_basenames([doc_a, same_bytes])
    with pytest.raises(ValueError, match=r"REPORT\.PDF"):
        _validate_source_document_basenames([doc_a, distinct_bytes])


@_NEEDS_EXTRACTION
def test_same_hash_case_variant_reports_have_only_written_artifact_refs(
    tmp_path: Path,
) -> None:
    bundle_root = tmp_path / "bundle"
    (bundle_root / "a").mkdir(parents=True)
    (bundle_root / "b").mkdir(parents=True)
    # Doc-Lineage reliably reads the conforming summit fixture in CI; the FRTIB
    # review PDFs can leave unreadable pages when the same bytes are extracted
    # as two primaries in one run.
    source_pdf = Path("tests/fixtures/extraction/summit_arc_investment_update_conforming.pdf")
    shutil.copyfile(source_pdf, bundle_root / "a" / "report.pdf")
    shutil.copyfile(source_pdf, bundle_root / "b" / "REPORT.PDF")
    bundle_payload = {
        "package_id": "pkg_same_hash_case_variant_source_basename",
        "metadata": {
            "firm_name": "Federal Retirement Thrift Investment Board",
            "fund_name": "TSP C Fund",
            "received_at": "2026-12-12T00:00:00Z",
            "version_date": "2026-05-28",
            "source_channel": "other",
        },
        "files": [
            {
                "file_name": "a/report.pdf",
                "role": "performance_report",
                "return_row": "TSP Fund (Net)",
                "return_column": "C Fund",
                "currency": "USD",
                "source_ref": "public:same-a",
            },
            {
                "file_name": "b/REPORT.PDF",
                "role": "performance_report",
                "return_row": "TSP Fund (Net)",
                "return_column": "C Fund",
                "currency": "USD",
                "source_ref": "public:same-b",
            },
        ],
    }
    bundle_path = bundle_root / "bundle.json"
    bundle_path.write_text(json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8")

    output_dir = tmp_path / "out"
    result = run_pipeline(bundle_path, output_dir=output_dir)

    for ref in result.artifact_refs:
        assert (output_dir / ref).exists(), ref
    run_payload = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
    for ref in run_payload["artifact_refs"]:
        assert (output_dir / ref).exists(), ref
    source_refs = [ref for ref in result.artifact_refs if ref.startswith("source/")]
    assert len(source_refs) == 1
    assert (output_dir / source_refs[0]).read_bytes() == source_pdf.read_bytes()
