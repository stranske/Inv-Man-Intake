"""Exercise annual return emission on FRTIB's December investment program reviews."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pypdf import PdfReader

from inv_man_intake.docproc.review_returns import read_annual_return_table
from inv_man_intake.emit.fact_file import build_period_return_facts
from inv_man_intake.extraction.providers.pdf_primary import PdfPrimaryExtractionProvider
from inv_man_intake.extraction.service import ensure_extraction_service
from inv_man_intake.run import PERIOD_RETURN_TABLE_NOT_FOUND_WARNING, run_pipeline

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "real_documents" / "frtib_c_fund"
_BUNDLE = _FIXTURES / "bundle_annual.json"
_SCHEMAS = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "schemas"
_DICTIONARY = (
    Path(__file__).resolve().parents[2] / "docs" / "contracts" / "dictionary" / "terms.json"
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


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


def _dictionary_allows_annual_period_return() -> bool:
    terms = json.loads(_DICTIONARY.read_text(encoding="utf-8"))["terms"]
    frequencies = terms.get("perf.period_return", {}).get("frequencies", [])
    return "A" in frequencies


def _extract_with_pypdf(content: bytes) -> list[str]:
    return [page.extract_text() for page in PdfReader(BytesIO(content)).pages]


@pytest.fixture
def local_pdf_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    service = ensure_extraction_service(PdfPrimaryExtractionProvider())
    monkeypatch.setattr(
        "inv_man_intake.v1_smoke.build_pyodide_light_service",
        lambda *args, **kwargs: service,
    )
    monkeypatch.setattr("inv_man_intake.run.extract_pdf_page_texts", _extract_with_pypdf)


def _assert_annual_run(out_dir: Path) -> None:
    run_pipeline(_BUNDLE, output_dir=out_dir)

    facts = json.loads((out_dir / "facts.json").read_text(encoding="utf-8"))["facts"]
    facts_by_period = {fact["period_end"]: fact for fact in facts}
    assert len(facts) == 3
    assert facts_by_period.keys() == {"2023-12-31", "2024-12-31", "2025-12-31"}

    schema = json.loads((_SCHEMAS / "tracked-variable-v1.schema.json").read_text(encoding="utf-8"))
    schema["properties"]["evidence"] = json.loads(
        (_SCHEMAS / "evidence-object-v1.schema.json").read_text(encoding="utf-8")
    )
    validator = Draft202012Validator(schema)
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest_paths = {artifact["path"] for artifact in manifest["artifacts"]}
    sources = json.loads((_FIXTURES / "SOURCES.json").read_text(encoding="utf-8"))
    sha_by_file = {source["file"]: source["sha256"] for source in sources}

    for year, reported, ratio in [
        (2023, 26.25, 0.2625),
        (2024, 24.96, 0.2496),
        (2025, 17.85, 0.1785),
    ]:
        fact = facts_by_period[f"{year}-12-31"]
        filename = f"frtib-ipr-{year}-12.pdf"
        source_hash = sha_by_file[filename]
        validator.validate(fact)
        assert fact["entity_ref"] == "fund:tsp_c_fund"
        assert fact["ontology_key"] == "perf.period_return"
        assert fact["frequency"] == "A"
        assert fact["return_basis"] == "net"
        assert fact["currency"] == "USD"
        assert fact["value"] == ratio
        assert fact["unit"] == "ratio_per_period"
        assert fact["as_reported_value"] == reported
        assert fact["as_reported_unit"] == "percent_per_period"
        assert fact["document_id"] == f"document:{source_hash}"
        assert fact["evidence"]["locator"] == {"page": 1}
        assert fact["evidence"]["source_id"] == source_hash
        assert fact["provenance"]["mirror"] == {
            "mirror_root": ".",
            "blob_path": f"source/{filename}",
            "page_anchor": "#page=2",
        }
        assert f"source/{filename}" in manifest_paths


@pytest.mark.usefixtures("local_pdf_extraction")
def test_december_reports_give_three_calendar_year_net_returns(tmp_path: Path) -> None:
    _assert_annual_run(tmp_path)


@pytest.mark.usefixtures("local_pdf_extraction")
@pytest.mark.parametrize(
    "frequency_order", [("M", "A"), ("A", "M")], ids=["monthly-first", "annual-first"]
)
def test_durable_ingest_reads_both_return_frequencies_from_the_same_report(
    tmp_path: Path, frequency_order: tuple[str, str]
) -> None:
    bundle = json.loads(_BUNDLE.read_text(encoding="utf-8"))
    entry = bundle["files"][-1]
    filename = entry["file_name"]
    shutil.copyfile(_FIXTURES / filename, tmp_path / filename)
    registry_db = tmp_path / "registry.sqlite"
    store_root = tmp_path / "document-store"
    version_date = bundle["metadata"]["version_date"]
    expected_returns = {"M": 0.06, "A": 17.85}

    facts = []
    for day, frequency in enumerate(frequency_order, start=23):
        bundle_path = tmp_path / f"bundle-{frequency}.json"
        bundle_path.write_text(
            json.dumps(
                {
                    **bundle,
                    "package_id": f"december-{frequency}",
                    "metadata": {
                        **bundle["metadata"],
                        "received_at": f"2026-12-{day}T00:00:00Z",
                    },
                    "files": [
                        {
                            **entry,
                            "return_frequency": frequency,
                            "source_ref": f"mail:december-{frequency}",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        result = run_pipeline(
            bundle_path,
            output_dir=tmp_path / frequency,
            registry_db=registry_db,
            document_store_root=store_root,
        )
        assert result.inputs["document_ids"] == [f"december-{frequency}:doc:0"]
        (fact,) = [item for item in result.facts if item["ontology_key"] == "perf.period_return"]
        assert fact["frequency"] == frequency
        assert fact["period_end"] == "2025-12-31"
        reported = expected_returns[frequency]
        assert fact["as_reported_value"] == reported
        facts.append(fact)

    assert facts[0]["document_id"] == facts[1]["document_id"]
    assert facts[0]["variable_id"] != facts[1]["variable_id"]
    source_hash = facts[0]["evidence"]["source_id"]
    with closing(sqlite3.connect(registry_db)) as connection:
        documents = connection.execute(
            "SELECT document_id, file_hash, version_date, received_at, source_ref "
            "FROM documents ORDER BY received_at"
        ).fetchall()
    assert documents == [
        (
            f"december-{frequency}:doc:0",
            source_hash,
            version_date,
            f"2026-12-{day}T00:00:00+00:00",
            f"mail:december-{frequency}",
        )
        for day, frequency in enumerate(frequency_order, start=23)
    ]


@pytest.mark.usefixtures("local_pdf_extraction")
def test_december_annual_returns_deliberate_break_without_annual_title_pattern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #1190 gate: annual tables require the split ``Annu*al`` title, not monthly titles only."""

    import inv_man_intake.docproc.review_returns as review_returns
    import inv_man_intake.run as run_module

    baseline = tmp_path / "baseline"
    _assert_annual_run(baseline)

    def monthly_only_annual_table(
        page_texts: list[str],
        *,
        row_label: str,
        column_label: str,
    ):
        return review_returns._read_return_table(
            page_texts,
            row_label,
            column_label,
            review_returns._MONTHLY_TITLE_RE,
        )

    original_annual_reader = review_returns.read_annual_return_table
    monkeypatch.setattr(review_returns, "read_annual_return_table", monthly_only_annual_table)
    monkeypatch.setattr(run_module, "read_annual_return_table", monthly_only_annual_table)
    broken = tmp_path / "broken"
    with pytest.raises(AssertionError):
        _assert_annual_run(broken)

    monkeypatch.setattr(review_returns, "read_annual_return_table", original_annual_reader)
    monkeypatch.setattr(run_module, "read_annual_return_table", original_annual_reader)
    restored = tmp_path / "restored"
    _assert_annual_run(restored)


