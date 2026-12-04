"""Acceptance test for the per-run ``manifest.json`` (#474)."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
from tests.conftest import stage_headless_reference_bundle

from inv_man_intake import run, run_manifest
from inv_man_intake.cli.ingest import main as ingest_main
from inv_man_intake.emit.evidence_objects import evidence_object_filename
from inv_man_intake.intake.versioning import compute_sha256
from inv_man_intake.run import (
    ARTIFACT_MANIFEST,
    NAMED_JSON_ARTIFACTS,
    SOURCE_DIR_NAME,
    run_pipeline,
)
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
    assert "visual-artifacts.json" in manifest_names
    source_names = {name for name in manifest_names if name.startswith("source/")}
    assert source_names, "reference run must emit a primary source copy"

    assert "facts.json" in artifact_refs
    assert "facts.json" in artifact_ids
    assert "visual-artifacts.json" in artifact_refs
    assert "visual-artifacts.json" in artifact_ids
    assert run_payload["visual_artifacts"] == {"count": 0, "items": []}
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
    assert run_payload["status"] == ("partial" if run_payload["final_score"] is None else "success")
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


def test_runbook_named_artifact_inventory_matches_writer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    fixtures = repo_root / "tests" / "fixtures"
    bundle = json.loads(
        (fixtures / "intake" / "pptx_primary_mixed_bundle.json").read_text(encoding="utf-8")
    )
    primary = "harborline_strategy_review.pptx"
    bundle["files"] = [entry for entry in bundle["files"] if entry["file_name"] == primary]
    shutil.copyfile(fixtures / "extraction" / primary, tmp_path / primary)
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")

    output_dir = tmp_path / "out"
    result = run_pipeline(bundle_path, output_dir=output_dir)
    supporting_inventory = (
        "evidence-<sha256>.json",
        f"{SOURCE_DIR_NAME}/<primary_file_name>",
        ARTIFACT_MANIFEST,
    )
    inventory = (*NAMED_JSON_ARTIFACTS, *supporting_inventory)
    evidence_files = {evidence_object_filename(item) for item in result.evidence_objects}
    assert evidence_files, "the reference run must exercise evidence output"
    written = {
        file.relative_to(output_dir).as_posix() for file in output_dir.rglob("*") if file.is_file()
    }
    expected_non_manifest = (
        set(NAMED_JSON_ARTIFACTS) | evidence_files | {f"{SOURCE_DIR_NAME}/{primary}"}
    )
    assert written == expected_non_manifest | {ARTIFACT_MANIFEST}

    manifest = json.loads((output_dir / ARTIFACT_MANIFEST).read_text(encoding="utf-8"))
    assert {entry["name"] for entry in manifest["artifacts"]} == expected_non_manifest
    assert set(run_manifest._KIND_BY_NAME) == set(NAMED_JSON_ARTIFACTS)

    runbook = (repo_root / "docs" / "runbooks" / "headless_ingest.md").read_text(encoding="utf-8")
    layout = runbook.partition("\n## Output directory layout\n")[2].split("\n## ", 1)[0]
    named_section, _, supporting_section = layout.partition(
        "\n### Evidence, source, and manifest\n"
    )
    named_inventory = inventory[: len(NAMED_JSON_ARTIFACTS)]
    expected_heading = f"### {len(named_inventory)} named JSON artifacts"
    assert (
        expected_heading in named_section.splitlines()
    ), f"expected runbook heading {expected_heading!r}"

    file_row = r"^\| `([^`]+)` \|"
    assert tuple(re.findall(file_row, named_section, re.MULTILINE)) == named_inventory
    assert (
        tuple(re.findall(file_row, supporting_section, re.MULTILINE))
        == inventory[len(NAMED_JSON_ARTIFACTS) :]
    )

    product_contract = (repo_root / "docs" / "PRODUCT_CONTRACT.md").read_text(encoding="utf-8")
    imi7_row = next(
        (line for line in product_contract.splitlines() if line.startswith("| IMI-7 |")),
        "",
    )
    assert imi7_row, "docs/PRODUCT_CONTRACT.md is missing the IMI-7 row"

    monkeypatch.setenv("COLUMNS", "80")
    with pytest.raises(SystemExit) as help_exit:
        ingest_main(["--help"])
    assert help_exit.value.code == 0
    descriptions = {
        "runbook introduction": runbook.split("\n## ", 1)[0],
        "run module docstring": run.__doc__ or "",
        "ingest CLI help": capsys.readouterr().out,
        "product contract IMI-7": imi7_row,
    }
    for label, description in descriptions.items():
        missing = [name for name in inventory if name not in description]
        assert not missing, f"{label} is missing artifacts: {missing}"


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
