"""Pytest runtime configuration shared across the test suite."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


def ensure_extraction_doc_lineage() -> None:
    """Match ``scripts/emit_reference_run.sh``: production PDF ingest needs Doc-Lineage."""

    try:
        import doc_lineage.extract  # noqa: F401
    except ModuleNotFoundError:
        if os.environ.get("CI") == "true":
            subprocess.check_call(
                [sys.executable, "-m", "pip", "install", "-e", ".[extraction-doc-lineage]"],
            )
            import doc_lineage.extract  # noqa: F401
        else:
            pytest.importorskip("doc_lineage.extract")


@pytest.fixture(scope="session", autouse=True)
def _ci_extraction_doc_lineage() -> None:
    """Install Doc-Lineage once per CI session before production PDF ingest tests run."""

    if os.environ.get("CI") != "true":
        return
    ensure_extraction_doc_lineage()


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config: object) -> int:  # pragma: no cover - xdist hook
    """Stabilize CI runs when workflows invoke pytest with ``-n auto``.

    The reusable CI workflow enables xdist automatically. Returning ``1`` keeps
    behavior deterministic while still allowing the workflow to pass ``-n auto``.
    """

    return 1


_V1_SMOKE_FIXTURE_ROOT = Path("tests/fixtures/intake")
_V1_SMOKE_PACKAGE_ID = "pkg_pdf_mixed_001"
_V1_SMOKE_EXPECTED_DOCUMENT_IDS: tuple[str, ...] = (
    "pkg_pdf_mixed_001:doc:0",
    "pkg_pdf_mixed_001:doc:1",
    "pkg_pdf_mixed_001:doc:2",
    "pkg_pdf_mixed_001:doc:3",
)
_HEADLESS_REFERENCE_BUNDLE = _V1_SMOKE_FIXTURE_ROOT / "pdf_primary_mixed_bundle.json"
_HEADLESS_REFERENCE_FILES = (
    "summit_arc_investment_update.pdf",
    "summit_arc_track_record.xlsx",
)
_EXTRACTION_FIXTURE_ROOT = Path("tests/fixtures/extraction")
# Production runs route PDFs to Doc-Lineage, so stage the conforming PDF under
# the bundle's file name; the pseudo-PDF of that name is the smoke-only corpus.
_HEADLESS_REFERENCE_SOURCES = {
    "summit_arc_investment_update.pdf": "summit_arc_investment_update_conforming.pdf",
}


def stage_headless_reference_bundle(tmp_path: Path) -> Path:
    """Lay out bundle JSON beside the document bytes headless ingest expects."""

    bundle_root = tmp_path / "bundle-root"
    bundle_root.mkdir(parents=True, exist_ok=True)
    payload = json.loads(_HEADLESS_REFERENCE_BUNDLE.read_text(encoding="utf-8"))
    payload["files"] = [
        entry for entry in payload["files"] if entry["file_name"] in _HEADLESS_REFERENCE_FILES
    ]
    for file_name in _HEADLESS_REFERENCE_FILES:
        source = _HEADLESS_REFERENCE_SOURCES.get(file_name, file_name)
        shutil.copyfile(_EXTRACTION_FIXTURE_ROOT / source, bundle_root / file_name)
    bundle_path = bundle_root / "reference_bundle.json"
    bundle_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return bundle_path


@pytest.fixture(scope="session")
def v1_smoke_artifacts():
    """Run the v1 intake-to-scoring smoke pipeline once and share its output.

    Both ``tests/test_v1_acceptance_smoke.py`` and the queue contract tests in
    ``tests/queue/test_v1_smoke_state_transition.py`` need the same set of
    pipeline artifacts. Running the pipeline twice in the same session was
    pure cost; this fixture makes them share one execution.
    """

    from inv_man_intake.v1_smoke import run_v1_smoke_pipeline

    return run_v1_smoke_pipeline(
        fixture_root=_V1_SMOKE_FIXTURE_ROOT,
        package_id=_V1_SMOKE_PACKAGE_ID,
        expected_document_ids=_V1_SMOKE_EXPECTED_DOCUMENT_IDS,
    )
