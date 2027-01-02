"""Exercise the upload verifier with real packet data at the Playwright boundary."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from shutil import copyfile
from unittest.mock import MagicMock

import pytest
from app.pyodide_packet_bridge import run_packet
from scripts import verify_static_spa_pyodide as verifier
from scripts.verify_static_spa_pyodide import DEFAULT_LOG_NAME, DEFAULT_PACKET_FIXTURE, main


@pytest.mark.parametrize(
    ("use_seed", "page_error", "expected_status"),
    [
        pytest.param(True, "", "fail", id="seed-instead-of-upload"),
        pytest.param(False, "late upload render failed", "fail", id="late-page-error"),
        pytest.param(False, "", "pass", id="real-upload"),
    ],
)
def test_browser_verification_upload_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_seed: bool,
    page_error: str,
    expected_status: str,
) -> None:
    packet_fixture = tmp_path / DEFAULT_PACKET_FIXTURE
    packet_fixture.parent.mkdir(parents=True)
    copyfile(DEFAULT_PACKET_FIXTURE, packet_fixture)
    uploaded = {
        "document_id": "upload_1",
        "filename": packet_fixture.name,
        "text": packet_fixture.read_text(encoding="utf-8"),
    }
    profile = run_packet([] if use_seed else [uploaded])
    coverage = profile["coverage"][0]
    expected_coverage = ("unknown", "0/0") if use_seed else ("deck", "1/4")
    assert (coverage["type"], coverage["coverage"]) == expected_coverage

    playwright = MagicMock()
    page = playwright.__enter__.return_value.chromium.launch.return_value.new_page.return_value
    page.title.return_value = "Inv-Man-Intake"
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: playwright)
    monkeypatch.setattr(verifier, "start_static_server", lambda *_: MagicMock())
    monkeypatch.setattr(verifier, "find_free_port", lambda: 8000)
    monkeypatch.setattr(verifier, "arm_packet_render_observer", lambda _: 0)
    monkeypatch.setattr(
        verifier, "read_profile_list_field", lambda _, label: profile["manager_profile"][label]
    )
    monkeypatch.setattr(verifier, "read_selected_upload_filename", lambda _: packet_fixture.name)
    locators = {
        selector: MagicMock() for selector in ("main", "#packet-upload", "#upload-count", "body")
    }
    page.locator.side_effect = locators.__getitem__
    locators["main"].get_attribute.return_value = profile["packet_path"]
    locators["#upload-count"].inner_text.return_value = "Uploaded file count: 1"
    locators["body"].inner_text.return_value = "Packet upload"
    row = page.get_by_role.return_value.get_by_role.return_value
    row.get_by_role.return_value.all_inner_texts.return_value = [
        coverage["document"],
        coverage["type"],
        coverage["coverage"],
    ]

    listeners: dict[str, Callable[[str], None]] = {}
    page.on.side_effect = listeners.__setitem__
    if page_error:
        page.screenshot.side_effect = lambda **_: listeners["pageerror"](page_error)

    args = ["--repo-root", str(tmp_path), "--output-dir", "artifacts"]
    assert main(args) == (1 if expected_status == "fail" else 0)
    locators["#packet-upload"].set_input_files.assert_called_once_with(str(packet_fixture))
    result = json.loads((tmp_path / "artifacts" / DEFAULT_LOG_NAME).read_text(encoding="utf-8"))
    assert result["status"] == expected_status
    assert result["observed_score"] == "0.9100"
    assert result["observed_upload_name"] == packet_fixture.name
    assert result["page_errors"] == ([page_error] if page_error else [])
