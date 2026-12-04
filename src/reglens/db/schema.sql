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

-- migration: 3 provenance
-- Additive only: existing rows keep NULL in the new columns until `reglens db load` backfills them.
-- publication_date = the version's issue / "updated as on" date; effective_date only from explicit
-- source text or the user-confirmed registry, never inferred.
ALTER TABLE documents ADD COLUMN doc_type TEXT CHECK (doc_type IS NULL OR doc_type IN
    ('master_direction', 'master_circular', 'circular', 'notification'));
ALTER TABLE documents ADD COLUMN ref TEXT;
ALTER TABLE document_versions ADD COLUMN publication_date TEXT;
ALTER TABLE document_versions ADD COLUMN effective_date TEXT;
ALTER TABLE document_versions ADD COLUMN source_url TEXT;
ALTER TABLE document_versions ADD COLUMN loaded_at TEXT;
ALTER TABLE paragraphs ADD COLUMN text TEXT;

-- Amendment footnotes as stated in the source (instrument and dates copied, not inferred).
CREATE TABLE paragraph_amendments (
    amendment_pk    INTEGER PRIMARY KEY AUTOINCREMENT,
    para_pk         INTEGER NOT NULL REFERENCES paragraphs (para_pk),
    footnote_id     TEXT NOT NULL,
    action          TEXT NOT NULL CHECK (action IN
                        ('inserted', 'substituted', 'deleted', 'amended', 'renumbered', 'other')),
    instrument      TEXT,
    instrument_date TEXT,
    effective_date  TEXT,
    footnote_text   TEXT NOT NULL,
    UNIQUE (para_pk, footnote_id)
);

-- One row per fetch attempt (no FK: a document can be fetched before it is loaded).
CREATE TABLE fetch_log (
    fetch_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id          TEXT NOT NULL,
    url             TEXT NOT NULL,
    fetched_at      TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('new', 'changed', 'unchanged', 'failed')),
    sha256          TEXT CHECK (sha256 IS NULL OR length(sha256) = 64),
    size_bytes      INTEGER,
    error           TEXT,
    CHECK ((status = 'failed') = (error IS NOT NULL))
);

CREATE INDEX fetch_log_doc ON fetch_log (doc_id, fetched_at);

CREATE TABLE parse_reports (
    report_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id          TEXT NOT NULL,
    content_sha256  TEXT CHECK (content_sha256 IS NULL OR length(content_sha256) = 64),
    parsed_at       TEXT NOT NULL,
    paragraphs      INTEGER NOT NULL,
    empty           INTEGER NOT NULL,
    unparsed        INTEGER NOT NULL,
    duplicate_ids   INTEGER NOT NULL,
    unresolved_refs INTEGER NOT NULL,
    report_json     TEXT NOT NULL CHECK (json_valid(report_json))
);

CREATE INDEX parse_reports_doc ON parse_reports (doc_id, parsed_at);

-- migration: 4 change_intelligence
-- SQLite cannot alter a CHECK constraint, so change_records is rebuilt (rows copied unchanged).
-- Suggestions are machine-generated (method rules / llm); human corrections go to human_label and
-- every correction is kept in change_label_history.
CREATE TABLE change_records_v4 (
    change_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id          TEXT NOT NULL REFERENCES documents (doc_id),
    from_version_id INTEGER NOT NULL REFERENCES document_versions (version_id),
    to_version_id   INTEGER NOT NULL REFERENCES document_versions (version_id),
    old_para_id     TEXT,
    new_para_id     TEXT,
    change_type     TEXT NOT NULL CHECK (change_type IN
                        ('added', 'removed', 'modified', 'tightened', 'relaxed', 'renumbered', 'replaced',
                        'clarification', 'formatting', 'effective_date_change')),
    summary         TEXT NOT NULL,
    effective_date  TEXT,
    evidence_old    TEXT,
    evidence_new    TEXT,
    confidence      REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    human_label     TEXT CHECK (human_label IS NULL OR human_label IN
                        ('added', 'removed', 'modified', 'tightened', 'relaxed', 'renumbered', 'replaced',
                        'clarification', 'formatting', 'effective_date_change')),
    substantive     INTEGER CHECK (substantive IS NULL OR substantive IN (0, 1)),
    method          TEXT NOT NULL DEFAULT 'rules' CHECK (method IN ('rules', 'llm', 'human')),
    evidence_json   TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(evidence_json)),
    created_at      TEXT,
    CHECK (old_para_id IS NOT NULL OR new_para_id IS NOT NULL)
);

