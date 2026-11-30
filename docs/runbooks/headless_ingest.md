# Headless ingest runbook (`inv-man-ingest`)

The `inv-man-ingest` console script runs the full deterministic
intake → extraction → thresholds → performance → queue → scoring path for a
single intake bundle and writes one replayable `run.json` plus three named
artifact files to an operator-supplied output directory. It is the production,
orchestrator-callable counterpart to the `run_v1_smoke_pipeline` test helper;
both delegate to the single core `inv_man_intake.v1_smoke._run_pipeline_core`,
exposed for headless use as `inv_man_intake.run.run_pipeline`.

## Invocation

Run every command from the **repository checkout root**. The staging helper imports
`tests.conftest`, so a dev install that includes **pytest** and the `tests` package
is required (for example `pip install -e ".[dev]"`); a runtime-only install may not
provide those modules, and paths in the helper are relative to the checkout root.

```bash
# Production resolves document bytes from the bundle JSON directory only
# (see src/inv_man_intake/run.py content_root=bundle_path.parent). The checked-in
# pdf_primary_mixed_bundle.json lists four files; only the PDF/XLSX bytes ship under
# tests/fixtures/extraction/. Stage those beside a trimmed bundle JSON:
BUNDLE="$(python -c 'from pathlib import Path; from tempfile import mkdtemp; from tests.conftest import stage_headless_reference_bundle; print(stage_headless_reference_bundle(Path(mkdtemp())))')"
inv-man-ingest "$BUNDLE" --out ./.run-out

# Equivalent module form (same path after staging):
python -m inv_man_intake.cli.ingest "$BUNDLE" --out ./.run-out
```

- `bundle` (positional): path to the intake bundle JSON file.
- `--out` (required): output directory. Created if missing.

Exit codes: `0` on success, `2` if the bundle file does not exist, `1` if the
bundle is structurally invalid or registration is rejected.

## Output directory layout

All four files are written directly into the supplied `--out` directory:

| File | Contents |
| --- | --- |
| `run.json` | Top-level replayable run record: `run_id`, `inputs`, per-field `fields`, `confidence_state`, `escalation_state`, `final_score`, `explainability`, `warnings`, `latency_ms`, `provenance` (per-field evidence pointers), `trace_refs`, `artifact_refs`. |
| `metadata.json` | Package / firm / fund IDs plus per-document metadata (file name, hash, fund, received-at, source channel) and the same `disposition` block as `run.json` `documents[*]`. |
| `threshold-summary.json` | The `confidence.document.*` summary fields plus the threshold decision (coverage ratio, auto-pass, escalation reason, auto-accept fields). |
| `explainability.json` | The deterministic `format_explainability_payload` output (per-component weights, contributions, rationale). |

## Per-document dispositions

Every registered document is processed and reported; none is silently dropped.
`run.json` `documents[*]` (and each `metadata.json` `documents[*]`) carries a
`disposition` block:

| Field | Meaning |
| --- | --- |
| `document_id` | Registered document ID. |
| `file_name` | Submitted file name. |
| `role` | `primary` (PDF/PPTX), `performance_workbook` (the declared `performance_track_record` XLSX, else the first XLSX), or `secondary` (everything else). |
| `status` | `analysed`, `review_required`, `unavailable`, or `not_processed` (smoke fixture only). |
| `reason` | Why it has that status (see below). |
| `field_count` | Extracted field count for an analysed primary, else `null`. |
| `queue_item_id` | The document's `validation-queue.json` item, else `null`. |

Status rules:

- **Primary, extracted** → `analysed` / `primary_extracted`. Every supported primary
  is extracted, in file-name order. The first one that extracts anchors `fields`,
  thresholds and scoring. The remaining primaries add evidence objects
  (`evidence_refs`) and are reconciled against the anchor, not ranked by role.
- **Primary, unreadable** → `review_required` / `incomplete-extraction`, with a
  document-scoped queue item. The run fails only if *no* primary extracts.
- **Performance workbook** → `analysed` with `performance_track_record` (or
  `first_workbook_without_track_record_role`) when it produced the performance
  series; otherwise `unavailable` / `performance_unavailable` (also reported as the
  `performance:unavailable` warning).
- **Secondary** (DOCX, EML, TXT, MD, or an extra XLSX) → routed through the
  unsupported-secondary boundary (`ops_review`) and marked `review_required` with
  reason `unsupported_secondary` or `extra_workbook`, plus one document-scoped
  queue item each. No DOCX or email parser runs.

Reconciliation across primaries:

- `performance.comparisons` lists one `MONTHLY_RETURN` comparison per extracted
  primary against the workbook (workbook precedence is unchanged).
  `performance.comparison` keeps its single-primary shape: the first comparable
  primary's comparison, else the anchor's. Each primary whose comparison exceeds
  5% gets its own `performance_conflict` queue item with that primary's
  `document_id`.
- `run.json` `reconciliation` cross-checks key numeric fields (AUM, management
  fee, 1Y net return) across extracted primaries. Its `status` is
  `not_applicable` (one primary), `consistent` or `conflict`. A conflict adds a
  package-scoped `primary_field_conflict` queue item. The anchor's values are
  still the ones scored; the conflict is for a reviewer, not resolved automatically.

## Data-zone constraint (privacy / LLM boundary)

The deterministic core (intake, `PdfPrimaryExtractionProvider`, thresholds,
scoring) performs **zero network/LLM egress**, so it may be run on real
proprietary packages locally. `run.json` is a *full* per-run artifact that can
carry extracted field values, so it is written **only** to the operator-supplied
`--out` directory and is **never** emitted to the fleet telemetry NDJSON sink
(which enforces its own `SENSITIVE_FIELD_TOKENS` denylist and
`redacted_metadata_only` status). Do not redirect `--out` into a fleet/telemetry
upload path. Any future LLM-backed extraction provider must be gated behind an
authorized no-train endpoint with redaction, or disabled for the proprietary
zone — out of scope for this entry point.

Production `inv-man-ingest` / `run_pipeline` always uses the local in-memory
trace sink. `LANGSMITH_API_KEY` and tracing environment toggles do not enable
remote export from this path, even when all toggles are true. Local spans remain
enabled for correlation and latency measurements. There is no remote-tracing
CLI switch. The separate synthetic smoke API may explicitly opt in as described
in [the tracing runbook](langsmith_tracing.md#explicit-synthetic-smoke-opt-in).
