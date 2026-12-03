"""Acceptance test for the per-run ``manifest.json`` (#474)."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
from tests.conftest import stage_headless_reference_bundle

from inv_man_intake import run
from inv_man_intake.cli.ingest import main as ingest_main
from inv_man_intake.emit.evidence_objects import evidence_object_filename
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
    inventory = (
        "run.json",
        "metadata.json",
        "threshold-summary.json",
        "explainability.json",
        "validation-queue.json",
        "facts.json",
        "evidence-<sha256>.json",
        "source/<primary_file_name>",
        "manifest.json",
    )
    evidence_files = {evidence_object_filename(item) for item in result.evidence_objects}
    assert evidence_files, "the reference run must exercise evidence output"
    written = {
        file.relative_to(output_dir).as_posix() for file in output_dir.rglob("*") if file.is_file()
    }
    expected = set(inventory) - {"evidence-<sha256>.json", "source/<primary_file_name>"}
    assert written == expected | evidence_files | {f"source/{primary}"}

    runbook = (repo_root / "docs" / "runbooks" / "headless_ingest.md").read_text(encoding="utf-8")
    layout = runbook.partition("\n## Output directory layout\n")[2].split("\n## ", 1)[0]
    named_section, _, supporting_section = layout.partition(
        "\n### Evidence, source, and manifest\n"
    )
    evidence_index = inventory.index("evidence-<sha256>.json")
    named_inventory = inventory[:evidence_index]
    expected_heading = f"### {len(named_inventory)} named JSON artifacts"
    assert (
        expected_heading in named_section.splitlines()
    ), f"expected runbook heading {expected_heading!r}"

    file_row = r"^\| `([^`]+)` \|"
    assert tuple(re.findall(file_row, named_section, re.MULTILINE)) == named_inventory
    assert (
        tuple(re.findall(file_row, supporting_section, re.MULTILINE)) == inventory[evidence_index:]
    )

    monkeypatch.setenv("COLUMNS", "80")
    with pytest.raises(SystemExit) as help_exit:
        ingest_main(["--help"])
    assert help_exit.value.code == 0
    descriptions = {
        "runbook introduction": runbook.split("\n## ", 1)[0],
        "run module docstring": run.__doc__ or "",
        "ingest CLI help": capsys.readouterr().out,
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
