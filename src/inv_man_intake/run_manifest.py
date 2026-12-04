"""Per-run artifact manifest (#474).

A run writes named artifacts (``run.json`` and friends) into an operator-supplied
output directory, but until now those artifacts were discoverable only through
advisory literal strings in the source. This module materializes a
``manifest.json`` that lists every artifact with a stable ID, a ``kind``, and a
SHA-256 hash + byte count computed from the bytes actually written to disk, so a
consumer can discover and verify a run's outputs (``artifact_discipline``).

For fixed run IDs and artifact bytes, the manifest is deterministically ordered
and serialized with ``json.dumps(..., sort_keys=True)`` (via
:func:`run._write_json`). Like the other run artifacts it is local to the
operator-supplied output directory and is never pushed to the fleet telemetry
NDJSON sink.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from inv_man_intake.intake.versioning import compute_sha256
from inv_man_intake.observability.langsmith_fleet import _is_safe_artifact_ref

MANIFEST_NAME = "manifest.json"

# Stable, human-readable kinds for the known named run artifacts; anything else
# falls back to its file suffix so the manifest still classifies new artifacts.
_KIND_BY_NAME = {
    "run.json": "envelope",
    "metadata.json": "data",
    "validation-queue.json": "data",
    "threshold-summary.json": "report",
    "explainability.json": "evidence",
    "facts.json": "tracked_variables",
    "visual-artifacts.json": "evidence",
}


def _artifact_kind(name: str) -> str:
    """Classify an artifact by its file name, defaulting to its suffix."""
    if name.startswith("evidence-") and name.endswith(".json"):
        return "evidence"
    if name in _KIND_BY_NAME:
        return _KIND_BY_NAME[name]
    return "other"


def build_manifest(
    run_id: str,
    trace_id: str | None,
    artifacts: Iterable[Path],
    *,
    root_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a deterministic manifest dict for ``artifacts``.

    Each entry is ``{artifact_id, name, kind, path, sha256, bytes}`` where
    ``sha256`` is :func:`compute_sha256` of the file's on-disk bytes and ``bytes``
    is that file's size. Entries are sorted by relative POSIX path so the
    serialized manifest is byte-stable for fixed IDs and artifact bytes. The
    owning ``run_id`` and ``trace_id`` are recorded at the top level.

    Each artifact is referenced inside the run directory as ``artifact:<path>``;
    that reference is validated with :func:`_is_safe_artifact_ref` (and any ``..``
    traversal segment is rejected) before the file is read, mirroring the safety
    rules the fleet emitter enforces. Absolute on-disk locations are expected
    (artifacts live in an operator-supplied directory); only the in-run-dir
    reference must be a safe relative POSIX path. When ``root_dir`` is omitted,
    nested paths are resolved relative to the common parent of ``artifacts``.

    Raises:
        ValueError: An artifact would produce an unsafe ``artifact:`` reference
            (e.g. an absolute or ``..`` traversal segment in its name) or lies
            outside ``root_dir``.
        OSError: An artifact cannot be read.
    """
    artifact_list = list(artifacts)
    for artifact in artifact_list:
        if ".." in artifact.parts:
            ref = f"artifact:{artifact.name}"
            raise ValueError(
                f"artifact {str(artifact)!r} would produce an unsafe artifact reference: {ref!r}"
            )

    resolved_root = root_dir
    if resolved_root is None and artifact_list:
        try:
            resolved_root = Path(
                os.path.commonpath([artifact.parent for artifact in artifact_list])
            )
        except ValueError:
            resolved_root = None

    indexed: list[tuple[str, Path]] = []
    for artifact in artifact_list:
        if resolved_root is not None:
            try:
                rel_name = artifact.relative_to(resolved_root).as_posix()
            except ValueError as exc:
                raise ValueError(
                    f"artifact {str(artifact)!r} is outside manifest root {str(resolved_root)!r}"
                ) from exc
        else:
            rel_name = artifact.name
        ref = f"artifact:{rel_name}"
        if not _is_safe_artifact_ref(ref):
            raise ValueError(
                f"artifact {str(artifact)!r} would produce an unsafe artifact reference: {ref!r}"
            )
        indexed.append((rel_name, artifact))

    entries: list[dict[str, Any]] = []
    for rel_name, artifact in sorted(indexed, key=lambda item: item[0]):
        content = artifact.read_bytes()
        entries.append(
            {
                "artifact_id": rel_name,
                "name": rel_name,
                "kind": _artifact_kind(rel_name),
                "path": rel_name,
                "sha256": compute_sha256(content),
                "bytes": len(content),
            }
        )
    return {
        "schema_version": "artifact-manifest/v1",
        "run_id": run_id,
        "trace_id": trace_id,
        "tool": "inv-man-ingest",
        "artifacts": entries,
    }
