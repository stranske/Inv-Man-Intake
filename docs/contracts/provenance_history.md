# Field Provenance and Correction History Schema

## Purpose

Track extracted field values with source-document provenance and preserve an append-only correction history.
This schema depends on the core `documents` table and must be applied after core schema migration.

## Tables

### `extracted_fields`

Stores machine-extracted values and provenance pointers:
- `field_id` (PK)
- `document_id` (FK -> `documents.document_id`)
- `field_key`
- `value`
- `confidence`
- `source_page`
- `source_snippet`
- `extracted_at`

### `field_corrections`

Stores human or system corrections over time:
- `correction_id` (PK, autoincrement)
- `field_id` (FK -> `extracted_fields.field_id`)
- `corrected_value`
- `reason`
- `corrected_by`
- `corrected_at`

## Append-Only Rule

Corrections are never in-place updates to `extracted_fields.value`.
Each correction inserts a new row in `field_corrections`.
The latest effective value is determined by the newest correction timestamp (and correction ID tie-breaker).

## `field_id` Identity

- Default: ``{document_id}:{field_key}`` (for example ``pkg:doc:0:terms.management_fee``).
- Management-fee schedule steps reuse ``field_key`` ``terms.management_fee`` but each step gets a distinct ``field_id`` by appending the same step index used in extraction deduplication: ``{document_id}:terms.management_fee:{step_index}`` (for example ``…:terms.management_fee:0`` and ``…:terms.management_fee:1``).
- Rows written before step-specific IDs used the unstepped form ``{document_id}:terms.management_fee`` for the lone extracted rate. On re-ingest, that legacy row is treated as schedule step ``0`` only: corrections stay attached, no duplicate step-0 row is inserted, and later steps still receive their own ``field_id`` values. Single-rate extractions without schedule metadata keep the unstepped ``field_id``.

## Key Access Patterns

- Fetch latest value for field: prefer newest correction, fallback to original extracted value.
- Fetch full correction history: ordered by correction timestamp (`corrected_at ASC`) with `correction_id` as tie-breaker.
