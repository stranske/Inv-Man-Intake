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
