"""Identity resolution coverage for firm/fund name variants during intake."""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

from inv_man_intake.data.models import Firm, Fund
from inv_man_intake.data.repository import CoreRepository
from inv_man_intake.intake.integration import (
    IntakeRegistrationResult,
    _identity_digest,
    _lossless_slug,
    _resolve_firm_id,
    _stable_identifier,
    normalize_entity_name,
    register_intake_bundle,
)
from inv_man_intake.intake.service import IngestionService
from inv_man_intake.run import run_pipeline
from inv_man_intake.storage.document_store import InMemoryDocumentStore
from tests.conftest import ensure_extraction_doc_lineage


def _registry() -> tuple[CoreRepository, InMemoryDocumentStore]:
    repository = CoreRepository(sqlite3.connect(":memory:"))
    repository.ensure_core_schema()
    return repository, InMemoryDocumentStore()


def _bundle(*, package_id: str, firm_name: str, fund_name: str) -> dict[str, Any]:
    return {
        "package_id": package_id,
        "metadata": {
            "firm_name": firm_name,
            "fund_name": fund_name,
            "received_at": "2026-03-04T08:20:00Z",
            "source_channel": "internal_forward",
        },
        "files": [
            {
                "file_name": "summit_arc_investment_update.pdf",
                "role": "investment_deck",
                "source_ref": f"email:{package_id}",
            }
        ],
    }


def test_name_variant_reuses_existing_firm_and_records_aliases() -> None:
    service = IngestionService()
    repository, store = _registry()

    first = register_intake_bundle(
        _bundle(
            package_id="pkg_summit_arc_001",
            firm_name="Summit Arc Advisors",
            fund_name="Summit Arc Special Situations",
        ),
        service,
        core_repository=repository,
        document_store=store,
    )
    second = register_intake_bundle(
        _bundle(
            package_id="pkg_summit_arc_002",
            firm_name="Summit Arc Advisors LLC",
            fund_name="Summit Arc Special Situations LP",
        ),
        service,
        core_repository=repository,
        document_store=store,
    )

    assert first.accepted is True
    assert second.accepted is True
    assert service.get_record("pkg_summit_arc_001").firm_id == "firm_summit_arc_advisors"
    assert service.get_record("pkg_summit_arc_002").firm_id == "firm_summit_arc_advisors"
    assert service.get_record("pkg_summit_arc_002").fund_id == (
        "fund_summit_arc_special_situations"
    )
    assert repository.count_core_rows() == (1, 1, 2)

    firm = repository.get_firm("firm_summit_arc_advisors")
    assert firm is not None
    aliases = json.loads(firm.aliases_json or "[]")
    assert {"name": "Summit Arc Advisors", "normalized": "summit arc advisors"} in aliases
    assert {"name": "Summit Arc Advisors LLC", "normalized": "summit arc advisors"} in aliases

    fund = repository.get_fund("fund_summit_arc_special_situations")
    assert fund is not None
    assert fund.fund_name == "Summit Arc Special Situations"
    fund_aliases = json.loads(fund.aliases_json or "[]")
    assert {
        "name": "Summit Arc Special Situations",
        "normalized": "summit arc special situations",
    } in fund_aliases
    assert {
        "name": "Summit Arc Special Situations LP",
        "normalized": "summit arc special situations",
    } in fund_aliases


def _fund_entity_refs(facts_payload: dict[str, Any]) -> set[str]:
    return {
        str(fact["entity_ref"])
        for fact in facts_payload.get("facts", [])
        if isinstance(fact, dict) and fact.get("entity_ref")
    }


def _validate_identity_maps(paths: list[Path]) -> None:
    from scripts.validate_run_contract import validate_identity_maps

    report = validate_identity_maps(
        paths=paths,
        schema_dir=Path("docs/contracts/schemas"),
    )
    assert report.conformant, [f"{item.path}: {item.message}" for item in report.violations]


def _export_unicode_partner_runs(
    tmp_path: Path,
    *,
    registration_order: tuple[tuple[str, str, str], tuple[str, str, str]],
) -> tuple[dict[str, tuple[str, str, dict[str, Any], dict[str, Any]]], Path, Path]:
    from tests.cli.test_ingest_entrypoint import _write_score_bundle

    ensure_extraction_doc_lineage()
    registry_db = tmp_path / "registry.sqlite"
    document_store_root = tmp_path / "document-store"
    registry_db.parent.mkdir(parents=True, exist_ok=True)

    exports: dict[str, tuple[str, str, dict[str, Any], dict[str, Any]]] = {}
    for suffix, firm_name, fund_name in registration_order:
        bundle_parent = tmp_path / f"bundle_{suffix}"
        bundle_path = _write_score_bundle(
            bundle_parent,
            name=suffix,
            include_return_basis=True,
            include_currency=True,
        )
        payload = json.loads(bundle_path.read_text(encoding="utf-8"))
        package_id = f"pkg_unicode_{suffix}"
        payload["package_id"] = package_id
        payload["metadata"]["firm_name"] = firm_name
        payload["metadata"]["fund_name"] = fund_name
        bundle_path.write_text(json.dumps(payload), encoding="utf-8")

        output_dir = tmp_path / f"out_{suffix}"
        run_pipeline(
            bundle_path,
            output_dir=output_dir,
            registry_db=registry_db,
            document_store_root=document_store_root,
        )
        run = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
        facts = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
        manager_ref, fund_ref = run["identity_refs"][:2]
        exports[suffix] = (manager_ref, fund_ref, run, facts)
    return exports, registry_db, document_store_root


