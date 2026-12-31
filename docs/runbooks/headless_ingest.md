# Headless ingest runbook (`inv-man-ingest`)

The `inv-man-ingest` console script runs the full deterministic
intake → extraction → thresholds → performance → queue → scoring path for a
single intake bundle. It writes `run.json`, `metadata.json`,
`threshold-summary.json`, `explainability.json`, `validation-queue.json`,
`facts.json`, `visual-artifacts.json`, `evidence-<sha256>.json` files,
`source/<primary_file_name>`, and `manifest.json`
to the supplied `--out` directory. It is the production,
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
- `--threshold-config PATH` (optional): threshold YAML config path (defaults to `config/extraction_thresholds.yaml`).
- `--operator-confirmation PATH` (optional): path to an `operator-confirmation/v1` JSON decision file used to unlock scoring for a non-standard performance series.
- `--registry-db PATH` and `--document-store DIR` (optional, always together): durable mode; see [Durable runs](#durable-runs).

Exit codes: `0` on success, `2` if the bundle file does not exist or only one
of `--registry-db` / `--document-store` is given, `1` if the bundle is
structurally invalid, registration is rejected, or a supplied
`--operator-confirmation` file path cannot be read.

## Validation-queue review copy (`inv-man-queue`)

After a run emits `validation-queue.json`, analysts triage with the separate
`inv-man-queue` command. It never overwrites the run's queue file or manifest;
claim and transition actions are written to an explicit review path you choose.

```bash
QUEUE="./.run-out/validation-queue.json"
REVIEW="./.run-out/review-validation-queue.json"

# Filter/paginate rows (reads the run queue, or --review when that path exists)
inv-man-queue list --queue "$QUEUE" --package-id pkg_pdf_mixed_001 --state pending_triage

# Claim one item into the review copy (first claim copies all items from the run queue)
inv-man-queue claim --queue "$QUEUE" --review "$REVIEW" \
  --item-id validation:… --analyst-id analyst-42 --note "Review started"

# Complete from the review copy (--queue guards against writing the run file)
inv-man-queue transition --queue "$QUEUE" --review "$REVIEW" --item-id validation:… \
  --analyst-id analyst-42 --to-state completed --note "Evidence verified"
```

- `list` accepts the same filters as `ValidationQueueQuery` (`--state`, `--package-id`,
  `--limit`, `--offset`, and related flags) and prints a JSON page to stdout.
- `list` with `--review` requires that file to exist; a missing or mistyped review path
  exits nonzero instead of falling back to `--queue`.
- `claim` requires distinct `--queue` and `--review` paths; a review path that resolves
  to the source queue exits nonzero without writing either file. An existing `--review`
  file must contain the same queue items as `--queue` (workflow progress may differ).
- `transition` requires distinct `--queue` and `--review` paths with the same alignment
  check as `claim`, reloads the review copy, appends workflow events, and writes the
  full queue back to `--review`.
- Invalid transitions or a second claim on an owned item exit nonzero and leave both
  the run queue and manifest byte-identical.

Equivalent module form: `python -m inv_man_intake.cli.queue …`

## Durable runs

By default every run uses a throwaway in-memory registry and document store, so
nothing survives the run: a manager's updated deck arriving next month is
registered as version 1 again and no extracted field is kept. Pass both
`--registry-db` and `--document-store` to keep that state on disk:

```bash
inv-man-ingest "$BUNDLE" --out ./.run-out-2026-03 \
  --registry-db ./.registry/registry.sqlite --document-store ./.registry/documents
```

- `--registry-db PATH` opens (or creates) a local SQLite registry and applies
  the core, field provenance, visual artifact and image feedback schemas on
  every run.
- `--document-store DIR` stores the submitted document bytes in a
  `FilesystemDocumentStore` (`blobs/` and `index/` under `DIR`).
- Giving one option without the other exits with code `2` and an error naming
  the missing option.

Reuse the same pair for every run of a fund. Then:

- Each document is a row in `documents` with its `file_hash` and `version_date`
  (the bundle's `metadata.version_date`, else the date part of `received_at`).
  `CoreRepository.list_document_versions(fund_id, file_name)` returns every
  version received under that file name. Use a new `package_id` (or new explicit
  `document_id`s) for a new delivery: re-using a `document_id` with different
  bytes is rejected as a collision.
- Firm and fund identity resolution (#1077) runs against the stored firms and
  funds, so a later bundle for the same fund resolves to the same `fund_id`.
- Every field in `run.json` `fields` is written to `extracted_fields` with
  `field_id = "<document_id>:<field key>"`, its value, confidence, source page
  and snippet. Re-running an identical document with unchanged extraction keeps
  the original rows; if an extractor upgrade changes the extracted value or
  provenance for a field without recorded `field_corrections`, that row is
  refreshed (and uncorrected stale keys no longer extracted are removed), while
  any corrected field keeps its original `extracted_fields` row and correction
  history intact.
- Visual artifact metadata is written to `visual_artifacts` by stable
  `artifact_id`. Re-running the same registered documents keeps the original
  rows and their reviewer feedback. A new `package_id` registers new
  `document_id`s, so its visual artifacts get new rows with no prior feedback.
- Analyst corrections are an API call, not a CLI option:
  `FieldProvenanceRepository(connection).append_correction(field_id, ...)`
  appends to `field_corrections`, and `get_latest_value(field_id)` returns the
  corrected value while the original `extracted_fields` row stays unchanged
  (see `docs/contracts/provenance_history.md`).

Durable mode does not change `run.json` or any other file in `--out`. The
registry is local SQLite only; there is no server or shared database.

## Operator confirmation for non-standard series (two-run workflow)

When a submitted performance workbook is characterized as non-standard (for
example, `backfilled` due to missing months, `pro_forma`, `blended`,
`gross_net_ambiguous`, `currency_noted`, or `composite`), the scoring gate stays
closed until an operator explicitly confirms the series:

1. **First run (gate closed, queue item emitted):**

   ```bash
   inv-man-ingest "$BUNDLE" --out ./.run-out-1
   ```

   - `run.json` records `"final_score": null`,
     `"explainability": {"status": "unavailable", "overall_score": null, "reason": "operator_confirmation_required"}`,
     and a `scoring:unavailable` warning. Its `run_id` is derived from the
     bundle and threshold config only (no operator-confirmation bytes yet).
   - `validation-queue.json` contains a `pending_triage` item with
     `escalation_reason: "operator_confirmation_required"` and `details`
     carrying the characterization `tag`, `rationale`, `confidence`, `evidence`,
     `workbook_source`, and deterministic series `evidence_hash` (`sha256:...`).
     When the monthly workbook has interior gaps, `details.evidence` also lists
     `missing_months:<count>` plus one stable `missing_month:<YYYY-MM-DD>` token
     per missing month-end (for example `missing_month:2024-02-29`).

2. **Record the operator decision (`operator-confirmation/v1`):**

   Create a JSON confirmation file referencing the exact `package_id` and
   `details.evidence_hash` from `validation-queue.json`:

   ```json
   {
     "schema_version": "operator-confirmation/v1",
     "package_id": "pkg_pdf_mixed_001",
     "decision": "confirm",
     "reviewer": "analyst_001",
     "decided_at": "2026-03-04T12:00:00Z",
     "evidence_hash": "sha256:<64-hex-digest-from-validation-queue>",
     "note": "Optional review rationale."
   }
   ```

   Required fields: `schema_version` (`"operator-confirmation/v1"`),
   `package_id` (exact match to the bundle), `decision` (`"confirm"`),
   `reviewer` (non-empty string), `decided_at` (timezone-aware ISO-8601
   timestamp), and `evidence_hash` (`sha256:<64-hex>` matching the normalized
   monthly series and document source names). `note` is optional (`string` or
   `null`). Unknown fields are rejected.

3. **Second run (gate unlocked, score computed):**

   ```bash
   inv-man-ingest "$BUNDLE" --out ./.run-out-2 --operator-confirmation ./operator-confirmation.json
   ```

   - Use a fresh `--out` directory if the previous queue file has saved review
     progress.
   - The pipeline validates the confirmation before characterization and unlocks
     scoring via `require_operator_confirmation` only on an exact match.
   - On a match, `run.json` produces a numeric `final_score`, clears the
     `operator_confirmation_required` queue item, and records
     `explainability.operator_confirmation` (`reviewer`, `decided_at`,
     `evidence_hash`, `source_path`, and optional `note`) in both `run.json` and
     `explainability.json`. The pending and confirmed passes use different
     `run_id` values: identity hashes bundle inputs, threshold config, and the
     raw operator-confirmation JSON bytes when supplied (never the confirmation
     file path). A replay consumer must not treat the pending `run_id` as proof
     that the confirmed scoring pass already ran.
     Confirmed backfilled series also retain gap metadata:
     `explainability.confirmed_missing_months` lists the same ISO month-end dates
     from the queue evidence, and `warnings` includes a non-blocking
     `performance:confirmed_missing_months:<comma-separated-dates>` entry so
     downstream replay keeps the caveat after scoring unlocks.
   - On any mismatch or stale evidence (wrong `package_id`, missing/blank
     `reviewer`, non-`confirm` `decision`, unsupported `schema_version`,
     malformed JSON, or changed workbook returns producing a new
     `evidence_hash`), the confirmation is rejected: `final_score` stays `null`,
     `explainability.reason` remains `"operator_confirmation_required"`, the
     pending queue item is written with the current `evidence_hash`, and
     `warnings` records `operator_confirmation:rejected:<reason>`.

## Output directory layout

### 7 named JSON artifacts

| File | Contents |
| --- | --- |
| `run.json` | Top-level replayable run record: `run_id`, `inputs`, per-field `fields`, `confidence_state`, `escalation_state`, `final_score`, `explainability`, `warnings`, `latency_ms`, `provenance` (per-field evidence pointers), `trace_refs`, `artifact_refs`. |
| `metadata.json` | Package / firm / fund IDs plus per-document metadata (file name, hash, fund, received-at, source channel) and the same `disposition` block as `run.json` `documents[*]`. |
| `threshold-summary.json` | The `confidence.document.*` summary fields plus the threshold decision (coverage ratio, auto-pass, escalation reason, auto-accept fields). |
| `explainability.json` | The deterministic `format_explainability_payload` output (per-component weights, contributions, rationale). |
| `validation-queue.json` | Analyst validation queue items for this run (`pending_triage` items for each escalation reason, such as threshold escalation, performance conflict or operator confirmation required). Re-using an `--out` directory whose queue has saved review progress is rejected. |
| `facts.json` | The `fact-set/v1` payload for analyst review, including the provenance-backed management fee when available. |
| `visual-artifacts.json` | The same `count` and classified `artifacts` inventory as `run.json` `visual_artifacts`. Entries link to a primary PDF page or PPTX slide. For PDFs, `source_page` `0` means the page link was unresolved and does not identify a usable page. |

When no images are extracted, both inventories contain `count: 0` and an empty
`artifacts` array. A visual extraction failure adds a
`visual_artifacts:extraction_failed:<document_id>:<exception_type>` run warning.
The run can still use extracted fields and visuals from other documents.

The `run.json` performance section includes `quarterly` and `annual` arrays when
those returns are present in the submitted XLSX. Each observation records the
period-end date in `as_of`, the decimal return in `value`, and the workbook name
in `source_file_name`. A workbook with monthly rows alone emits neither optional
key. If the workbook has no monthly rows, performance is `unavailable` and the
run emits a `performance:unavailable` warning.

### Evidence, source, and manifest

| File | Contents |
| --- | --- |
| `evidence-<sha256>.json` | One content-addressed evidence object per extracted field's evidence (source document, page, snippet); the name is the `evidence_id` digest. |
| `source/<primary_file_name>` | A byte-for-byte copy of the primary PDF or PPTX that anchors the run. |
| `manifest.json` | Deterministic artifact manifest (#474): `run_id`, `trace_id`, and per-artifact `artifact_id`, `name`, `kind`, `path`, `sha256`, `bytes` for every file above. |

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
| `pages_with_text` | For a Doc-Lineage primary, the count of PDF pages that yielded readable text (native text layer plus OCR); excludes unreadable pages. Else `null`. |
| `text_basis` | For a Doc-Lineage primary, `native`, `ocr`, or `mixed` according to how those readable pages were obtained; `null` when no page yielded readable text. Else `null`. |
| `pages_unreadable` | For a Doc-Lineage primary routed to review, how many pages Doc-Lineage could not read; else `0` when every page was readable, else `null`. |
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
  `not_applicable` (one primary), `consistent` or `conflict`. Stepped management
  fees are compared step by step across primaries; a document's own tiers are not
  treated as a cross-document conflict. A conflict adds a package-scoped
  `primary_field_conflict` queue item. The anchor's values are still the ones
  scored; the conflict is for a reviewer, not resolved automatically.

## Data-zone constraint (privacy / LLM boundary)

The deterministic core (intake, `DocLineageExtractionProvider` for PDFs and
`PptxPrimaryExtractionProvider` for decks, thresholds,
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
