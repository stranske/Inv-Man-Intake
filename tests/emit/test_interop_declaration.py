"""Tests for the interoperability producer declaration and expected-pages fixture."""

from __future__ import annotations

import json
import os
from pathlib import Path

from pypdf import PdfReader

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PRODUCER_PATH = _REPO_ROOT / "interop" / "producer.json"
_EXPECTED_PAGES_PATH = _REPO_ROOT / "interop" / "expected_pages.json"
_SOURCE_PDF_PATH = (
    _REPO_ROOT / "tests" / "fixtures" / "extraction" / "summit_arc_investment_update_conforming.pdf"
)
_EXPECTED_SCRIPT = "scripts/emit_reference_run.sh"
_EXPECTED_TEXT_BY_ONTOLOGY_KEY = {
    "fees.management_fee_rate": "1.25%",
}


def test_expected_pages_match_the_source_pdf_text() -> None:
    """Each declared expected page must carry the source PDF text for that fact."""

    assert _EXPECTED_PAGES_PATH.is_file(), f"missing {_EXPECTED_PAGES_PATH}"
    payload = json.loads(_EXPECTED_PAGES_PATH.read_text(encoding="utf-8"))
    assert payload.get("schema_version") == "interop-expected-pages/v1"

    facts = payload.get("facts")
    assert isinstance(facts, list) and facts, "expected_pages.json must list at least one fact"

    reader = PdfReader(str(_SOURCE_PDF_PATH))
    for entry in facts:
        assert isinstance(entry, dict)
        ontology_key = entry.get("ontology_key")
        assert (
            ontology_key in _EXPECTED_TEXT_BY_ONTOLOGY_KEY
        ), f"unexpected ontology_key {ontology_key!r} in {_EXPECTED_PAGES_PATH}"
        page_index = entry.get("page_index")
        assert isinstance(page_index, int) and not isinstance(page_index, bool)
        assert (
            0 <= page_index < len(reader.pages)
        ), f"page_index {page_index} out of range for {len(reader.pages)} PDF pages"
        page_text = reader.pages[page_index].extract_text() or ""
        expected_text = _EXPECTED_TEXT_BY_ONTOLOGY_KEY[ontology_key]
        assert expected_text in page_text, (
            f"expected {expected_text!r} on page index {page_index} for {ontology_key}, "
            f"got {page_text!r}"
        )


def test_producer_declaration_runs_the_reference_run_script() -> None:
    """interop/producer.json must invoke the executable reference-run script within 120s."""

    assert _PRODUCER_PATH.is_file(), f"missing {_PRODUCER_PATH}"
    payload = json.loads(_PRODUCER_PATH.read_text(encoding="utf-8"))
    assert payload.get("schema_version") == "interop-producer/v1"
    assert payload.get("repo") == "stranske/Inv-Man-Intake"
    assert payload.get("expected_pages") == "interop/expected_pages.json"
    assert (_REPO_ROOT / payload["expected_pages"]).is_file()

    reference_run = payload.get("reference_run")
    assert isinstance(reference_run, dict)

    command = reference_run.get("command")
    assert isinstance(command, list) and command
    assert all(isinstance(part, str) for part in command)
    assert _EXPECTED_SCRIPT in command
    assert any("{output}" in part for part in command)

    script_path = _REPO_ROOT / _EXPECTED_SCRIPT
    assert script_path.is_file(), f"missing {script_path}"
    assert os.access(script_path, os.X_OK), f"{script_path} must be executable"

    timeout_seconds = reference_run.get("timeout_seconds")
    assert isinstance(timeout_seconds, int) and not isinstance(timeout_seconds, bool)
    assert 1 <= timeout_seconds <= 120