@pytest.mark.usefixtures("production_extraction_extra")
def test_annual_return_run_with_production_extractor(tmp_path: Path) -> None:
    _assert_annual_run(tmp_path)


@pytest.mark.usefixtures("production_extraction_extra")
def test_annual_returns_validate_with_the_dictionary(tmp_path: Path) -> None:
    if not _dictionary_allows_annual_period_return():
        pytest.skip("waits for stranske/Workflows#6018 (frequency A) to arrive by template sync")

    out_dir = tmp_path / "run"
    _emit_real_document_annual_returns_run(out_dir)
    facts_path = out_dir / "facts.json"
    assert facts_path.is_file()

    completed = subprocess.run(
        [
            sys.executable,
            "scripts/validate_run_contract.py",
            "--fact-set",
            str(facts_path),
            "--schema-dir",
            str(_SCHEMAS),
            "--dictionary",
            str(_DICTIONARY),
        ],
        cwd=_repo_root(),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)


def test_annual_table_can_have_split_title_and_does_not_read_monthly_row() -> None:
    annual = (
        "2025 Annu al Returns and Benchmark Differences " "Fixed Income (F Fund) Large Cap (C Fund)"
    )
    monthly = (
        "December 2025 Returns and Benchmark Differences "
        "Fixed Income (F Fund) Large Cap (C Fund) TSP Fund (Net) -0.26% 0.06%"
    )
    labels = {"row_label": "TSP Fund (Net)", "column_label": "C Fund"}

    assert read_annual_return_table([f"{annual} {monthly}"], **labels) is None
    observation = read_annual_return_table(
        [monthly, f"{annual} TSP Fund (Net) 7.21% 17.85%"], **labels
    )
    assert observation is not None
    assert observation.page_index == 1
    assert observation.period_end == "2025-12-31"
    assert observation.as_reported_value == 17.85
    assert observation.excerpt == "TSP Fund (Net) 7.21% 17.85%"