def test_distinct_names_do_not_share_ascii_collapsed_firm_id(tmp_path: Path) -> None:
    service = IngestionService()
    repository, store = _registry()

    emile = register_intake_bundle(
        _bundle(
            package_id="pkg_emile_001",
            firm_name="Émile Partners",
            fund_name="Émile Opportunities",
        ),
        service,
        core_repository=repository,
        document_store=store,
    )
    mile = register_intake_bundle(
        _bundle(
            package_id="pkg_mile_001",
            firm_name="Mile Partners",
            fund_name="Mile Opportunities",
        ),
        service,
        core_repository=repository,
        document_store=store,
    )
    assert emile.accepted is True
    assert mile.accepted is True
    emile_record = service.get_record("pkg_emile_001")
    mile_record = service.get_record("pkg_mile_001")
    emile_firm_id = emile_record.firm_id
    mile_firm_id = mile_record.firm_id
    assert emile_firm_id == "firm_émile_partners"
    assert mile_firm_id == "firm_mile_partners"
    assert emile_firm_id != mile_firm_id
    assert emile_record.fund_id == "fund_émile_opportunities"
    assert mile_record.fund_id == "fund_mile_opportunities"
    assert emile_record.fund_id != mile_record.fund_id
    assert "__" not in emile_firm_id
    assert "__" not in mile_firm_id
    assert repository.count_core_rows()[0] == 2

    cross_order_emile: tuple[str, str] | None = None
    cross_order_mile: tuple[str, str] | None = None

    for registration_order in (
        (
            ("emile", "Émile Partners", "Émile Opportunities"),
            ("mile", "Mile Partners", "Mile Opportunities"),
        ),
        (
            ("mile", "Mile Partners", "Mile Opportunities"),
            ("emile", "Émile Partners", "Émile Opportunities"),
        ),
    ):
        exports, registry_db, document_store_root = _export_unicode_partner_runs(
            tmp_path / registration_order[0][0],
            registration_order=registration_order,
        )
        emile_manager, emile_fund, emile_run, emile_facts = exports["emile"]
        mile_manager, mile_fund, mile_run, mile_facts = exports["mile"]
        refs = {emile_manager, mile_manager, emile_fund, mile_fund}
        assert len(refs) == 4
        assert emile_manager != mile_manager
        assert emile_fund != mile_fund
        assert ".u_" in emile_manager
        assert emile_fund.startswith("fund:mile_opportunities")
        assert mile_fund.startswith("fund:mile_opportunities")
        assert _fund_entity_refs(emile_facts) == {emile_fund}
        assert _fund_entity_refs(mile_facts) == {mile_fund}
        export_root = tmp_path / registration_order[0][0]
        emile_out = export_root / "out_emile"
        mile_out = export_root / "out_mile"
        for run_out, native_firm_id, native_fund_id, run_doc in (
            (emile_out, emile_run["inputs"]["firm_id"], emile_run["inputs"]["fund_id"], emile_run),
            (mile_out, mile_run["inputs"]["firm_id"], mile_run["inputs"]["fund_id"], mile_run),
        ):
            manager_map = json.loads(
                (run_out / "identity-map-manager.json").read_text(encoding="utf-8")
            )
            fund_map = json.loads((run_out / "identity-map-fund.json").read_text(encoding="utf-8"))
            assert len(manager_map["entries"]) == 1
            assert len(fund_map["entries"]) == 1
            assert manager_map["entries"][0]["native_keys"]["firm_id"] == native_firm_id
            assert fund_map["entries"][0]["native_keys"]["fund_id"] == native_fund_id
            assert manager_map["entries"][0]["canonical_id"] == run_doc["identity_refs"][0]
            assert fund_map["entries"][0]["canonical_id"] == run_doc["identity_refs"][1]
        _validate_identity_maps(
            [
                emile_out / "identity-map-manager.json",
                emile_out / "identity-map-fund.json",
                mile_out / "identity-map-manager.json",
                mile_out / "identity-map-fund.json",
            ]
        )
        replay_emile = export_root / "replay_emile"
        replay_mile = export_root / "replay_mile"
        emile_bundle = export_root / "bundle_emile" / "emile" / "external_intake_bundle.json"
        mile_bundle = export_root / "bundle_mile" / "mile" / "external_intake_bundle.json"
        run_pipeline(
            emile_bundle,
            output_dir=replay_emile,
            registry_db=registry_db,
            document_store_root=document_store_root,
        )
        run_pipeline(
            mile_bundle,
            output_dir=replay_mile,
            registry_db=registry_db,
            document_store_root=document_store_root,
        )
        replayed_emile = json.loads((replay_emile / "run.json").read_text(encoding="utf-8"))
        replayed_mile = json.loads((replay_mile / "run.json").read_text(encoding="utf-8"))
        replayed_refs = {
            *replayed_emile["identity_refs"][:2],
            *replayed_mile["identity_refs"][:2],
        }
        assert len(replayed_refs) == 4
        replayed_emile_facts = json.loads((replay_emile / "facts.json").read_text(encoding="utf-8"))
        replayed_mile_facts = json.loads((replay_mile / "facts.json").read_text(encoding="utf-8"))
        assert replayed_emile["identity_refs"][:2] == emile_run["identity_refs"][:2]
        assert replayed_mile["identity_refs"][:2] == mile_run["identity_refs"][:2]
        assert _fund_entity_refs(replayed_emile_facts) == {replayed_emile["identity_refs"][1]}
        assert _fund_entity_refs(replayed_mile_facts) == {replayed_mile["identity_refs"][1]}

        emile_pair = (emile_manager, emile_fund)
        mile_pair = (mile_manager, mile_fund)
        if cross_order_emile is not None:
            assert emile_pair == cross_order_emile
            assert mile_pair == cross_order_mile
        cross_order_emile = emile_pair
        cross_order_mile = mile_pair

    jp_service = IngestionService()
    jp_repository, jp_store = _registry()
    advisors = register_intake_bundle(
        _bundle(
            package_id="pkg_jp_advisors_001",
            firm_name="株式会社アドバイザーズ",
            fund_name="アドバイザーズ・オポチュニティ",
        ),
        jp_service,
        core_repository=jp_repository,
        document_store=jp_store,
    )
    bridge = register_intake_bundle(
        _bundle(
            package_id="pkg_jp_bridge_001",
            firm_name="株式会社ブリッジキャピタル",
            fund_name="ブリッジ・グロース",
        ),
        jp_service,
        core_repository=jp_repository,
        document_store=jp_store,
    )
    assert advisors.accepted is True
    assert bridge.accepted is True
    advisors_record = jp_service.get_record("pkg_jp_advisors_001")
    bridge_record = jp_service.get_record("pkg_jp_bridge_001")
    advisors_firm_id = advisors_record.firm_id
    bridge_firm_id = bridge_record.firm_id
    assert advisors_firm_id == "firm_株式会社アドバイザーズ"
    assert bridge_firm_id == "firm_株式会社ブリッジキャピタル"
    assert advisors_firm_id != bridge_firm_id
    assert advisors_record.fund_id == "fund_アドバイザーズ_オポチュニティ"
    assert bridge_record.fund_id == "fund_ブリッジ_グロース"
    assert advisors_record.fund_id != bridge_record.fund_id
    assert "__" not in advisors_firm_id
    assert "__" not in bridge_firm_id
    assert jp_repository.count_core_rows()[0] == 2


def test_ascii_slug_collision_does_not_reassign_bare_canonical_id(tmp_path: Path) -> None:
    ensure_extraction_doc_lineage()
    from tests.cli.test_ingest_entrypoint import _write_score_bundle

    registry_db = tmp_path / "registry.sqlite"
    document_store_root = tmp_path / "document-store"

    def _export(
        *, suffix: str, firm_name: str, fund_name: str, package_id: str
    ) -> tuple[str, Path]:
        bundle_parent = tmp_path / f"bundle_{suffix}"
        bundle_path = _write_score_bundle(bundle_parent, name=suffix)
        payload = json.loads(bundle_path.read_text(encoding="utf-8"))
        payload["package_id"] = package_id
        payload["metadata"]["firm_name"] = firm_name
        payload["metadata"]["fund_name"] = fund_name
        bundle_path.write_text(json.dumps(payload), encoding="utf-8")
        output_dir = tmp_path / f"out_{suffix}"
        run_pipeline(
            bundle_path,
            output_dir=output_dir,
            registry_db=registry_db,
            document_store_root=document_store_root,
        )
        run = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
        return str(run["identity_refs"][1]), bundle_path

    original_fund_ref, gamma_bundle = _export(
        suffix="gamma",
        firm_name="Global Opportunities Firm Beta Advisors",
        fund_name="Global Opportunities Firm Beta Advisors",
        package_id="pkg_gamma_go_long",
    )
    assert original_fund_ref == "fund:global_opportunities_firm_beta_advisors"

    _export(
        suffix="beta",
        firm_name="Beta Advisors",
        fund_name="Global Opportunities",
        package_id="pkg_beta_go",
    )

    replay_out = tmp_path / "replay_gamma"
    run_pipeline(
        gamma_bundle,
        output_dir=replay_out,
        registry_db=registry_db,
        document_store_root=document_store_root,
    )
    replayed = json.loads((replay_out / "run.json").read_text(encoding="utf-8"))
    assert replayed["identity_refs"][1] == original_fund_ref
    fund_map = json.loads((replay_out / "identity-map-fund.json").read_text(encoding="utf-8"))
    assert fund_map["entries"][0]["canonical_id"] == original_fund_ref


