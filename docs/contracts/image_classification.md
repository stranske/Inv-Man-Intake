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

## Headless ingest

`inv-man-ingest` extracts and classifies images from primary PDFs and PPTX
decks after field extraction. The manifest hashes `visual-artifacts.json`,
which contains the same `count` and `artifacts` array as the
`visual_artifacts` section in `run.json`. The count is explicit even when it
is zero.

Each row includes the classification, `source_doc_id`, `source_ref`, the image
SHA-256, MIME type and byte size, and `source_page` for PDFs or `source_slide`
for decks. Source coordinates are 1-based. The PDF extractor uses page `0`
when it cannot resolve a page link. An unsupported image encoding or color
space is recorded in `unsupported_reason` and in the run warnings, and a
document-level extraction error produces a run warning.

In durable mode the SQLite registry keeps one metadata row per stable
`artifact_id` for reviewer feedback. The headless JSON files and registry
contain image metadata. The registry's `storage_path` is the suggested path
from the extractor.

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

## Limitations

- The classifier does not decode raster pixels or perform OCR.
- Binary-only chart screenshots without embedded text may fall back to low-density
  boilerplate until OCR/model features are added.
- The confidence score is calibrated for queue ordering, not statistical certainty.
