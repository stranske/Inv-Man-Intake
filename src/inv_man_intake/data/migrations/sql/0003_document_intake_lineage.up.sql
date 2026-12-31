-- Additive per-document intake provenance (source_ref, received_page_hint).
-- Applied idempotently by ensure_document_intake_lineage_columns().

ALTER TABLE documents ADD COLUMN source_ref TEXT;
ALTER TABLE documents ADD COLUMN received_page_hint INTEGER;