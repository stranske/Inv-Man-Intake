PRAGMA foreign_keys = OFF;

ALTER TABLE documents DROP COLUMN source_ref;
ALTER TABLE documents DROP COLUMN received_page_hint;

PRAGMA foreign_keys = ON;