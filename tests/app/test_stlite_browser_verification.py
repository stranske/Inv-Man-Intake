from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts.verify_static_spa_pyodide import (
    DEFAULT_LOG_NAME,
    DEFAULT_SCREENSHOT_NAME,
    build_artifact_paths,
    is_local_browser_url,
    main,
    parse_args,
    validate_browser_observations,
    write_pre_browser_failure_receipt,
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


_VALID_OBSERVATIONS = {
    "upload_count": 1,
    "observed_packet_path": "inv-man-intake.ingest_packet",
    "observed_upload_name": "pdf_primary_mixed_bundle.json",
    "observed_score": "0.9100",
    "observed_explanation": "extraction_confidence",
}


def test_validate_browser_observations_accepts_matching_values() -> None:
    validate_browser_observations(expected_score="0.9100", **_VALID_OBSERVATIONS)


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"upload_count": 0}, "upload_count"),
        ({"observed_packet_path": "wrong.path"}, "packet_path"),
        ({"observed_upload_name": "other.json"}, "upload_name"),
        ({"observed_score": "0.7809"}, "score"),
        ({"observed_explanation": "no confidence here"}, "explanation"),
    ],
    ids=["upload_count", "packet_path", "upload_name", "score", "explanation"],
)
def test_validate_browser_observations_rejects_mismatch(
    overrides: dict[str, object], match: str
) -> None:
    observations = {**_VALID_OBSERVATIONS, **overrides}
    with pytest.raises(RuntimeError, match=match):
        validate_browser_observations(expected_score="0.9100", **observations)


def test_main_replaces_stale_failure_receipt_when_fixture_missing(tmp_path: Path) -> None:
    output_dir = tmp_path / "artifacts"
    output_dir.mkdir()
    _, log_path = build_artifact_paths(output_dir)
    log_path.write_text(
        json.dumps({"status": "fail", "page_errors": ["earlier browser timeout"]}) + "\n",
        encoding="utf-8",
    )

    exit_code = main(
        [
            "--repo-root",
            str(tmp_path),
            "--output-dir",
            "artifacts",
            "--browser-channel",
            "",
        ]
    )

    assert exit_code == 1
    payload = json.loads(log_path.read_text(encoding="utf-8"))
    assert payload["status"] == "fail"
    assert payload["page_errors"] == [
        f"Missing browser packet fixture: {tmp_path / 'tests/fixtures/intake/pdf_primary_mixed_bundle.json'}"
    ]


def test_pre_browser_failure_receipt_replaces_passing_log(tmp_path: Path) -> None:
    output_dir = tmp_path / "artifacts"
    output_dir.mkdir()
    _, log_path = build_artifact_paths(output_dir)
    log_path.write_text(json.dumps({"status": "pass"}) + "\n", encoding="utf-8")

    write_pre_browser_failure_receipt(
        repo_root=tmp_path,
        output_dir=Path("artifacts"),
        expected_score="0.9100",
        error_message="Missing browser packet fixture",
    )

    payload = json.loads(log_path.read_text(encoding="utf-8"))
    assert payload["status"] == "fail"
    assert payload["page_errors"] == ["Missing browser packet fixture"]


def test_offline_url_filter_allows_only_local_browser_urls() -> None:
    assert is_local_browser_url("http://127.0.0.1:8000/app/index.html")
    assert is_local_browser_url("http://localhost:8000/app/index.html")
    assert is_local_browser_url("blob:http://127.0.0.1:8000/token")
    assert is_local_browser_url("data:text/plain,ok")
    assert is_local_browser_url("about:blank")
    assert not is_local_browser_url("https://cdn.jsdelivr.net/npm/pyodide")
