"""Acceptance coverage for the evidence-object/v1 run emitter."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import pytest
from jsonschema import Draft202012Validator
from tests.conftest import stage_headless_reference_bundle

from inv_man_intake.emit.evidence_objects import (
    build_evidence_objects,
    evidence_object_filename,
)
from inv_man_intake.emit.fact_file import (
    build_management_fee_fact,
    fee_evidence_lookup_key,
    management_fee_variable_id,
)
from inv_man_intake.emit.validate_evidence import Report, _load_emitted_evidence, validate_envelope
from inv_man_intake.emit.validate_evidence import main as validate_run_contract
from inv_man_intake.extraction.providers.pptx_primary import PptxPrimaryExtractionProvider
from inv_man_intake.run import _source_location_payload, run_pipeline

_EVIDENCE_SCHEMA_PATH = Path("docs/contracts/schemas/evidence-object-v1.schema.json")
_TRACKED_VARIABLE_SCHEMA_PATH = Path("docs/contracts/schemas/tracked-variable-v1.schema.json")
_NEEDS_EXTRACTION = pytest.mark.usefixtures("production_extraction_extra")


def _write_registry(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "participants": [
                    {
                        "repo": "stranske/Inv-Man-Intake",
                        "role": "producer",
                        "status": "conformant",
                        "required_sections": ["evidence_refs", "identity_refs", "latency"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def _registry() -> dict[str, Any]:
    return {
        "participants": [
            {
                "repo": "stranske/Inv-Man-Intake",
                "role": "producer",
                "status": "conformant",
                "required_sections": ["evidence_refs", "identity_refs", "latency"],
            }
        ]
    }


def _valid_envelope(*evidence_refs: object) -> dict[str, Any]:
    return {
        "schema_version": "run-contract/v1",
        "repo": "stranske/Inv-Man-Intake",
        "tool": "test-emitter",
        "run_id": "run:test",
        "status": "success",
        "github_issue": "stranske/Inv-Man-Intake#949",
        "actor": {"kind": "agent", "id": "test"},
        "inputs": {"validated": True},
        "outputs": {"manifest_ref": "manifest.json"},
        "provenance": {"tool_version": "test"},
        "latency": {"wall_ms": 1},
        "identity_refs": [],
        "evidence_refs": list(evidence_refs),
    }


def _evidence(evidence_id: str = "evidence:sha256:test") -> dict[str, Any]:
    return {
        "schema_version": "evidence-object/v1",
        "evidence_id": evidence_id,
        "fact_ref": "field:test",
        "source_id": "document:test",
        "method": "parser",
        "excerpt": "Test excerpt",
    }


def _validate(envelope: dict[str, Any], evidence_objects: list[dict[str, Any]] | None) -> Report:
    return validate_envelope(
        envelope=envelope,
        schema_dir=Path("docs/contracts/schemas"),
        registry=_registry(),
        repo="stranske/Inv-Man-Intake",
        manifest=None,
        evidence_objects=evidence_objects,
    )


def _evidence_validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(_EVIDENCE_SCHEMA_PATH.read_text(encoding="utf-8")))


def _tracked_variable_validator() -> Draft202012Validator:
    tv_schema = json.loads(_TRACKED_VARIABLE_SCHEMA_PATH.read_text(encoding="utf-8"))
    ev_schema = json.loads(_EVIDENCE_SCHEMA_PATH.read_text(encoding="utf-8"))
    tv_schema["properties"]["evidence"] = ev_schema
    return Draft202012Validator(tv_schema)


def _assert_run_contract_valid(output_dir: Path, tmp_path: Path) -> None:
    registry = tmp_path / "registry.json"
    _write_registry(registry)
    exit_code = validate_run_contract(
        [
            str(output_dir / "run.json"),
            "--manifest",
            str(output_dir / "manifest.json"),
            "--registry",
            str(registry),
            "--schema-dir",
            "docs/contracts/schemas",
            "--repo",
            "stranske/Inv-Man-Intake",
        ]
    )
    assert exit_code == 0


def _paged_field(source_page: int, *, key: str = "terms.management_fee") -> dict[str, Any]:
    return {
        "key": key,
        "source_doc_id": "doc_paged",
        "source_page": source_page,
        "method": "pptx-primary",
        "snippet": "Management fee: 1.25%",
        "confidence": 0.93,
        "location": {
            "source_doc_id": "doc_paged",
            "source_page": source_page,
            "table_index": 2,
            "bbox": [1, 2, 3, 4],
        },
    }


def test_one_based_provider_pages_emit_zero_based_locator() -> None:
    validator = _evidence_validator()
    expected_pages = {1: 0, 3: 2}
    for provider_page, locator_page in expected_pages.items():
        (evidence,) = build_evidence_objects([_paged_field(provider_page)])
        validator.validate(evidence)
        assert evidence["locator"] == {
            "page": locator_page,
            "table_index": 2,
            "bbox": [1.0, 2.0, 3.0, 4.0],
        }

    (unknown,) = build_evidence_objects([_paged_field(0)])
    validator.validate(unknown)
    assert "page" not in unknown["locator"]
    assert unknown["locator"] == {"table_index": 2, "bbox": [1.0, 2.0, 3.0, 4.0]}

    location_only = _paged_field(3)
    location_only.pop("source_page")
    (from_location,) = build_evidence_objects([location_only])
    assert from_location["locator"]["page"] == 2

    unknown_only = _paged_field(0)
    unknown_only["location"] = {"source_doc_id": "doc_paged", "source_page": 0}
    (no_locator,) = build_evidence_objects([unknown_only])
    validator.validate(no_locator)
    assert "locator" not in no_locator


def test_negative_provider_page_is_rejected() -> None:
    with pytest.raises(ValueError, match="source_page must be non-negative"):
        build_evidence_objects([_paged_field(-1)])


def test_distinct_documents_with_identical_content_emit_one_evidence_object() -> None:
    shared_hash = "ab" * 32
    document_hashes = {"doc_copy_a": shared_hash, "doc_copy_b": shared_hash}
    fields = [
        {**_paged_field(1, key="terms.management_fee"), "source_doc_id": doc_id}
        for doc_id in ("doc_copy_a", "doc_copy_b")
    ]
    evidence_objects = build_evidence_objects(fields, document_hashes=document_hashes)
    evidence_ids = [item["evidence_id"] for item in evidence_objects]
    assert len(evidence_ids) == len(set(evidence_ids)) == 1
    (only,) = evidence_objects
    assert only["source_id"] == shared_hash


def test_pptx_provider_slides_emit_zero_based_locators_deterministically() -> None:
    result = PptxPrimaryExtractionProvider().extract(
        source_doc_id="doc_pptx_1",
        content=Path("tests/fixtures/extraction/harborline_strategy_review.pptx").read_bytes(),
    )
    fields = [
        {
            "key": field.key,
            "value": field.value,
            "confidence": field.confidence,
            "source_doc_id": field.source_doc_id,
            "source_page": field.source_page,
            "method": field.method,
            "location": _source_location_payload(field.location),
            "snippet": field.snippet,
        }
        for field in result.fields
    ]
    slides = {field.key: field.source_page for field in result.fields}
    assert slides["strategy.asset_class"] == 1
    assert slides["operations.aum"] == 2

    first = build_evidence_objects(fields)
    second = build_evidence_objects([dict(field) for field in fields])

    validator = _evidence_validator()
    for evidence in first:
        validator.validate(evidence)
    pages = {evidence["fact_ref"]: evidence["locator"]["page"] for evidence in first}
    assert pages == {key: slide - 1 for key, slide in slides.items()}
    assert pages["strategy.asset_class"] == 0
    assert pages["operations.aum"] == 1
    assert [item["evidence_id"] for item in first] == [item["evidence_id"] for item in second]
    assert first == second


def _evidence_objects_by_id(output_dir: Path) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for path in sorted(output_dir.glob("evidence-*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        by_id[str(payload["evidence_id"])] = payload
    return by_id


def _build_pptx_bytes(slides: list[tuple[str, ...]]) -> bytes:
    slide_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
    slide_ids: list[str] = []
    rels: list[str] = []
    slide_xmls: list[tuple[str, str]] = []
    for index, lines in enumerate(slides, start=1):
        rel_id = f"rId{index}"
        slide_ids.append(f'<p:sldId id="{255 + index}" r:id="{rel_id}"/>')
        rels.append(
            f'<Relationship Id="{rel_id}" Type="{slide_type}" Target="slides/slide{index}.xml"/>'
        )
        paragraphs = "".join(f"<a:p><a:r><a:t>{escape(line)}</a:t></a:r></a:p>" for line in lines)
        slide_xmls.append(
            (
                f"ppt/slides/slide{index}.xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                f"<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>{paragraphs}</p:txBody></p:sp>"
                "</p:spTree></p:cSld></p:sld>",
            )
        )

    presentation = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<p:sldIdLst>{''.join(slide_ids)}</p:sldIdLst></p:presentation>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{''.join(rels)}</Relationships>"
    )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ppt/presentation.xml", presentation)
        archive.writestr("ppt/_rels/presentation.xml.rels", rels_xml)
        for path, xml in slide_xmls:
            archive.writestr(path, xml)
    return buffer.getvalue()


def _stage_pptx_fee_bundle(tmp_path: Path, *, fee_line: str, package_id: str) -> Path:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    deck_name = "stepped_fee_deck.pptx"
    (bundle_dir / deck_name).write_bytes(
        _build_pptx_bytes(
            [
                (
                    "Strategy asset class: Special Situations Credit",
                    fee_line,
                    "Net return 1y: 8.4%",
                ),
                ("AUM: $1.2bn",),
            ]
        )
    )
    bundle_path = bundle_dir / "bundle.json"
    bundle_path.write_text(
        json.dumps(
            {
                "package_id": package_id,
                "metadata": {
                    "firm_id": "firm_summit_arc",
                    "firm_name": "Summit Arc Partners",
                    "fund_id": "fund_summit_arc_special_situations",
                    "fund_name": "Summit Arc Special Situations",
                    "source_channel": "email",
                    "received_at": "2026-03-05T12:00:00Z",
                    "version_date": "2026-03-04",
                    "file_count": 1,
                },
                "files": [
                    {
                        "file_name": deck_name,
                        "role": "investment_presentation",
                        "content_type": (
                            "application/vnd.openxmlformats-officedocument"
                            ".presentationml.presentation"
                        ),
                    }
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return bundle_path


def test_long_management_fee_excerpt_preserves_both_tiers_and_evidence_links(
    tmp_path: Path,
) -> None:
    """Finding 1: a fee tier whose excerpt exceeds 2,000 chars must not be silently dropped."""
    long_clause = " ".join(f"clause{idx}" for idx in range(320))
    fee_line = (
        f"Management Fee: 1.75% during the Commitment Period {long_clause} and 1.25% thereafter"
    )
    assert len(fee_line) > 2000

    bundle_path = _stage_pptx_fee_bundle(
        tmp_path,
        fee_line=fee_line,
        package_id="pkg_long_fee_excerpt",
    )
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    run_payload = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
    facts_payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    fee_facts = [
        fact
        for fact in facts_payload["facts"]
        if fact["ontology_key"] == "fees.management_fee_rate"
    ]
    assert len(fee_facts) == 2
    by_step = {fact["step"]: fact for fact in fee_facts}
    assert set(by_step) == {0, 1}
    assert by_step[0]["value"] == 0.0175
    assert by_step[1]["value"] == 0.0125
    assert len(by_step[0]["evidence"]["excerpt"]) == 2000

    evidence_by_id = _evidence_objects_by_id(output_dir)
    validator = _evidence_validator()
    fact_validator = _tracked_variable_validator()
    manifest = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest_evidence = {
        item["name"] for item in manifest["artifacts"] if item.get("kind") == "evidence"
    }
    fact_ids = {fact["variable_id"] for fact in fee_facts}
    for fact in fee_facts:
        fact_validator.validate(fact)
        embedded = fact["evidence"]
        validator.validate(embedded)
        ev_id = str(embedded["evidence_id"])
        assert ev_id in run_payload["evidence_refs"]
        expected_filename = evidence_object_filename(embedded)
        assert (output_dir / expected_filename).is_file()
        assert expected_filename in manifest_evidence
        standalone = evidence_by_id[ev_id]
        validator.validate(standalone)
        assert standalone == embedded
        assert standalone["fact_ref"] == fact["variable_id"]

    # No standalone var: fact_ref may point to a missing variable_id.
    for standalone in evidence_by_id.values():
        if str(standalone["fact_ref"]).startswith("var:"):
            assert standalone["fact_ref"] in fact_ids

    _assert_run_contract_valid(output_dir, tmp_path)


def test_non_ascii_management_fee_excerpt_shares_one_evidence_id(tmp_path: Path) -> None:
    """Finding 2: non-ASCII fee excerpts must hash identically in standalone and embedded records."""
    fee_line = "Management Fee: 1.75% during the société commitment period and 1.25% thereafter"
    bundle_path = _stage_pptx_fee_bundle(
        tmp_path,
        fee_line=fee_line,
        package_id="pkg_unicode_fee_excerpt",
    )
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    run_payload = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
    facts_payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    fee_facts = [
        fact
        for fact in facts_payload["facts"]
        if fact["ontology_key"] == "fees.management_fee_rate"
    ]
    assert len(fee_facts) == 2

    evidence_by_id = _evidence_objects_by_id(output_dir)
    fact_validator = _tracked_variable_validator()
    manifest = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest_evidence = {
        item["name"] for item in manifest["artifacts"] if item.get("kind") == "evidence"
    }
    step0 = next(fact for fact in fee_facts if fact["step"] == 0)
    assert "société" in step0["evidence"]["excerpt"]

    for fact in fee_facts:
        fact_validator.validate(fact)
        embedded_id = str(fact["evidence"]["evidence_id"])
        assert embedded_id in run_payload["evidence_refs"]
        assert embedded_id in evidence_by_id
        assert evidence_by_id[embedded_id] == fact["evidence"]
        expected_filename = evidence_object_filename(fact["evidence"])
        assert (output_dir / expected_filename).is_file()
        assert expected_filename in manifest_evidence

    _assert_run_contract_valid(output_dir, tmp_path)


def test_build_evidence_objects_and_embedded_evidence_agree_on_unicode_and_long_excerpts() -> None:
    """Unit check: standalone and embedded evidence builders produce identical IDs and excerpts."""
    file_hash = "c" * 64
    entity_ref = "fund:unicode_example"
    var_id = management_fee_variable_id(entity_ref=entity_ref, file_hash=file_hash, step=0)
    snippet = "1.75% during the société commitment period " + ("x" * 2100)
    field = {
        "key": "terms.management_fee",
        "value": "1.75%",
        "source_doc_id": "doc_unicode",
        "source_page": 2,
        "method": "pptx-primary",
        "snippet": snippet,
        "confidence": 0.82,
        "step": 0,
        "step_label": "during the société commitment period",
    }
    lookup_key = fee_evidence_lookup_key(field)
    assert lookup_key == ("terms.management_fee", "doc_unicode", 0, snippet)
    (standalone,) = build_evidence_objects(
        [field],
        document_hashes={"doc_unicode": file_hash},
        fee_variable_ids={lookup_key: var_id},
    )
    fact = build_management_fee_fact(
        field=field,
        evidence=standalone,
        entity_ref=entity_ref,
        as_of="2026-03-04",
        file_hash=file_hash,
        file_name="deck.pptx",
    )
    assert fact is not None
    assert len(standalone["excerpt"]) == 2000
    assert fact["evidence"] == standalone
    assert fact["evidence"]["evidence_id"] == standalone["evidence_id"]

    # Direct callers passing an un-truncated Unicode excerpt to build_management_fee_fact
    # must still get the exact same schema-bounded excerpt and evidence_id.
    fact_from_raw_excerpt = build_management_fee_fact(
        field=field,
        evidence={
            "method": standalone["method"],
            "excerpt": snippet,
            "confidence": standalone["confidence"],
            "locator": standalone["locator"],
        },
        entity_ref=entity_ref,
        as_of="2026-03-04",
        file_hash=file_hash,
        file_name="deck.pptx",
    )
    assert fact_from_raw_excerpt is not None
    assert fact_from_raw_excerpt["evidence"] == standalone
    assert fact_from_raw_excerpt["evidence"]["evidence_id"] == standalone["evidence_id"]


def test_fee_evidence_lookup_key_supports_location_source_doc_id_and_rejects_bool_step() -> None:
    """fee_evidence_lookup_key matches build_evidence_objects location fallback and ignores bool steps."""
    file_hash = "d" * 64
    var_id = management_fee_variable_id(
        entity_ref="fund:location_fallback",
        file_hash=file_hash,
        step=None,
    )
    field: dict[str, Any] = {
        "key": "terms.management_fee",
        "value": "1.50%",
        "source_page": 1,
        "method": "pptx-primary",
        "snippet": "Management fee: 1.50%",
        "confidence": 0.9,
        "step": True,
        "location": {"source_doc_id": "doc_from_location", "source_page": 1},
    }
    lookup_key = fee_evidence_lookup_key(field)
    assert lookup_key == (
        "terms.management_fee",
        "doc_from_location",
        None,
        "Management fee: 1.50%",
    )

    (standalone,) = build_evidence_objects(
        [field],
        document_hashes={"doc_from_location": file_hash},
        fee_variable_ids={lookup_key: var_id},
    )
    assert standalone["fact_ref"] == var_id
    fact = build_management_fee_fact(
        field=field,
        evidence=standalone,
        entity_ref="fund:location_fallback",
        as_of="2026-03-04",
        file_hash=file_hash,
        file_name="deck.pptx",
    )
    assert fact is not None
    assert "step" not in fact
    assert fact["variable_id"] == var_id
    assert fact["evidence"] == standalone


@_NEEDS_EXTRACTION
def test_reference_run_fee_evidence_resolves_from_evidence_refs(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    run_payload = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
    facts_payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    fee_facts = [
        fact
        for fact in facts_payload["facts"]
        if fact["ontology_key"] == "fees.management_fee_rate"
    ]
    assert len(fee_facts) == 1
    (fee_fact,) = fee_facts

    evidence_by_id = _evidence_objects_by_id(output_dir)
    fee_evidence_id = str(fee_fact["evidence"]["evidence_id"])
    assert fee_evidence_id in run_payload["evidence_refs"]
    standalone = evidence_by_id[fee_evidence_id]

    pdf_hash = fee_fact["provenance"]["document"]["source_id"]
    assert standalone["source_id"] == pdf_hash
    assert standalone["fact_ref"] == fee_fact["variable_id"]
    assert standalone["locator"] == fee_fact["evidence"]["locator"]
    assert standalone["excerpt"] == fee_fact["evidence"]["excerpt"]


@_NEEDS_EXTRACTION
def test_document_reorder_preserves_evidence_content_ids(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    first_out = tmp_path / "first"
    run_pipeline(bundle_path, output_dir=first_out)

    bundle_payload = json.loads(bundle_path.read_text(encoding="utf-8"))
    bundle_payload["files"] = list(reversed(bundle_payload["files"]))
    reordered_bundle = bundle_path.parent / "reordered_bundle.json"
    reordered_bundle.write_text(json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8")
    second_out = tmp_path / "second"
    run_pipeline(reordered_bundle, output_dir=second_out)

    def evidence_ids(directory: Path) -> set[str]:
        return {
            str(json.loads(path.read_text(encoding="utf-8"))["evidence_id"])
            for path in directory.glob("evidence-*.json")
        }

    assert evidence_ids(first_out) == evidence_ids(second_out)


def test_run_evidence_refs_are_evidence_ids(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    run_payload = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
    evidence_paths = sorted(output_dir.glob("evidence-*.json"))
    evidence_objects = [json.loads(path.read_text(encoding="utf-8")) for path in evidence_paths]
    evidence_ids = sorted(item["evidence_id"] for item in evidence_objects)

    assert evidence_paths
    assert len(evidence_paths) == len(run_payload["fields"])
    assert run_payload["evidence_refs"] == evidence_ids
    assert all(ref.startswith("evidence:sha256:") for ref in evidence_ids)
    assert all("#page=" not in ref for ref in evidence_ids)

    schema = json.loads(
        Path("docs/contracts/schemas/evidence-object-v1.schema.json").read_text(encoding="utf-8")
    )
    validator = Draft202012Validator(schema)
    for evidence in evidence_objects:
        validator.validate(evidence)

    manifest = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest_evidence = {
        item["name"] for item in manifest["artifacts"] if item.get("kind") == "evidence"
    }
    assert {path.name for path in evidence_paths} <= manifest_evidence


def test_run_contract_validator_rejects_malformed_emitted_evidence(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)
    registry = tmp_path / "registry.json"
    _write_registry(registry)
    args = [
        str(output_dir / "run.json"),
        "--manifest",
        str(output_dir / "manifest.json"),
        "--registry",
        str(registry),
        "--schema-dir",
        "docs/contracts/schemas",
        "--repo",
        "stranske/Inv-Man-Intake",
    ]
    assert validate_run_contract(args) == 0

    evidence_path = next(output_dir.glob("evidence-*.json"))
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    evidence.pop("excerpt")
    evidence_path.write_text(json.dumps(evidence), encoding="utf-8")

    assert validate_run_contract(args) == 1


@pytest.mark.parametrize("document", ["run", "manifest", "registry"])
def test_run_contract_validator_rejects_non_object_cli_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], document: str
) -> None:
    paths = {name: tmp_path / f"{name}.json" for name in ("run", "manifest", "registry")}
    for path in paths.values():
        path.write_text("[]", encoding="utf-8")
    args = [
        str(paths["run"]),
        "--manifest",
        str(paths["manifest"]),
        "--registry",
        str(paths["registry"]),
        "--schema-dir",
        "docs/contracts/schemas",
        "--repo",
        "stranske/Inv-Man-Intake",
    ]
    for name, path in paths.items():
        if name != document:
            path.write_text("{}", encoding="utf-8")

    assert validate_run_contract(args) == 2
    assert "must be an object" in capsys.readouterr().err


@pytest.mark.parametrize("artifacts", [None, {}, [None], ["evidence.json"]])
def test_run_contract_validator_rejects_malformed_manifest_artifacts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], artifacts: object
) -> None:
    run_path = tmp_path / "run.json"
    manifest_path = tmp_path / "manifest.json"
    registry_path = tmp_path / "registry.json"
    run_path.write_text(json.dumps(_valid_envelope()), encoding="utf-8")
    manifest_path.write_text(json.dumps({"artifacts": artifacts}), encoding="utf-8")
    _write_registry(registry_path)

    assert (
        validate_run_contract(
            [
                str(run_path),
                "--manifest",
                str(manifest_path),
                "--registry",
                str(registry_path),
                "--schema-dir",
                "docs/contracts/schemas",
                "--repo",
                "stranske/Inv-Man-Intake",
            ]
        )
        == 2
    )
    assert "manifest artifact" in capsys.readouterr().err


def test_validate_envelope_reports_dangling_evidence_ref() -> None:
    report = _validate(_valid_envelope("evidence:sha256:missing"), [])

    assert any(
        "has no emitted evidence-object/v1 file" in item.message for item in report.violations
    )


def test_validate_envelope_reports_orphan_evidence_object() -> None:
    report = _validate(_valid_envelope(), [_evidence()])

    assert any(
        "is not referenced by the run envelope" in item.message for item in report.violations
    )


def test_validate_envelope_reports_duplicate_evidence_id() -> None:
    evidence_id = "evidence:sha256:duplicate"
    report = _validate(
        _valid_envelope(evidence_id), [_evidence(evidence_id), _evidence(evidence_id)]
    )

    assert any("duplicate emitted evidence_id" in item.message for item in report.violations)


def test_validate_envelope_without_manifest_skips_evidence_resolution() -> None:
    assert _load_emitted_evidence(run_dir=Path("."), manifest=None) is None

    report = _validate(_valid_envelope("evidence:sha256:not-loaded"), None)

    assert report.conformant


def test_validate_envelope_reports_non_string_ref_without_crashing() -> None:
    report = _validate(_valid_envelope(["not", "hashable"]), [])

    assert not report.conformant
    assert any(item.path == "evidence_refs/0" for item in report.violations)
