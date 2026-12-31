"""Build and resolve ``identity-map/v1`` snapshots for intake registry entities."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from inv_man_intake.data.models import Firm, Fund
from inv_man_intake.data.repository import CoreRepository
from inv_man_intake.intake.integration import normalize_entity_name

_PUBLISHER = "stranske/Inv-Man-Intake"
_CANONICAL_KEY = re.compile(r"[a-z0-9][a-z0-9_.:-]*")
_LEI_FUND_ID = re.compile(r"^fund:lei_([A-Za-z0-9]{20})$", re.IGNORECASE)
_NATIVE_KEY_FIRM = "firm_id"
_NATIVE_KEY_FUND = "fund_id"
_QUALIFIER_DIGEST_LEN = 12
_LOGGER = logging.getLogger(__name__)


class AmbiguousIdentityError(ValueError):
    """Raised when a native registry key maps to more than one canonical ID."""


def _digest_part(native_id: str) -> str:
    return sha256(native_id.encode("utf-8")).hexdigest()[:_QUALIFIER_DIGEST_LEN]


def _lossless_native_slug(local_type: str, native_id: str) -> str:
    value = unicodedata.normalize("NFKC", native_id).casefold().strip()
    if value.startswith(f"{local_type}_"):
        return value.removeprefix(f"{local_type}_").strip("_")
    return _ascii_slug_key(value)


def _ascii_slug_key(slug: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", slug).strip("_")


def _already_canonical(namespace: str, native_id: str) -> str | None:
    value = unicodedata.normalize("NFKC", native_id).casefold().strip()
    prefix = f"{namespace}:"
    if value.startswith(prefix) and _CANONICAL_KEY.fullmatch(value[len(prefix) :]):
        return value
    return None


def _lei_canonical_fund_id(native_id: str) -> tuple[str, dict[str, str]] | None:
    match = _LEI_FUND_ID.match(native_id.strip())
    if match is None:
        return None
    lei = match.group(1).upper()
    return f"fund:lei_{lei.lower()}", {"lei": lei}


def _aliases_for_entity(*, legal_name: str, aliases_json: str | None) -> list[str]:
    aliases: list[str] = []
    normalized_legal = normalize_entity_name(legal_name)
    if normalized_legal:
        aliases.append(normalized_legal)
    if aliases_json:
        try:
            loaded = json.loads(aliases_json)
        except json.JSONDecodeError as exc:
            _LOGGER.warning(
                "Ignoring malformed aliases_json for %r (%s); using legal-name aliases only",
                legal_name,
                exc,
            )
            loaded = None
        if isinstance(loaded, list):
            for item in loaded:
                if not isinstance(item, dict):
                    continue
                normalized = item.get("normalized")
                if isinstance(normalized, str) and normalized and normalized not in aliases:
                    aliases.append(normalized)
    if not aliases:
        aliases = [legal_name.casefold().strip() or legal_name]
    return aliases


def _assign_ascii_keys(
    *,
    namespace: str,
    native_ids: Sequence[str],
    local_type: str,
    fixed_canonical: Mapping[str, str],
) -> dict[str, str]:
    assigned: dict[str, str] = dict(fixed_canonical)
    used_suffixes: set[str] = set(fixed_canonical.values())
    pending: list[tuple[str, str]] = []
    for native_id in native_ids:
        if native_id in assigned:
            continue
        canonical = _already_canonical(namespace, native_id)
        if canonical is not None:
            suffix = canonical.removeprefix(f"{namespace}:")
            assigned[native_id] = suffix
            used_suffixes.add(suffix)
            continue
        lossless = _lossless_native_slug(local_type, native_id)
        if not lossless:
            pending.append((native_id, f"id_{_digest_part(native_id)}"))
            continue
        ascii_key = _ascii_slug_key(lossless) or f"id_{_digest_part(native_id)}"
        pending.append((native_id, ascii_key))

    by_ascii: dict[str, list[str]] = {}
    for native_id, ascii_key in pending:
        by_ascii.setdefault(ascii_key, []).append(native_id)

    def _qualify(native_id: str, ascii_key: str) -> str:
        return f"{ascii_key}.u_{_digest_part(native_id)}"

    def _take_ascii_or_qualify(native_id: str, ascii_key: str) -> str:
        if ascii_key not in used_suffixes:
            used_suffixes.add(ascii_key)
            return ascii_key
        qualified = _qualify(native_id, ascii_key)
        used_suffixes.add(qualified)
        return qualified

    for ascii_key, grouped_native_ids in by_ascii.items():
        ordered = sorted(grouped_native_ids)
        if len(ordered) == 1:
            native_id = ordered[0]
            lossless = _lossless_native_slug(local_type, native_id)
            if re.search(r"[^\x00-\x7f]", lossless):
                qualified = _qualify(native_id, ascii_key)
                used_suffixes.add(qualified)
                assigned[native_id] = qualified
            else:
                assigned[native_id] = _take_ascii_or_qualify(native_id, ascii_key)
            continue
        bare_holder: str | None = None
        for native_id in ordered:
            lossless = _lossless_native_slug(local_type, native_id)
            if re.search(r"[^\x00-\x7f]", lossless):
                continue
            if _ascii_slug_key(lossless) == ascii_key:
                bare_holder = native_id
                break
        for native_id in ordered:
            if native_id == bare_holder and ascii_key not in used_suffixes:
                used_suffixes.add(ascii_key)
                assigned[native_id] = ascii_key
            else:
                qualified = _qualify(native_id, ascii_key)
                used_suffixes.add(qualified)
                assigned[native_id] = qualified
    return assigned


def _map_entry(
    *,
    entity_type: str,
    canonical_id: str,
    native_id: str,
    native_key: str,
    aliases: list[str],
    registry_ids: dict[str, str] | None,
    confidence: float,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "canonical_id": f"{entity_type}:{canonical_id}",
        "aliases": aliases,
        "native_keys": {native_key: native_id},
        "confidence": confidence,
    }
    if registry_ids:
        entry["registry_ids"] = registry_ids
    return entry


def build_identity_maps(
    repository: CoreRepository,
    *,
    published_at: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return manager and fund identity-map/v1 documents for the whole registry."""
    firms = repository.list_firms()
    funds = repository.list_funds()

    manager_fixed: dict[str, str] = {}
    for firm in firms:
        canonical = _already_canonical("manager", firm.firm_id)
        if canonical is not None:
            manager_fixed[firm.firm_id] = canonical.removeprefix("manager:")

    manager_keys = _assign_ascii_keys(
        namespace="manager",
        native_ids=tuple(firm.firm_id for firm in firms),
        local_type="firm",
        fixed_canonical=manager_fixed,
    )

    fund_fixed: dict[str, str] = {}
    fund_registry: dict[str, dict[str, str]] = {}
    for fund in funds:
        lei = _lei_canonical_fund_id(fund.fund_id)
        if lei is not None:
            canonical_id, registry_ids = lei
            fund_fixed[fund.fund_id] = canonical_id.removeprefix("fund:")
            fund_registry[fund.fund_id] = registry_ids
            continue
        canonical = _already_canonical("fund", fund.fund_id)
        if canonical is not None:
            fund_fixed[fund.fund_id] = canonical.removeprefix("fund:")

    fund_keys = _assign_ascii_keys(
        namespace="fund",
        native_ids=tuple(fund.fund_id for fund in funds),
        local_type="fund",
        fixed_canonical=fund_fixed,
    )

    manager_entries: list[dict[str, Any]] = []
    for firm in sorted(firms, key=lambda item: item.firm_id):
        key = manager_keys[firm.firm_id]
        manager_entries.append(
            _map_entry(
                entity_type="manager",
                canonical_id=key,
                native_id=firm.firm_id,
                native_key=_NATIVE_KEY_FIRM,
                aliases=_aliases_for_entity(
                    legal_name=firm.legal_name,
                    aliases_json=firm.aliases_json,
                ),
                registry_ids=None,
                confidence=0.82,
            )
        )

    fund_entries: list[dict[str, Any]] = []
    for fund in sorted(funds, key=lambda item: item.fund_id):
        key = fund_keys[fund.fund_id]
        fund_row_registry_ids = fund_registry.get(fund.fund_id)
        fund_entries.append(
            _map_entry(
                entity_type="fund",
                canonical_id=key,
                native_id=fund.fund_id,
                native_key=_NATIVE_KEY_FUND,
                aliases=_aliases_for_entity(
                    legal_name=fund.fund_name,
                    aliases_json=fund.aliases_json,
                ),
                registry_ids=fund_row_registry_ids,
                confidence=1.0 if fund_row_registry_ids else 0.82,
            )
        )

    manager_map: dict[str, Any] = {
        "schema_version": "identity-map/v1",
        "entity_type": "manager",
        "publisher": _PUBLISHER,
        "published_at": published_at,
        "entries": manager_entries,
    }
    fund_map: dict[str, Any] = {
        "schema_version": "identity-map/v1",
        "entity_type": "fund",
        "publisher": _PUBLISHER,
        "published_at": published_at,
        "entries": fund_entries,
    }
    return manager_map, fund_map


