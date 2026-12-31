from __future__ import annotations

from pathlib import Path

import pytest
from scripts.verify_static_spa_pyodide import (
    DEFAULT_LOG_NAME,
    DEFAULT_SCREENSHOT_NAME,
    build_artifact_paths,
    is_local_browser_url,
    parse_args,
    validate_browser_observations,
)


def test_artifact_paths_are_stable() -> None:
    screenshot_path, log_path = build_artifact_paths(Path("app/live-verification-artifacts"))

    assert screenshot_path == Path("app/live-verification-artifacts") / DEFAULT_SCREENSHOT_NAME
    assert log_path == Path("app/live-verification-artifacts") / DEFAULT_LOG_NAME


def test_cli_defaults_to_chrome_channel_and_expected_score() -> None:
    args = parse_args([])

    assert args.browser_channel == "chrome"
    assert args.expected_score == "0.9100"
    assert args.output_dir == Path("app/live-verification-artifacts")


def test_cli_allows_bundled_chromium_channel() -> None:
    args = parse_args(["--browser-channel", ""])

    assert args.browser_channel == ""


def test_cli_accepts_offline_mode() -> None:
    args = parse_args(["--offline"])

    assert args.offline is True


def test_validate_browser_observations_rejects_wrong_score() -> None:
    with pytest.raises(RuntimeError, match="score"):
        validate_browser_observations(
            expected_score="0.9100",
            upload_count=1,
            observed_packet_path="inv-man-intake.ingest_packet",
            observed_upload_name="pdf_primary_mixed_bundle.json",
            observed_score="0.7809",
            observed_explanation="extraction_confidence",
        )


def test_offline_url_filter_allows_only_local_browser_urls() -> None:
    assert is_local_browser_url("http://127.0.0.1:8000/app/index.html")
    assert is_local_browser_url("http://localhost:8000/app/index.html")
    assert is_local_browser_url("blob:http://127.0.0.1:8000/token")
    assert is_local_browser_url("data:text/plain,ok")
    assert is_local_browser_url("about:blank")
    assert not is_local_browser_url("https://cdn.jsdelivr.net/npm/pyodide")
