"""Acceptance tests for per-run ``facts.json`` (``fact-set/v1``) and ``source/`` copy."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from tests.conftest import stage_headless_reference_bundle

import inv_man_intake.run as run_module
from inv_man_intake.emit.fact_file import (
    MANAGEMENT_FEE_FIELD_KEY,
    build_fact_file,
    build_management_fee_fact,
    parse_percent_rate,
)
from inv_man_intake.run import run_pipeline

_SCHEMA_DIR = Path("docs/contracts/schemas")


def _tracked_variable_validator() -> Draft202012Validator:
    tv_schema = json.loads((_SCHEMA_DIR / "tracked-variable-v1.schema.json").read_text("utf-8"))
    ev_schema = json.loads((_SCHEMA_DIR / "evidence-object-v1.schema.json").read_text("utf-8"))
    tv_schema["properties"]["evidence"] = ev_schema
    return Draft202012Validator(tv_schema)


def test_run_writes_one_typed_fee_fact(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    result = run_pipeline(bundle_path, output_dir=output_dir)

    facts_path = output_dir / "facts.json"
    assert facts_path.is_file(), "run did not write facts.json"

    raw_text = facts_path.read_text(encoding="utf-8")
    assert result.run_id not in raw_text
    assert str(tmp_path) not in raw_text

    payload = json.loads(raw_text)
    assert isinstance(payload, dict)
    assert payload["schema_version"] == "fact-set/v1"
    assert payload["producer"] == "stranske/Inv-Man-Intake"
    assert payload["dictionary_version"] == "1"
    assert isinstance(payload["facts"], list)
    assert len(payload["facts"]) == 1

    fact = payload["facts"][0]
    assert fact["schema_version"] == "tracked-variable/v1"
    assert fact["ontology_key"] == "fees.management_fee_rate"
    assert fact["value"] == 0.0125
    assert fact["unit"] == "ratio_per_year"
    assert fact["as_reported_value"] == 1.25
    assert fact["as_reported_unit"] == "percent_per_year"
    assert fact["entity_ref"] == "fund:summit_arc_special_situations"
    assert fact["as_of"] == "2026-03-04"
    assert fact["text_basis"] == "native"
    assert "step" not in fact
    assert fact["status"] == "asserted"
    assert fact["value_text"] == "1.25%"
    assert fact["confidence"] == 0.82

    _tracked_variable_validator().validate(fact)


def test_fact_names_the_document_by_its_hash(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    sample_pdf_bytes = (bundle_path.parent / "summit_arc_investment_update.pdf").read_bytes()
    expected_hash = hashlib.sha256(sample_pdf_bytes).hexdigest()

    payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    (fact,) = payload["facts"]

    expected_var_digest = hashlib.sha256(
        json.dumps(
            [
                "fund:summit_arc_special_situations",
                "fees.management_fee_rate",
                expected_hash,
                None,
            ],
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    assert fact["variable_id"] == f"var:{expected_var_digest}"
    assert fact["document_id"] == f"document:{expected_hash}"
    assert fact["evidence"]["source_id"] == expected_hash
    assert fact["evidence"]["fact_ref"] == fact["variable_id"]
    assert fact["evidence"]["locator"]["page"] == 2
    assert fact["provenance"]["document"] == {
        "source_id": expected_hash,
        "locator": {"page": 2},
    }
    assert fact["provenance"]["mirror"] == {
        "mirror_root": ".",
        "blob_path": "source/summit_arc_investment_update.pdf",
        "page_anchor": "#page=3",
    }

    copied_pdf = output_dir / "source" / "summit_arc_investment_update.pdf"
    assert copied_pdf.is_file()
    assert hashlib.sha256(copied_pdf.read_bytes()).hexdigest() == expected_hash


def test_fee_without_percent_sign_gives_no_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert parse_percent_rate("1.25") is None
    assert parse_percent_rate("125 bps") is None
    assert parse_percent_rate("") is None
    assert parse_percent_rate("1.25%") == (1.25, 0.0125)

    real_core = run_module._run_pipeline_core

    def core_with_unitless_fee(*args: Any, **kwargs: Any) -> Any:
        artifacts = real_core(*args, **kwargs)
        updated_fields = tuple(
            replace(field, value="1.25") if field.key == "terms.management_fee" else field
            for field in artifacts.extraction_with_thresholds.fields
        )
        updated_extraction = replace(artifacts.extraction_with_thresholds, fields=updated_fields)
        return replace(artifacts, extraction_with_thresholds=updated_extraction)

    monkeypatch.setattr(run_module, "_run_pipeline_core", core_with_unitless_fee)

    bundle_path = stage_headless_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    result = run_pipeline(bundle_path, output_dir=output_dir)

    facts_payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    assert facts_payload["schema_version"] == "fact-set/v1"
    assert facts_payload["facts"] == []

    assert result.warnings.count("facts:management_fee:no_percent_unit") == 1
    run_payload = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
    warning_codes = [item["code"] for item in run_payload["warnings"]]
    assert warning_codes.count("facts:management_fee:no_percent_unit") == 1

    fee_evidence_path = next(
        path
        for path in sorted(output_dir.glob("evidence-*.json"))
        if json.loads(path.read_text(encoding="utf-8"))["fact_ref"] == MANAGEMENT_FEE_FIELD_KEY
    )
    fee_evidence = json.loads(fee_evidence_path.read_text(encoding="utf-8"))
    assert fee_evidence["fact_ref"] == MANAGEMENT_FEE_FIELD_KEY
    assert not str(fee_evidence["fact_ref"]).startswith("var:")


def test_unicode_partner_fee_and_return_facts_keep_distinct_fund_refs(tmp_path: Path) -> None:
    from tests.intake.test_identity_resolution import _export_unicode_partner_runs

    exports, registry_db, document_store_root = _export_unicode_partner_runs(
        tmp_path,
        registration_order=(
            ("emile", "Émile Partners", "Émile Opportunities"),
            ("mile", "Mile Partners", "Mile Opportunities"),
        ),
    )
    emile_manager, emile_fund, _, emile_facts = exports["emile"]
    mile_manager, mile_fund, _, mile_facts = exports["mile"]
    assert len({emile_manager, mile_manager, emile_fund, mile_fund}) == 4

    def entity_refs(payload: dict[str, Any]) -> set[str]:
        return {
            str(fact["entity_ref"])
            for fact in payload.get("facts", [])
            if isinstance(fact, dict) and fact.get("entity_ref")
        }

    assert entity_refs(emile_facts) == {emile_fund}
    assert entity_refs(mile_facts) == {mile_fund}
    emile_fact_list = [fact for fact in emile_facts.get("facts", []) if isinstance(fact, dict)]
    assert emile_fact_list
    assert {fact.get("ontology_key") for fact in emile_fact_list} == {"fees.management_fee_rate"}

    replay_emile = tmp_path / "replay_emile"
    replay_mile = tmp_path / "replay_mile"
    run_pipeline(
        tmp_path / "bundle_emile" / "emile" / "external_intake_bundle.json",
        output_dir=replay_emile,
        registry_db=registry_db,
        document_store_root=document_store_root,
    )
    run_pipeline(
        tmp_path / "bundle_mile" / "mile" / "external_intake_bundle.json",
        output_dir=replay_mile,
        registry_db=registry_db,
        document_store_root=document_store_root,
    )
    replayed_emile_facts = json.loads((replay_emile / "facts.json").read_text(encoding="utf-8"))
    replayed_mile_facts = json.loads((replay_mile / "facts.json").read_text(encoding="utf-8"))
    assert entity_refs(replayed_emile_facts) == {emile_fund}
    assert entity_refs(replayed_mile_facts) == {mile_fund}


@pytest.mark.usefixtures("production_extraction_extra")
def test_unicode_partner_period_return_facts_use_distinct_fund_refs(
    tmp_path: Path,
) -> None:
    from tests.emit.test_period_return_facts import _stage_returns_reference_bundle

    registry_db = tmp_path / "registry.sqlite"
    document_store_root = tmp_path / "document-store"
    partners = {
        "emile": ("Émile Partners", "Émile Opportunities"),
        "mile": ("Mile Partners", "Mile Opportunities"),
    }
    fund_refs: dict[str, str] = {}
    for suffix, (firm_name, fund_name) in partners.items():
        bundle_root = tmp_path / f"returns_{suffix}"
        bundle_path = _stage_returns_reference_bundle(bundle_root)
        payload = json.loads(bundle_path.read_text(encoding="utf-8"))
        payload["package_id"] = f"pkg_returns_unicode_{suffix}"
        payload["metadata"]["firm_name"] = firm_name
        payload["metadata"]["fund_name"] = fund_name
        bundle_path.write_text(json.dumps(payload), encoding="utf-8")
        output_dir = tmp_path / f"returns_out_{suffix}"
        run_pipeline(
            bundle_path,
            output_dir=output_dir,
            registry_db=registry_db,
            document_store_root=document_store_root,
        )
        facts = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
        return_facts = [
            fact
            for fact in facts.get("facts", [])
            if isinstance(fact, dict) and fact.get("ontology_key") == "perf.period_return"
        ]
        assert return_facts
        refs = {fact["entity_ref"] for fact in return_facts}
        assert len(refs) == 1
        fund_refs[suffix] = next(iter(refs))
    assert len(set(fund_refs.values())) == 2


def test_fact_file_is_listed_and_byte_identical_on_rerun(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    out_a = tmp_path / "run_a"
    out_b = tmp_path / "run_b"

    run_pipeline(bundle_path, output_dir=out_a)
    run_pipeline(bundle_path, output_dir=out_b)

    manifest = json.loads((out_a / "manifest.json").read_text(encoding="utf-8"))
    by_path = {entry["path"]: entry for entry in manifest["artifacts"]}

    facts_bytes_a = (out_a / "facts.json").read_bytes()
    facts_bytes_b = (out_b / "facts.json").read_bytes()
    assert facts_bytes_a == facts_bytes_b

    assert "facts.json" in by_path
    assert by_path["facts.json"]["sha256"] == hashlib.sha256(facts_bytes_a).hexdigest()
    assert by_path["facts.json"]["bytes"] == len(facts_bytes_a)

    source_rel = "source/summit_arc_investment_update.pdf"
    source_bytes = (out_a / source_rel).read_bytes()
    assert source_rel in by_path
    assert by_path[source_rel]["sha256"] == hashlib.sha256(source_bytes).hexdigest()
    assert by_path[source_rel]["bytes"] == len(source_bytes)


def test_stepped_management_fee_facts_use_distinct_variable_ids() -> None:
    file_hash = "f" * 64
    entity_ref = "fund:stepped_example"
    base_field = {
        "key": "terms.management_fee",
        "method": "primary-regex",
        "confidence": 0.82,
    }
    fact0 = build_management_fee_fact(
        field={
            **base_field,
            "value": "1.75%",
            "step": 0,
            "step_label": "during the Commitment Period",
        },
        evidence={
            "method": "parser",
            "excerpt": "1.75% during the Commitment Period",
            "confidence": 0.82,
            "locator": {"page": 0},
        },
        entity_ref=entity_ref,
        as_of="2026-03-04",
        file_hash=file_hash,
        file_name="memo.pdf",
        step=0,
        step_label="during the Commitment Period",
    )
    fact1 = build_management_fee_fact(
        field={**base_field, "value": "1.25%", "step": 1, "step_label": "thereafter"},
        evidence={
            "method": "parser",
            "excerpt": "1.25% thereafter",
            "confidence": 0.82,
            "locator": {"page": 0},
        },
        entity_ref=entity_ref,
        as_of="2026-03-04",
        file_hash=file_hash,
        file_name="memo.pdf",
        step=1,
        step_label="thereafter",
    )
    assert fact0 is not None and fact1 is not None
    assert fact0["step"] == 0
    assert fact1["step"] == 1
    assert fact0["step_label"] == "during the Commitment Period"
    assert fact1["step_label"] == "thereafter"
    assert fact0["variable_id"] != fact1["variable_id"]
    assert fact0["value"] == 0.0175
    assert fact1["value"] == 0.0125


def test_management_fee_schedule_parses_nj_bpea_ix_basis_qualified_transition() -> None:
    """Regression for NJ BPEA IX: basis before investment period and ``Thereafter,`` tier two."""

    from inv_man_intake.extraction.providers.primary import parse_management_fee_schedule

    fixture_root = Path(__file__).resolve().parents[1] / "fixtures" / "real_documents"
    (source,) = json.loads((fixture_root / "SOURCES.json").read_text(encoding="utf-8"))
    sentence = source["fee_sentence"]
    context = (
        f"{sentence} (First close $200 million commitment qualifies for 1.5% management fee) "
        "Carry: 20% Hurdle: 8% Additional Expenses: 100% Management Fee Offset"
    )
    entries = parse_management_fee_schedule(context)
    assert entries is not None
    assert len(entries) == 2
    assert entries[0].rate == "1.70%"
    assert entries[1].rate == "1.35%"
    assert entries[0].step_label == "during the investment period"
    assert entries[1].step_label == "thereafter"
    assert "capital commitments" in entries[0].snippet
    assert "capital contributions" in entries[1].snippet
    assert "1.5%" not in entries[0].snippet and "1.5%" not in entries[1].snippet


def test_management_fee_schedule_regex_rejects_non_period_label2() -> None:
    """Schedule regex must not treat unrelated ``and <rate>`` prose as tier-two label2."""

    from inv_man_intake.extraction.providers.primary import (
        _MANAGEMENT_FEE_SCHEDULE_RE,
        parse_management_fee_schedule,
    )

    text = (
        "Management Fee: 1.25% during the life of the fund and "
        "8.5% preferred return applies to distributions."
    )
    # Deliberate break: widening label2 to free prose makes this match.
    assert _MANAGEMENT_FEE_SCHEDULE_RE.search(text) is None
    assert parse_management_fee_schedule(text) is None


def test_flat_management_fee_schedule_parse_does_not_emit_steps() -> None:
    from inv_man_intake.extraction.providers.primary import (
        PrimaryRegexExtractionProvider,
        management_fee_schedule_step,
        parse_management_fee_schedule,
    )

    assert parse_management_fee_schedule("Management Fee: 1.25%") is None
    assert (
        parse_management_fee_schedule(
            "Management Fee: 1.25% near an 8.5% hurdle during the Commitment Period"
        )
        is None
    )
    assert (
        parse_management_fee_schedule(
            "Management Fee: 1.25% during the life of the fund and "
            "8.5% preferred return applies to distributions."
        )
        is None
    )

    newline_schedule = parse_management_fee_schedule(
        "Management Fee: 1.25% during the life of the fund and 1.25% thereafter\n"
        "Net return 1y: 8.5%"
    )
    assert newline_schedule is not None
    assert newline_schedule[1].step_label == "thereafter"
    assert newline_schedule[1].snippet == "1.25% thereafter"

    result_pref = PrimaryRegexExtractionProvider().extract(
        "doc-preferred-return",
        (
            b"Management Fee: 1.25% during the life of the fund and "
            b"8.5% preferred return applies to distributions."
        ),
    )
    for field in result_pref.fields:
        if field.key != "terms.management_fee":
            continue
        step = management_fee_schedule_step(field)
        assert step is None or step[0] != 1

    result = PrimaryRegexExtractionProvider().extract(
        "doc-flat",
        b"Management Fee: 1.25%",
    )
    fee_fields = [field for field in result.fields if field.key == "terms.management_fee"]
    assert len(fee_fields) == 1
    from inv_man_intake.extraction.providers.primary import management_fee_schedule_step

    assert management_fee_schedule_step(fee_fields[0]) is None


def test_fact_builder_ocr_basis_and_sorting() -> None:
    fact_b = build_management_fee_fact(
        field={"key": "terms.management_fee", "value": "2.0%", "method": "doc-lineage:ocr"},
        evidence={
            "method": "ocr",
            "excerpt": "Management Fee: 2.0%",
            "confidence": 0.75,
            "locator": {"page": 0},
        },
        entity_ref="fund:z_fund",
        as_of="2026-03-04",
        file_hash="a" * 64,
        file_name="update.pdf",
    )
    fact_a = build_management_fee_fact(
        field={"key": "terms.management_fee", "value": "1.5%", "method": "doc-lineage:text_layer"},
        evidence={
            "method": "text",
            "excerpt": "Management Fee: 1.5%",
            "confidence": 0.9,
            "locator": {"page": 1},
        },
        entity_ref="fund:a_fund",
        as_of="2026-03-04",
        file_hash="b" * 64,
        file_name="update.pdf",
    )
    assert fact_b is not None and fact_a is not None
    assert fact_b["text_basis"] == "ocr"
    assert fact_a["text_basis"] == "native"

    fact_file = build_fact_file([fact_b, fact_a])
    assert [item["entity_ref"] for item in fact_file["facts"]] == ["fund:a_fund", "fund:z_fund"]


def test_fact_as_of_uses_version_date_not_received_at(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    bundle_payload = json.loads(bundle_path.read_text(encoding="utf-8"))
    bundle_payload["metadata"]["received_at"] = "2026-03-19T08:20:00Z"
    assert bundle_payload["metadata"]["version_date"] == "2026-03-04"
    bundle_path.write_text(json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8")

    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    (fact,) = payload["facts"]
    assert fact["as_of"] == "2026-03-04"