def filter_identity_map_to_native_id(
    identity_map: dict[str, Any],
    *,
    native_key: str,
    native_id: str,
) -> dict[str, Any]:
    """Return a per-run identity-map/v1 view containing only ``native_id``."""
    entries = identity_map.get("entries")
    if not isinstance(entries, list):
        raise ValueError("identity map is missing entries")
    filtered = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entry.get("native_keys"), dict)
        and entry["native_keys"].get(native_key) == native_id
    ]
    if not filtered:
        raise KeyError(f"identity map has no entry for native {native_key}={native_id!r}")
    return {**identity_map, "entries": filtered}


@dataclass(frozen=True)
class IdentityResolver:
    """Resolve intake ``firm_id`` / ``fund_id`` native keys to canonical backplane refs."""

    _manager_by_native: dict[str, str]
    _fund_by_native: dict[str, str]

    @classmethod
    def from_repository(
        cls,
        repository: CoreRepository,
        *,
        published_at: str,
    ) -> tuple[IdentityResolver, dict[str, Any], dict[str, Any]]:
        manager_map, fund_map = build_identity_maps(repository, published_at=published_at)
        return cls.from_maps(manager_map, fund_map), manager_map, fund_map

    @classmethod
    def from_maps(
        cls,
        manager_map: Mapping[str, Any],
        fund_map: Mapping[str, Any],
    ) -> IdentityResolver:
        manager_by_native = _native_index(manager_map, native_key=_NATIVE_KEY_FIRM)
        fund_by_native = _native_index(fund_map, native_key=_NATIVE_KEY_FUND)
        return cls(_manager_by_native=manager_by_native, _fund_by_native=fund_by_native)

    @classmethod
    def for_legacy_native_pair(cls, firm_id: str, fund_id: str) -> IdentityResolver:
        published_at = "1970-01-01T00:00:00+00:00"
        firms = (Firm(firm_id=firm_id, legal_name=firm_id, aliases_json=None, created_at=""),)
        funds = (
            Fund(
                fund_id=fund_id,
                firm_id=firm_id,
                fund_name=fund_id,
                strategy=None,
                asset_class=None,
                created_at="",
                aliases_json=None,
            ),
        )
        manager_map, fund_map = _maps_from_rows(firms=firms, funds=funds, published_at=published_at)
        return cls.from_maps(manager_map, fund_map)

    def entity_refs(self, firm_id: str, fund_id: str) -> tuple[str, str]:
        return self.manager_ref(firm_id), self.fund_ref(fund_id)

    def manager_ref(self, firm_id: str) -> str:
        return self._resolve(self._manager_by_native, firm_id, label="manager")

    def fund_ref(self, fund_id: str) -> str:
        return self._resolve(self._fund_by_native, fund_id, label="fund")

    @staticmethod
    def _resolve(index: Mapping[str, str], native_id: str, *, label: str) -> str:
        if native_id not in index:
            raise KeyError(f"unknown native {label} key {native_id!r}")
        return index[native_id]


def _native_index(identity_map: Mapping[str, Any], *, native_key: str) -> dict[str, str]:
    entries = identity_map.get("entries")
    if not isinstance(entries, list):
        return {}
    index: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        canonical_id = entry.get("canonical_id")
        native_keys = entry.get("native_keys")
        if not isinstance(canonical_id, str) or not isinstance(native_keys, dict):
            continue
        native_id = native_keys.get(native_key)
        if not isinstance(native_id, str):
            continue
        existing = index.get(native_id)
        if existing is not None and existing != canonical_id:
            raise AmbiguousIdentityError(
                f"identity map lists multiple canonical IDs for native key {native_id!r}"
            )
        index[native_id] = canonical_id
    return index


def _maps_from_rows(
    *,
    firms: Sequence[Firm],
    funds: Sequence[Fund],
    published_at: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    class _SnapshotRepository:
        def list_firms(self) -> tuple[Firm, ...]:
            return tuple(firms)

        def list_funds(self, firm_id: str | None = None) -> tuple[Fund, ...]:
            del firm_id
            return tuple(funds)

    return build_identity_maps(_SnapshotRepository(), published_at=published_at)  # type: ignore[arg-type]
