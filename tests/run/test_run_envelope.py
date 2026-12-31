"""Run envelope identity and status (#1143)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from tests.conftest import stage_headless_reference_bundle

import inv_man_intake.run as run_module
from inv_man_intake.run import (
    DEFAULT_THRESHOLD_CONFIG_PATH,
    _bundle_file_bytes,
    derive_run_id,
    run_pipeline,
)

if TYPE_CHECKING:
    from inv_man_intake.v1_smoke import V1SmokeArtifacts

_BYTE_IDENTICAL_ARTIFACTS = (
    "metadata.json",
    "threshold-summary.json",
    "explainability.json",
    "validation-queue.json",
    "facts.json",
    "visual-artifacts.json",
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _assert_matching_run_ids(first_out: Path, second_out: Path) -> None:
    run1 = json.loads((first_out / "run.json").read_text(encoding="utf-8"))
    run2 = json.loads((second_out / "run.json").read_text(encoding="utf-8"))
    assert run1["run_id"] == run2["run_id"]


def _emit_reference_run(out_dir: Path) -> None:
    script = _repo_root() / "scripts" / "emit_reference_run.sh"
    subprocess.run([str(script), str(out_dir)], cwd=_repo_root(), check=True)


def _emit_reference_run_twice(first_out: Path, second_out: Path) -> None:
    _emit_reference_run(first_out)
    _emit_reference_run(second_out)


def test_derive_run_id_is_content_addressed() -> None:
    shared = {
        "bundle_bytes": b'{"package_id": "pkg-a"}',
        "file_bytes": [("z.pdf", b"pdf"), ("a.pdf", b"other")],
        "threshold_config_bytes": b"threshold:v1",
        "package_id": "pkg-a",
    }
    first = derive_run_id(**shared)
    second = derive_run_id(**shared)
    assert first == second
    assert re.fullmatch(r"run_[0-9a-f]{32}", first)

    varied_package = derive_run_id(**{**shared, "package_id": "pkg-b"})
    assert varied_package != first

    varied_file_order = derive_run_id(
        **{
            **shared,
            "file_bytes": [("a.pdf", b"other"), ("z.pdf", b"pdf")],
        }
    )
    assert varied_file_order == first


def test_derive_run_id_omits_absent_operator_decision() -> None:
    shared = {
        "bundle_bytes": b'{"package_id": "pkg-a"}',
        "file_bytes": [("doc.pdf", b"pdf")],
        "threshold_config_bytes": b"threshold:v1",
        "package_id": "pkg-a",
    }
    without_decision = derive_run_id(**shared)
    assert derive_run_id(**shared, operator_decision_bytes=None) == without_decision


def test_derive_run_id_includes_operator_decision_bytes() -> None:
    shared = {
        "bundle_bytes": b'{"package_id": "pkg-a"}',
        "file_bytes": [("doc.pdf", b"pdf")],
        "threshold_config_bytes": b"threshold:v1",
        "package_id": "pkg-a",
    }
    without_decision = derive_run_id(**shared)
    confirmed_bytes = b'{"decision": "confirm"}\n'
    confirmed_id = derive_run_id(**shared, operator_decision_bytes=confirmed_bytes)
    assert without_decision != confirmed_id
    assert derive_run_id(**shared, operator_decision_bytes=confirmed_bytes) == confirmed_id
    rejected_bytes = b'{"decision": "reject"}\n'
    rejected_id = derive_run_id(**shared, operator_decision_bytes=rejected_bytes)
    assert rejected_id != confirmed_id


def test_run_pipeline_operator_decision_id_independent_of_path(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path / "bundle")
    decision_bytes = b'{"schema_version":"operator-confirmation/v1","decision":"confirm"}\n'
    path_a = tmp_path / "dir-a" / "operator-confirmation.json"
    path_b = tmp_path / "dir-b" / "operator-confirmation.json"
    path_a.parent.mkdir(parents=True)
    path_b.parent.mkdir(parents=True)
    path_a.write_bytes(decision_bytes)
    path_b.write_bytes(decision_bytes)

    out_a = tmp_path / "out-a"
    out_b = tmp_path / "out-b"
    run_pipeline(bundle_path, output_dir=out_a, operator_confirmation_path=path_a)
    run_pipeline(bundle_path, output_dir=out_b, operator_confirmation_path=path_b)

    id_a = json.loads((out_a / "run.json").read_text(encoding="utf-8"))["run_id"]
    id_b = json.loads((out_b / "run.json").read_text(encoding="utf-8"))["run_id"]
    assert id_a == id_b


def test_run_pipeline_rejected_operator_decision_changes_run_id(tmp_path: Path) -> None:
    from tests.cli.test_ingest_entrypoint import (
        _run_score,
        _write_operator_confirmation,
        _write_score_bundle,
    )
    from tests.conftest import ensure_extraction_doc_lineage

    from inv_man_intake.cli.ingest import main
    from inv_man_intake.workflow_validation import load_validation_queue, queue_replay_key

    ensure_extraction_doc_lineage()
    rows = [
        ("2024-01-31", 0.12),
        ("2024-03-31", 0.03),
        ("2024-04-30", -0.02),
        ("2024-05-31", 0.04),
    ]
    bundle = _write_score_bundle(tmp_path, name="bundle-gap", rows=rows)
    first_out = tmp_path / "out-pending"
    pending_run = _run_score(bundle, first_out)
    pending_id = pending_run["run_id"]

    confirm_item = load_validation_queue(first_out / "validation-queue.json")[0]
    evidence_hash = str(confirm_item.details["evidence_hash"])
    valid_path = _write_operator_confirmation(
        tmp_path / "confirm-valid.json",
        package_id=confirm_item.package_id,
        evidence_hash=evidence_hash,
    )
    confirmed_out = tmp_path / "out-confirmed"
    assert (
        main(
            [
                str(bundle),
                "--out",
                str(confirmed_out),
                "--operator-confirmation",
                str(valid_path),
            ]
        )
        == 0
    )
    confirmed_id = json.loads((confirmed_out / "run.json").read_text(encoding="utf-8"))["run_id"]
    assert confirmed_id != pending_id

    stale_path = _write_operator_confirmation(
        tmp_path / "confirm-stale.json",
        package_id=confirm_item.package_id,
        evidence_hash="sha256:" + "0" * 64,
    )
    rejected_out = tmp_path / "out-rejected"
    assert (
        main(
            [
                str(bundle),
                "--out",
                str(rejected_out),
                "--operator-confirmation",
                str(stale_path),
            ]
        )
        == 0
    )
    rejected_run = json.loads((rejected_out / "run.json").read_text(encoding="utf-8"))
    assert rejected_run["run_id"] != confirmed_id
    assert rejected_run["final_score"] is None
    stale_item = load_validation_queue(rejected_out / "validation-queue.json")[0]
    assert stale_item.item_id == queue_replay_key(
        confirm_item.package_id, "operator_confirmation_required"
    )


def test_run_pipeline_emits_derived_run_id(tmp_path: Path) -> None:
    """``run_pipeline`` must wire ``derive_run_id`` into the written envelope."""

    bundle_path = stage_headless_reference_bundle(tmp_path / "bundle")
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    expected_run_id = derive_run_id(
        bundle_bytes=bundle_path.read_bytes(),
        file_bytes=_bundle_file_bytes(bundle=bundle, bundle_root=bundle_path.parent),
        threshold_config_bytes=DEFAULT_THRESHOLD_CONFIG_PATH.read_bytes(),
        package_id=bundle["package_id"],
    )
    output_dir = tmp_path / "out"
    run_pipeline(bundle_path, output_dir=output_dir)

    run_payload = json.loads((output_dir / "run.json").read_text(encoding="utf-8"))
    manifest = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
    assert run_payload["run_id"] == expected_run_id
    assert manifest["run_id"] == expected_run_id


def test_emit_reference_run_writes_derived_run_id(tmp_path: Path) -> None:
    """``emit_reference_run.sh`` must emit the same derived id as the reference bundle inputs."""

    out_dir = tmp_path / "emit-out"
    _emit_reference_run(out_dir)

    bundle_path = stage_headless_reference_bundle(tmp_path / "bundle")
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    expected_run_id = derive_run_id(
        bundle_bytes=bundle_path.read_bytes(),
        file_bytes=_bundle_file_bytes(bundle=bundle, bundle_root=bundle_path.parent),
        threshold_config_bytes=DEFAULT_THRESHOLD_CONFIG_PATH.read_bytes(),
        package_id=bundle["package_id"],
    )
    run_payload = json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert run_payload["run_id"] == expected_run_id
    assert manifest["run_id"] == expected_run_id


def test_committed_reference_run_serializes_visual_artifacts() -> None:
    """Committed reference ``run.json`` must mirror ``visual-artifacts.json`` (#1149)."""

    reference_dir = _repo_root() / "artifacts" / "reference"
    run_payload = json.loads((reference_dir / "run.json").read_text(encoding="utf-8"))
    visuals_payload = json.loads(
        (reference_dir / "visual-artifacts.json").read_text(encoding="utf-8")
    )

    assert run_payload["visual_artifacts"] == {"count": 0, "artifacts": []}
    assert visuals_payload == run_payload["visual_artifacts"]
    assert "visual-artifacts.json" in run_payload["artifact_refs"]
    manifest = json.loads((reference_dir / "manifest.json").read_text(encoding="utf-8"))
    entry = next(item for item in manifest["artifacts"] if item["path"] == "visual-artifacts.json")
    assert entry["kind"] == "data"


def test_committed_reference_run_uses_derived_run_id(tmp_path: Path) -> None:
    """Guard ``artifacts/reference`` against stale random ``run_id`` regeneration."""

    bundle_path = stage_headless_reference_bundle(tmp_path / "staging")
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    package_id = bundle["package_id"]
    expected_run_id = derive_run_id(
        bundle_bytes=bundle_path.read_bytes(),
        file_bytes=_bundle_file_bytes(bundle=bundle, bundle_root=bundle_path.parent),
        threshold_config_bytes=DEFAULT_THRESHOLD_CONFIG_PATH.read_bytes(),
        package_id=package_id,
    )

    reference_dir = _repo_root() / "artifacts" / "reference"
    run_payload = json.loads((reference_dir / "run.json").read_text(encoding="utf-8"))
    manifest = json.loads((reference_dir / "manifest.json").read_text(encoding="utf-8"))

    assert run_payload["run_id"] == expected_run_id
    assert manifest["run_id"] == expected_run_id
    assert run_payload["status"] == "partial"
    assert run_payload["final_score"] is None


def test_reference_run_id_stable_across_reruns(tmp_path: Path) -> None:
    """Issue #1143 acceptance: identical inputs via ``emit_reference_run.sh`` share a derived id."""

    out1 = tmp_path / "first"
    out2 = tmp_path / "second"
    _emit_reference_run_twice(out1, out2)

    run1 = json.loads((out1 / "run.json").read_text(encoding="utf-8"))
    run2 = json.loads((out2 / "run.json").read_text(encoding="utf-8"))
    manifest1 = json.loads((out1 / "manifest.json").read_text(encoding="utf-8"))
    manifest2 = json.loads((out2 / "manifest.json").read_text(encoding="utf-8"))

    assert run1["run_id"] == run2["run_id"]
    assert re.fullmatch(r"run_[0-9a-f]{32}", run1["run_id"])
    assert manifest1["run_id"] == manifest2["run_id"] == run1["run_id"]

    for name in _BYTE_IDENTICAL_ARTIFACTS:
        assert (out1 / name).read_bytes() == (out2 / name).read_bytes(), name


def test_run_status_partial_when_final_score_null(tmp_path: Path) -> None:
    out_dir = tmp_path / "reference"
    _emit_reference_run(out_dir)

    run_payload = json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
    assert run_payload["final_score"] is None
    assert run_payload["status"] == "partial"
    warning_codes = {item["code"] for item in run_payload["warnings"]}
    assert "run:final_score:missing" in warning_codes


def test_reference_run_id_changes_with_inputs(tmp_path: Path) -> None:
    bundle_path = stage_headless_reference_bundle(tmp_path / "baseline")
    baseline_out = tmp_path / "baseline-out"
    run_pipeline(bundle_path, output_dir=baseline_out)
    baseline_id = json.loads((baseline_out / "run.json").read_text(encoding="utf-8"))["run_id"]

    variant_root = tmp_path / "variant"
    variant_bundle = stage_headless_reference_bundle(variant_root)
    tweaked_config = variant_root / "thresholds.yaml"
    shutil.copyfile(DEFAULT_THRESHOLD_CONFIG_PATH, tweaked_config)
    data = bytearray(tweaked_config.read_bytes())
    data[-1] ^= 0x01
    tweaked_config.write_bytes(bytes(data))

    variant_out = tmp_path / "variant-out"
    run_pipeline(variant_bundle, output_dir=variant_out, threshold_config_path=tweaked_config)
    variant_id = json.loads((variant_out / "run.json").read_text(encoding="utf-8"))["run_id"]

    assert baseline_id != variant_id


def test_reference_run_id_deliberate_break_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #1143 gate: trace-context run ids must make stable-rerun assertions fail."""
    bundle_path = stage_headless_reference_bundle(tmp_path / "shared-bundle")
    baseline_a = tmp_path / "baseline-a"
    baseline_b = tmp_path / "baseline-b"
    run_pipeline(bundle_path, output_dir=baseline_a)
    run_pipeline(bundle_path, output_dir=baseline_b)
    _assert_matching_run_ids(baseline_a, baseline_b)

    original_build = run_module._build_run_result

    def _build_with_trace_run_id(artifacts: V1SmokeArtifacts, *, run_id: str):
        trace = artifacts.trace_context
        return original_build(artifacts, run_id=trace.run_id or trace.trace_id)

    monkeypatch.setattr(run_module, "_build_run_result", _build_with_trace_run_id)
    broken_a = tmp_path / "broken-a"
    broken_b = tmp_path / "broken-b"
    run_pipeline(bundle_path, output_dir=broken_a)
    run_pipeline(bundle_path, output_dir=broken_b)
    with pytest.raises(AssertionError, match=r"run_[0-9a-f]{32}"):
        _assert_matching_run_ids(broken_a, broken_b)

    monkeypatch.setattr(run_module, "_build_run_result", original_build)
    restored_a = tmp_path / "restored-a"
    restored_b = tmp_path / "restored-b"
    run_pipeline(bundle_path, output_dir=restored_a)
    run_pipeline(bundle_path, output_dir=restored_b)
    _assert_matching_run_ids(restored_a, restored_b)