INSERT INTO change_records_v4 (change_id, doc_id, from_version_id, to_version_id, old_para_id,
    new_para_id, change_type, summary, effective_date, evidence_old, evidence_new, confidence,
    human_label)
SELECT change_id, doc_id, from_version_id, to_version_id, old_para_id, new_para_id, change_type,
    summary, effective_date, evidence_old, evidence_new, confidence, human_label
FROM change_records;

DROP TABLE change_records;

ALTER TABLE change_records_v4 RENAME TO change_records;

CREATE INDEX change_records_doc ON change_records (doc_id);

CREATE TABLE change_label_history (
    history_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id       INTEGER NOT NULL REFERENCES change_records (change_id),
    labelled_at     TEXT NOT NULL,
    previous_label  TEXT,
    new_label       TEXT NOT NULL CHECK (new_label IN
                        ('added', 'removed', 'modified', 'tightened', 'relaxed', 'renumbered', 'replaced',
                        'clarification', 'formatting', 'effective_date_change')),
    reviewer        TEXT NOT NULL CHECK (length(reviewer) BETWEEN 1 AND 80),
    note            TEXT
);

-- migration: 5 monitoring
-- (migrate() refuses to apply this when two versions already share a (doc_id, version_date).)
-- One version per (document, version date): different content under an existing date is refused
-- (it needs a human to confirm the date), so a per-date snapshot can never be overwritten.
CREATE UNIQUE INDEX document_versions_doc_date ON document_versions (doc_id, version_date);
ALTER TABLE document_versions ADD COLUMN date_source TEXT
    CHECK (date_source IS NULL OR date_source IN ('registry', 'rbi_text'));

CREATE TABLE monitor_runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL CHECK (status IN
                        ('PENDING', 'RUNNING', 'SUCCEEDED', 'PARTIAL', 'FAILED', 'CANCELLED')),
    trigger_kind    TEXT NOT NULL CHECK (trigger_kind IN ('manual', 'schedule')),
    sources_total   INTEGER NOT NULL DEFAULT 0 CHECK (sources_total >= 0),
    changed         INTEGER NOT NULL DEFAULT 0 CHECK (changed >= 0),
    failed          INTEGER NOT NULL DEFAULT 0 CHECK (failed >= 0),
    error           TEXT,
    heartbeat_at    TEXT,  -- refreshed after each source check; a live slow run is not reaped
    CHECK ((status IN ('PENDING', 'RUNNING')) = (finished_at IS NULL))
);
-- at most one RUNNING run: the insert itself is the lock
CREATE UNIQUE INDEX monitor_runs_one_running ON monitor_runs (status) WHERE status = 'RUNNING';

CREATE TABLE monitor_checks (
    check_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL REFERENCES monitor_runs (run_id),
    doc_id          TEXT NOT NULL,
    url             TEXT NOT NULL,
    checked_at      TEXT NOT NULL,
    outcome         TEXT NOT NULL CHECK (outcome IN
                        ('new', 'changed', 'unchanged', 'not_modified', 'failed')),
    http_status     INTEGER,
    etag            TEXT,
    last_modified   TEXT,
    sha256          TEXT CHECK (sha256 IS NULL OR length(sha256) = 64),
    previous_sha256 TEXT CHECK (previous_sha256 IS NULL OR length(previous_sha256) = 64),
    archive_path    TEXT,
    attempts        INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 1),
    error           TEXT,
    CHECK ((outcome = 'failed') = (error IS NOT NULL)),
    CHECK (outcome NOT IN ('new', 'changed') OR (sha256 IS NOT NULL AND archive_path IS NOT NULL)),
    CHECK (outcome <> 'not_modified' OR sha256 IS NOT NULL),
    UNIQUE (run_id, doc_id)
);
CREATE INDEX monitor_checks_doc ON monitor_checks (doc_id, check_id);

-- migration: 6 as_of_answers
-- An answer can be asked "as of" a date: the versions in force on that date are searched.
-- Each answer records that date and, per citation, the version it cited, so a logged answer
-- can be traced to the exact text even after newer versions arrive.
ALTER TABLE queries ADD COLUMN as_of_date TEXT
    CHECK (as_of_date IS NULL OR date(as_of_date) = as_of_date);
ALTER TABLE query_citations ADD COLUMN version_date TEXT
    CHECK (version_date IS NULL OR date(version_date) = version_date);
