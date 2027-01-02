-- Rebuild legacy registries while keeping the IDs referenced by provenance and visual artifacts.
-- The migration runner owns the transaction and compares foreign key violations around this script.
-- It splits the script on semicolons, so keep them out of comments and string literals.

CREATE TABLE documents_new (
    document_id TEXT PRIMARY KEY CHECK (length(trim(document_id)) > 0),
    fund_id TEXT NOT NULL CHECK (length(trim(fund_id)) > 0),
    file_name TEXT NOT NULL CHECK (length(trim(file_name)) > 0),
    file_hash TEXT NOT NULL CHECK (length(trim(file_hash)) > 0),
    received_at TEXT NOT NULL,
    version_date TEXT NOT NULL,
    source_channel TEXT NOT NULL CHECK (length(trim(source_channel)) > 0),
    created_at TEXT NOT NULL,
    source_ref TEXT,
    received_page_hint INTEGER,
    CONSTRAINT fk_documents_fund
        FOREIGN KEY (fund_id)
        REFERENCES funds (fund_id)
        ON DELETE CASCADE
);

-- Keep each rowid so an existing violation has the same identity before and after the copy.
INSERT INTO documents_new (rowid, document_id, fund_id, file_name, file_hash, received_at,
                           version_date, source_channel, created_at, source_ref,
                           received_page_hint)
SELECT rowid, document_id, fund_id, file_name, file_hash, received_at,
       version_date, source_channel, created_at, source_ref, received_page_hint
FROM documents;

DROP TABLE documents;
ALTER TABLE documents_new RENAME TO documents;

CREATE INDEX idx_documents_fund_id ON documents (fund_id);
CREATE INDEX idx_documents_received_at ON documents (received_at);
