# Inv-Man-Intake

Inv-Man-Intake is an investment manager package intake pipeline. It tracks a
firm -> fund -> document hierarchy, validates incoming package metadata, routes
low-confidence extraction work to an analyst/ops queue, normalizes performance
inputs, and produces explainable asset-class-specific priority scores.

The v1 design target is documented in
[`docs/INV_MAN_INTAKE_PLAN_V1.md`](docs/INV_MAN_INTAKE_PLAN_V1.md).

## Fact file

Each headless `run_pipeline` run writes `facts.json` (`fact-set/v1`) and a
byte-identical copy of the primary document under `source/<file_name>`, both
recorded in `manifest.json`. `facts.json` carries typed `tracked-variable/v1`
claims keyed by canonical fund `entity_ref` and primary document SHA-256
(`document:<file_hash>`), starting with the management fee
(`fees.management_fee_rate`).

- `value`: normalized decimal fraction per year (for example, `0.0125` for a
  stated `1.25%` fee); `as_reported_value` and `as_reported_unit` retain the
  stated percent figure.
- `unit`: canonical unit for the normalized `value` (`ratio_per_year` for
  `fees.management_fee_rate`).
- `as_of`: `YYYY-MM-DD` version date of the primary document.

If a management-fee field cannot be parsed as an explicit percent rate, no fact
is emitted (`facts` is empty) and `facts:management_fee:no_percent_unit` is
recorded as a run warning.

## Current Capabilities

- Intake contract validation for PDF, PPTX, XLSX, Word, and email-note package inputs.
- Document registration, versioning, storage, provenance, and correction-history contracts.
- Extraction provider contracts, fallback orchestration, confidence thresholds, and escalation payloads.
- Image artifact extraction primitives for PDF/PPTX visual review.
- Performance normalization, metric calculation, and source-conflict escalation.
- Analyst-first validation queue states, ownership, SLA, audit, and API contracts.
- Configurable scoring weights, score explainability, red-flag hooks, and regression fixtures.
- Observability helpers for tracing, LangSmith export, fleet dashboard records, logging, metrics, and setup validation.

## Headless Backend Contract

Inv-Man-Intake is intentionally a headless intake, scoring, and
validation-queue backend. The repo-local package under `src/` does not ship a
production HTTP/API server such as FastAPI, Gradio, or uvicorn; human review is
expected to happen in a consuming analyst queue rather than in this package.

The consumer UI integration contract for that analyst queue surface is
`src/inv_man_intake/validation_queue_api.py`, which defines filter/query helpers
and paginated queue response contracts for validation rows. A Manager-Database
style analyst queue, or another portfolio operations UI, should integrate
against that contract when it needs to display or triage intake validation work.

The browser demo below is fixture-backed verification evidence for the
deterministic intake path. It lives under `app/`, is demo-only, and is not a
planned production human-facing UI for this repo. The absence of a production
repo-local server in `src/` is a recorded product decision rather than a missing
front-end gap.

Production `inv-man-ingest` performance uses the workbook registered in the
submitted bundle. One worksheet must contain `as_of` and `value` headers in its first row;
`frequency` is optional and defaults to `monthly`. Dates may be ISO dates or
Excel dates, and values are decimal returns (for example, `0.02` means 2%).
Unsupported, ambiguous, or invalid rows yield `performance.status = unavailable`
and null monthly data/metrics in `run.json`. Invalid workbook containers remain
input errors. Production never substitutes smoke fixtures, comparison returns,
or a benchmark. `final_score` and score explainability remain unavailable/null
until evidence-backed scoring components exist; the fixture score is smoke-only.

### Headless ingest

Production orchestrators call the `inv-man-ingest` console script to run the
full intake path against a bundle JSON file and write run artifacts under
`--out`. Step-by-step invocation, staging, and output layout are in
[`docs/runbooks/headless_ingest.md`](docs/runbooks/headless_ingest.md).

Bundle `metadata` and `files` shape follow
[`docs/contracts/intake_contract.md`](docs/contracts/intake_contract.md).
Example bundle JSON paths are catalogued in
[`docs/runbooks/intake_fixture_catalog.md`](docs/runbooks/intake_fixture_catalog.md).

```bash
inv-man-ingest path/to/bundle.json --out ./.run-out
```

## Quick Start

```bash
python -m pip install -e ".[dev,extraction-doc-lineage]"
pytest
ruff check src/ tests/
mypy
```

### Browser Demo

The synthetic intake demo runs in a local browser as a static SPA with the
vendored Pyodide runtime. Serve it from the repo root so the browser can fetch
the local Pyodide and packet bridge modules; direct `file://` opening is not a
supported verification path. The browser-local bridge routes packet-shaped
uploads through the deterministic packet pipeline when package sources are
available and never sends proprietary payload to LangSmith, an LLM provider, or
an application server.

Live verification gate (no terminal required for reviewer):

1. Run `python -m http.server 8000` from the repo root and open
   `http://127.0.0.1:8000/app/index.html`.
2. Select `pdf_primary_mixed_bundle.json`.
3. Confirm the UI shows `Final score: 0.9100` and a non-empty Explainability
   entry. In this demo, that number is the average confidence of the extracted
   fields, not a rating of the manager. The sample yields one field, the
   manager name, with a fixed confidence of 0.91.
4. Verification evidence and screenshot are recorded in
   `app/live-verification.md`.

### Static SPA is the sole live surface

`app/streamlit_app.py` has been removed. Browser verification and operator use
must go through `app/index.html` and the static-Pyodide path above.

The repository uses the shared
[`stranske/Workflows`](https://github.com/stranske/Workflows) CI and agent
automation stack. The local project package is `inv_man_intake`.

## Project Structure

```text
Inv-Man-Intake/
├── config/
│   ├── extraction_thresholds.yaml
│   └── scoring_weights/
├── docs/
│   ├── contracts/
│   ├── runbooks/
│   └── INV_MAN_INTAKE_PLAN_V1.md
├── src/
│   └── inv_man_intake/
│       ├── audit/
│       ├── contracts/
│       ├── data/
│       ├── extraction/
│       ├── images/
│       ├── intake/
│       ├── observability/
│       ├── performance/
│       ├── queue/
│       ├── scoring/
│       └── storage/
└── tests/
```

## Key Commands

```bash
pytest
pytest tests/observability/test_pipeline_smoke.py --no-cov
pytest tests/observability/test_langsmith_fleet.py --no-cov
python -m inv_man_intake.readiness.throughput --output reports/readiness/throughput_readiness.json
inv-man-ingest path/to/bundle.json --out ./.run-out
ruff check src/ tests/
mypy
```

Headless production ingest uses `inv-man-ingest`; see
[`docs/runbooks/headless_ingest.md`](docs/runbooks/headless_ingest.md) for invocation and
[`docs/contracts/intake_contract.md`](docs/contracts/intake_contract.md) for bundle JSON shape
([fixture catalog](docs/runbooks/intake_fixture_catalog.md)).

The throughput readiness command reports a synthetic lower-bound fixture timing. It verifies
that the local smoke path still produces measurable stage timings, but it excludes real
extraction and IO cost and must not be treated as proof of live same-business-day capacity.

LangSmith runtime setup and dashboard artifact fields are documented in
[`docs/runbooks/langsmith_tracing.md`](docs/runbooks/langsmith_tracing.md).

For the current implementation sequence and milestone traceability, see
[`docs/ISSUE_EXECUTION_SEQUENCE.md`](docs/ISSUE_EXECUTION_SEQUENCE.md).
