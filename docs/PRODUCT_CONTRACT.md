# Product contract — stranske/Inv-Man-Intake
_First draft generated 2026-09-20 from the audit scorecard; the repo owns this file from now on. A PR that adds a user-facing route, command or page adds a line here. The audit's Phase 1.5 scores every line below and prints any surface not listed as UNSCORED._

## Purpose
Register manager document packages, extract provenance-backed fields, apply thresholds, and produce analyst scoring and queue artifacts.

## Primary journey
Submit bundle → register and extract fields → evaluate thresholds → normalize workbook performance → score and explain → review queue → export artifacts.

## Core functions
| id | a user can … and sees … | entry point | probe (how to exercise it; vary these determinants) | status 2026-09-20 |
|---|---|---|---|---|
| IMI-1 | an analyst can ingest a document package and sees a registered run with document IDs and artifacts | `inv-man-ingest <bundle.json> --out <dir>` | vary Alpha/Beta and invalid required metadata, received_at, filename/extension and primary-document cases; compare errors/run IDs | WORKS |
| IMI-2 | an analyst can extract fields and sees page pointer, snippet and confidence | pipeline / `DocLineageExtractionProvider` (production); `PdfPrimaryExtractionProvider` (smoke corpus and default caller compatibility fallback when `doc_lineage` is absent) | process Alpha vs Beta PDFs; compare asset class, AUM, returns and source pages | WORKS |
| IMI-3 | an analyst can apply thresholds and sees escalation reason and threshold summary | `v1_smoke._run_pipeline_core` thresholds | run bundles with differing fields; inspect coverage and escalation | WORKS |
| IMI-4 | an analyst can normalize workbook performance and sees submitted-file decimal returns and metrics | bundle `performance_track_record` XLSX | ingest different Alpha/Beta returns workbooks; compare series and source | WORKS |
| IMI-5 | an analyst can compute priority score and sees numeric score with evidence-backed components | scoring stage → `final_score`, `explainability.json` | run production Alpha/Beta bundles; compare against smoke demo score | WORKS |
| IMI-6 | an analyst can list, claim, and complete production queue items via a local CLI review copy | `inv-man-queue` (`list`, `claim`, `transition`); `workflow_validation.load_validation_queue_rows`, `validation_queue_api.list_validation_queue` | ingest an escalating bundle, filter the run queue, claim and complete one item in separate CLI invocations against a separate review file; reload owner and events; keep the run queue and manifest byte-identical | WORKS |
| IMI-7 | an analyst can export a run and see its named artifacts, including classified visuals | `--out` directory | Ingest Alpha/Beta bundles and diff `run.json`, `metadata.json`, `threshold-summary.json`, `explainability.json`, `validation-queue.json`, `facts.json`, `visual-artifacts.json`, and `manifest.json`. Use the manifest paths to locate and compare the `evidence-<sha256>.json` files and `source/<primary_file_name>` copies. | WORKS |

## Known gaps at draft time
- IMI-5: production runs derive the five components from extracted fields (asset class, fee, 1Y return, AUM, key-person risk) and submitted-workbook metrics via `_evidence_backed_score_components`, score with `weights_for_registry()`, and emit provenance-backed explainability; below minimum evidence they emit `final_score: None` with `evidence_backed_score_components_unavailable` / `scoring:unavailable`. Smoke headline `0.7809` remains a fixture-only demo.
- IMI-2: production PDFs require the `extraction-doc-lineage` extra and carry physical-page pointers (audit B15). A missing extra fails with `MissingExtractionDependencyError`; a broken install propagates its import error; an unresolved extraction fails with the attributable `incomplete-extraction` review disposition instead of an id-only result (audit B18). The smoke pipeline uses the dedicated legacy fixture builder. Default `build_pyodide_light_service` PDF callers (`require_doc_lineage=False`) retain the `pdf-primary` compatibility fallback when `doc_lineage` is absent.
- IMI-6: `inv-man-ingest` emits `validation-queue.json` (`validation-queue/v1`) on every production run, registered and hashed in the manifest. `inv-man-queue` lists rows with `ValidationQueueQuery`, then writes claim/transition results only to an explicit review copy (it refuses a review path that resolves to the run queue). Threshold/extraction escalations create unowned pending items with stable package/reason IDs and UTC timestamps; accepted bundles emit an empty queue. This is a local handoff, not a queue database or hosted service.
