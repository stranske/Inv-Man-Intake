"""Verify the extraction-doc-lineage extra installs a Doc-Lineage build with reference-run."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from importlib.metadata import distribution
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_OLD_DOC_LINEAGE_PIN = "bcfc2ecb1290eda6c119335928cf018c7b78734b"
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


def test_doc_lineage_old_pin_deliberate_break_lacks_reference_run(tmp_path: Path) -> None:
    """The 2026-09-22 pin has no ``doc_lineage.emit.reference_run`` module."""

    target = tmp_path / "old-pin-site"
    requirement = (
        f"doc-lineage[ocr] @ git+https://github.com/stranske/Doc-Lineage.git@{_OLD_DOC_LINEAGE_PIN}"
    )
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "-q", "--target", str(target), requirement],
    )
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys\n"
                f"sys.path.insert(0, {str(target)!r})\n"
                "import doc_lineage.emit.reference_run  # noqa: F401\n"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    combined = f"{probe.stdout}\n{probe.stderr}"
    assert probe.returncode != 0, combined
    expected_error = "ModuleNotFoundError: No module named 'doc_lineage.emit.reference_run'"
    assert expected_error in combined, combined


def test_extra_installs_doc_lineage_with_reference_run(
    production_extraction_extra: None,
) -> None:
    import doc_lineage.emit.reference_run as reference_run
    from doc_lineage import cli

    if os.environ.get("CI") == "true":
        direct_url = distribution("doc-lineage").read_text("direct_url.json")
        assert direct_url is not None, "Doc-Lineage must be installed from the pinned Git URL"
        origin = json.loads(direct_url)
        assert origin["url"] == "https://github.com/stranske/Doc-Lineage.git"
        assert origin["vcs_info"]["commit_id"] == _doc_lineage_git_pin()

    assert callable(reference_run.emit_reference_run)

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["reference-run", "--help"])
    assert exc_info.value.code == 0
