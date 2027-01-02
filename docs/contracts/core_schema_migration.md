# Core Schema Migration (Issue #28)

## Scope

This migration introduces the foundational relational hierarchy for v1:
- `firms`
- `funds`
- `documents`

## Relationship Rules

- `funds.firm_id` -> `firms.firm_id` (foreign key, `ON DELETE CASCADE`)
- `documents.fund_id` -> `funds.fund_id` (foreign key, `ON DELETE CASCADE`)

## Constraints

- Every table uses a text primary key (`firm_id`, `fund_id`, `document_id`).
- Required identifier/name fields are guarded with non-blank `CHECK (length(trim(...)) > 0)` constraints.
- Documents include date/version fields (`received_at`, `version_date`) to support version history.
- `document_id` identifies one document registration within an intake package. Separate packages can register the same file version, so `(fund_id, file_hash, version_date)` is not unique.

## Upgrading Existing Registries

Migration 0004 removes the former unique constraint on `(fund_id, file_hash, version_date)` by rebuilding `documents`. It keeps document IDs and the rows that reference them.

The runner checks foreign keys before and after the rebuild in one write transaction. Violations that already existed are left in place. If the rebuild introduces a violation, the upgrade rolls back and the error names the child table and row.

## Indexes

- `idx_funds_firm_id`
- `idx_documents_fund_id`
- `idx_documents_received_at`

These indexes target the primary lookup paths for hierarchy traversal and date-based scans.

## Rollback Assumptions

Rollback is SQLite-specific and intentionally disables FK enforcement before drops:
- `PRAGMA foreign_keys = OFF`

Then it drops tables in reverse dependency order:
1. `documents`
2. `funds`
3. `firms`

Finally, rollback restores FK enforcement:
- `PRAGMA foreign_keys = ON`

Rollback is intended for test/dev environments or controlled migration reversal events.

## Files

- Up migration:
  - `src/inv_man_intake/data/migrations/sql/0001_core_firm_fund_document.up.sql`
  - `src/inv_man_intake/data/migrations/sql/0004_remove_document_version_uniqueness.up.sql`
- Down migration:
  - `src/inv_man_intake/data/migrations/sql/0001_core_firm_fund_document.down.sql`
- Migration runner:
  - `src/inv_man_intake/data/migrations/core_schema.py`
- Tests:
  - `tests/data/test_migration_core_schema.py`