def test_symbol_only_firm_names_receive_distinct_digest_ids() -> None:
    service = IngestionService()
    repository, store = _registry()

    first = register_intake_bundle(
        _bundle(package_id="pkg_symbol_a", firm_name="@@@", fund_name="Fund A"),
        service,
        core_repository=repository,
        document_store=store,
    )
    second = register_intake_bundle(
        _bundle(package_id="pkg_symbol_b", firm_name="###", fund_name="Fund B"),
        service,
        core_repository=repository,
        document_store=store,
    )

    assert first.accepted is True
    assert second.accepted is True
    first_id = service.get_record("pkg_symbol_a").firm_id
    second_id = service.get_record("pkg_symbol_b").firm_id
    assert first_id.startswith("firm_")
    assert second_id.startswith("firm_")
    assert first_id != second_id
    assert first_id != "firm_unknown"
    assert second_id != "firm_unknown"
    assert repository.count_core_rows()[0] == 2

    third = register_intake_bundle(
        _bundle(package_id="pkg_symbol_a_again", firm_name="@@@", fund_name="Fund A Again"),
        service,
        core_repository=repository,
        document_store=store,
    )
    assert third.accepted is True
    assert service.get_record("pkg_symbol_a_again").firm_id == first_id
    assert repository.count_core_rows()[0] == 2


def test_occupied_fallback_firm_id_mints_disambiguated_entity() -> None:
    service = IngestionService()
    repository, store = _registry()
    received_at = "2026-03-04T08:20:00Z"
    occupied_id = "firm_shared_fallback"
    repository.create_firm(
        Firm(
            firm_id=occupied_id,
            legal_name="First Entity",
            aliases_json=json.dumps(
                [{"name": "First Entity", "normalized": "first entity"}],
            ),
            created_at=received_at,
        )
    )

    incoming_name = "Shared Fallback"
    resolved_id = _resolve_firm_id(
        core_repository=repository,
        explicit_id="",
        fallback_id=occupied_id,
        name=incoming_name,
    )
    assert resolved_id.startswith(f"{occupied_id}__")
    assert resolved_id != occupied_id

    result = register_intake_bundle(
        _bundle(
            package_id="pkg_shared_fallback_001",
            firm_name=incoming_name,
            fund_name="Shared Fallback Fund",
        ),
        service,
        core_repository=repository,
        document_store=store,
    )
    assert result.accepted is True
    assert service.get_record("pkg_shared_fallback_001").firm_id == resolved_id
    assert repository.count_core_rows()[0] == 2

    occupied = repository.get_firm(occupied_id)
    assert occupied is not None
    occupied_aliases = json.loads(occupied.aliases_json or "[]")
    assert {"name": incoming_name, "normalized": normalize_entity_name(incoming_name)} not in (
        occupied_aliases
    )

    incoming = repository.get_firm(resolved_id)
    assert incoming is not None
    assert incoming.legal_name == incoming_name


def test_double_occupied_fallback_firm_id_is_rejected() -> None:
    service = IngestionService()
    repository, store = _registry()
    received_at = "2026-03-04T08:20:00Z"
    fallback_id = "firm_shared_fallback"
    incoming_name = "Shared Fallback"
    normalized = normalize_entity_name(incoming_name)
    disambiguated_id = f"{fallback_id}__{_identity_digest(normalized)}"

    repository.create_firm(
        Firm(
            firm_id=fallback_id,
            legal_name="First Entity",
            aliases_json=json.dumps(
                [{"name": "First Entity", "normalized": "first entity"}],
            ),
            created_at=received_at,
        )
    )
    repository.create_firm(
        Firm(
            firm_id=disambiguated_id,
            legal_name="Second Entity",
            aliases_json=json.dumps(
                [{"name": "Second Entity", "normalized": "second entity"}],
            ),
            created_at=received_at,
        )
    )

    result = register_intake_bundle(
        _bundle(
            package_id="pkg_incoming_001",
            firm_name=incoming_name,
            fund_name="Incoming Fund",
        ),
        service,
        core_repository=repository,
        document_store=store,
    )

    assert result.accepted is False
    assert len(result.errors) == 1
    assert result.errors[0].code == "identity_resolution_error"

    first = repository.get_firm(fallback_id)
    assert first is not None
    first_aliases = json.loads(first.aliases_json or "[]")
    second = repository.get_firm(disambiguated_id)
    assert second is not None
    second_aliases = json.loads(second.aliases_json or "[]")
    assert {"name": incoming_name, "normalized": normalized} not in (first_aliases + second_aliases)

    assert repository.count_core_rows() == (2, 0, 0)
    with pytest.raises(KeyError, match="unknown package_id=pkg_incoming_001"):
        service.get_record("pkg_incoming_001")


def test_distinct_firm_name_mints_fresh_entity() -> None:
    service = IngestionService()
    repository, store = _registry()

    summit = _bundle(
        package_id="pkg_summit_arc_001",
        firm_name="Summit Arc Advisors",
        fund_name="Summit Arc Special Situations",
    )
    crestline = copy.deepcopy(summit)
    crestline["package_id"] = "pkg_crestline_001"
    crestline["metadata"]["firm_name"] = "Crestline Capital"
    crestline["metadata"]["fund_name"] = "Crestline Credit Fund"

    register_intake_bundle(
        summit,
        service,
        core_repository=repository,
        document_store=store,
    )
    register_intake_bundle(
        crestline,
        service,
        core_repository=repository,
        document_store=store,
    )

    assert service.get_record("pkg_summit_arc_001").firm_id == "firm_summit_arc_advisors"
    assert service.get_record("pkg_crestline_001").firm_id == "firm_crestline_capital"
    assert repository.count_core_rows() == (2, 2, 2)


