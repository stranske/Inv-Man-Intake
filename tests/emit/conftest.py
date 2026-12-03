"""Fixtures for emit tests that execute the production ingest path on real PDF bytes."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest


def _ensure_extraction_doc_lineage() -> None:
    """Match ``scripts/emit_real_document_run.sh``: production PDF ingest needs Doc-Lineage."""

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


@pytest.fixture(scope="session")
def production_extraction_extra() -> None:
    """Opt-in: request it only from tests that run production PDF extraction.

    Not autouse, so tests under ``tests/emit`` that read no PDF (source integrity, fact
    builders) still run when ``doc_lineage`` is absent outside CI.
    """

    _ensure_extraction_doc_lineage()
