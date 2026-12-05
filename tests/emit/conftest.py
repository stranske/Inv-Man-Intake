"""Fixtures for emit tests that execute the production ingest path on real PDF bytes."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest


def _clear_doc_lineage_modules() -> None:
    for name in list(sys.modules):
        if name == "doc_lineage" or name.startswith("doc_lineage."):
            del sys.modules[name]


def _ensure_extraction_doc_lineage() -> None:
    """Match ``scripts/emit_real_document_run.sh``: production PDF ingest needs Doc-Lineage."""

    def _ready() -> bool:
        try:
            import doc_lineage.extract  # noqa: F401
            import doc_lineage.emit.reference_run  # noqa: F401
        except (ModuleNotFoundError, ImportError):
            return False
        return True

    if _ready():
        return
    if os.environ.get("CI") == "true":
        subprocess.check_call(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--force-reinstall",
                "-e",
                ".[extraction-doc-lineage]",
            ],
        )
        _clear_doc_lineage_modules()
        if not _ready():
            raise RuntimeError(
                "extraction-doc-lineage extra is missing doc_lineage.extract or "
                "doc_lineage.emit.reference_run after install",
            )
        return
    pytest.importorskip("doc_lineage.extract")
    pytest.importorskip("doc_lineage.emit.reference_run")


@pytest.fixture(scope="session")
def production_extraction_extra() -> None:
    """Opt-in: request it only from tests that run production PDF extraction.

    Not autouse, so tests under ``tests/emit`` that read no PDF (source integrity, fact
    builders) still run when ``doc_lineage`` is absent outside CI.
    """

    _ensure_extraction_doc_lineage()
