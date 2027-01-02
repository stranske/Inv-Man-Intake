"""Integration helpers for registering intake bundles from fixture-style payloads."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from json import JSONDecodeError
from pathlib import Path
from typing import Any

from inv_man_intake.contracts.intake_contract import IntakeValidationIssue, validate_intake_payload
from inv_man_intake.data.models import Document, Firm, Fund
from inv_man_intake.data.repository import CoreRepository
from inv_man_intake.intake.models import IngestStatus, IntakeFile
from inv_man_intake.intake.service import IngestionService
from inv_man_intake.intake.versioning import create_fingerprint
from inv_man_intake.storage.document_store import (
    DocumentStore,
    DocumentVersionRecord,
    FilesystemDocumentStore,
)


@dataclass(frozen=True)
class IntakeRegistrationResult:
    """Outcome for one intake bundle registration attempt."""

    accepted: bool
    package_id: str | None
    status: IngestStatus | None
    errors: tuple[IntakeValidationIssue, ...]
    warnings: tuple[IntakeValidationIssue, ...]
    persisted_documents: tuple[DocumentVersionRecord, ...] = ()


def register_intake_bundle(
    bundle: dict[str, Any],
    service: IngestionService,
    core_repository: CoreRepository | None = None,
    document_store: DocumentStore | None = None,
    content_resolver: DocumentContentResolver | None = None,
) -> IntakeRegistrationResult:
    """Validate and register one intake bundle with deterministic errors."""

    if not isinstance(bundle, dict):
        return IntakeRegistrationResult(
            accepted=False,
            package_id=None,
            status=None,
            errors=(
                IntakeValidationIssue(
                    code="invalid_bundle_structure",
                    path="$",
                    message="bundle root must be an object",
                ),
            ),
            warnings=(),
        )

    validation = validate_intake_payload(bundle)
    package_id = _as_non_empty_str(bundle.get("package_id"))
    if not package_id:
        return IntakeRegistrationResult(
            accepted=False,
            package_id=None,
            status=None,
            errors=(
                IntakeValidationIssue(
                    code="missing_package_id",
                    path="package_id",
                    message="package_id is required",
                ),
                *validation.errors,
            ),
            warnings=validation.warnings,
        )

    if not validation.is_valid:
        return IntakeRegistrationResult(
            accepted=False,
            package_id=package_id,
            status=None,
            errors=validation.errors,
            warnings=validation.warnings,
        )

    metadata = bundle["metadata"]
    normalized_firm_name = _normalized_name(_as_non_empty_str(metadata.get("firm_name")))
    normalized_fund_name = _normalized_name(_as_non_empty_str(metadata.get("fund_name")))
    firm_id = _stable_identifier(
        preferred=metadata.get("firm_id"),
        fallback=normalized_firm_name,
        prefix="firm",
    )
    fund_id = _stable_identifier(
        preferred=metadata.get("fund_id"),
        fallback=normalized_fund_name,
        prefix="fund",
    )

    file_entries = [entry for entry in bundle["files"] if isinstance(entry, dict)]
    files = [
        IntakeFile(
            file_name=_as_non_empty_str(entry.get("file_name")),
            role=_as_non_empty_str(entry.get("role")),
            source_ref=_as_non_empty_str(entry.get("source_ref")) or None,
            received_page_hint=_optional_received_page_hint(entry.get("received_page_hint")),
            document_id=_as_non_empty_str(entry.get("document_id")) or None,
        )
        for entry in file_entries
    ]

    initial_firm_id, initial_fund_id = firm_id, fund_id
    if core_repository is not None and document_store is not None:
        core_repository.ensure_core_schema()
        duplicate_message = _duplicate_registration_message(
            service=service,
            package_id=package_id,
            files=files,
        )
        if duplicate_message is not None:
            return IntakeRegistrationResult(
                accepted=False,
                package_id=package_id,
                status=None,
                errors=(
                    IntakeValidationIssue(
                        code="duplicate_package_id",
                        path="package_id",
                        message=duplicate_message,
                    ),
                ),
                warnings=validation.warnings,
            )
        try:
            firm_id, fund_id = core_repository.run_write_serialized(
                lambda: _resolve_firm_fund(
                    core_repository=core_repository,
                    metadata=metadata,
                    initial_firm_id=initial_firm_id,
                    initial_fund_id=initial_fund_id,
                )
            )
        except ValueError as exc:
            return _identity_error_result(package_id, exc, validation.warnings)

    try:
        record = service.receive_package(
            package_id=package_id,
            firm_id=firm_id,
            fund_id=fund_id,
            files=files,
            at=_as_non_empty_str(metadata.get("received_at")),
        )
    except ValueError as exc:
        return IntakeRegistrationResult(
            accepted=False,
            package_id=package_id,
            status=None,
            errors=(
                IntakeValidationIssue(
                    code="duplicate_package_id",
                    path="package_id",
                    message=str(exc),
                ),
            ),
            warnings=validation.warnings,
        )

    persisted_documents: tuple[DocumentVersionRecord, ...] = ()
    if core_repository is not None and document_store is not None:
        try:
            persisted_documents = _persist_accepted_bundle(
                core_repository=core_repository,
                document_store=document_store,
                content_resolver=content_resolver or deterministic_fixture_content,
                package_id=record.package_id,
                firm_id=record.firm_id,
                fund_id=record.fund_id,
                initial_firm_id=initial_firm_id,
                initial_fund_id=initial_fund_id,
                document_ids=record.document_ids,
                metadata=metadata,
                file_entries=file_entries,
            )
        except BaseException as exc:
            # Nothing from this package was committed to the registry, so a corrected retry
            # must not be rejected as a duplicate.
            service.withdraw_package(record.package_id)
            if isinstance(exc, _IdentityClaimError):
                return _identity_error_result(package_id, exc, validation.warnings)
            if not isinstance(exc, _IdentityChangedError):
                raise
            # Another registration committed first and now owns the planned IDs. Each restart
            # needs such a commit, so this cannot loop on its own.
            return register_intake_bundle(
                bundle,
                service,
                core_repository=core_repository,
                document_store=document_store,
                content_resolver=content_resolver,
            )

    return IntakeRegistrationResult(
        accepted=True,
        package_id=record.package_id,
        status=record.status,
        errors=(),
        warnings=validation.warnings,
        persisted_documents=persisted_documents,
    )


class _IdentityChangedError(Exception):
    """The firm/fund IDs planned for a package no longer match the registry."""


class _IdentityClaimError(ValueError):
    """The firm/fund claim was rejected inside the final registration transaction."""


def _identity_error_result(
    package_id: str, error: ValueError, warnings: tuple[IntakeValidationIssue, ...]
) -> IntakeRegistrationResult:
    return IntakeRegistrationResult(
        accepted=False,
        package_id=package_id,
        status=None,
        errors=(
            IntakeValidationIssue(
                code="identity_resolution_error",
                path="metadata",
                message=str(error),
            ),
        ),
        warnings=warnings,
    )


def register_intake_bundle_file(
    path: Path | str,
    service: IngestionService,
    core_repository: CoreRepository | None = None,
    document_store: DocumentStore | None = None,
    content_resolver: DocumentContentResolver | None = None,
) -> IntakeRegistrationResult:
    """Load, validate, and register an intake bundle from disk."""

    bundle_path = Path(path)
    try:
        raw_text = bundle_path.read_text(encoding="utf-8")
    except OSError as exc:
        return IntakeRegistrationResult(
            accepted=False,
            package_id=None,
            status=None,
            errors=(
                IntakeValidationIssue(
                    code="bundle_read_error",
                    path=str(bundle_path),
                    message=_stable_read_error_message(exc),
                ),
            ),
            warnings=(),
        )

    try:
        parsed = json.loads(raw_text)
    except JSONDecodeError as exc:
        return IntakeRegistrationResult(
            accepted=False,
            package_id=None,
            status=None,
            errors=(
                IntakeValidationIssue(
                    code="invalid_json_bundle",
                    path=str(bundle_path),
                    message=(f"malformed JSON at line {exc.lineno}, column {exc.colno}"),
                ),
            ),
            warnings=(),
        )

    if not isinstance(parsed, dict):
        return IntakeRegistrationResult(
            accepted=False,
            package_id=None,
            status=None,
            errors=(
                IntakeValidationIssue(
                    code="invalid_bundle_structure",
                    path=str(bundle_path),
                    message="bundle root must be an object",
                ),
            ),
            warnings=(),
        )

    return register_intake_bundle(
        parsed,
        service,
        core_repository=core_repository,
        document_store=document_store,
        content_resolver=content_resolver,
    )


def register_intake_bundle_to_path(
    bundle_path: Path | str,
    *,
    db_path: Path | str,
    store_root: Path | str,
    service: IngestionService | None = None,
    content_resolver: DocumentContentResolver | None = None,
) -> IntakeRegistrationResult:
    """Register an intake bundle using on-disk SQLite and filesystem document storage."""

    sqlite_path = Path(db_path)
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(sqlite_path)
    try:
        return register_intake_bundle_file(
            bundle_path,
            service or IngestionService(),
            core_repository=CoreRepository(connection),
            document_store=FilesystemDocumentStore(store_root),
            content_resolver=content_resolver,
        )
    finally:
        connection.close()


type DocumentContentResolver = Callable[[dict[str, Any], str], bytes]

_LEGAL_SUFFIX_PATTERN = re.compile(
    r"\b(l\.?\s*l\.?\s*c\.?|l\.?\s*p\.?|ltd\.?|inc\.?)\b\.?$",
    flags=re.IGNORECASE,
)


def deterministic_fixture_content(entry: dict[str, Any], package_id: str) -> bytes:
    """Resolve deterministic bytes for fixture-style intake bundles."""
    file_name = _as_non_empty_str(entry.get("file_name"))
    source_ref = _as_non_empty_str(entry.get("source_ref"))
    return f"{package_id}\n{file_name}\n{source_ref}\n".encode()


def filesystem_content_resolver(base_dir: Path | str) -> DocumentContentResolver:
    """Build a resolver that loads the *real* document bytes for each bundle entry.

    Each entry's ``file_name`` is mapped to a path inside ``base_dir`` and the file's
    actual bytes are returned, so the persisted ``file_hash``/``byte_size`` describe
    the document the extractor parsed rather than fabricated placeholder text. Unlike
    :func:`deterministic_fixture_content`, this resolver never synthesizes content and
    never silently falls back to fabricated bytes: a missing or unreadable source file
    raises ``FileNotFoundError`` so the gap is surfaced instead of masked.
    """

    resolved_base = Path(base_dir).resolve()

    def _resolve(entry: dict[str, Any], package_id: str) -> bytes:
        file_name = _as_non_empty_str(entry.get("file_name"))
        if not file_name:
            raise ValueError("intake entry is missing a file_name; cannot resolve real content")
        source_path = (resolved_base / file_name).resolve()
        try:
            source_path.relative_to(resolved_base)
        except ValueError as exc:
            raise ValueError(
                f"intake entry file_name {file_name!r} escapes the content base directory"
            ) from exc
        try:
            return source_path.read_bytes()
        except OSError as exc:
            raise FileNotFoundError(
                f"real document bytes not found for {file_name!r} at {source_path}"
            ) from exc

    return _resolve


def _persist_accepted_bundle(
    *,
    core_repository: CoreRepository,
    document_store: DocumentStore,
    content_resolver: DocumentContentResolver,
    package_id: str,
    firm_id: str,
    fund_id: str,
    initial_firm_id: str,
    initial_fund_id: str,
    document_ids: tuple[str, ...],
    metadata: dict[str, Any],
    file_entries: list[dict[str, Any]],
) -> tuple[DocumentVersionRecord, ...]:
    """Commit a package's firm, fund and documents to the registry, or none of them."""
    core_repository.ensure_core_schema()
    received_at = _as_non_empty_str(metadata.get("received_at"))
    source_channel = _as_non_empty_str(metadata.get("source_channel"))
    version_date = _version_date(metadata, received_at)

    # Resolve content before taking the write lock: resolvers run caller code and file I/O.
    contents = [content_resolver(entry, package_id) for entry in file_entries]

    def _plan() -> list[tuple[Document, bool]]:
        pending: list[tuple[Document, bool]] = []
        for document_id, entry, content in zip(document_ids, file_entries, contents, strict=True):
            source_ref = _as_non_empty_str(entry.get("source_ref")) or None
            received_page_hint = _optional_received_page_hint(entry.get("received_page_hint"))
            existing = core_repository.get_document(document_id)
            if existing is not None:
                source_ref, received_page_hint = _merge_document_lineage(
                    existing=existing,
                    source_ref=source_ref,
                    received_page_hint=received_page_hint,
                )
            # Same hash source as document_store.put, so this is the hash that will be stored.
            fingerprint = create_fingerprint(content=content, received_at=received_at)
            document = Document(
                document_id=document_id,
                fund_id=fund_id,
                file_name=_as_non_empty_str(entry.get("file_name")),
                file_hash=fingerprint.sha256,
                received_at=fingerprint.received_at,
                version_date=version_date,
                source_channel=source_channel,
                created_at=received_at,
                source_ref=source_ref,
                received_page_hint=received_page_hint,
            )
            if existing is not None:
                _ensure_document_invariants(existing=existing, incoming=document)
            pending.append((document, existing is not None))
        return pending

    # Validate every file before the first store write: the store cannot roll back, so a
    # rejected package must not leave orphan versions (#697).
    planned = core_repository.run_write_serialized(_plan)

    # Store writes can be slow, so they must not hold the registry's write lock.
    versions = tuple(
        document_store.put(
            document_key=_document_key(fund_id=fund_id, document_id=document.document_id),
            file_name=document.file_name,
            content=content,
            received_at=received_at,
        )
        for (document, _), content in zip(planned, contents, strict=True)
    )

    def _commit() -> None:
        # Other registrations may have committed during the store writes: resolve and check again.
        try:
            claimed = _resolve_firm_fund(
                core_repository=core_repository,
                metadata=metadata,
                initial_firm_id=initial_firm_id,
                initial_fund_id=initial_fund_id,
            )
            if claimed != (firm_id, fund_id):
                raise _IdentityChangedError
            _upsert_firm_and_fund(
                core_repository=core_repository,
                firm_id=firm_id,
                fund_id=fund_id,
                metadata=metadata,
                received_at=received_at,
            )
        except ValueError as exc:
            raise _IdentityClaimError(str(exc)) from exc
        for (document, is_update), version in zip(_plan(), versions, strict=True):
            stored = replace(document, file_hash=version.file_hash, received_at=version.received_at)
            if is_update:
                core_repository.update_document(stored)
            else:
                core_repository.create_document(stored)

    # One write transaction covers the final checks and every registry write, so a failure
    # leaves the firm, fund and document rows as they were.
    core_repository.run_write_serialized(_commit)
    return versions


