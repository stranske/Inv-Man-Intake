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
# Shape only: a name such as "LeicesterGrowthFund2024" also fits the LEI branch, so
# match through ``_match_registry_id``, which verifies the check digits.
_REGISTRY_ID = re.compile(
    r"lei_?(?P<lei>[a-z0-9]{18}[0-9]{2})|cik_?(?P<cik>[0-9]{1,10})|crd_(?P<crd>[0-9]+)"
)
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


def _earns_bare_ascii_key(*, local_type: str, native_id: str, ascii_key: str) -> bool:
    """True when this entity alone should publish ``ascii_key`` without a digest qualifier."""
    lossless = _lossless_native_slug(local_type, native_id)
    if re.search(r"[^\x00-\x7f]", lossless):
        return False
    if _ascii_slug_key(lossless) != ascii_key:
        return False
    return lossless == ascii_key


def _slug_drops_letters(native_id: str) -> bool:
    """True when slugging ``native_id`` loses a letter or digit, not just punctuation."""
    value = unicodedata.normalize("NFKC", native_id).casefold()
    return any(char.isalnum() and not char.isascii() for char in value)


def _already_canonical(namespace: str, native_id: str) -> str | None:
    value = unicodedata.normalize("NFKC", native_id).casefold().strip()
    prefix = f"{namespace}:"
    if value.startswith(prefix) and _CANONICAL_KEY.fullmatch(value[len(prefix) :]):
        return value
    return None


def _match_registry_id(slug: str) -> re.Match[str] | None:
    """Match a registry ID, accepting an LEI only if its ISO 7064 MOD 97-10 check passes."""
    match = _REGISTRY_ID.fullmatch(slug)
    if match is None or not match["lei"]:
        return match
    number = int("".join(str(int(char, 36)) for char in match["lei"]))
    return match if number % 97 == 1 else None


def _registry_key(namespace: str, local_type: str, native_id: str) -> str | None:
    """Return the one standard key for any spelling of an LEI, CIK or CRD ID.

    Case, separators, CIK zero-padding and the namespace or local type prefix do
    not change which legal entity a registry ID names.
    """
    slug = _ascii_slug_key(unicodedata.normalize("NFKC", native_id).casefold())
    for prefix in (f"{namespace}_", f"{local_type}_"):
        if slug.startswith(prefix):
            slug = slug.removeprefix(prefix)
            break
    match = _match_registry_id(slug)
    if match is None:
        return None
    if match["cik"]:
        return f"cik_{match['cik'].zfill(10)}"
    if match["crd"]:
        return f"crd_{match['crd']}"
    return f"lei_{match['lei']}"


def _lei_registry_ids(key: str) -> dict[str, str] | None:
    """Read the LEI from an assigned key, so every spelling publishes the same one."""
    match = _match_registry_id(key)
    return {"lei": match["lei"].upper()} if match and match["lei"] else None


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
) -> dict[str, str]:
    """Assign one key per native ID, in registration order.

    Each key depends only on the IDs registered before it, so a later
    registration can neither take a published key nor share one. A conflicting
    ID, explicit canonical IDs included, gets a digest-qualified key.
    """
    assigned: dict[str, str] = {}
    used: set[str] = set()
    for native_id in native_ids:
        registry_key = _registry_key(namespace, local_type, native_id)
        if registry_key is not None and not _slug_drops_letters(native_id):
            # Every spelling of a registry ID is the same legal entity, with or
            # without the namespace, so all of them share the bare key.
            used.add(registry_key)
            assigned[native_id] = registry_key
            continue
        canonical = _already_canonical(namespace, native_id)
        if registry_key is not None:
            base, bare = registry_key, False
        elif canonical is not None:
            base, bare = canonical.removeprefix(f"{namespace}:"), True
        else:
            base = _ascii_slug_key(_lossless_native_slug(local_type, native_id))
            base = base or f"id_{_digest_part(native_id)}"
            bare = _earns_bare_ascii_key(local_type=local_type, native_id=native_id, ascii_key=base)
        key = base if bare else _qualify(base, native_id)
        while key in used:
            key = _qualify(key, native_id)
        used.add(key)
        assigned[native_id] = key
    return assigned


def _qualify(key: str, native_id: str) -> str:
    return f"{key}.u_{_digest_part(native_id)}"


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
    firms = repository.list_firms(by_registration=True)
    funds = repository.list_funds(by_registration=True)

    manager_keys = _assign_ascii_keys(
        namespace="manager",
        native_ids=tuple(firm.firm_id for firm in firms),
        local_type="firm",
    )

    fund_keys = _assign_ascii_keys(
        namespace="fund",
        native_ids=tuple(fund.fund_id for fund in funds),
        local_type="fund",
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
        fund_row_registry_ids = _lei_registry_ids(key)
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
        def list_firms(self, *, by_registration: bool = False) -> tuple[Firm, ...]:
            del by_registration
            return tuple(firms)

        def list_funds(
            self, firm_id: str | None = None, *, by_registration: bool = False
        ) -> tuple[Fund, ...]:
            del firm_id, by_registration
            return tuple(funds)

    return build_identity_maps(_SnapshotRepository(), published_at=published_at)  # type: ignore[arg-type]
