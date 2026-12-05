"""Verify the extraction-doc-lineage extra installs a Doc-Lineage build with reference-run."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DOC_LINEAGE_GIT_PIN_RE = re.compile(
    r"Doc-Lineage\.git@([0-9a-f]{40})",
)


def _doc_lineage_git_pin() -> str:
    pyproject = (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = _DOC_LINEAGE_GIT_PIN_RE.search(pyproject)
    assert match is not None, "pyproject.toml must pin stranske/Doc-Lineage to a git commit"
    return match.group(1)


def test_manager_mosaic_runner_requirements_resolves_without_conflicting_url(
    tmp_path: Path,
) -> None:
    """Measure for Manager-Mosaic runner-requirements: aligned doc-lineage git URLs must resolve."""

    pin = _doc_lineage_git_pin()
    repo_uri = _REPO_ROOT.resolve().as_uri()
    requirements = tmp_path / "runner-requirements.txt"
    requirements.write_text(
        "\n".join(
            (
                f"doc-lineage[ocr] @ git+https://github.com/stranske/Doc-Lineage.git@{pin}",
                f"inv-man-intake[extraction-doc-lineage] @ {repo_uri}",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--dry-run", "-r", str(requirements)],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = f"{completed.stdout}\n{completed.stderr}".lower()
    assert completed.returncode == 0, combined
    assert "conflicting" not in combined


def test_extra_installs_doc_lineage_with_reference_run(
    production_extraction_extra: None,
) -> None:
    import doc_lineage.emit.reference_run as reference_run
    from doc_lineage import cli

    assert callable(reference_run.emit_reference_run)

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["reference-run", "--help"])
    assert exc_info.value.code == 0
