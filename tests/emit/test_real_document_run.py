"""Acceptance tests for fee extraction from the New Jersey investment memo."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from inv_man_intake.run import run_pipeline

_FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "real_documents"


def test_nj_bpea_ix_memo_gives_one_fee_fact(tmp_path: Path) -> None:
    (source,) = json.loads((_FIXTURE_ROOT / "SOURCES.json").read_text(encoding="utf-8"))
    bundle_path = tmp_path / "nj_bpea_ix_bundle.json"
    shutil.copyfile(_FIXTURE_ROOT / bundle_path.name, bundle_path)
    shutil.copyfile(_FIXTURE_ROOT / source["file"], tmp_path / source["file"])

    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    payload = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
    fee_facts = [
        fact for fact in payload["facts"] if fact["ontology_key"] == "fees.management_fee_rate"
    ]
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
    assert fact["document_id"] == f"document:{source['sha256']}"


def test_committed_real_document_matches_sources() -> None:
    (source,) = json.loads((_FIXTURE_ROOT / "SOURCES.json").read_text(encoding="utf-8"))
    content = (_FIXTURE_ROOT / source["file"]).read_bytes()

    assert len(content) == source["bytes"]
    assert hashlib.sha256(content).hexdigest() == source["sha256"]
