"""Live browser coverage for the local static operator SPA."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.request import urlopen

import pytest
from scripts.verify_static_spa_pyodide import (
    arm_packet_render_observer,
    handle_offline_route,
    wait_for_fresh_packet_render,
)
from tests.app.vector_chart_pdf import build_vector_chart_pdf as _vector_chart_pdf

try:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import expect, sync_playwright
except ImportError:  # pragma: no cover - exercised when playwright is absent
    if os.environ.get("CI") == "true":
        raise
    pytest.skip("playwright.sync_api is not installed", allow_module_level=True)

ROOT = Path(__file__).resolve().parents[2]
PACKET_FIXTURE = ROOT / "tests" / "fixtures" / "intake" / "pdf_primary_mixed_bundle.json"
E2E_ENV = "STATIC_SPA_E2E"


def _require_browser_e2e() -> None:
    """Keep browser-only checks in the dedicated workflow with Chromium installed."""

    if os.environ.get(E2E_ENV) != "true":
        pytest.skip("static SPA browser E2E runs in its dedicated Chromium workflow")


def _free_port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def local_static_spa() -> Iterator[str]:
    """Serve the committed SPA bundle from a local-only HTTP endpoint."""

    port = _free_port()
    server = subprocess.Popen(
        [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}/app/index.html"
    try:
        for _ in range(50):
            try:
                with urlopen(url, timeout=0.2):  # noqa: S310 - fixed loopback URL
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("local static SPA server did not become ready")
        yield url
    finally:
        server.terminate()
        server.wait(timeout=5)


def _verify_static_spa_interactions(page: object) -> None:
    """Exercise the MVP packet surfaces through accessible browser UI."""

    page.locator("#packet-upload").set_input_files(str(PACKET_FIXTURE))
    upload_count = page.locator("#upload-count")
    expect(upload_count).to_have_text("Uploaded file count: 1", timeout=45_000)

    coverage_table = page.get_by_role("table", name="Packet coverage results")
    coverage_row = coverage_table.get_by_role("row", name=re.compile(r"upload_1 .*"))
    coverage_row.wait_for(timeout=45_000)
    assert coverage_row.is_visible()
    runtime_status = page.get_by_role("status").first
    assert (
        "Pyodide packet pipeline ready (inv-man-intake.ingest_packet)."
        in runtime_status.text_content()
    )
    assert page.locator("main").get_attribute("data-packet-path") == "inv-man-intake.ingest_packet"

    one_pager = page.locator("#one-pager")
    assert "strategy summary" in one_pager.inner_text().lower()
    assert "Explainability" in one_pager.inner_text()

    profile_details = page.locator("#profile-list")
    assert "Manager" in profile_details.inner_text()
    assert "Summit Arc Capital" in profile_details.inner_text()
    assert "Provenance" in profile_details.inner_text()
    profile_heading = page.get_by_role(
        "heading", name=re.compile(r"Manager profile: Summit Arc Capital")
    )
    assert profile_heading.is_visible()

    page.get_by_role("button", name="Open graphic").first.click()
    graphics_table = page.get_by_role("table", name="Packet graphics")
    assert re.search(r"Previewed", graphics_table.inner_text(timeout=45_000))
    preview = page.locator("#graphic-preview img")
    preview.wait_for(timeout=45_000)
    assert preview.get_attribute("src").startswith("blob:")

    returns_table = page.get_by_role("table", name="Packet return stream")
    assert returns_table.locator("tbody tr").count() == 1

    page.get_by_role("button", name="Seed deterministic conflict").click()
    queue_table = page.get_by_role("table", name="Exception queue")
    seeded_row = queue_table.get_by_role(
        "row",
        name="Seeded deterministic conflict Browser-verification escalation Operations review",
    )
    assert seeded_row.count() == 1

    assistant_answer = page.locator("#assistant-answer")
    page.get_by_role("button", name="Refresh recommendation").click()
    assert "Recommendation refreshed for Summit Arc Capital" in assistant_answer.inner_text()
    page.get_by_role("button", name="Open graphic").first.click()
    assert "Recommendation refreshed for Summit Arc Capital" in assistant_answer.inner_text()


def _with_page(
    test_controls: dict[str, bool] | None = None,
    *,
    enforce_local_requests: bool = False,
) -> tuple[object, object, object, object, list[str]]:
    """Open the static SPA with optional test-only handler controls."""

    server_context = local_static_spa()
    playwright_context = None
    browser = None
    try:
        url = server_context.__enter__()
        playwright_context = sync_playwright()
        playwright = playwright_context.__enter__()
        # CI installs bundled Chromium; local prefer Chrome channel when present.
        launch_kwargs: dict[str, object] = {"headless": True}
        if os.environ.get("CI") != "true":
            launch_kwargs["channel"] = "chrome"
        try:
            browser = playwright.chromium.launch(**launch_kwargs)
        except Exception:
            if "channel" not in launch_kwargs:
                raise
            launch_kwargs.pop("channel")
            browser = playwright.chromium.launch(**launch_kwargs)
        page = browser.new_page()
        external_requests: list[str] = []
        if enforce_local_requests:
            # This is deliberately registered before navigation so initial Pyodide
            # bootstrap requests cannot bypass the no-egress assertion.
            page.route("**/*", lambda route: handle_offline_route(route, external_requests))
        if test_controls:
            page.add_init_script(
                f"window.__STATIC_SPA_TEST_CONTROLS__ = {json.dumps(test_controls)};"
            )
        page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        page.get_by_role("heading", name="Packet upload").wait_for(timeout=45_000)
        # Finish the seeded packet before an upload starts another async render.
        expect(page.locator("main")).to_have_attribute(
            "data-packet-path", "inv-man-intake.ingest_packet", timeout=45_000
        )
        return server_context, playwright_context, browser, page, external_requests
    except Exception:
        if browser is not None:
            browser.close()
        if playwright_context is not None:
            playwright_context.__exit__(None, None, None)
        server_context.__exit__(None, None, None)
        raise


def _close_page(server_context: object, playwright_context: object, browser: object) -> None:
    browser.close()
    playwright_context.__exit__(None, None, None)
    server_context.__exit__(None, None, None)


def test_stalled_upload_increments_count_without_fresh_packet_render() -> None:
    """A stalled upload must not count as a fresh upload-driven packet result."""

    _require_browser_e2e()
    server_context, playwright_context, browser, page, _ = _with_page({"stallPacketReload": True})
    try:
        render_generation = arm_packet_render_observer(page)
        seeded_profile_text = page.locator("#profile-list").inner_text()
        page.locator("#packet-upload").set_input_files(str(PACKET_FIXTURE))
        expect(page.locator("#upload-count")).to_have_text("Uploaded file count: 1", timeout=45_000)
        assert page.locator("#profile-list").inner_text() == seeded_profile_text
        with pytest.raises(PlaywrightTimeoutError):
            wait_for_fresh_packet_render(page, render_generation, 2_000)
    finally:
        _close_page(server_context, playwright_context, browser)


def test_static_spa_offline_upload_runs_local_pyodide_packet_path_without_egress() -> None:
    """The full initial-load path is local-only and runs the deterministic Pyodide bridge."""

    _require_browser_e2e()
    server_context, playwright_context, browser, page, external_requests = _with_page(
        enforce_local_requests=True
    )
    try:
        _verify_static_spa_interactions(page)
        assert external_requests == []
    finally:
        _close_page(server_context, playwright_context, browser)


def test_vector_figure_export_renders_a_local_pdf_region_without_egress() -> None:
    """A PDF drawing operator becomes a cropped local PNG preview, never a network request."""

    _require_browser_e2e()
    server_context, playwright_context, browser, page, external_requests = _with_page(
        enforce_local_requests=True
    )
    try:
        page.locator("#packet-upload").set_input_files(
            {
                "name": "vector-chart.pdf",
                "mimeType": "application/pdf",
                "buffer": _vector_chart_pdf(),
            }
        )
        graphics_table = page.get_by_role("table", name="Packet graphics")
        vector_row = graphics_table.get_by_role("row", name=re.compile(r"vector-chart"))
        expect(vector_row).to_contain_text("Rendered page 1 bbox", timeout=45_000)
        vector_row.get_by_role("button", name="Preview graphic").click()
        expect(vector_row).to_contain_text("Previewed", timeout=45_000)
        preview = page.locator("#graphic-preview img")
        preview.wait_for(timeout=45_000)
        assert preview.get_attribute("src").startswith("blob:")
        image_details = page.evaluate("""async () => {
              const image = document.querySelector('#graphic-preview img');
              const bytes = new Uint8Array(await (await fetch(image.src)).arrayBuffer());
              const canvas = document.createElement('canvas');
              canvas.width = image.naturalWidth;
              canvas.height = image.naturalHeight;
              canvas.getContext('2d').drawImage(image, 0, 0);
              const pixels = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data;
              const distinctPixels = new Set();
              for (let offset = 0; offset < pixels.length; offset += 4) {
                distinctPixels.add(pixels.slice(offset, offset + 4).join(','));
              }
              return {magic: Array.from(bytes.slice(0, 8)), width: image.naturalWidth,
                height: image.naturalHeight, colors: distinctPixels.size};
            }""")
        assert image_details["magic"] == [137, 80, 78, 71, 13, 10, 26, 10]
        assert image_details["width"] > 0 and image_details["height"] > 0
        assert image_details["colors"] > 1
        assert external_requests == []
    finally:
        _close_page(server_context, playwright_context, browser)


@pytest.mark.parametrize(
    "control", ["disableGraphicHandler", "disableConflictHandler", "disableExportSelectionHandler"]
)
def test_static_spa_deliberate_break_fails_the_interaction_assertion(control: str) -> None:
    """Disabling a concrete handler makes the matching browser path fail."""

    _require_browser_e2e()
    server_context, playwright_context, browser, page, _ = _with_page({control: True})
    try:
        with pytest.raises(AssertionError):
            if control == "disableExportSelectionHandler":
                _verify_export_panel(page)
            else:
                _verify_static_spa_interactions(page)
    finally:
        _close_page(server_context, playwright_context, browser)


def _verify_export_panel(page: object) -> None:
    """Drive select → export and assert local artifacts + skipped-with-reason rows."""

    page.locator("#packet-upload").set_input_files(
        {
            "name": "vector-chart.pdf",
            "mimeType": "application/pdf",
            "buffer": _vector_chart_pdf(),
        }
    )
    export_table = page.get_by_role("table", name="Export artifacts")
    # The seeded table is already visible; wait for the uploaded PDF's artifact.
    expect(export_table).to_contain_text("vector-chart", timeout=45_000)
    page.get_by_role("button", name="Select all artifacts").click()
    page.get_by_role("button", name="Export selected").click()
    status = page.locator("#export-status")
    assert "Exported" in status.inner_text()

    artifact_text = export_table.inner_text()
    assert ".png" in artifact_text.lower() or "graphic" in artifact_text.lower()
    assert "return-series.xlsx" in artifact_text

    thumbs = page.locator("#export-thumbnails img")
    assert thumbs.count() >= 1
    assert thumbs.first.get_attribute("src").startswith("blob:")

    skip_table = page.get_by_role("table", name="Export manifest skips")
    skip_text = skip_table.inner_text()
    assert re.search(r"unsupported_(encoding|colorspace)|no_series_found", skip_text)

    one_pager = page.locator("#one-pager")
    assert one_pager.count() == 1

    png_magic = page.evaluate("""async () => {
          const image = document.querySelector('#export-thumbnails img');
          const bytes = new Uint8Array(await (await fetch(image.src)).arrayBuffer());
          return Array.from(bytes.slice(0, 8));
        }""")
    assert png_magic == [137, 80, 78, 71, 13, 10, 26, 10]

    xlsx_probe = page.evaluate("""() => {
          const rows = Array.from(document.querySelectorAll('#export-artifacts-table tbody tr'));
          return rows.some((row) => row.innerText.includes('return-series.xlsx'));
        }""")
    assert xlsx_probe is True


def test_export_panel_produces_artifacts_and_manifest() -> None:
    """Export panel yields graphic bytes, xlsx, one-pager surface, and a skip reason row."""

    _require_browser_e2e()
    server_context, playwright_context, browser, page, external_requests = _with_page(
        enforce_local_requests=True
    )
    try:
        _verify_export_panel(page)
        assert external_requests == []
    finally:
        _close_page(server_context, playwright_context, browser)


def test_e2e_suite_is_not_skipped() -> None:
    """In CI, Playwright must be importable and able to launch Chromium.

    Local runs may skip when Playwright/browser binaries are missing; under
    ``CI=true`` this guard must fail instead of silently skipping the suite.
    """

    _require_browser_e2e()
    from playwright.sync_api import sync_playwright as _sp

    with _sp() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content("<html><body>ok</body></html>")
            assert "ok" in page.content()
        finally:
            browser.close()


def test_one_pager_renders_single_page_in_print_layout() -> None:
    """The print-only summary is bounded to one US-Letter page and hides app chrome."""

    _require_browser_e2e()
    server_context, playwright_context, browser, page, _ = _with_page()
    try:
        page.locator("#packet-upload").set_input_files(str(PACKET_FIXTURE))
        page.locator("#one-pager-identity li").wait_for(timeout=45_000)
        page.emulate_media(media="print")
        box = page.locator("#one-pager").bounding_box()
        assert box is not None and box["height"] <= 1056
        operator_grid = page.locator(".operator-grid")
        assert operator_grid.count() == 1
        assert not operator_grid.is_visible()
    finally:
        _close_page(server_context, playwright_context, browser)
