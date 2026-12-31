"""Headless pipeline wiring for visual artifact extraction (#1149)."""

from __future__ import annotations

import inspect

from inv_man_intake import v1_smoke


def test_run_pipeline_stages_calls_extract_and_classify_visual_artifacts() -> None:
    """Guard: deleting the images stage should fail CLI acceptance, not only integration tests."""

    source = inspect.getsource(v1_smoke._run_pipeline_stages)
    assert "extract_and_classify_visual_artifacts" in source
    assert "PRIMARY_EXTENSIONS" in source
    assert "visual_artifacts:extraction_failed" in source
    assert "visual_warnings.append" in source
    assert "visual_artifacts=tuple(visual_artifacts)" in source


def test_run_pipeline_core_persists_visual_artifacts_for_durable_runs() -> None:
    source = inspect.getsource(v1_smoke._run_pipeline_core)
    assert "_persist_visual_artifacts" in source


def test_run_py_registers_visual_artifacts_named_artifact() -> None:
    """Guard: run writer must hash visual-artifacts.json and surface stage warnings (#1149)."""

    from inv_man_intake import run as run_module
    from inv_man_intake.run import ARTIFACT_VISUALS, NAMED_JSON_ARTIFACTS

    assert ARTIFACT_VISUALS == "visual-artifacts.json"
    assert ARTIFACT_VISUALS in NAMED_JSON_ARTIFACTS

    build_source = inspect.getsource(run_module._build_run_result)
    assert "ARTIFACT_VISUALS" in build_source
    assert "late_artifact_refs = [" in build_source
    assert "ARTIFACT_FACTS,\n        ARTIFACT_VISUALS," in build_source
    assert "artifacts.visual_warnings" in build_source


def test_run_manifest_classifies_visual_artifacts_as_data() -> None:
    from inv_man_intake.run_manifest import _artifact_kind

    assert _artifact_kind("visual-artifacts.json") == "data"
