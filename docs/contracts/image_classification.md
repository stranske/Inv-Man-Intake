# Image Classification Contract

Issue: #25

## Scope

`inv_man_intake.images.classifier.classify_visual_artifact` provides the baseline
informative-vs-boilerplate label for extracted `VisualArtifact` records. It is a
deterministic heuristic classifier intended to prioritize review queues before any
model-backed image classifier exists.

Each classification returns:

- `artifact_id`
- `label`: `informative` or `boilerplate`
- `confidence`: a bounded `0.0` to `1.0` score
- `reason_codes`: stable machine-readable heuristic reasons
- `rationale`: a short analyst-readable explanation

## Heuristic Signals

Feature set (deterministic, extracted from artifact preview metadata/text):

- `text_density_high`: token count is at least 18
- `text_density_low`: token count is 5 or fewer, or artifact byte size is 512 bytes or smaller
- `has_chart_indicators`: preview text contains quarter/year/fiscal-year/percent markers
- `has_logo_banner_pattern`: source reference includes logo/banner/footer/masthead markers

Informative signals include:

- chart, table, benchmark, performance, risk, return, exposure, and related
  investment-analysis terms
- numeric chart markers such as quarters, years, and percentage values
- higher text density in the extracted artifact preview

Boilerplate signals include:

- logo, disclaimer, copyright, confidential, trademark, and offer/distribution
  language
- source references such as logo, banner, footer, or masthead
- very low text density or very small payloads

Typical `reason_codes` include:

- `informative_terms`
- `boilerplate_terms`
- `chart_indicators`
- `text_density_high`
- `text_density_low`
- `logo_banner_pattern`

## Override Path

Human review tools should treat this classifier as a first-pass routing signal, not
as final truth. When an analyst corrects a label, persist the override alongside:

- `artifact_id`
- corrected label
- reviewer identifier
- override reason
- review timestamp

Downstream tuning reports should compare overrides against `reason_codes` so common
false positives and false negatives can be promoted into classifier fixtures.

## Headless run artifacts

Production `inv-man-ingest` runs classify visuals for every supported primary
(`.pdf` / `.pptx`) immediately after field extraction. Outputs:

- `run.json` → `visual_artifacts.count` (always present, including `0`) and
  `visual_artifacts.items[]` with `artifact_id`, `label`, `confidence`, and
  `source_page` or `source_slide` when known.
- `visual-artifacts.json` (`visual-artifacts/v1`) — the same items with
  `reason_codes`, `rationale`, and storage metadata; hashed in `manifest.json`.
- Durable mode (`--registry-db`) persists rows in `visual_artifacts` keyed by
  `artifact_id` (`INSERT OR IGNORE` keeps repeat ingestions idempotent).

Extraction or classification failures for one primary are recorded as
`visual_artifacts:extraction_failed:<document_id>:<ExceptionName>` warnings and
do not abort the rest of the run.

## Limitations

- The classifier does not decode raster pixels or perform OCR.
- Binary-only chart screenshots without embedded text may fall back to low-density
  boilerplate until OCR/model features are added.
- The confidence score is calibrated for queue ordering, not statistical certainty.