def _as_non_empty_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _optional_received_page_hint(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("received_page_hint must be a positive integer")
    if value < 1:
        raise ValueError("received_page_hint must be a positive integer")
    return value


def _merge_document_lineage(
    *,
    existing: Document,
    source_ref: str | None,
    received_page_hint: int | None,
) -> tuple[str | None, int | None]:
    """Keep stored lineage when a later registration omits optional provenance."""
    merged_ref = source_ref if source_ref is not None else existing.source_ref
    if (
        source_ref is not None
        and existing.source_ref is not None
        and source_ref != existing.source_ref
    ):
        raise ValueError(
            f"document_id={existing.document_id!r} collision: "
            f"source_ref={existing.source_ref!r}->{source_ref!r}"
        )

    merged_hint = (
        received_page_hint if received_page_hint is not None else existing.received_page_hint
    )
    if (
        received_page_hint is not None
        and existing.received_page_hint is not None
        and received_page_hint != existing.received_page_hint
    ):
        raise ValueError(
            f"document_id={existing.document_id!r} collision: "
            f"received_page_hint={existing.received_page_hint!r}->{received_page_hint!r}"
        )
    return merged_ref, merged_hint


def normalize_entity_name(name: str) -> str:
    """Normalize a firm or fund name, stripping trailing legal suffix chains."""
    normalized = _normalized_name(name)
    previous = None
    while previous != normalized:
        previous = normalized
        normalized = _LEGAL_SUFFIX_PATTERN.sub("", normalized).strip()
        normalized = normalized.rstrip(",").strip()
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized


def _identity_digest(normalized_name: str) -> str:
    return hashlib.sha256(normalized_name.encode("utf-8")).hexdigest()[:12]


def _lossless_slug(normalized_name: str) -> str:
    """Build a slug that preserves Unicode letters so distinct names stay distinct."""
    slug = re.sub(r"[^\w]+", "_", normalized_name, flags=re.UNICODE).strip("_")
    if slug:
        return slug
    return _identity_digest(normalized_name)


def _stable_identifier(preferred: Any, fallback: Any, prefix: str) -> str:
    preferred_value = _as_non_empty_str(preferred)
    if preferred_value:
        return preferred_value

    fallback_value = normalize_entity_name(_as_non_empty_str(fallback))
    return f"{prefix}_{_lossless_slug(fallback_value)}"


def _normalized_name(name: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", name).casefold()).strip()


def _document_key(*, fund_id: str, document_id: str) -> str:
    return f"{fund_id}/{document_id}"


def _version_date(metadata: dict[str, Any], received_at: str) -> str:
    explicit_version_date = _as_non_empty_str(metadata.get("version_date"))
    if explicit_version_date and _is_iso_date(explicit_version_date):
        return explicit_version_date
    return received_at[:10]


def _is_iso_date(value: str) -> bool:
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _duplicate_registration_message(
    *,
    service: IngestionService,
    package_id: str,
    files: list[IntakeFile],
) -> str | None:
    try:
        service.get_record(package_id)
    except KeyError:
        pass
    else:
        return f"package_id={package_id} already exists"

    try:
        document_ids = IngestionService._resolve_document_ids(package_id=package_id, files=files)
    except ValueError as exc:
        return str(exc)
    for document_id in document_ids:
        try:
            existing = service.get_record_by_document(document_id)
        except KeyError:
            continue
        return f"document_id={document_id} already exists on package_id={existing.package_id}"
    return None


def _resolve_firm_fund(
    *,
    core_repository: CoreRepository,
    metadata: dict[str, Any],
    initial_firm_id: str,
    initial_fund_id: str,
) -> tuple[str, str]:
    firm_name = _as_non_empty_str(metadata.get("firm_name")) or initial_firm_id
    firm_id = _resolve_firm_id(
        core_repository=core_repository,
        explicit_id=_as_non_empty_str(metadata.get("firm_id")),
        fallback_id=initial_firm_id,
        name=firm_name,
    )
    fund_name = _as_non_empty_str(metadata.get("fund_name")) or initial_fund_id
    fund_id = _resolve_fund_id(
        core_repository=core_repository,
        explicit_id=_as_non_empty_str(metadata.get("fund_id")),
        fallback_id=initial_fund_id,
        firm_id=firm_id,
        name=fund_name,
    )
    return firm_id, fund_id


def _upsert_firm_and_fund(
    *,
    core_repository: CoreRepository,
    firm_id: str,
    fund_id: str,
    metadata: dict[str, Any],
    received_at: str,
) -> None:
    firm_name = _as_non_empty_str(metadata.get("firm_name")) or firm_id
    if core_repository.get_firm(firm_id) is None:
        core_repository.create_firm(
            Firm(
                firm_id=firm_id,
                legal_name=firm_name,
                aliases_json=_aliases_json_for_name(firm_name),
                created_at=received_at,
            )
        )
    else:
        _append_firm_alias(core_repository, firm_id, firm_name)

    fund_name = _as_non_empty_str(metadata.get("fund_name")) or fund_id
    fund = Fund(
        fund_id=fund_id,
        firm_id=firm_id,
        fund_name=fund_name,
        strategy=_as_non_empty_str(metadata.get("strategy")) or None,
        asset_class=_as_non_empty_str(metadata.get("asset_class")) or None,
        created_at=received_at,
        aliases_json=_aliases_json_for_name(fund_name),
    )
    existing_fund = core_repository.get_fund(fund_id)
    if existing_fund is None:
        core_repository.create_fund(fund)
    else:
        merged_fund = _merge_fund(existing=existing_fund, incoming=fund)
        if merged_fund != existing_fund:
            core_repository.update_fund(merged_fund)


def _resolve_firm_id(
    *,
    core_repository: CoreRepository,
    explicit_id: str,
    fallback_id: str,
    name: str,
) -> str:
    if explicit_id:
        return explicit_id

    normalized = normalize_entity_name(name)
    matches = [
        firm.firm_id for firm in core_repository.list_firms() if _firm_has_alias(firm, normalized)
    ]
    unique_matches = sorted(set(matches))
    if len(unique_matches) > 1:
        raise ValueError(
            f"ambiguous firm identity for normalized_name={normalized!r}: "
            + ", ".join(unique_matches)
        )
    if unique_matches:
        return unique_matches[0]

    existing = core_repository.get_firm(fallback_id)
    if existing is not None and not _firm_has_alias(existing, normalized):
        disambiguated = f"{fallback_id}__{_identity_digest(normalized)}"
        if core_repository.get_firm(disambiguated) is not None:
            raise ValueError(f"fallback firm_id={disambiguated!r} is already in use")
        return disambiguated
    return fallback_id


def _resolve_fund_id(
    *,
    core_repository: CoreRepository,
    explicit_id: str,
    fallback_id: str,
    firm_id: str,
    name: str,
) -> str:
    if explicit_id:
        _ensure_fund_belongs_to_firm(core_repository, explicit_id, firm_id)
        return explicit_id

    normalized = normalize_entity_name(name)
    matches = [
        fund.fund_id
        for fund in core_repository.list_funds(firm_id)
        if _fund_has_alias(fund, normalized)
    ]
    unique_matches = sorted(set(matches))
    if len(unique_matches) > 1:
        raise ValueError(
            f"ambiguous fund identity for firm_id={firm_id!r}, normalized_name={normalized!r}: "
            + ", ".join(unique_matches)
        )
    if unique_matches:
        return unique_matches[0]

    # Keep legacy fallback IDs unless another firm or another fund under this firm owns the ID.
    existing = core_repository.get_fund(fallback_id)
    if existing is not None:
        if existing.firm_id != firm_id:
            fallback_id = f"{fallback_id}__{firm_id}"
            if core_repository.get_fund(fallback_id) is not None:
                raise ValueError(f"fallback fund_id={fallback_id!r} is already in use")
        elif not _fund_has_alias(existing, normalized):
            raise ValueError(
                f"fallback fund_id={fallback_id!r} is already in use by "
                f"fund_name={existing.fund_name!r} under firm_id={firm_id!r}"
            )
    return fallback_id


def _ensure_fund_belongs_to_firm(
    core_repository: CoreRepository, fund_id: str, firm_id: str
) -> None:
    existing = core_repository.get_fund(fund_id)
    if existing is not None and existing.firm_id != firm_id:
        raise ValueError(
            f"fund_id={fund_id!r} belongs to firm_id={existing.firm_id!r}, not firm_id={firm_id!r}"
        )


def _firm_has_alias(firm: Firm, normalized_name: str) -> bool:
    if normalize_entity_name(firm.legal_name) == normalized_name:
        return True
    return any(
        normalize_entity_name(str(alias["name"])) == normalized_name
        for alias in _load_alias_entries(firm.aliases_json)
        if isinstance(alias.get("name"), str)
    )


def _fund_has_alias(fund: Fund, normalized_name: str) -> bool:
    if normalize_entity_name(fund.fund_name) == normalized_name:
        return True
    return any(
        normalize_entity_name(str(alias["name"])) == normalized_name
        for alias in _load_alias_entries(fund.aliases_json)
        if isinstance(alias.get("name"), str)
    )


def _append_firm_alias(
    core_repository: CoreRepository,
    firm_id: str,
    name: str,
) -> None:
    firm = core_repository.get_firm(firm_id)
    if firm is None:
        raise KeyError(f"unknown firm_id={firm_id}")

    updated = _merge_alias_entries(firm.aliases_json, name)
    if updated != firm.aliases_json:
        core_repository.update_firm_aliases(firm_id, updated)


def _aliases_json_for_name(name: str) -> str:
    return _merge_alias_entries(None, name)


def _merge_alias_entries(aliases_json: str | None, name: str) -> str:
    entries = _load_alias_entries(aliases_json)
    normalized = normalize_entity_name(name)
    if not any(entry.get("name") == name for entry in entries):
        entries.append({"name": name, "normalized": normalized})

    entries.sort(key=lambda entry: (str(entry.get("normalized", "")), str(entry.get("name", ""))))
    return json.dumps(entries, sort_keys=True)


def _load_alias_entries(aliases_json: str | None) -> list[dict[str, str]]:
    if aliases_json is None:
        return []
    try:
        parsed = json.loads(aliases_json)
    except JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []

    entries: list[dict[str, str]] = []
    for item in parsed:
        if isinstance(item, str):
            entries.append({"name": item, "normalized": normalize_entity_name(item)})
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            name = str(item["name"])
            normalized = item.get("normalized")
            entries.append(
                {
                    "name": name,
                    "normalized": (
                        str(normalized)
                        if isinstance(normalized, str)
                        else normalize_entity_name(name)
                    ),
                }
            )
    return entries


def _merge_fund(*, existing: Fund, incoming: Fund) -> Fund:
    """Preserve canonical fund identity while recording incoming name variants."""
    return replace(
        existing,
        fund_name=existing.fund_name,
        strategy=incoming.strategy if incoming.strategy is not None else existing.strategy,
        asset_class=(
            incoming.asset_class if incoming.asset_class is not None else existing.asset_class
        ),
        aliases_json=_merge_alias_entries(existing.aliases_json, incoming.fund_name),
    )


def _ensure_document_invariants(*, existing: Document, incoming: Document) -> None:
    """Reject document_id collisions where structural identity or provenance changed."""
    mismatches: list[str] = []
    if existing.fund_id != incoming.fund_id:
        mismatches.append(f"fund_id={existing.fund_id!r}->{incoming.fund_id!r}")
    if existing.file_hash != incoming.file_hash:
        mismatches.append(f"file_hash={existing.file_hash!r}->{incoming.file_hash!r}")
    if existing.source_channel != incoming.source_channel:
        mismatches.append(
            f"source_channel={existing.source_channel!r}->{incoming.source_channel!r}"
        )
    if mismatches:
        raise ValueError(
            f"document_id={incoming.document_id!r} collision: " + ", ".join(mismatches)
        )


def _stable_read_error_message(exc: OSError) -> str:
    """Normalize OSError text for deterministic malformed-bundle output."""
    if isinstance(exc, FileNotFoundError):
        return "bundle file not found"
    if isinstance(exc, PermissionError):
        return "bundle file is not readable"
    if isinstance(exc, IsADirectoryError):
        return "bundle path must reference a file"
    return "failed to read bundle file"
