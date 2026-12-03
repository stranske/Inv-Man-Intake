"""Run envelope identity and status (#1143)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from tests.conftest import stage_headless_reference_bundle

from inv_man_intake.run import DEFAULT_THRESHOLD_CONFIG_PATH, run_pipeline

_BYTE_IDENTICAL_ARTIFACTS = (
    "metadata.json",
    "threshold-summary.json",
    "explainability.json",
    "validation-queue.json",
    "facts.json",
)


def test_reference_run_id_stable_across_reruns(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "emit_reference_run.sh"
    out1 = tmp_path / "first"
    out2 = tmp_path / "second"
    subprocess.run([str(script), str(out1)], cwd=repo_root, check=True)
    subprocess.run([str(script), str(out2)], cwd=repo_root, check=True)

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
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "emit_reference_run.sh"
    out_dir = tmp_path / "reference"
    subprocess.run([str(script), str(out_dir)], cwd=repo_root, check=True)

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
