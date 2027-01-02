"""Coverage for persisting accepted intake bundles into the core registry."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from inv_man_intake.data.repository import CoreRepository
from inv_man_intake.intake.integration import register_intake_bundle, register_intake_bundle_file
from inv_man_intake.intake.service import IngestionService
from inv_man_intake.storage.document_store import DocumentVersionRecord, InMemoryDocumentStore

_FIXTURE_ROOT = Path("tests/fixtures/intake")


def _registry() -> tuple[CoreRepository, InMemoryDocumentStore]:
    connection = sqlite3.connect(":memory:")
    repository = CoreRepository(connection)
    repository.ensure_core_schema()
    return repository, InMemoryDocumentStore()


def test_mixed_bundle_persists_firm_fund_documents_and_versions() -> None:
    service = IngestionService()
    repository, store = _registry()

    result = register_intake_bundle_file(
        _FIXTURE_ROOT / "pdf_primary_mixed_bundle.json",
        service,
        core_repository=repository,
        document_store=store,
    )

    assert result.accepted is True
    assert result.package_id == "pkg_pdf_mixed_001"
    assert len(result.persisted_documents) == 4

    firm = repository.get_firm("firm_summit_arc_advisors")
    fund = repository.get_fund("fund_summit_arc_special_situations")
    assert firm is not None
    assert firm.legal_name == "Summit Arc Advisors"
    assert fund is not None
    assert fund.firm_id == firm.firm_id
    assert fund.fund_name == "Summit Arc Special Situations"

    record = service.get_record("pkg_pdf_mixed_001")
    for document_id, version in zip(record.document_ids, result.persisted_documents, strict=True):
        document = repository.get_document(document_id)
        assert document is not None
        assert document.fund_id == "fund_summit_arc_special_situations"
        assert document.file_hash == version.file_hash
        assert document.received_at == "2026-03-04T08:20:00+00:00"
        assert document.version_date == "2026-03-04"
        assert document.source_channel == "internal_forward"
        assert store.exists(f"{document.fund_id}/{document.document_id}", version.version_id)


def test_duplicate_package_id_does_not_write_additional_versions() -> None:
    service = IngestionService()
    repository, store = _registry()

    first = register_intake_bundle_file(
        _FIXTURE_ROOT / "pdf_primary_bundle.json",
        service,
        core_repository=repository,
        document_store=store,
    )
    second = register_intake_bundle_file(
        _FIXTURE_ROOT / "pdf_primary_bundle.json",
        service,
        core_repository=repository,
        document_store=store,
    )

    assert first.accepted is True
    assert second.accepted is False
    assert second.errors[0].code == "duplicate_package_id"
    document_id = service.get_record("pkg_pdf_primary_001").document_ids[0]
    document = repository.get_document(document_id)
    assert document is not None
    assert len(store.list_versions(f"{document.fund_id}/{document_id}")) == 1


def test_intake_source_ref_and_page_hint_survive_reopen_and_reordered_replay(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "registry.sqlite"

    def _registry_on_disk() -> tuple[sqlite3.Connection, CoreRepository, InMemoryDocumentStore]:
        connection = sqlite3.connect(db_path)
        repository = CoreRepository(connection)
        repository.ensure_core_schema()
        return connection, repository, InMemoryDocumentStore()

    def _two_file_bundle(*, package_id: str, files: list[dict[str, object]]) -> Path:
        path = tmp_path / f"{package_id}.json"
        path.write_text(
            json.dumps(
                {
                    "package_id": package_id,
                    "metadata": {
                        "firm_id": "firm_lineage",
                        "fund_id": "fund_lineage",
                        "firm_name": "Lineage Firm",
                        "fund_name": "Lineage Fund",
                        "received_at": "2026-03-10T09:00:00Z",
                        "source_channel": "portal_upload",
                    },
                    "files": files,
                }
            ),
            encoding="utf-8",
        )
        return path

    pdf_id = "lineage_pdf_doc"
    xlsx_id = "lineage_xlsx_doc"
    ordered_files = [
        {
            "file_name": "summit_arc_investment_update.pdf",
            "role": "investment_deck",
            "source_ref": "portal:upload-2001",
            "received_page_hint": 3,
            "document_id": pdf_id,
        },
        {
            "file_name": "summit_arc_track_record.xlsx",
            "role": "performance_track_record",
            "source_ref": "portal:upload-2002",
            "received_page_hint": 9,
            "document_id": xlsx_id,
        },
    ]
    reordered_files = list(reversed(ordered_files))

    service = IngestionService()
    connection, repository, store = _registry_on_disk()
    first_path = _two_file_bundle(package_id="pkg_lineage_001", files=ordered_files)
    first = register_intake_bundle_file(
        first_path,
        service,
        core_repository=repository,
        document_store=store,
    )
    assert first.accepted is True
    assert service.get_record("pkg_lineage_001").document_ids == (pdf_id, xlsx_id)

    connection.close()

    reopened = sqlite3.connect(db_path)
    repo_after_reopen = CoreRepository(reopened)
    repo_after_reopen.ensure_core_schema()
    pdf_doc = repo_after_reopen.get_document(pdf_id)
    xlsx_doc = repo_after_reopen.get_document(xlsx_id)
    assert pdf_doc is not None and xlsx_doc is not None
    assert pdf_doc.source_ref == "portal:upload-2001"
    assert pdf_doc.received_page_hint == 3
    assert xlsx_doc.source_ref == "portal:upload-2002"
    assert xlsx_doc.received_page_hint == 9

    replay_service = IngestionService()
    replay_store = InMemoryDocumentStore()
    replay_path = _two_file_bundle(package_id="pkg_lineage_001", files=reordered_files)
    replay = register_intake_bundle_file(
        replay_path,
        replay_service,
        core_repository=repo_after_reopen,
        document_store=replay_store,
    )
    assert replay.accepted is True
    assert set(replay_service.get_record("pkg_lineage_001").document_ids) == {pdf_id, xlsx_id}

    pdf_after = repo_after_reopen.get_document(pdf_id)
    xlsx_after = repo_after_reopen.get_document(xlsx_id)
    assert pdf_after is not None and xlsx_after is not None
    assert pdf_after.source_ref == "portal:upload-2001"
    assert pdf_after.received_page_hint == 3
    assert xlsx_after.source_ref == "portal:upload-2002"
    assert xlsx_after.received_page_hint == 9
    reopened.close()


def test_registry_loads_documents_without_optional_intake_provenance_fields(
    tmp_path: Path,
) -> None:
    bundle_path = tmp_path / "sparse_provenance.json"
    bundle_path.write_text(
        json.dumps(
            {
                "package_id": "pkg_sparse_provenance",
                "metadata": {
                    "firm_name": "Sparse Firm",
                    "fund_name": "Sparse Fund",
                    "received_at": "2026-03-01T09:00:00Z",
                    "source_channel": "email",
                },
                "files": [
                    {
                        "file_name": "north_ridge_q1_update.pdf",
                        "role": "investment_deck",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    service = IngestionService()
    repository, store = _registry()

    result = register_intake_bundle_file(
        bundle_path,
        service,
        core_repository=repository,
        document_store=store,
    )
    assert result.accepted is True
    document_id = service.get_record("pkg_sparse_provenance").document_ids[0]
    document = repository.get_document(document_id)
    assert document is not None
    assert document.source_ref is None
    assert document.received_page_hint is None


def test_document_lineage_preserved_when_later_registration_omits_optional_fields(
    tmp_path: Path,
) -> None:
    stable_content = b"stable document bytes for lineage preservation"

    def _stable_content(_entry: dict[str, object], _package_id: str) -> bytes:
        return stable_content

    def _bundle(
        *,
        package_id: str,
        include_lineage: bool,
    ) -> Path:
        file_entry: dict[str, object] = {
            "file_name": "deck.pdf",
            "role": "investment_deck",
            "document_id": "lineage_doc_id",
        }
        if include_lineage:
            file_entry["source_ref"] = "portal:upload-2001"
            file_entry["received_page_hint"] = 3
        path = tmp_path / f"{package_id}.json"
        path.write_text(
            json.dumps(
                {
                    "package_id": package_id,
                    "metadata": {
                        "firm_id": "firm_lineage_preserve",
                        "fund_id": "fund_lineage_preserve",
                        "firm_name": "Lineage Preserve Firm",
                        "fund_name": "Lineage Preserve Fund",
                        "received_at": "2026-03-01T09:00:00Z",
                        "source_channel": "email",
                    },
                    "files": [file_entry],
                }
            ),
            encoding="utf-8",
        )
        return path

    service = IngestionService()
    repository, store = _registry()

    first = register_intake_bundle_file(
        _bundle(package_id="pkg_lineage_first", include_lineage=True),
        service,
        core_repository=repository,
        document_store=store,
        content_resolver=_stable_content,
    )
    assert first.accepted is True

    second = register_intake_bundle_file(
        _bundle(package_id="pkg_lineage_second", include_lineage=False),
        IngestionService(),
        core_repository=repository,
        document_store=store,
        content_resolver=_stable_content,
    )
    assert second.accepted is True

    document = repository.get_document("lineage_doc_id")
    assert document is not None
    assert document.source_ref == "portal:upload-2001"
    assert document.received_page_hint == 3


@pytest.mark.parametrize("bad_hint", ["9", 9.0, 0, -4, True])
def test_invalid_received_page_hint_rejected(tmp_path: Path, bad_hint: object) -> None:
    bundle_path = tmp_path / "bad_hint.json"
    bundle_path.write_text(
        json.dumps(
            {
                "package_id": "pkg_bad_hint",
                "metadata": {
                    "firm_name": "Hint Firm",
                    "fund_name": "Hint Fund",
                    "received_at": "2026-03-01T09:00:00Z",
                    "source_channel": "email",
                },
                "files": [
                    {
                        "file_name": "deck.pdf",
                        "role": "investment_deck",
                        "received_page_hint": bad_hint,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    repository, store = _registry()
    with pytest.raises(ValueError, match="received_page_hint must be a positive integer"):
        register_intake_bundle_file(
            bundle_path,
            IngestionService(),
            core_repository=repository,
            document_store=store,
        )


def test_re_registering_identical_bytes_returns_prior_version_record() -> None:
    service = IngestionService()
    repository, store = _registry()

    first = register_intake_bundle_file(
        _FIXTURE_ROOT / "pdf_primary_bundle.json",
        service,
        core_repository=repository,
        document_store=store,
    )
    repeated = store.put(
        document_key="fund_north_ridge_opportunities_i/pkg_pdf_primary_001:doc:0",
        file_name="north_ridge_q1_update.pdf",
        content=b"pkg_pdf_primary_001\nnorth_ridge_q1_update.pdf\nemail:msg-1001\n",
        received_at="2026-03-01T09:00:00Z",
    )

    assert first.persisted_documents[0] == repeated
    assert (
        len(store.list_versions("fund_north_ridge_opportunities_i/pkg_pdf_primary_001:doc:0")) == 1
    )


def test_core_document_versions_sort_deterministically_for_intake_rows(tmp_path: Path) -> None:
    service = IngestionService()
    repository, store = _registry()

    early = tmp_path / "early.json"
    late = tmp_path / "late.json"
    _write_bundle(early, package_id="pkg_order_early", received_at="2026-03-01T09:00:00Z")
    _write_bundle(late, package_id="pkg_order_late", received_at="2026-03-02T09:00:00Z")

    for path in (late, early):
        register_intake_bundle_file(
            path,
            service,
            core_repository=repository,
            document_store=store,
        )

    versions = repository.list_document_versions(
        "fund_order_fund",
        "order_deck.pdf",
    )

    assert [version.document_id for version in versions] == [
        "pkg_order_early:doc:0",
        "pkg_order_late:doc:0",
    ]


def test_fund_strategy_and_asset_class_are_preserved_when_omitted(tmp_path: Path) -> None:
    service = IngestionService()
    repository, store = _registry()

    full_bundle = tmp_path / "full.json"
    sparse_bundle = tmp_path / "sparse.json"
    full_bundle.write_text(
        json.dumps(
            {
                "package_id": "pkg_full_001",
                "metadata": {
                    "firm_id": "firm_curated",
                    "fund_id": "fund_curated",
                    "firm_name": "Curated Firm",
                    "fund_name": "Curated Fund",
                    "strategy": "Long/Short Equity",
                    "asset_class": "equity",
                    "received_at": "2026-03-01T09:00:00Z",
                    "source_channel": "email",
                },
                "files": [
                    {
                        "file_name": "curated_q1.pdf",
                        "role": "investment_deck",
                        "source_ref": "email:pkg_full_001",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    sparse_bundle.write_text(
        json.dumps(
            {
                "package_id": "pkg_sparse_001",
                "metadata": {
                    "firm_id": "firm_curated",
                    "fund_id": "fund_curated",
                    "firm_name": "Curated Firm",
                    "fund_name": "Curated Fund",
                    "received_at": "2026-03-02T09:00:00Z",
                    "source_channel": "email",
                },
                "files": [
                    {
                        "file_name": "curated_q2.pdf",
                        "role": "investment_deck",
                        "source_ref": "email:pkg_sparse_001",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    register_intake_bundle_file(
        full_bundle,
        service,
        core_repository=repository,
        document_store=store,
    )
    register_intake_bundle_file(
        sparse_bundle,
        service,
        core_repository=repository,
        document_store=store,
    )

    fund = repository.get_fund("fund_curated")
    assert fund is not None
    assert fund.strategy == "Long/Short Equity"
    assert fund.asset_class == "equity"


def test_document_id_collision_with_different_content_raises(tmp_path: Path) -> None:
    repository, store = _registry()

    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    first.write_text(
        json.dumps(
            {
                "package_id": "pkg_collision_a",
                "metadata": {
                    "firm_id": "firm_collision",
                    "fund_id": "fund_collision",
                    "firm_name": "Collision Firm",
                    "fund_name": "Collision Fund",
                    "received_at": "2026-03-01T09:00:00Z",
                    "source_channel": "email",
                },
                "files": [
                    {
                        "file_name": "deck.pdf",
                        "role": "investment_deck",
                        "source_ref": "email:pkg_collision_a",
                        "document_id": "shared_doc_id",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    second.write_text(
        json.dumps(
            {
                "package_id": "pkg_collision_b",
                "metadata": {
                    "firm_id": "firm_collision",
                    "fund_id": "fund_collision",
                    "firm_name": "Collision Firm",
                    "fund_name": "Collision Fund",
                    "received_at": "2026-03-02T09:00:00Z",
                    "source_channel": "email",
                },
                "files": [
                    {
                        "file_name": "deck-changed.pdf",
                        "role": "investment_deck",
                        "source_ref": "email:pkg_collision_b",
                        "document_id": "shared_doc_id",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    first_result = register_intake_bundle_file(
        first,
        IngestionService(),
        core_repository=repository,
        document_store=store,
    )
    assert first_result.accepted is True

    with pytest.raises(ValueError, match="document_id='shared_doc_id' collision"):
        register_intake_bundle_file(
            second,
            IngestionService(),
            core_repository=repository,
            document_store=store,
        )


def test_document_id_collision_with_different_source_channel_raises(tmp_path: Path) -> None:
    repository, store = _registry()

    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    bundle = {
        "metadata": {
            "firm_id": "firm_source_collision",
            "fund_id": "fund_source_collision",
            "firm_name": "Source Collision Firm",
            "fund_name": "Source Collision Fund",
            "received_at": "2026-03-01T09:00:00Z",
            "source_channel": "email",
        },
        "files": [
            {
                "file_name": "deck.pdf",
                "role": "investment_deck",
                "source_ref": "shared:deck",
                "document_id": "source_shared_doc_id",
            }
        ],
    }
    first.write_text(json.dumps({"package_id": "pkg_source_a", **bundle}), encoding="utf-8")
    second_bundle = {
        **bundle,
        "metadata": {
            **bundle["metadata"],
            "received_at": "2026-03-02T09:00:00Z",
            "source_channel": "portal_upload",
        },
    }
    second.write_text(json.dumps({"package_id": "pkg_source_b", **second_bundle}), encoding="utf-8")

    first_result = register_intake_bundle_file(
        first,
        IngestionService(),
        core_repository=repository,
        document_store=store,
        content_resolver=lambda _entry, _package_id: b"same deck bytes",
    )
    assert first_result.accepted is True
    original = repository.get_document("source_shared_doc_id")
    assert original is not None
    assert original.source_channel == "email"

    with pytest.raises(
        ValueError,
        match=(
            "document_id='source_shared_doc_id' collision: source_channel='email'->'portal_upload'"
        ),
    ):
        register_intake_bundle_file(
            second,
            IngestionService(),
            core_repository=repository,
            document_store=store,
            content_resolver=lambda _entry, _package_id: b"same deck bytes",
        )

    preserved = repository.get_document("source_shared_doc_id")
    assert preserved == original


def test_invalid_version_date_falls_back_to_received_at(tmp_path: Path) -> None:
    service = IngestionService()
    repository, store = _registry()

    bundle_path = tmp_path / "bad_version.json"
    bundle_path.write_text(
        json.dumps(
            {
                "package_id": "pkg_bad_version",
                "metadata": {
                    "firm_id": "firm_bad_version",
                    "fund_id": "fund_bad_version",
                    "firm_name": "Bad Version Firm",
                    "fund_name": "Bad Version Fund",
                    "received_at": "2026-04-15T09:00:00Z",
                    "source_channel": "email",
                    "version_date": "not-a-date",
                },
                "files": [
                    {
                        "file_name": "report.pdf",
                        "role": "investment_deck",
                        "source_ref": "email:pkg_bad_version",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    result = register_intake_bundle_file(
        bundle_path,
        service,
        core_repository=repository,
        document_store=store,
    )

    assert result.accepted is True
    document_id = service.get_record("pkg_bad_version").document_ids[0]
    document = repository.get_document(document_id)
    assert document is not None
    assert document.version_date == "2026-04-15"


def _write_bundle(path: Path, *, package_id: str, received_at: str) -> None:
    path.write_text(
        json.dumps(
            {
                "package_id": package_id,
                "metadata": {
                    "firm_name": "Order Firm",
                    "fund_name": "Order Fund",
                    "received_at": received_at,
                    "source_channel": "email",
                },
                "files": [
                    {
                        "file_name": "order_deck.pdf",
                        "role": "investment_deck",
                        "source_ref": f"email:{package_id}",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def test_rejected_reingest_leaves_document_store_unchanged(tmp_path: Path) -> None:
    """A rejected re-ingest (different content, same document_id) must not leave an orphan version
    in the document store: provenance is validated before the store write (#697)."""
    repository, store = _registry()

    def _bundle(package_id: str, file_name: str, received_at: str) -> dict[str, object]:
        return {
            "package_id": package_id,
            "metadata": {
                "firm_id": "firm_atomic",
                "fund_id": "fund_atomic",
                "firm_name": "Atomic Firm",
                "fund_name": "Atomic Fund",
                "received_at": received_at,
                "source_channel": "email",
            },
            "files": [
                {
                    "file_name": file_name,
                    "role": "investment_deck",
                    "source_ref": f"email:{package_id}",
                    "document_id": "atomic_doc_id",
                }
            ],
        }

    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    first.write_text(
        json.dumps(_bundle("pkg_atomic_a", "deck.pdf", "2026-03-01T09:00:00Z")), encoding="utf-8"
    )
    second.write_text(
        json.dumps(_bundle("pkg_atomic_b", "deck-changed.pdf", "2026-03-02T09:00:00Z")),
        encoding="utf-8",
    )

    first_result = register_intake_bundle_file(
        first, IngestionService(), core_repository=repository, document_store=store
    )
    assert first_result.accepted is True
    document_key = "fund_atomic/atomic_doc_id"
    assert len(store.list_versions(document_key)) == 1

    with pytest.raises(ValueError, match="document_id='atomic_doc_id' collision"):
        register_intake_bundle_file(
            second, IngestionService(), core_repository=repository, document_store=store
        )

    # No orphan version may be left by the rejected re-ingest.
    assert len(store.list_versions(document_key)) == 1


def _lineage_bundle(package_id: str, *files: dict[str, object]) -> dict[str, Any]:
    return {
        "package_id": package_id,
        "metadata": {
            "firm_id": "firm_lineage_race",
            "fund_id": "fund_lineage_race",
            "firm_name": "Lineage Race Firm",
            "fund_name": "Lineage Race Fund",
            "received_at": "2026-03-01T09:00:00Z",
            "source_channel": "email",
        },
        "files": [{"role": "investment_deck", **entry} for entry in files],
    }


def test_overlapping_registration_cannot_replace_committed_lineage(tmp_path: Path) -> None:
    """A registration that commits while another resolves content keeps its lineage (#1299)."""
    db_path = tmp_path / "registry.sqlite"
    store = InMemoryDocumentStore()
    outer_connection = sqlite3.connect(db_path)
    inner_connection = sqlite3.connect(db_path)
    try:
        outer = CoreRepository(outer_connection)
        inner = CoreRepository(inner_connection)
        entry: dict[str, object] = {"file_name": "deck.pdf", "document_id": "legacy_doc"}

        def _content(_entry: dict[str, object], _package_id: str) -> bytes:
            return b"same deck bytes"

        legacy = register_intake_bundle(
            _lineage_bundle("pkg_legacy", entry), IngestionService(), outer, store, _content
        )
        assert legacy.accepted is True

        def _content_after_rival_commits(_entry: dict[str, object], _package_id: str) -> bytes:
            rival = register_intake_bundle(
                _lineage_bundle(
                    "pkg_rival", {**entry, "source_ref": "email:rival", "received_page_hint": 3}
                ),
                IngestionService(),
                inner,
                store,
                _content,
            )
            assert rival.accepted is True
            return b"same deck bytes"

        with pytest.raises(ValueError, match="document_id='legacy_doc' collision: source_ref"):
            register_intake_bundle(
                _lineage_bundle(
                    "pkg_late", {**entry, "source_ref": "email:late", "received_page_hint": 9}
                ),
                IngestionService(),
                outer,
                store,
                _content_after_rival_commits,
            )

        document = outer.get_document("legacy_doc")
        assert document is not None
        assert (document.source_ref, document.received_page_hint) == ("email:rival", 3)
    finally:
        inner_connection.close()
        outer_connection.close()


def test_conflict_on_later_file_rolls_back_package_and_allows_retry() -> None:
    """A rejected package leaves no document, version or service record behind (#1299)."""
    repository, store = _registry()
    service = IngestionService()
    first_file: dict[str, object] = {"file_name": "new.pdf", "document_id": "new_doc"}
    shared: dict[str, object] = {"file_name": "shared.pdf", "document_id": "shared_doc"}

    def _content(entry: dict[str, object], _package_id: str) -> bytes:
        return str(entry["file_name"]).encode()

    seeded = register_intake_bundle(
        _lineage_bundle("pkg_seed", {**shared, "source_ref": "email:seed"}),
        IngestionService(),
        repository,
        store,
        _content,
    )
    assert seeded.accepted is True

    with pytest.raises(ValueError, match="document_id='shared_doc' collision: source_ref"):
        register_intake_bundle(
            _lineage_bundle("pkg_two", first_file, {**shared, "source_ref": "email:other"}),
            service,
            repository,
            store,
            _content,
        )

    assert repository.get_document("new_doc") is None
    assert store.list_versions("fund_lineage_race/new_doc") == ()
    for lookup in (
        lambda: service.get_record("pkg_two"),
        lambda: service.get_events("pkg_two"),
        lambda: service.get_record_by_document("new_doc"),
    ):
        with pytest.raises(KeyError):
            lookup()

    retry = register_intake_bundle(
        _lineage_bundle("pkg_two", first_file, {**shared, "source_ref": "email:seed"}),
        service,
        repository,
        store,
        _content,
    )
    assert retry.accepted is True
    assert repository.get_document("new_doc") is not None


def test_store_failure_on_later_file_rolls_back_registry_rows() -> None:
    """An error after the first row is written must not commit that row (#1299)."""

    class _FailingStore(InMemoryDocumentStore):
        def put(
            self, document_key: str, file_name: str, content: bytes, received_at: str
        ) -> DocumentVersionRecord:
            if file_name == "second.pdf":
                raise OSError("disk full")
            return super().put(document_key, file_name, content, received_at)

    repository, store = _registry()
    service = IngestionService()
    bundle = _lineage_bundle(
        "pkg_disk",
        {"file_name": "first.pdf", "document_id": "first_doc"},
        {"file_name": "second.pdf", "document_id": "second_doc"},
    )

    with pytest.raises(OSError, match="disk full"):
        register_intake_bundle(bundle, service, repository, _FailingStore())

    assert repository.get_document("first_doc") is None
    assert register_intake_bundle(bundle, service, repository, store).accepted is True


@pytest.mark.parametrize("failure", ["lineage_conflict", "missing_source"])
def test_rejected_package_leaves_firm_and_fund_unchanged(failure: str) -> None:
    """Fund metadata and aliases from a rejected package must not reach the registry (#1299)."""
    repository, store = _registry()
    entry: dict[str, object] = {"file_name": "deck.pdf", "document_id": "curated_doc"}

    def _content(_entry: dict[str, object], _package_id: str) -> bytes:
        return b"deck bytes"

    def _missing(_entry: dict[str, object], _package_id: str) -> bytes:
        raise FileNotFoundError("deck.pdf")

    curated = _lineage_bundle("pkg_curated", {**entry, "source_ref": "email:curated"})
    curated["metadata"].update(strategy="Long/Short Equity", asset_class="equity")
    service = IngestionService()
    assert register_intake_bundle(curated, service, repository, store, _content).accepted is True
    before = (repository.list_firms(), repository.list_funds())

    rejected = _lineage_bundle("pkg_rejected", {**entry, "source_ref": "email:other"})
    rejected["metadata"].update(
        strategy="Macro",
        asset_class="multi-asset",
        firm_name="Renamed Firm",
        fund_name="Renamed Fund",
    )
    with pytest.raises((ValueError, FileNotFoundError)):
        register_intake_bundle(
            rejected,
            IngestionService(),
            repository,
            store,
            _missing if failure == "missing_source" else _content,
        )

    assert (repository.list_firms(), repository.list_funds()) == before


class _RivalDuringPutStore(InMemoryDocumentStore):
    """Run another registration in the middle of the first store write."""

    def __init__(self, rival: Callable[[], None]) -> None:
        super().__init__()
        self._rival: Callable[[], None] | None = rival

    def put(
        self, document_key: str, file_name: str, content: bytes, received_at: str
    ) -> DocumentVersionRecord:
        rival, self._rival = self._rival, None
        if rival is not None:
            rival()
        return super().put(document_key, file_name, content, received_at)


def test_store_writes_do_not_block_an_unrelated_registration(tmp_path: Path) -> None:
    """A slow upload must not hold the registry's write lock (#1299)."""
    db_path = tmp_path / "registry.sqlite"
    with (
        closing(sqlite3.connect(db_path)) as slow_connection,
        closing(sqlite3.connect(db_path, timeout=0)) as rival_connection,
    ):
        slow = CoreRepository(slow_connection)
        slow.ensure_core_schema()

        def _rival() -> None:
            rival = register_intake_bundle(
                _lineage_bundle("pkg_rival", {"file_name": "r.pdf", "document_id": "rival_doc"}),
                IngestionService(),
                CoreRepository(rival_connection),
                InMemoryDocumentStore(),
            )
            assert rival.accepted is True

        result = register_intake_bundle(
            _lineage_bundle("pkg_slow", {"file_name": "s.pdf", "document_id": "slow_doc"}),
            IngestionService(),
            slow,
            _RivalDuringPutStore(_rival),
        )

        assert result.accepted is True
        assert slow.get_document("rival_doc") is not None
        assert slow.get_document("slow_doc") is not None


def test_lineage_committed_during_store_write_is_not_replaced(tmp_path: Path) -> None:
    """Checks are repeated after the unlocked store writes (#1299)."""
    db_path = tmp_path / "registry.sqlite"
    entry: dict[str, object] = {"file_name": "deck.pdf", "document_id": "raced_doc"}

    def _content(_entry: dict[str, object], _package_id: str) -> bytes:
        return b"same deck bytes"

    with (
        closing(sqlite3.connect(db_path)) as late_connection,
        closing(sqlite3.connect(db_path, timeout=0)) as rival_connection,
    ):
        late = CoreRepository(late_connection)
        late.ensure_core_schema()

        def _rival() -> None:
            register_intake_bundle(
                _lineage_bundle("pkg_rival", {**entry, "source_ref": "email:rival"}),
                IngestionService(),
                CoreRepository(rival_connection),
                InMemoryDocumentStore(),
                _content,
            )

        bundle = _lineage_bundle("pkg_late", {**entry, "source_ref": "email:late"})
        bundle["metadata"].update(strategy="Macro")
        with pytest.raises(ValueError, match="document_id='raced_doc' collision: source_ref"):
            register_intake_bundle(
                bundle, IngestionService(), late, _RivalDuringPutStore(_rival), _content
            )

        document = late.get_document("raced_doc")
        fund = late.get_fund("fund_lineage_race")
        assert document is not None and document.source_ref == "email:rival"
        assert fund is not None and fund.strategy is None


@pytest.mark.parametrize("explicit_fund_id", [False, True])
def test_fund_id_taken_during_store_write(tmp_path: Path, explicit_fund_id: bool) -> None:
    """A fund ID claimed by another firm mid-upload is re-resolved or rejected (#1299)."""
    db_path = tmp_path / "registry.sqlite"

    def _bundle_for(firm: str) -> dict[str, Any]:
        bundle = _lineage_bundle(
            f"pkg_{firm}", {"file_name": "deck.pdf", "document_id": f"doc_{firm}"}
        )
        bundle["metadata"].update(firm_id=f"firm_{firm}", firm_name=firm)
        if not explicit_fund_id:
            del bundle["metadata"]["fund_id"]
        return bundle

    with (
        closing(sqlite3.connect(db_path)) as late_connection,
        closing(sqlite3.connect(db_path, timeout=0)) as rival_connection,
    ):
        late = CoreRepository(late_connection)
        late.ensure_core_schema()

        def _rival() -> None:
            register_intake_bundle(
                _bundle_for("rival"),
                IngestionService(),
                CoreRepository(rival_connection),
                InMemoryDocumentStore(),
            )

        service = IngestionService()
        result = register_intake_bundle(
            _bundle_for("late"), service, late, _RivalDuringPutStore(_rival)
        )

        document = late.get_document("doc_late")
        if explicit_fund_id:
            assert [error.code for error in result.errors] == ["identity_resolution_error"]
            assert document is None
            assert late.get_firm("firm_late") is None
            with pytest.raises(KeyError):
                service.get_record("pkg_late")
        else:
            assert result.accepted is True
            assert document is not None
            assert document.fund_id == "fund_lineage_race_fund__firm_late"
            assert service.get_record("pkg_late").fund_id == document.fund_id
