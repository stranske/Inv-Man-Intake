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
        rf"\]\({re.escape(FIXTURE_CATALOG)}\)",
        text,
    ), f"README must include a markdown link to {FIXTURE_CATALOG}"
