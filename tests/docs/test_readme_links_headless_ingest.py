"""Ensure README documents headless ingest runbook and intake contract links."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

README_PATH = Path("README.md")
HEADLESS_RUNBOOK = "docs/runbooks/headless_ingest.md"
INTAKE_CONTRACT = "docs/contracts/intake_contract.md"
FIXTURE_CATALOG = "docs/runbooks/intake_fixture_catalog.md"


def assert_readme_headless_ingest_docs(text: str) -> None:
    """Shared assertions for README headless ingest documentation."""
    assert "inv-man-ingest" in text, "README must document the inv-man-ingest console command"
    runbook_links = re.findall(rf"\]\({re.escape(HEADLESS_RUNBOOK)}\)", text)
    assert (
        len(runbook_links) >= 2
    ), f"README must link to {HEADLESS_RUNBOOK} from Headless ingest and Key Commands"
    contract_mentions = text.count(INTAKE_CONTRACT)
    assert contract_mentions >= 2, (
        f"README must mention bundle contract path {INTAKE_CONTRACT} in Headless ingest "
        "and Key Commands"
    )
    assert re.search(
        rf"\]\({re.escape(INTAKE_CONTRACT)}\)",
        text,
    ), f"README must include a markdown link to {INTAKE_CONTRACT}"
    assert re.search(
        rf"\]\({re.escape(FIXTURE_CATALOG)}\)",
        text,
    ), f"README must include a markdown link to {FIXTURE_CATALOG}"


def test_readme_links_headless_ingest_runbook() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    text = (repo_root / README_PATH).read_text(encoding="utf-8")
    assert re.search(
        rf"\]\({re.escape(HEADLESS_RUNBOOK)}\)",
        text,
    ), f"README must contain a markdown link to {HEADLESS_RUNBOOK}"
    assert (
        INTAKE_CONTRACT in text
    ), f"README must mention bundle intake contract path {INTAKE_CONTRACT}"
    assert_readme_headless_ingest_docs(text)


def test_readme_links_headless_ingest_deliberate_break_strips_runbook_links() -> None:
    """Issue #1202 gate: removing runbook/contract links must fail the README doc test."""
    repo_root = Path(__file__).resolve().parents[2]
    text = (repo_root / README_PATH).read_text(encoding="utf-8")
    stripped = re.sub(rf"\]\({re.escape(HEADLESS_RUNBOOK)}\)", "](docs/runbooks/removed.md)", text)
    stripped = re.sub(
        rf"\]\({re.escape(INTAKE_CONTRACT)}\)",
        "](docs/contracts/removed_contract.md)",
        stripped,
    )
    stripped = stripped.replace(INTAKE_CONTRACT, "docs/contracts/removed_contract.md")
    with pytest.raises(AssertionError, match=HEADLESS_RUNBOOK):
        assert_readme_headless_ingest_docs(stripped)