def test_explicit_ids_are_preserved_over_normalized_name_matches() -> None:
    service = IngestionService()
    repository, store = _registry()

    register_intake_bundle(
        _bundle(
            package_id="pkg_summit_arc_001",
            firm_name="Summit Arc Advisors",
            fund_name="Summit Arc Special Situations",
        ),
        service,
        core_repository=repository,
        document_store=store,
    )
    explicit = _bundle(
        package_id="pkg_summit_arc_002",
        firm_name="Summit Arc Advisors LLC",
        fund_name="Summit Arc Special Situations LP",
    )
    explicit["metadata"]["firm_id"] = "firm_custom_summit_arc"
    explicit["metadata"]["fund_id"] = "fund_custom_special_situations"

    result = register_intake_bundle(
        explicit,
        service,
        core_repository=repository,
        document_store=store,
    )

    assert result.accepted is True
    assert service.get_record("pkg_summit_arc_002").firm_id == "firm_custom_summit_arc"
    assert service.get_record("pkg_summit_arc_002").fund_id == "fund_custom_special_situations"
    assert repository.get_firm("firm_custom_summit_arc") is not None
    assert repository.get_fund("fund_custom_special_situations") is not None


def test_same_fund_name_under_two_firms_stays_distinct() -> None:
    service = IngestionService()
    repository, store = _registry()
    alpha = _bundle(
        package_id="pkg_alpha",
        firm_name="Alpha Advisors",
        fund_name="Global Opportunities",
    )
    beta = _bundle(
        package_id="pkg_beta",
        firm_name="Beta Advisors",
        fund_name="Global Opportunities",
    )

    first = register_intake_bundle(alpha, service, repository, store)
    assert first.accepted
    alpha_record = service.get_record("pkg_alpha")
    original = repository.get_fund(alpha_record.fund_id)
    assert original is not None
    assert original.fund_id == "fund_global_opportunities"
    assert original.firm_id == "firm_alpha_advisors"

    second = register_intake_bundle(beta, service, repository, store)
    assert second.accepted
    beta_record = service.get_record("pkg_beta")
    assert alpha_record.fund_id != beta_record.fund_id
    assert beta_record.fund_id == "fund_global_opportunities__firm_beta_advisors"
    assert repository.get_fund(original.fund_id) == original
    assert repository.count_core_rows() == (2, 2, 2)

    for record, expected_firm in (
        (alpha_record, "firm_alpha_advisors"),
        (beta_record, "firm_beta_advisors"),
    ):
        document = repository.get_document(record.document_ids[0])
        assert document is not None
        assert document.fund_id == record.fund_id
        document_fund = repository.get_fund(document.fund_id)
        assert document_fund is not None
        assert document_fund.firm_id == record.firm_id == expected_firm

    beta_alias = _bundle(
        package_id="pkg_beta_alias",
        firm_name="Beta Advisors LLC",
        fund_name="Global Opportunities LP",
    )
    assert register_intake_bundle(beta_alias, service, repository, store).accepted
    assert service.get_record("pkg_beta_alias").fund_id == beta_record.fund_id
    assert repository.count_core_rows() == (2, 2, 3)


def test_explicit_fund_id_reused_across_firms_is_rejected() -> None:
    service = IngestionService()
    connection = sqlite3.connect(":memory:")
    repository = CoreRepository(connection)
    store = InMemoryDocumentStore()
    alpha = _bundle(
        package_id="pkg_alpha",
        firm_name="Alpha Advisors",
        fund_name="Global Opportunities",
    )
    first = register_intake_bundle(alpha, service, repository, store)
    assert first.accepted
    (original_version,) = first.persisted_documents
    original_rows = tuple(connection.iterdump())

    beta = _bundle(
        package_id="pkg_beta",
        firm_name="Beta Advisors",
        fund_name="Global Opportunities",
    )
    beta["metadata"]["fund_id"] = "fund_global_opportunities"
    beta["files"][0]["document_id"] = "doc_beta"
    result = register_intake_bundle(beta, service, repository, store)

    assert not result.accepted
    (error,) = result.errors
    assert error.code == "identity_resolution_error"
    assert error.path == "metadata"
    assert error.message == (
        "fund_id='fund_global_opportunities' belongs to firm_id='firm_alpha_advisors', "
        "not firm_id='firm_beta_advisors'"
    )
    assert result.persisted_documents == ()
    with pytest.raises(KeyError, match="unknown package_id=pkg_beta"):
        service.get_record("pkg_beta")
    assert tuple(connection.iterdump()) == original_rows
    assert store.list_versions(original_version.document_key) == (original_version,)
    assert store.list_versions("fund_global_opportunities/doc_beta") == ()


def test_normalize_legacy_identity_refs_keep_unicode_partners_distinct() -> None:
    from inv_man_intake.emit.identity_refs import normalize_legacy_identity_refs

    def legacy_envelope(firm_id: str, fund_id: str) -> dict[str, Any]:
        return {
            "schema_version": "run-contract/v1",
            "repo": "stranske/Inv-Man-Intake",
            "tool": "inv-man-ingest",
            "inputs": {"firm_id": firm_id, "fund_id": fund_id},
            "identity_refs": [f"firm:{firm_id}", f"fund:{fund_id}"],
        }

    emile = normalize_legacy_identity_refs(
        legacy_envelope("firm_émile_partners", "fund_émile_opportunities")
    )
    mile = normalize_legacy_identity_refs(
        legacy_envelope("firm_mile_partners", "fund_mile_opportunities")
    )
    emile_refs = emile["identity_refs"][:2]
    mile_refs = mile["identity_refs"][:2]
    assert emile_refs[0] != mile_refs[0]
    assert emile_refs[1] != mile_refs[1]


_IDENTITY_PUBLISHED_AT = "2026-03-04T08:20:00Z"


def _register_pair(repository: CoreRepository, firm_id: str, fund_id: str) -> None:
    repository.create_firm(
        Firm(
            firm_id=firm_id,
            legal_name=firm_id,
            aliases_json=None,
            created_at=_IDENTITY_PUBLISHED_AT,
        )
    )
    repository.create_fund(
        Fund(
            fund_id=fund_id,
            firm_id=firm_id,
            fund_name=fund_id,
            strategy=None,
            asset_class=None,
            created_at=_IDENTITY_PUBLISHED_AT,
        )
    )


def _published_refs(repository: CoreRepository, firm_id: str, fund_id: str) -> tuple[str, str]:
    from inv_man_intake.emit.identity_map import IdentityResolver

    resolver, _, _ = IdentityResolver.from_repository(
        repository, published_at=_IDENTITY_PUBLISHED_AT
    )
    return resolver.entity_refs(firm_id, fund_id)


def _canonical_claim_on_emile() -> tuple[str, str]:
    """Explicit IDs equal to the refs Émile publishes when registered alone."""
    repository, _ = _registry()
    _register_pair(repository, "firm_émile", "fund_émile")
    manager_ref, fund_ref = _published_refs(repository, "firm_émile", "fund_émile")
    assert ".u_" in manager_ref
    assert ".u_" in fund_ref
    return manager_ref, fund_ref


@pytest.mark.parametrize("claim_first", [False, True])
def test_explicit_canonical_id_cannot_share_a_qualified_ref(claim_first: bool) -> None:
    """Issue #1281: a qualified ref another entity reserved is never handed out twice."""
    emile = ("firm_émile", "fund_émile")
    claim = _canonical_claim_on_emile()
    first, second = (claim, emile) if claim_first else (emile, claim)
    repository, _ = _registry()

    _register_pair(repository, *first)
    first_refs = _published_refs(repository, *first)
    _register_pair(repository, *second)
    second_refs = _published_refs(repository, *second)

    assert first_refs == claim
    assert first_refs[0] != second_refs[0]
    assert first_refs[1] != second_refs[1]
    assert _published_refs(repository, *first) == first_refs


