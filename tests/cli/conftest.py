"""Shared fixtures for headless CLI ingest tests."""

from __future__ import annotations

import pytest
from tests.conftest import ensure_extraction_doc_lineage

# CLI tests that never run production PDF extraction (audit helpers, arg parsing, …).
_DOC_LINEAGE_FIXTURE_OPTIONAL = frozenset(
    {
        "test_ingest_entrypoint_returns_nonzero_for_missing_bundle",
        "test_production_smoke_audit_inventories_reachable_smoke_mode_branches",
        "test_smoke_branch_inventory_rejects_unreviewed_conditionals",
        "test_audit_test_evidence_rejects_missing_or_partial_citations",
        "test_audit_test_evidence_accepts_exact_names_with_punctuation",
        "test_audit_scoring_evidence_requires_both_owner_modules",
        "test_production_smoke_audit_classifies_boundaries_with_existing_tests",
        "test_ingest_performance_smoke_retains_fixture_returns",
        "test_ingest_durable_options_must_be_given_together",
    }
)


@pytest.fixture(scope="session")
def _headless_production_extraction_extra() -> None:
    ensure_extraction_doc_lineage()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Attach Doc-Lineage setup only to ingest tests that exercise PDF extraction."""

    marker = pytest.mark.usefixtures("_headless_production_extraction_extra")
    for item in items:
        base_name = item.originalname or item.name.split("[", 1)[0]
        if base_name in _DOC_LINEAGE_FIXTURE_OPTIONAL:
            continue
        item.add_marker(marker)
