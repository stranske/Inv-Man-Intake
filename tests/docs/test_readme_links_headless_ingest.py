"""Ensure README documents headless ingest runbook and intake contract links."""

from __future__ import annotations

import re
from pathlib import Path

README_PATH = Path("README.md")
HEADLESS_RUNBOOK = "docs/runbooks/headless_ingest.md"
INTAKE_CONTRACT = "docs/contracts/intake_contract.md"
FIXTURE_CATALOG = "docs/runbooks/intake_fixture_catalog.md"


def test_readme_links_headless_ingest_runbook() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    text = (repo_root / README_PATH).read_text(encoding="utf-8")
    assert "inv-man-ingest" in text, "README must document the inv-man-ingest console command"
    assert re.search(
        rf"\]\({re.escape(HEADLESS_RUNBOOK)}\)",
        text,
    ), f"README must include a markdown link to {HEADLESS_RUNBOOK}"
    assert INTAKE_CONTRACT in text, f"README must mention bundle contract path {INTAKE_CONTRACT}"
    assert re.search(
        rf"\]\({re.escape(FIXTURE_CATALOG)}\)",
        text,
    ), f"README must include a markdown link to {FIXTURE_CATALOG}"