@pytest.mark.parametrize(
    "newcomer",
    [("Mile", "Mile"), ("mile", "mile"), ("manager:mile", "fund:mile")],
)
def test_later_registration_cannot_take_published_refs(newcomer: tuple[str, str]) -> None:
    """Issue #1281: published refs stay with the entity that registered first."""
    from inv_man_intake.emit.identity_map import IdentityResolver
    from inv_man_intake.emit.identity_refs import normalize_legacy_identity_refs

    original = ("firm_mile", "fund_mile")
    repository, _ = _registry()
    _register_pair(repository, *original)
    assert _published_refs(repository, *original) == ("manager:mile", "fund:mile")

    _register_pair(repository, *newcomer)

    assert _published_refs(repository, *original) == ("manager:mile", "fund:mile")
    newcomer_refs = _published_refs(repository, *newcomer)
    assert newcomer_refs[0].startswith("manager:mile.u_")
    assert newcomer_refs[1].startswith("fund:mile.u_")

    resolver, _, _ = IdentityResolver.from_repository(
        repository, published_at=_IDENTITY_PUBLISHED_AT
    )

    def legacy_envelope(firm_id: str, fund_id: str) -> dict[str, Any]:
        return {
            "schema_version": "run-contract/v1",
            "repo": "stranske/Inv-Man-Intake",
            "tool": "inv-man-ingest",
            "inputs": {"firm_id": firm_id, "fund_id": fund_id},
            "identity_refs": [f"firm:{firm_id}", f"fund:{fund_id}"],
        }

    # Without a registry the historical reader agrees with the original owner;
    # with one, it also tells the newcomer apart.
    original_alias = legacy_envelope(*original)
    assert normalize_legacy_identity_refs(original_alias)["identity_refs"] == [
        "manager:mile",
        "fund:mile",
    ]
    for pair, expected in ((original, ("manager:mile", "fund:mile")), (newcomer, newcomer_refs)):
        normalized = normalize_legacy_identity_refs(legacy_envelope(*pair), resolver=resolver)
        assert normalized["identity_refs"] == list(expected)


def test_spellings_of_one_lei_keep_sharing_a_fund_ref() -> None:
    """A registry ID names one legal entity, so its spellings are not a collision."""
    repository, _ = _registry()
    upper = ("firm_a", "fund:lei_5493001KJTIIGC8Y1R12")
    lower = ("firm_b", "fund:lei_5493001kjtiigc8y1r12")
    _register_pair(repository, *upper)
    _register_pair(repository, *lower)

    assert _published_refs(repository, *upper)[1] == "fund:lei_5493001kjtiigc8y1r12"
    assert _published_refs(repository, *lower)[1] == "fund:lei_5493001kjtiigc8y1r12"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("bare_fund_id", ["LEI_5493001KJTIIGC8Y1R12", "LEI:5493001KJTIIGC8Y1R12"])
