"""Acceptance tests for fee extraction from the New Jersey investment memo."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from io import BytesIO
from pathlib import Path

import pytest
from tests.conftest import stage_headless_reference_bundle

from inv_man_intake.run import run_pipeline

_FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "real_documents"
_REFERENCE_EMIT_FACTS_SHA256 = "10a893ac037e424b8662d011f9265fb12b1703526aaee9bb75f08057731d73a3"
_REAL_EMIT_FACTS_SHA256 = "d1d1d1e2640929689adfb24ac2e8adb5de55ab5e85ff5cf59e22f4a695af902c"
# Every test here except the source-integrity check runs production PDF extraction.
_NEEDS_EXTRACTION = pytest.mark.usefixtures("production_extraction_extra")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _emit_real_document_run(out_dir: Path) -> None:
    script = _repo_root() / "scripts" / "emit_real_document_run.sh"
    subprocess.run([str(script), str(out_dir)], check=True, cwd=_repo_root())


def _emit_reference_run(out_dir: Path) -> None:
    script = _repo_root() / "scripts" / "emit_reference_run.sh"
    subprocess.run([str(script), str(out_dir)], check=True, cwd=_repo_root())


def _stage_nj_memo_bundle(tmp_path: Path) -> Path:
    (source,) = json.loads((_FIXTURE_ROOT / "SOURCES.json").read_text(encoding="utf-8"))
    bundle_path = tmp_path / "nj_bpea_ix_bundle.json"
    shutil.copyfile(_FIXTURE_ROOT / bundle_path.name, bundle_path)
    shutil.copyfile(_FIXTURE_ROOT / source["file"], tmp_path / source["file"])
    return bundle_path


def _management_fee_facts(output_dir: Path) -> list[dict[str, object]]:
    payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    return [fact for fact in payload["facts"] if fact["ontology_key"] == "fees.management_fee_rate"]


def _stepped_fee_pdf_bytes() -> bytes:
    from reportlab.pdfgen import canvas

    stream = BytesIO()
    pdf = canvas.Canvas(stream)
    pdf.drawString(
        72,
        720,
        "Management Fee: 1.75% during the Commitment Period and 1.25% thereafter",
    )
    pdf.save()
    return stream.getvalue()


def _split_stepped_fee_pdf_bytes() -> bytes:
    from reportlab.pdfgen import canvas

    stream = BytesIO()
    pdf = canvas.Canvas(stream)
    pdf.drawString(72, 720, "Summit Arc investment update")
    pdf.showPage()
    pdf.drawString(72, 720, "Management Fee: 1.75% during the Commitment Period")
    pdf.drawString(72, 700, "and 1.25% thereafter")
    pdf.drawString(72, 680, "Net return 1y: 8.4%")
    pdf.save()
    return stream.getvalue()


def _stage_stepped_fee_bundle(tmp_path: Path, pdf_bytes: bytes | None = None) -> Path:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    pdf_path = bundle_path.parent / "summit_arc_investment_update.pdf"
    pdf_path.write_bytes(_stepped_fee_pdf_bytes() if pdf_bytes is None else pdf_bytes)
    return bundle_path


def _assert_nj_bpea_ix_fee_fact(output_dir: Path) -> None:
    """Shared gate for ``test_nj_bpea_ix_memo_gives_one_fee_fact`` and deliberate-break checks."""

    (source,) = json.loads((_FIXTURE_ROOT / "SOURCES.json").read_text(encoding="utf-8"))
    fee_facts = _management_fee_facts(output_dir)
    assert len(fee_facts) == 1
    (fact,) = fee_facts
    expected = json.loads(
        (_FIXTURE_ROOT / "nj_bpea_ix.expected_facts.json").read_text(encoding="utf-8")
    )
    assert [
        {
            "ontology_key": fact["ontology_key"],
            "entity_ref": fact["entity_ref"],
            "page": fact["evidence"]["locator"]["page"],
            "value": fact["value"],
            "as_reported_value": fact["as_reported_value"],
            "as_of": fact["as_of"],
        }
    ] == expected
    assert fact["evidence"]["excerpt"] == "Management Fee: 1.70%"
    assert fact["document_id"] == f"document:{source['sha256']}"


@_NEEDS_EXTRACTION
def test_stepped_fee_emits_two_distinct_management_fee_facts(tmp_path: Path) -> None:
    bundle_path = _stage_stepped_fee_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    fee_facts = _management_fee_facts(output_dir)
    assert len(fee_facts) == 2
    assert {fact["step"] for fact in fee_facts} == {0, 1}
    by_step = {int(fact["step"]): fact for fact in fee_facts}
    assert by_step[0]["step_label"] == "during the Commitment Period"
    assert by_step[1]["step_label"] == "thereafter"
    assert by_step[0]["as_reported_value"] == 1.75
    assert by_step[1]["as_reported_value"] == 1.25
    assert by_step[0]["value"] == 0.0175
    assert by_step[1]["value"] == 0.0125
    assert by_step[0]["variable_id"] != by_step[1]["variable_id"]
    assert by_step[0]["evidence"]["excerpt"] == "1.75% during the Commitment Period"
    assert by_step[1]["evidence"]["excerpt"] == "1.25% thereafter"

    rerun_dir = tmp_path / "rerun"
    run_pipeline(bundle_path, output_dir=rerun_dir)
    assert (output_dir / "facts.json").read_bytes() == (rerun_dir / "facts.json").read_bytes()


@_NEEDS_EXTRACTION
def test_stepped_fee_split_across_lines_on_later_page_keeps_both_tiers(tmp_path: Path) -> None:
    bundle_path = _stage_stepped_fee_bundle(tmp_path, _split_stepped_fee_pdf_bytes())
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    fee_facts = _management_fee_facts(output_dir)
    assert len(fee_facts) == 2
    by_step = {int(fact["step"]): fact for fact in fee_facts}
    assert set(by_step) == {0, 1}
    assert by_step[0]["step_label"] == "during the Commitment Period"
    assert by_step[1]["step_label"] == "thereafter"
    assert by_step[0]["evidence"]["excerpt"] == "1.75% during the Commitment Period"
    assert by_step[1]["evidence"]["excerpt"] == "1.25% thereafter"
    # ``locator.page`` is zero-based, so the schedule on PDF page 2 reports 1.
    assert [by_step[step]["evidence"]["locator"]["page"] for step in (0, 1)] == [1, 1]
    assert [by_step[step]["as_reported_value"] for step in (0, 1)] == [1.75, 1.25]
    assert [by_step[step]["value"] for step in (0, 1)] == [0.0175, 0.0125]
    assert by_step[0]["variable_id"] != by_step[1]["variable_id"]

    rerun_dir = tmp_path / "rerun"
    run_pipeline(bundle_path, output_dir=rerun_dir)
    assert (output_dir / "facts.json").read_bytes() == (rerun_dir / "facts.json").read_bytes()


@_NEEDS_EXTRACTION
def test_stepped_fee_flat_control_still_emits_one_unstepped_fact(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)
    fee_facts = _management_fee_facts(output_dir)
    assert len(fee_facts) == 1
    (fact,) = fee_facts
    assert "step" not in fact
    assert fact["as_reported_value"] == 1.25
    assert fact["value"] == 0.0125


@_NEEDS_EXTRACTION
def test_nj_bpea_ix_memo_gives_one_fee_fact(tmp_path: Path) -> None:
    bundle_path = _stage_nj_memo_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)
    _assert_nj_bpea_ix_fee_fact(output_dir)


def test_committed_real_document_matches_sources() -> None:
    (source,) = json.loads((_FIXTURE_ROOT / "SOURCES.json").read_text(encoding="utf-8"))
    content = (_FIXTURE_ROOT / source["file"]).read_bytes()

    assert len(content) == source["bytes"]
    assert hashlib.sha256(content).hexdigest() == source["sha256"]


@_NEEDS_EXTRACTION
def test_acceptance_bash_emit_real_document_run_exit_and_fee(tmp_path: Path) -> None:
    """Acceptance #1145: ``bash scripts/emit_real_document_run.sh`` exits 0 with the pinned fee."""

    repo = _repo_root()
    out_dir = tmp_path / "emit"
    completed = subprocess.run(
        ["bash", "scripts/emit_real_document_run.sh", str(out_dir)],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    fee_facts = _management_fee_facts(out_dir)
    assert len(fee_facts) == 1
    (fact,) = fee_facts
    assert fact["value"] == 0.017
    assert fact["entity_ref"] == "fund:bpea_private_equity_fund_ix"


@_NEEDS_EXTRACTION
def test_emit_real_document_run_script_is_deterministic(tmp_path: Path) -> None:
    """Issue #1145: ``emit_real_document_run.sh`` must write a stable ``facts.json``."""

    out1 = tmp_path / "first"
    out2 = tmp_path / "second"
    _emit_real_document_run(out1)
    _emit_real_document_run(out2)

    facts_bytes = (out1 / "facts.json").read_bytes()
    assert facts_bytes == (out2 / "facts.json").read_bytes()

    payload = json.loads(facts_bytes.decode("utf-8"))
    fee_facts = [
        fact for fact in payload["facts"] if fact["ontology_key"] == "fees.management_fee_rate"
    ]
    assert len(fee_facts) == 1
    (fact,) = fee_facts
    assert fact["value"] == 0.017
    assert fact["entity_ref"] == "fund:bpea_private_equity_fund_ix"


@_NEEDS_EXTRACTION
def test_emit_real_document_run_script_matches_expected_facts(tmp_path: Path) -> None:
    """Acceptance #1145: the emit script's ``facts.json`` matches ``nj_bpea_ix.expected_facts.json``."""

    out_dir = tmp_path / "emit"
    _emit_real_document_run(out_dir)
    _assert_nj_bpea_ix_fee_fact(out_dir)


@_NEEDS_EXTRACTION
def test_emit_real_document_run_matches_pipeline_facts(tmp_path: Path) -> None:
    """Issue #1145: the shell emitter and ``run_pipeline`` must agree on ``facts.json``."""

    bundle_dir = tmp_path / "inputs"
    bundle_dir.mkdir()
    bundle_path = _stage_nj_memo_bundle(bundle_dir)
    pipeline_out = tmp_path / "pipeline"
    emit_out = tmp_path / "emit"
    run_pipeline(bundle_path, output_dir=pipeline_out)
    _emit_real_document_run(emit_out)
    assert (pipeline_out / "facts.json").read_bytes() == (emit_out / "facts.json").read_bytes()


@_NEEDS_EXTRACTION
def test_emit_real_document_run_facts_hash_unchanged(tmp_path: Path) -> None:
    """Manager-Mosaic join tests will pin the NJ memo ``facts.json`` at this digest."""

    out_dir = tmp_path / "real"
    _emit_real_document_run(out_dir)
    digest = hashlib.sha256((out_dir / "facts.json").read_bytes()).hexdigest()
    assert digest == _REAL_EMIT_FACTS_SHA256


@_NEEDS_EXTRACTION
def test_emit_reference_run_facts_hash_unchanged(tmp_path: Path) -> None:
    """Manager-Mosaic pins the synthetic reference ``facts.json`` at this digest."""

    out_dir = tmp_path / "reference"
    _emit_reference_run(out_dir)
    digest = hashlib.sha256((out_dir / "facts.json").read_bytes()).hexdigest()
    assert digest == _REFERENCE_EMIT_FACTS_SHA256


@_NEEDS_EXTRACTION
def test_nj_bpea_ix_memo_fee_pattern_deliberate_break_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #1145 gate: the management-fee regex must accept ``:`` between label and rate.

    Production ingest on the NJ memo uses Doc-Lineage, which parses each span through
    ``PrimaryRegexExtractionProvider`` (the same colon-or-hyphen separator class cited at
    ``pdf_primary.py:30``). Breaking only ``PdfPrimaryExtractionProvider`` does not gate
    this document because the committed PDF is not a pdf-primary smoke fixture.
    """

    import inv_man_intake.extraction.providers.pdf_primary as pdf_primary_provider
    import inv_man_intake.extraction.providers.primary as primary_provider

    bundle_path = _stage_nj_memo_bundle(tmp_path)
    baseline_out = tmp_path / "baseline"
    run_pipeline(bundle_path, output_dir=baseline_out)
    assert len(_management_fee_facts(baseline_out)) == 1

    original_pdf_patterns = pdf_primary_provider.PdfPrimaryExtractionProvider._PATTERNS
    pdf_only_break = tuple(
        (
            (key, r"management fee\s*[\-]\s*([0-9]+(?:\.[0-9]+)?%)", confidence)
            if key == "terms.management_fee"
            else (key, pattern, confidence)
        )
        for key, pattern, confidence in original_pdf_patterns
    )
    monkeypatch.setattr(
        pdf_primary_provider.PdfPrimaryExtractionProvider,
        "_PATTERNS",
        pdf_only_break,
    )
    pdf_break_out = tmp_path / "pdf_primary_only_break"
    run_pipeline(bundle_path, output_dir=pdf_break_out)
    assert len(_management_fee_facts(pdf_break_out)) == 1

    monkeypatch.setattr(
        pdf_primary_provider.PdfPrimaryExtractionProvider,
        "_PATTERNS",
        original_pdf_patterns,
    )

    original_patterns = primary_provider.PrimaryRegexExtractionProvider._PATTERNS
    broken_patterns = tuple(
        (
            (key, r"management fee\s*[\-]\s*([0-9]+(?:\.[0-9]+)?%)")
            if key == "terms.management_fee"
            else (key, pattern)
        )
        for key, pattern in original_patterns
    )
    monkeypatch.setattr(
        primary_provider.PrimaryRegexExtractionProvider,
        "_PATTERNS",
        broken_patterns,
    )

    broken_out = tmp_path / "broken"
    run_pipeline(bundle_path, output_dir=broken_out)
    assert _management_fee_facts(broken_out) == []
    with pytest.raises(AssertionError):
        _assert_nj_bpea_ix_fee_fact(broken_out)

    monkeypatch.setattr(
        primary_provider.PrimaryRegexExtractionProvider,
        "_PATTERNS",
        original_patterns,
    )
    restored_out = tmp_path / "restored"
    run_pipeline(bundle_path, output_dir=restored_out)
    _assert_nj_bpea_ix_fee_fact(restored_out)
