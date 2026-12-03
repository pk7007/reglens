-- RegLens SQLite schema (ADR-002). Applied by reglens.db.repository.migrate().
-- Each block starts with "-- migration: <N> <name>" and runs once, in order, inside one
-- transaction; its number is then recorded in schema_version. Never edit an applied block:
-- add a new numbered block instead. Dates are ISO-8601 TEXT; booleans are INTEGER 0/1.

-- migration: 1 initial
CREATE TABLE documents (
    doc_id          TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    source_url      TEXT NOT NULL,
    format          TEXT NOT NULL CHECK (format IN ('html', 'pdf')),
    issue_date      TEXT NOT NULL,
    last_amended    TEXT NOT NULL,
    content_sha256  TEXT CHECK (content_sha256 IS NULL OR length(content_sha256) = 64),
    ingested_at     TEXT NOT NULL
);

CREATE TABLE document_versions (
    version_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id          TEXT NOT NULL REFERENCES documents (doc_id),
    version_date    TEXT NOT NULL,
    content_sha256  TEXT NOT NULL CHECK (length(content_sha256) = 64),
    is_current      INTEGER NOT NULL DEFAULT 0 CHECK (is_current IN (0, 1)),
    UNIQUE (doc_id, content_sha256)
);

-- At most one current version per document.
CREATE UNIQUE INDEX one_current_version ON document_versions (doc_id) WHERE is_current = 1;

CREATE TABLE paragraphs (
    para_pk         INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id          TEXT NOT NULL REFERENCES documents (doc_id),
    version_id      INTEGER NOT NULL REFERENCES document_versions (version_id),
    para_id         TEXT NOT NULL,
    heading_path    TEXT NOT NULL CHECK (json_valid(heading_path)),
    text_sha256     TEXT NOT NULL CHECK (length(text_sha256) = 64),
    source_url      TEXT NOT NULL,
    UNIQUE (version_id, para_id)
);

-- A paragraph's doc_id must match its version's doc_id.
CREATE TRIGGER paragraphs_doc_matches_version
BEFORE INSERT ON paragraphs
WHEN NEW.doc_id <> (SELECT doc_id FROM document_versions WHERE version_id = NEW.version_id)
BEGIN
    SELECT RAISE(ABORT, 'paragraph doc_id does not match its version');
END;

CREATE TABLE queries (
    query_id        TEXT PRIMARY KEY,
    asked_at        TEXT NOT NULL,
    question        TEXT,  -- NULL unless STORE_QUESTION_TEXT is on (privacy default)
    question_sha256 TEXT NOT NULL CHECK (length(question_sha256) = 64),  -- HMAC-SHA256 (privacy.py)
    answer_text     TEXT,
    refused         INTEGER NOT NULL CHECK (refused IN (0, 1)),
    latency_ms      INTEGER CHECK (latency_ms IS NULL OR latency_ms >= 0),
    tokens_in       INTEGER CHECK (tokens_in IS NULL OR tokens_in >= 0),
    tokens_out      INTEGER CHECK (tokens_out IS NULL OR tokens_out >= 0),
    cost_inr        REAL CHECK (cost_inr IS NULL OR cost_inr >= 0),
    model_name      TEXT,
    config_hash     TEXT,
    confidence      REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1))
);

CREATE INDEX queries_asked_at ON queries (asked_at);

CREATE TABLE query_citations (
    query_id        TEXT NOT NULL REFERENCES queries (query_id) ON DELETE CASCADE,
    doc_id          TEXT NOT NULL,
    para_id         TEXT NOT NULL,
    source_url      TEXT NOT NULL,
    verified        INTEGER NOT NULL CHECK (verified IN (0, 1)),
    PRIMARY KEY (query_id, doc_id, para_id)
);

CREATE TABLE eval_runs (
    run_id          TEXT PRIMARY KEY,
    started_at      TEXT NOT NULL,
    eval_set        TEXT NOT NULL,
    split           TEXT NOT NULL CHECK (split IN ('dev', 'heldout', 'all')),
    model_name      TEXT NOT NULL,
    config_hash     TEXT NOT NULL,
    metrics_json    TEXT NOT NULL CHECK (json_valid(metrics_json))
);

CREATE TABLE change_records (
    change_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id          TEXT NOT NULL REFERENCES documents (doc_id),
    from_version_id INTEGER NOT NULL REFERENCES document_versions (version_id),
    to_version_id   INTEGER NOT NULL REFERENCES document_versions (version_id),
    old_para_id     TEXT,
    new_para_id     TEXT,
    change_type     TEXT NOT NULL CHECK (change_type IN
                        ('added', 'removed', 'modified', 'tightened', 'relaxed', 'renumbered')),
    summary         TEXT NOT NULL,
    effective_date  TEXT,
    evidence_old    TEXT,
    evidence_new    TEXT,
    confidence      REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    human_label     TEXT,
    CHECK (old_para_id IS NOT NULL OR new_para_id IS NOT NULL)
);

CREATE INDEX change_records_doc ON change_records (doc_id);

-- migration: 2 query_status
-- Failed generations are logged as status 'error' rows with no answer and no citations.
ALTER TABLE queries ADD COLUMN status TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok', 'error'));
ALTER TABLE queries ADD COLUMN error_type TEXT;
CREATE INDEX eval_runs_started_at ON eval_runs (started_at);
