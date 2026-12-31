# Live Verification Gate (Browser, No Python Install)

This gate validates that the static SPA (`app/index.html`) is usable by a
non-technical reviewer with no local Python runtime.

## Automated Browser Evidence

Run this from the repository root:

```bash
uv run --extra dev python scripts/verify_static_spa_pyodide.py --browser-channel chrome
```

The command starts a local static server, opens `app/index.html` in a real
headless Chrome/Chromium browser, waits for the seeded Pyodide render, selects
`tests/fixtures/intake/pdf_primary_mixed_bundle.json` through `#packet-upload`,
waits for a fresh upload-driven packet result (score `0.9100`,
`extraction_confidence`, path `inv-man-intake.ingest_packet`, upload count `1`),
and writes durable artifacts:

- `app/live-verification-artifacts/browser-demo-score.png`
- `app/live-verification-artifacts/browser-demo-score.json`

If the host does not have system Chrome available, install Playwright's bundled
Chromium and run:

```bash
uv run --extra dev python -m playwright install chromium
uv run --extra dev python scripts/verify_static_spa_pyodide.py --browser-channel ""
```

## Manual Open/Serve Step

Use either option for manual review:

1. Direct open: open `app/index.html` in a browser.
2. Static serve (recommended): from repository root run `python -m http.server 8000` and open `http://127.0.0.1:8000/app/index.html`.

## Reviewer Checks

1. Confirm the page loads with the `Inv-Man-Intake` title.
2. Confirm `Packet upload` and `Pyodide packet pipeline ready` are visible.
3. Upload `tests/fixtures/intake/pdf_primary_mixed_bundle.json` through the
   Packet upload control and confirm `Uploaded file count: 1`.
4. Confirm `Final score` is `0.9100` with `extraction_confidence` in
   `Explainability` after the upload finishes.
5. Confirm `Explainability` / provenance surfaces render and the Exception
   queue and Assistant panel are present.

## Legacy Screenshot Evidence

![Live browser verification screenshot](./live-verification-screenshot.svg)

This SVG is retained as a static visual reference only. Source issues #469 and
#470 require the automated browser evidence above because the static SVG does
not prove that the static SPA rendered in a real browser.
