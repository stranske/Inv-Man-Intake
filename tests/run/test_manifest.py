"""Acceptance test for the per-run ``manifest.json`` (#474)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.conftest import stage_headless_reference_bundle

from inv_man_intake.intake.versioning import compute_sha256
from inv_man_intake.run import ARTIFACT_MANIFEST, run_pipeline
from inv_man_intake.run_manifest import build_manifest


def test_manifest_hashes_every_non_manifest_artifact(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    manifest_path = output_dir / ARTIFACT_MANIFEST
    assert manifest_path.is_file(), "run did not write manifest.json"

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = {entry["name"]: entry for entry in manifest["artifacts"]}

    on_disk = {
        p.relative_to(output_dir).as_posix()
        for p in output_dir.rglob("*")
        if p.is_file() and p.relative_to(output_dir).as_posix() != ARTIFACT_MANIFEST
    }
    assert set(entries) == on_disk, "manifest must list exactly the non-manifest files"
    assert manifest["schema_version"] == "artifact-manifest/v1"
    assert manifest["tool"] == "inv-man-ingest"

    for name, entry in entries.items():
        content = (output_dir / name).read_bytes()
        assert entry["artifact_id"] == name
        assert entry["sha256"] == compute_sha256(content)
        assert entry["bytes"] == len(content)
        assert entry["path"] == name
        assert entry["artifact_id"]
        assert entry["kind"]

    # The manifest itself is not one of its own entries, and it records the run.
    assert ARTIFACT_MANIFEST not in entries
    assert manifest["run_id"]
    assert "trace_id" in manifest


def test_run_json_lists_facts_and_source_in_artifact_ids(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    manifest = json.loads((output_dir / ARTIFACT_MANIFEST).read_text(encoding="utf-8"))
    manifest_names = {entry["name"] for entry in manifest["artifacts"]}

    run_payload = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
    artifact_refs = set(run_payload["artifact_refs"])
    artifact_ids = set(run_payload["outputs"]["artifact_ids"])

    assert "facts.json" in manifest_names
    source_names = {name for name in manifest_names if name.startswith("source/")}
    assert source_names, "reference run must emit a primary source copy"

    assert "facts.json" in artifact_refs
    assert "facts.json" in artifact_ids
    for source_name in source_names:
        assert source_name in artifact_refs
        assert source_name in artifact_ids

    assert artifact_refs == manifest_names
    assert artifact_ids == manifest_names


def test_run_json_carries_manifest_pointer(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path)
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)
    run_payload = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))

    assert run_payload["schema_version"] == "run-contract/v1"
    assert run_payload["repo"] == "stranske/Inv-Man-Intake"
    assert run_payload["tool"] == "inv-man-ingest"
    assert run_payload["status"] == "success"
    assert run_payload["inputs"]["validated"] is True
    assert run_payload["outputs"]["manifest_ref"] == f"artifact:{ARTIFACT_MANIFEST}"
    assert {
        "run.json",
        "metadata.json",
        "threshold-summary.json",
        "explainability.json",
    } <= set(run_payload["outputs"]["artifact_ids"])
    assert any(
        artifact_id.startswith("evidence-")
        for artifact_id in run_payload["outputs"]["artifact_ids"]
    )
    assert run_payload["manifest"] == f"artifact:{ARTIFACT_MANIFEST}"


def test_build_manifest_rejects_unsafe_artifact_refs(tmp_path: Path) -> None:
    # A ``..`` traversal segment in the path is rejected before any read.
    with pytest.raises(ValueError):
        build_manifest("run-1", None, [tmp_path / "sub" / ".." / "escape.json"])

    # A name that is itself a ``..`` segment yields an unsafe ``artifact:`` ref.
    with pytest.raises(ValueError):
        build_manifest("run-1", None, [tmp_path / "child" / ".."])

    # An absolute path whose ``name`` is safe does not bypass the ``..`` check,
    # but a path whose parts contain ``..`` is always rejected regardless of name.
    with pytest.raises(ValueError):
        build_manifest("run-1", None, [tmp_path / ".." / "escape.json"])


def test_build_manifest_unknown_artifact_kind(tmp_path: Path) -> None:
    # A file whose name is not in _KIND_BY_NAME falls back to kind "other".
    custom = tmp_path / "report.pdf"
    custom.write_bytes(b"binary content")
    result = build_manifest("run-1", None, [custom])
    entry = result["artifacts"][0]
    assert entry["kind"] == "other"
    assert entry["name"] == "report.pdf"
