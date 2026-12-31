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
_REAL_EMIT_FACTS_SHA256 = "6ed3925d68235aa5c73c00428360e71c6d32c9c23d5039f812523ce319b55f9d"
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


def _standalone_evidence_by_id(output_dir: Path) -> dict[str, dict[str, object]]:
    by_id: dict[str, dict[str, object]] = {}
    for path in sorted(output_dir.glob("evidence-*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        by_id[str(payload["evidence_id"])] = payload
    return by_id


def _assert_fee_standalone_evidence_resolves_to_facts(
    output_dir: Path, fee_facts: list[dict[str, object]]
) -> None:
    run_payload = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
    evidence_by_id = _standalone_evidence_by_id(output_dir)
    for fact in fee_facts:
        evidence_id = str(fact["evidence"]["evidence_id"])
        assert evidence_id in run_payload["evidence_refs"]
        standalone = evidence_by_id[evidence_id]
        provenance = fact["provenance"]["document"]
        assert standalone["source_id"] == provenance["source_id"]
        assert standalone["fact_ref"] == fact["variable_id"]
        assert standalone["excerpt"] == fact["evidence"]["excerpt"]
        assert standalone.get("locator") == fact["evidence"].get("locator")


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


def _stepped_fee_split_page_pdf_bytes() -> bytes:
    from reportlab.pdfgen import canvas

    stream = BytesIO()
    pdf = canvas.Canvas(stream)
    pdf.drawString(72, 720, "Management Fee: 1.75% during the Commitment Period and")
    pdf.showPage()
    pdf.drawString(72, 720, "1.25% thereafter")
    pdf.save()
    return stream.getvalue()


def _split_fee_native_then_ocr_pdf_bytes() -> bytes:
    from reportlab.pdfgen import canvas

    stream = BytesIO()
    pdf = canvas.Canvas(stream)
    pdf.drawString(72, 720, "Management Fee: 1.75% during the Commitment Period and")
    pdf.showPage()
    pdf.showPage()
    pdf.save()
    return stream.getvalue()


def _split_fee_ocr_then_native_pdf_bytes() -> bytes:
    from reportlab.pdfgen import canvas

    stream = BytesIO()
    pdf = canvas.Canvas(stream)
    pdf.showPage()
    pdf.drawString(72, 720, "1.25% thereafter")
    pdf.save()
    return stream.getvalue()


def _stage_stepped_fee_bundle(tmp_path: Path) -> Path:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    pdf_path = bundle_path.parent / "summit_arc_investment_update.pdf"
    pdf_path.write_bytes(_stepped_fee_pdf_bytes())
    return bundle_path


def _assert_nj_bpea_ix_fee_facts(output_dir: Path) -> None:
    """Shared gate for NJ BPEA IX fee schedule assertions and deliberate-break checks."""

    (source,) = json.loads((_FIXTURE_ROOT / "SOURCES.json").read_text(encoding="utf-8"))
    fee_facts = _management_fee_facts(output_dir)
    assert len(fee_facts) == 2
    fee_facts.sort(key=lambda fact: int(fact["step"]))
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
        for fact in fee_facts
    ] == expected
    by_step = {int(fact["step"]): fact for fact in fee_facts}
    assert by_step[0]["step_label"] == "during the investment period"
    assert by_step[1]["step_label"] == "thereafter"
    assert by_step[0]["variable_id"] != by_step[1]["variable_id"]
    assert "capital commitments" in by_step[0]["evidence"]["excerpt"]
    assert "capital contributions" in by_step[1]["evidence"]["excerpt"]
    assert by_step[0]["document_id"] == by_step[1]["document_id"] == f"document:{source['sha256']}"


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
    _assert_fee_standalone_evidence_resolves_to_facts(output_dir, fee_facts)

    rerun_dir = tmp_path / "rerun"
    run_pipeline(bundle_path, output_dir=rerun_dir)
    assert (output_dir / "facts.json").read_bytes() == (rerun_dir / "facts.json").read_bytes()


@_NEEDS_EXTRACTION
def test_stepped_fee_split_page_emits_both_tiers_with_page_locators(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    pdf_path = bundle_path.parent / "summit_arc_investment_update.pdf"
    pdf_path.write_bytes(_stepped_fee_split_page_pdf_bytes())
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    fee_facts = _management_fee_facts(output_dir)
    assert len(fee_facts) == 2
    by_step = {int(fact["step"]): fact for fact in fee_facts}
    assert by_step[0]["step_label"] == "during the Commitment Period"
    assert by_step[1]["step_label"] == "thereafter"
    assert by_step[0]["evidence"]["locator"]["page"] == 0
    assert by_step[1]["evidence"]["locator"]["page"] == 1

    rerun_dir = tmp_path / "rerun"
    run_pipeline(bundle_path, output_dir=rerun_dir)
    assert (output_dir / "facts.json").read_bytes() == (rerun_dir / "facts.json").read_bytes()


@_NEEDS_EXTRACTION
@pytest.mark.parametrize(
    ("pdf_factory", "ocr_page_text", "expected_methods", "expected_text_basis"),
    [
        pytest.param(
            _split_fee_native_then_ocr_pdf_bytes,
            "1.25% thereafter",
            ("text", "ocr"),
            ("native", "ocr"),
            id="native-then-ocr",
        ),
        pytest.param(
            _split_fee_ocr_then_native_pdf_bytes,
            "Management Fee: 1.75% during the Commitment Period and",
            ("ocr", "text"),
            ("ocr", "native"),
            id="ocr-then-native",
        ),
    ],
)
def test_stepped_fee_split_page_mixed_source_emits_per_step_extraction_method(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pdf_factory,
    ocr_page_text: str,
    expected_methods: tuple[str, str],
    expected_text_basis: tuple[str, str],
) -> None:
    from inv_man_intake.extraction.providers import doc_lineage_adapter

    upstream = pytest.importorskip("doc_lineage.extract")
    pytest.importorskip("pypdfium2")

    class Recognizer:
        def recognize(self, _image: object, *, rotation: int) -> str:
            assert rotation == 0
            return ocr_page_text

    def extract(path: Path, **kwargs: object) -> object:
        return upstream.extract(path, ocr_backend=Recognizer(), **kwargs)

    provider_type = doc_lineage_adapter.DocLineageExtractionProvider

    def _mixed_source_provider(
        **_: object,
    ) -> doc_lineage_adapter.DocLineageExtractionProvider:
        return provider_type(
            extractor=extract,
            cache_factory=upstream.ExtractCache,
        )

    monkeypatch.setattr(
        doc_lineage_adapter,
        "DocLineageExtractionProvider",
        _mixed_source_provider,
    )

    bundle_path = stage_headless_reference_bundle(tmp_path)
    pdf_path = bundle_path.parent / "summit_arc_investment_update.pdf"
    pdf_path.write_bytes(pdf_factory())
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    fee_facts = _management_fee_facts(output_dir)
    assert len(fee_facts) == 2
    by_step = {int(fact["step"]): fact for fact in fee_facts}
    assert by_step[0]["evidence"]["locator"]["page"] == 0
    assert by_step[1]["evidence"]["locator"]["page"] == 1
    assert by_step[0]["evidence"]["method"] == expected_methods[0]
    assert by_step[1]["evidence"]["method"] == expected_methods[1]
    assert by_step[0]["text_basis"] == expected_text_basis[0]
    assert by_step[1]["text_basis"] == expected_text_basis[1]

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
def test_nj_bpea_ix_memo_gives_two_fee_schedule_facts(tmp_path: Path) -> None:
    bundle_path = _stage_nj_memo_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)
    _assert_nj_bpea_ix_fee_facts(output_dir)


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
    assert len(fee_facts) == 2
    fee_facts.sort(key=lambda fact: int(fact["step"]))
    assert fee_facts[0]["value"] == 0.017
    assert fee_facts[1]["value"] == 0.0135
    assert (
        fee_facts[0]["entity_ref"]
        == fee_facts[1]["entity_ref"]
        == ("fund:bpea_private_equity_fund_ix")
    )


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
    assert len(fee_facts) == 2
    fee_facts.sort(key=lambda fact: int(fact["step"]))
    assert fee_facts[0]["value"] == 0.017
    assert fee_facts[1]["value"] == 0.0135
    assert fee_facts[0]["entity_ref"] == "fund:bpea_private_equity_fund_ix"


@_NEEDS_EXTRACTION
def test_emit_real_document_run_script_matches_expected_facts(tmp_path: Path) -> None:
    """Acceptance #1145: the emit script's ``facts.json`` matches ``nj_bpea_ix.expected_facts.json``."""

    out_dir = tmp_path / "emit"
    _emit_real_document_run(out_dir)
    _assert_nj_bpea_ix_fee_facts(out_dir)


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
    assert len(_management_fee_facts(baseline_out)) == 2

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
    assert len(_management_fee_facts(pdf_break_out)) == 2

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
    original_parse_schedule = primary_provider.parse_management_fee_schedule
    monkeypatch.setattr(primary_provider, "parse_management_fee_schedule", lambda _text: None)

    broken_out = tmp_path / "broken"
    run_pipeline(bundle_path, output_dir=broken_out)
    assert _management_fee_facts(broken_out) == []
    with pytest.raises(AssertionError):
        _assert_nj_bpea_ix_fee_facts(broken_out)

    monkeypatch.setattr(
        primary_provider.PrimaryRegexExtractionProvider,
        "_PATTERNS",
        original_patterns,
    )
    monkeypatch.setattr(primary_provider, "parse_management_fee_schedule", original_parse_schedule)
    restored_out = tmp_path / "restored"
    run_pipeline(bundle_path, output_dir=restored_out)
    _assert_nj_bpea_ix_fee_facts(restored_out)
