"""Fixtures for headless run tests that execute the production ingest path."""

from __future__ import annotations

import pytest

from tests.conftest import ensure_extraction_doc_lineage


@pytest.fixture(scope="session", autouse=True)
def _headless_production_extraction_extra() -> None:
    ensure_extraction_doc_lineage()
