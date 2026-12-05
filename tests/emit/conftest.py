"""Fixtures for emit tests that execute the production ingest path on real PDF bytes."""

from __future__ import annotations

import pytest

from tests.conftest import ensure_extraction_doc_lineage


@pytest.fixture(scope="session")
def production_extraction_extra() -> None:
    """Opt-in: request it only from tests that run production PDF extraction.

    Not autouse, so tests under ``tests/emit`` that read no PDF (source integrity, fact
    builders) still run when ``doc_lineage`` is absent outside CI.
    """

    ensure_extraction_doc_lineage()