def test_registry_ids_share_one_ref_with_or_without_namespace(
    bare_fund_id: str, reverse: bool
) -> None:
    """Every LEI or CIK spelling gets the standard ref, whichever registered first."""
    pairs = [
        ("CIK 0001067983", bare_fund_id),
        ("manager:cik_0001067983", "fund:lei_5493001KJTIIGC8Y1R12"),
        ("manager:CIK_0001067983", "fund:lei_5493001kjtiigc8y1r12"),
    ]
    if reverse:
        pairs.reverse()
    repository, _ = _registry()
    for pair in pairs:
        _register_pair(repository, *pair)

    assert {_published_refs(repository, *pair) for pair in pairs} == {
        ("manager:cik_0001067983", "fund:lei_5493001kjtiigc8y1r12")
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_registry_id_spellings_publish_one_ref_and_the_same_entry(reverse: bool) -> None:
    """Separators, padding and namespaces never split a registry ID or drop its LEI."""
    from inv_man_intake.emit.identity_map import build_identity_maps

    pairs = [
        ("manager:cik_0001067983", "fund:lei_5493001KJTIIGC8Y1R12"),
        ("manager:CIK:0001067983", "fund:LEI:5493001KJTIIGC8Y1R12"),
        ("CIK 0001067983", "LEI:5493001KJTIIGC8Y1R12"),
        ("CIK 1067983", "LEI_5493001KJTIIGC8Y1R12"),
        ("manager:cik-1067983", "fund:lei-5493001kjtiigc8y1r12"),
        ("CIK0001067983", "LEI5493001KJTIIGC8Y1R12"),
        ("firm_cik_1067983", "fund_lei_5493001kjtiigc8y1r12"),
    ]
    if reverse:
        pairs.reverse()
    repository, _ = _registry()
    for pair in pairs:
        _register_pair(repository, *pair)

    assert {pair: _published_refs(repository, *pair) for pair in pairs} == dict.fromkeys(
        pairs, ("manager:cik_0001067983", "fund:lei_5493001kjtiigc8y1r12")
    )
    _, fund_map = build_identity_maps(repository, published_at=_IDENTITY_PUBLISHED_AT)
    assert len(fund_map["entries"]) == len(pairs)
    for entry in fund_map["entries"]:
        assert entry.get("registry_ids") == {"lei": "5493001KJTIIGC8Y1R12"}, entry["native_keys"]
        assert entry["confidence"] == 1.0


@pytest.mark.parametrize(
    ("fund_id", "expected_ref"),
    [
        ("leicesterpropertyfundsx", "fund:leicesterpropertyfundsx"),
        # Minted by intake from the fund name "Lei Internationalization LP".
        ("fund_lei_internationalization", "fund:lei_internationalization"),
        ("fund:lei_internationalization", "fund:lei_internationalization"),
    ],
)
def test_name_starting_with_lei_is_not_an_lei(fund_id: str, expected_ref: str) -> None:
    """A name shaped like an LEI must not publish a made-up one with full confidence."""
    from inv_man_intake.emit.identity_map import build_identity_maps

    repository, _ = _registry()
    _register_pair(repository, "firm_a", fund_id)

    _, fund_map = build_identity_maps(repository, published_at=_IDENTITY_PUBLISHED_AT)
    (entry,) = fund_map["entries"]
    assert entry["canonical_id"] == expected_ref
    assert "registry_ids" not in entry
    assert entry["confidence"] == 0.82


def test_one_word_name_starting_with_lei_is_not_an_lei() -> None:
    """A 23-letter name must not publish a made-up LEI with full confidence."""
    from inv_man_intake.emit.identity_map import build_identity_maps

    name = "leicesterpropertyfundsx"
    assert len(name) == 23
    repository, _ = _registry()
    _register_pair(repository, "firm_a", name)

    _, fund_map = build_identity_maps(repository, published_at=_IDENTITY_PUBLISHED_AT)
    (entry,) = fund_map["entries"]
    assert entry["canonical_id"] == f"fund:{name}"
    assert "registry_ids" not in entry


@pytest.mark.parametrize(
    ("fund_id", "expected_ref"),
    [
        # Minted by intake from the fund name "LeicesterGrowthFund2024".
        ("fund_leicestergrowthfund2024", "fund:leicestergrowthfund2024"),
        ("fund:leicestergrowthfund2024", "fund:leicestergrowthfund2024"),
        # A real LEI with its last check digit mistyped.
        ("fund:lei_5493001kjtiigc8y1r13", "fund:lei_5493001kjtiigc8y1r13"),
    ],
)
def test_lei_shape_with_wrong_check_digits_is_not_an_lei(fund_id: str, expected_ref: str) -> None:
    """Ending in two digits, such as a year, does not make a name an LEI."""
    from inv_man_intake.emit.identity_map import build_identity_maps

    repository, _ = _registry()
    _register_pair(repository, "firm_a", fund_id)

    _, fund_map = build_identity_maps(repository, published_at=_IDENTITY_PUBLISHED_AT)
    (entry,) = fund_map["entries"]
    assert entry["canonical_id"] == expected_ref
    assert "registry_ids" not in entry
    assert entry["confidence"] == 0.82


def test_id_that_only_slugs_to_a_registry_key_does_not_take_its_ref() -> None:
    """Dropping a non-ASCII letter must not turn an ID into someone's LEI or CRD."""
    lookalike = ("CRD 12é", "LEI_5493001KJTIIGC8Y1R12é")
    registered = ("manager:crd_12", "fund:lei_5493001KJTIIGC8Y1R12")
    repository, _ = _registry()
    _register_pair(repository, *lookalike)
    _register_pair(repository, *registered)

    assert _published_refs(repository, *registered) == (
        "manager:crd_12",
        "fund:lei_5493001kjtiigc8y1r12",
    )
    lookalike_refs = _published_refs(repository, *lookalike)
    assert lookalike_refs[0].startswith("manager:crd_12.u_")
    assert lookalike_refs[1].startswith("fund:lei_5493001kjtiigc8y1r12.u_")


@pytest.mark.parametrize("scenario", ["qualified_ref_claim", "bare_ref_claim"])
def test_colliding_explicit_ids_stay_distinct_through_runs_and_replay(
    tmp_path: Path, scenario: str
) -> None:
    """Issue #1281: exported runs, facts and per-run maps keep both entities apart."""
    from tests.cli.test_ingest_entrypoint import _write_score_bundle

    ensure_extraction_doc_lineage()
    original, newcomer = {
        "qualified_ref_claim": (("firm_émile", "fund_émile"), _canonical_claim_on_emile()),
        "bare_ref_claim": (("firm_mile", "fund_mile"), ("Mile", "Mile")),
    }[scenario]

    bundles: dict[str, Path] = {}

    def export(label: str, pair: tuple[str, str], output_name: str) -> tuple[str, str]:
        # A replay reads the same files: a rewritten workbook has new timestamps, so a
        # new hash under the same document ID, which the document store rejects.
        if label not in bundles:
            bundle_path = _write_score_bundle(
                tmp_path / f"bundle_{label}",
                name=label,
                include_return_basis=True,
                include_currency=True,
            )
            payload = json.loads(bundle_path.read_text(encoding="utf-8"))
            payload["package_id"] = f"pkg_collision_{label}"
            payload["metadata"].update(
                firm_id=pair[0],
                fund_id=pair[1],
                firm_name=f"{label} Partners",
                fund_name=f"{label} Opportunities",
            )
            bundle_path.write_text(json.dumps(payload), encoding="utf-8")
            bundles[label] = bundle_path
        bundle_path = bundles[label]
        output_dir = tmp_path / output_name
        run_pipeline(
            bundle_path,
            output_dir=output_dir,
            registry_db=tmp_path / "registry.sqlite",
            document_store_root=tmp_path / "document-store",
        )
        run = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
        facts = json.loads((output_dir / "facts.json").read_text(encoding="utf-8"))
        manager_ref, fund_ref = run["identity_refs"][:2]
        assert _fund_entity_refs(facts) == {fund_ref}
        map_paths = [
            output_dir / "identity-map-manager.json",
            output_dir / "identity-map-fund.json",
        ]
        _validate_identity_maps(map_paths)
        assert [
            json.loads(path.read_text(encoding="utf-8"))["entries"][0]["canonical_id"]
            for path in map_paths
        ] == [manager_ref, fund_ref]
        return manager_ref, fund_ref

    original_refs = export("original", original, "out_original")
    newcomer_refs = export("newcomer", newcomer, "out_newcomer")
    assert original_refs[0] != newcomer_refs[0]
    assert original_refs[1] != newcomer_refs[1]
    assert export("original", original, "replay_original") == original_refs
    assert export("newcomer", newcomer, "replay_newcomer") == newcomer_refs


def test_identity_map_rejects_ambiguous_native_keys() -> None:
    from inv_man_intake.emit.identity_map import AmbiguousIdentityError, IdentityResolver

    published_at = "1970-01-01T00:00:00+00:00"
    manager_map = {
        "schema_version": "identity-map/v1",
        "entity_type": "manager",
        "publisher": "stranske/Inv-Man-Intake",
        "published_at": published_at,
        "entries": [
            {
                "canonical_id": "manager:first",
                "aliases": ["alpha"],
                "native_keys": {"firm_id": "firm_shared"},
                "confidence": 0.82,
            },
            {
                "canonical_id": "manager:second",
                "aliases": ["alpha"],
                "native_keys": {"firm_id": "firm_shared"},
                "confidence": 0.82,
            },
        ],
    }
    fund_map = {
        "schema_version": "identity-map/v1",
        "entity_type": "fund",
        "publisher": "stranske/Inv-Man-Intake",
        "published_at": published_at,
        "entries": [
            {
                "canonical_id": "fund:only",
                "aliases": ["beta"],
                "native_keys": {"fund_id": "fund_only"},
                "confidence": 0.82,
            }
        ],
    }
    with pytest.raises(AmbiguousIdentityError, match="firm_shared"):
        IdentityResolver.from_maps(manager_map, fund_map)


def test_stable_identifier_mints_distinct_unicode_fallback_ids() -> None:
    emile_firm = _stable_identifier("", "Émile Partners", "firm")
    mile_firm = _stable_identifier("", "Mile Partners", "firm")
    assert emile_firm == "firm_émile_partners"
    assert mile_firm == "firm_mile_partners"
    assert emile_firm != mile_firm

    advisors_fund = _stable_identifier("", "アドバイザーズ・オポチュニティ", "fund")
    bridge_fund = _stable_identifier("", "ブリッジ・グロース", "fund")
    assert advisors_fund == "fund_アドバイザーズ_オポチュニティ"
    assert bridge_fund == "fund_ブリッジ_グロース"
    assert advisors_fund != bridge_fund


def test_lossless_slug_preserves_distinct_unicode_letters() -> None:
    emile = normalize_entity_name("Émile Partners")
    mile = normalize_entity_name("Mile Partners")
    advisors = normalize_entity_name("株式会社アドバイザーズ")
    bridge = normalize_entity_name("株式会社ブリッジキャピタル")
    assert _lossless_slug(emile) == "émile_partners"
    assert _lossless_slug(mile) == "mile_partners"
    assert _lossless_slug(emile) != _lossless_slug(mile)
    assert _lossless_slug(advisors) != _lossless_slug(bridge)


def test_lossless_slug_uses_identity_digest_for_symbol_only_names() -> None:
    symbols_a = normalize_entity_name("@@@")
    symbols_b = normalize_entity_name("###")
    assert _lossless_slug(symbols_a) == _identity_digest(symbols_a)
    assert _lossless_slug(symbols_b) == _identity_digest(symbols_b)
    assert _lossless_slug(symbols_a) != _lossless_slug(symbols_b)


def test_normalize_entity_name_strips_common_legal_suffixes() -> None:
    assert normalize_entity_name("  Summit   Arc Advisors, L.L.C. ") == "summit arc advisors"
    assert normalize_entity_name("Summit Arc Special Situations L.P.") == (
        "summit arc special situations"
    )


def test_normalize_entity_name_collapses_unicode_spacing_before_id_minting() -> None:
    assert normalize_entity_name("Summit\u00a0Arc Advisors LLC") == "summit arc advisors"


def test_race_overlapping_automatic_registrations_keep_distinct_ownership(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "identity_race.sqlite"
    barrier = threading.Barrier(2)
    results: list[IntakeRegistrationResult] = []
    errors: list[BaseException] = []

    def _register(
        *,
        package_id: str,
        firm_name: str,
        document_id: str,
    ) -> None:
        connection = sqlite3.connect(db_path, timeout=30.0)
        connection.execute("PRAGMA busy_timeout = 30000")
        repository = CoreRepository(connection)
        repository.ensure_core_schema()
        bundle = _bundle(
            package_id=package_id,
            firm_name=firm_name,
            fund_name="Global Opportunities",
        )
        bundle["files"][0]["document_id"] = document_id
        try:
            barrier.wait(timeout=30.0)
            results.append(
                register_intake_bundle(
                    bundle,
                    IngestionService(),
                    core_repository=repository,
                    document_store=InMemoryDocumentStore(),
                )
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            connection.close()

    alpha = threading.Thread(
        target=_register,
        kwargs={
            "package_id": "pkg_alpha",
            "firm_name": "Alpha Advisors",
            "document_id": "doc_alpha",
        },
    )
    beta = threading.Thread(
        target=_register,
        kwargs={
            "package_id": "pkg_beta",
            "firm_name": "Beta Advisors",
            "document_id": "doc_beta",
        },
    )
    alpha.start()
    beta.start()
    alpha.join(timeout=30.0)
    beta.join(timeout=30.0)

    assert not errors
    assert len(results) == 2
    assert all(result.accepted for result in results)
    inspect_connection = sqlite3.connect(db_path)
    inspect_repository = CoreRepository(inspect_connection)
    inspect_repository.ensure_core_schema()
    legacy_fund = inspect_repository.get_fund("fund_global_opportunities")
    scoped_fund = None
    for candidate_id in (
        "fund_global_opportunities__firm_beta_advisors",
        "fund_global_opportunities__firm_alpha_advisors",
    ):
        scoped_fund = inspect_repository.get_fund(candidate_id)
        if scoped_fund is not None:
            break
    assert legacy_fund is not None
    assert scoped_fund is not None
    assert {legacy_fund.firm_id, scoped_fund.firm_id} == {
        "firm_alpha_advisors",
        "firm_beta_advisors",
    }
    assert inspect_repository.count_core_rows() == (2, 2, 2)

    for result in results:
        (document_version,) = result.persisted_documents
        _, document_id = document_version.document_key.split("/", 1)
        document = inspect_repository.get_document(document_id)
        assert document is not None
        fund = inspect_repository.get_fund(document.fund_id)
        assert fund is not None
        if document_id == "doc_alpha":
            assert fund.firm_id == "firm_alpha_advisors"
        else:
            assert fund.firm_id == "firm_beta_advisors"

    inspect_connection.close()


def test_race_explicit_cross_firm_fund_id_rejected_without_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "identity_explicit_race.sqlite"
    seed_connection = sqlite3.connect(db_path)
    seed_repository = CoreRepository(seed_connection)
    seed_repository.ensure_core_schema()
    seed_repository.create_firm(
        Firm(
            firm_id="firm_alpha_advisors",
            legal_name="Alpha Advisors",
            aliases_json=json.dumps(
                [{"name": "Alpha Advisors", "normalized": "alpha advisors"}],
                sort_keys=True,
            ),
            created_at="2026-03-04T08:20:00Z",
        )
    )
    seed_repository.create_fund(
        Fund(
            fund_id="fund_global_opportunities",
            firm_id="firm_alpha_advisors",
            fund_name="Global Opportunities",
            strategy=None,
            asset_class=None,
            created_at="2026-03-04T08:20:00Z",
            aliases_json=json.dumps(
                [{"name": "Global Opportunities", "normalized": "global opportunities"}],
                sort_keys=True,
            ),
        )
    )
    seed_connection.close()

    barrier = threading.Barrier(2)
    results: list[IntakeRegistrationResult] = []
    errors: list[BaseException] = []

    def _register_alpha() -> None:
        connection = sqlite3.connect(db_path, timeout=30.0)
        connection.execute("PRAGMA busy_timeout = 30000")
        repository = CoreRepository(connection)
        repository.ensure_core_schema()
        bundle = _bundle(
            package_id="pkg_alpha",
            firm_name="Alpha Advisors",
            fund_name="Global Opportunities",
        )
        bundle["files"][0]["document_id"] = "doc_alpha"
        try:
            barrier.wait(timeout=30.0)
            results.append(
                register_intake_bundle(
                    bundle,
                    IngestionService(),
                    core_repository=repository,
                    document_store=InMemoryDocumentStore(),
                )
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            connection.close()

    def _register_beta_explicit() -> None:
        connection = sqlite3.connect(db_path, timeout=30.0)
        connection.execute("PRAGMA busy_timeout = 30000")
        repository = CoreRepository(connection)
        repository.ensure_core_schema()
        bundle = _bundle(
            package_id="pkg_beta",
            firm_name="Beta Advisors",
            fund_name="Global Opportunities",
        )
        bundle["metadata"]["fund_id"] = "fund_global_opportunities"
        bundle["files"][0]["document_id"] = "doc_beta"
        try:
            barrier.wait(timeout=30.0)
            results.append(
                register_intake_bundle(
                    bundle,
                    IngestionService(),
                    core_repository=repository,
                    document_store=InMemoryDocumentStore(),
                )
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            connection.close()

    alpha = threading.Thread(target=_register_alpha)
    beta = threading.Thread(target=_register_beta_explicit)
    alpha.start()
    beta.start()
    alpha.join(timeout=30.0)
    beta.join(timeout=30.0)

    assert not errors
    assert len(results) == 2

    accepted = tuple(result for result in results if result.accepted)
    rejected = tuple(result for result in results if not result.accepted)
    assert len(accepted) == 1
    assert len(rejected) == 1
    (failure,) = rejected
    (error,) = failure.errors
    assert error.code == "identity_resolution_error"
    assert failure.persisted_documents == ()
    assert failure.package_id == "pkg_beta"

    inspect_connection = sqlite3.connect(db_path)
    inspect_repository = CoreRepository(inspect_connection)
    assert inspect_repository.count_core_rows() == (1, 1, 1)
    alpha_fund = inspect_repository.get_fund("fund_global_opportunities")
    assert alpha_fund is not None
    assert alpha_fund.firm_id == "firm_alpha_advisors"
    assert inspect_repository.get_document("doc_alpha") is not None
    assert inspect_repository.get_document("doc_beta") is None
    inspect_connection.close()


def test_duplicate_package_id_leaves_no_additional_firm_fund_rows() -> None:
    service = IngestionService()
    repository, store = _registry()
    bundle = _bundle(
        package_id="pkg_summit_arc_dup",
        firm_name="Summit Arc Advisors",
        fund_name="Summit Arc Special Situations",
    )

    first = register_intake_bundle(
        bundle, service, core_repository=repository, document_store=store
    )
    rows_after_first = repository.count_core_rows()

    second = register_intake_bundle(
        bundle, service, core_repository=repository, document_store=store
    )

    assert first.accepted is True
    assert second.accepted is False
    assert second.errors[0].code == "duplicate_package_id"
    assert repository.count_core_rows() == rows_after_first


def test_occupied_scoped_fallback_cannot_capture_unrelated_fund() -> None:
    service = IngestionService()
    repository, store = _registry()
    alpha = _bundle(
        package_id="pkg_alpha", firm_name="Alpha Advisors", fund_name="Global Opportunities"
    )
    assert register_intake_bundle(alpha, service, repository, store).accepted

    beta_income = _bundle(
        package_id="pkg_beta_income", firm_name="Beta Advisors", fund_name="Income"
    )
    scoped_id = "fund_global_opportunities__firm_beta_advisors"
    beta_income["metadata"]["fund_id"] = scoped_id
    assert register_intake_bundle(beta_income, service, repository, store).accepted
    original = repository.get_fund(scoped_id)

    beta_global = _bundle(
        package_id="pkg_beta_global", firm_name="Beta Advisors", fund_name="Global Opportunities"
    )
    result = register_intake_bundle(beta_global, service, repository, store)

    assert not result.accepted
    assert result.errors[0].code == "identity_resolution_error"
    assert repository.get_fund(scoped_id) == original
    assert repository.count_core_rows() == (2, 2, 2)
    with pytest.raises(KeyError, match="unknown package_id=pkg_beta_global"):
        service.get_record("pkg_beta_global")


def test_same_firm_fallback_fund_id_collision_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture_bundle = json.loads(
        Path("tests/fixtures/intake/pdf_primary_bundle.json").read_text(encoding="utf-8")
    )
    service = IngestionService()
    connection = sqlite3.connect(":memory:")
    repository = CoreRepository(connection)
    repository.ensure_core_schema()
    store = InMemoryDocumentStore()

    income = copy.deepcopy(fixture_bundle)
    income["package_id"] = "pkg_north_ridge_income_001"
    income["metadata"]["fund_name"] = "Income"
    income["metadata"]["fund_id"] = "fund_global_opportunities"
    income["files"][0]["document_id"] = "doc_income_001"

    first = register_intake_bundle(income, service, repository, store)
    assert first.accepted
    (income_version,) = first.persisted_documents
    original_fund = repository.get_fund("fund_global_opportunities")
    assert original_fund is not None
    assert original_fund.fund_name == "Income"
    original_rows = tuple(connection.iterdump())

    put_calls: list[tuple[str, str]] = []
    real_put = store.put

    def _recording_put(
        document_key: str,
        file_name: str,
        content: bytes,
        received_at: str,
    ):
        put_calls.append((document_key, file_name))
        return real_put(document_key, file_name, content, received_at)

    monkeypatch.setattr(store, "put", _recording_put)

    colliding = copy.deepcopy(fixture_bundle)
    colliding["package_id"] = "pkg_north_ridge_global_001"
    colliding["metadata"]["fund_name"] = "Global Opportunities"
    colliding["metadata"].pop("fund_id", None)
    colliding["files"][0]["document_id"] = "doc_global_001"

    second = register_intake_bundle(colliding, service, repository, store)

    assert not second.accepted
    (error,) = second.errors
    assert error.code == "identity_resolution_error"
    assert error.path == "metadata"
    assert "fallback fund_id='fund_global_opportunities'" in error.message
    assert second.persisted_documents == ()
    assert put_calls == []
    assert repository.get_fund("fund_global_opportunities") == original_fund
    assert repository.count_core_rows() == (1, 1, 1)
    assert tuple(connection.iterdump()) == original_rows
    assert store.list_versions(income_version.document_key) == (income_version,)
    assert store.list_versions("fund_global_opportunities/doc_global_001") == ()
    with pytest.raises(KeyError, match="unknown package_id=pkg_north_ridge_global_001"):
        service.get_record("pkg_north_ridge_global_001")

    monkeypatch.undo()

    alias_bundle = copy.deepcopy(fixture_bundle)
    alias_bundle["package_id"] = "pkg_north_ridge_income_alias_001"
    alias_bundle["metadata"]["fund_name"] = "Income LP"
    alias_bundle["metadata"].pop("fund_id", None)
    alias_bundle["files"][0]["document_id"] = "doc_income_alias_001"

    alias_result = register_intake_bundle(alias_bundle, service, repository, store)
    assert alias_result.accepted
    assert service.get_record("pkg_north_ridge_income_alias_001").fund_id == (
        "fund_global_opportunities"
    )
    updated_income = repository.get_fund("fund_global_opportunities")
    assert updated_income is not None
    assert updated_income.fund_name == "Income"
    income_aliases = json.loads(updated_income.aliases_json or "[]")
    assert {"name": "Income", "normalized": "income"} in income_aliases
    assert {"name": "Income LP", "normalized": "income"} in income_aliases
    assert repository.count_core_rows() == (1, 1, 2)

    distinct = copy.deepcopy(fixture_bundle)
    distinct["package_id"] = "pkg_north_ridge_global_distinct_001"
    distinct["metadata"]["fund_name"] = "Global Opportunities"
    distinct["metadata"]["fund_id"] = "fund_global_opportunities_distinct"
    distinct["files"][0]["document_id"] = "doc_global_distinct_001"

    distinct_result = register_intake_bundle(distinct, service, repository, store)
    assert distinct_result.accepted
    assert service.get_record("pkg_north_ridge_global_distinct_001").fund_id == (
        "fund_global_opportunities_distinct"
    )
    distinct_fund = repository.get_fund("fund_global_opportunities_distinct")
    assert distinct_fund is not None
    assert distinct_fund.fund_name == "Global Opportunities"
    assert repository.count_core_rows() == (1, 2, 3)
    connection.close()
