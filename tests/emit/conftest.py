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


@pytest.fixture(scope="session", autouse=True)
def _production_extraction_extra_for_emit() -> None:
    _ensure_extraction_doc_lineage()