def test_annual_and_monthly_facts_at_same_period_end_have_distinct_ids() -> None:
    point = {
        "period_end": "2025-12-31",
        "as_reported_value": 17.85,
        "page": 1,
        "return_basis": "net",
        "currency": "USD",
    }
    annual_point = {**point, "frequency": "A"}
    source = {
        "entity_ref": "fund:tsp_c_fund",
        "file_hash": "c" * 64,
        "file_name": "frtib-ipr-2025-12.pdf",
    }
    (annual,) = build_period_return_facts(points=[annual_point], **source)
    (monthly,) = build_period_return_facts(points=[point], **source)
    assert annual["frequency"] == "A"
    assert monthly["frequency"] == "M"
    assert annual["variable_id"] != monthly["variable_id"]

    with pytest.raises(ValueError, match="may not mix frequencies"):
        build_period_return_facts(points=[annual_point, point], **source)


def test_build_period_return_facts_rejects_invalid_frequencies() -> None:
    source = {
        "entity_ref": "fund:tsp_c_fund",
        "file_hash": "c" * 64,
        "file_name": "frtib-ipr-2025-12.pdf",
    }
    point = {
        "period_end": "2025-12-31",
        "as_reported_value": 17.85,
        "page": 1,
        "return_basis": "net",
        "currency": "USD",
    }
    with pytest.raises(ValueError, match="frequency must be one of"):
        build_period_return_facts(points=[point], frequency="weekly", **source)

    invalid_point = {**point, "frequency": "monthly"}
    assert build_period_return_facts(points=[invalid_point], **source) == []

    (normalized,) = build_period_return_facts(
        points=[{**point, "frequency": "A"}],
        frequency=" a ",
        **source,
    )
    assert normalized["frequency"] == "A"


@pytest.mark.usefixtures("local_pdf_extraction")
def test_run_pipeline_rejects_unsupported_return_frequency(tmp_path: Path) -> None:
    bundle = json.loads(_BUNDLE.read_text(encoding="utf-8"))
    entry = bundle["files"][0]
    filename = entry["file_name"]
    shutil.copyfile(_FIXTURES / filename, tmp_path / filename)
    unsupported = {
        **bundle,
        "files": [{**entry, "return_frequency": "monthly"}],
    }
    bundle_path = tmp_path / "unsupported.json"
    bundle_path.write_text(json.dumps(unsupported), encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported return_frequency"):
        run_pipeline(bundle_path, output_dir=tmp_path / "bad")

    normalized = {
        **bundle,
        "files": [{**entry, "return_frequency": " a "}],
    }
    bundle_path.write_text(json.dumps(normalized), encoding="utf-8")
    result = run_pipeline(bundle_path, output_dir=tmp_path / "ok")
    assert len(result.facts) == 1
    assert result.facts[0]["frequency"] == "A"


@pytest.mark.usefixtures("local_pdf_extraction")
def test_mixed_report_frequencies_are_checked_only_for_configured_reports(tmp_path: Path) -> None:
    bundle = json.loads(_BUNDLE.read_text(encoding="utf-8"))
    bundle_path = tmp_path / _BUNDLE.name
    for entry in bundle["files"]:
        filename = entry["file_name"]
        shutil.copyfile(_FIXTURES / filename, tmp_path / filename)

    monthly = bundle["files"][-1]
    monthly.pop("return_frequency")
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    with pytest.raises(ValueError, match="may not mix return frequencies"):
        run_pipeline(bundle_path, output_dir=tmp_path / "mixed")

    monthly.pop("return_row")
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    result = run_pipeline(bundle_path, output_dir=tmp_path / "annual")
    assert f"{PERIOD_RETURN_TABLE_NOT_FOUND_WARNING}:{monthly['file_name']}" in result.warnings
    assert [fact["frequency"] for fact in result.facts] == ["A", "A"]
