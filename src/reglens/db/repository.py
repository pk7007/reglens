"""The only module that talks SQL (ADR-002).

Rules:
- Every statement is a constant string with ``?`` placeholders; values are always bound as
  parameters, never formatted into SQL.
- Connections run in autocommit mode so PRAGMAs apply (WAL and foreign keys cannot be set inside
  a transaction); every write runs in an explicit BEGIN IMMEDIATE ... COMMIT, with ROLLBACK on any
  error, so a failed write leaves nothing behind.
- sqlite3 errors are re-raised as StorageError with a short message (no row data, no secrets).
"""

import hashlib
import json
import logging
import os
import sqlite3
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from importlib import resources
from pathlib import Path

from reglens.db.records import (
    AmendmentRow,
    ChangeRecordRow,
    ChangeType,
    CitationRow,
    DateSource,
    DocumentRow,
    EvalRunRow,
    FetchLogRow,
    LabelHistoryRow,
    MonitorCheckRow,
    MonitorRunRow,
    ParagraphRow,
    ParseReportRow,
    QueryRow,
    VersionRow,
)
from reglens.errors import MonitorBusyError, StorageError, VersionConflictError
from reglens.models import Paragraph

logger = logging.getLogger(__name__)

Connection = sqlite3.Connection  # re-exported so other modules never import sqlite3

BUSY_TIMEOUT_S = 5.0
MIGRATION_MARKER = "-- migration:"

# ------------------------------------------------------------------ connection and migrations


def connect(path: Path | str) -> sqlite3.Connection:
    """Open the database with foreign keys on and (for files) WAL journaling."""
    in_memory = str(path) == ":memory:"
    if not in_memory:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(path, autocommit=True, timeout=BUSY_TIMEOUT_S)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if not in_memory:
            mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                logger.warning("SQLite journal_mode is %s, not wal", mode)
            conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        raise StorageError(f"cannot open database {path}: {exc}") from exc
    return conn


def _rollback(conn: sqlite3.Connection) -> None:
    """ROLLBACK without masking the original error (SQLite may already have rolled back)."""
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        logger.warning("rollback failed (transaction may already be closed): %s", exc)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT; ROLLBACK and raise StorageError on any failure."""
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        raise StorageError(f"cannot start transaction: {exc}") from exc
    try:
        yield conn
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        _rollback(conn)
        raise StorageError(f"database write failed and was rolled back: {exc}") from exc
    except BaseException:
        _rollback(conn)
        raise


@contextmanager
def _reading(what: str) -> Iterator[None]:
    """Wrap read errors (locked or corrupt database) as StorageError."""
    try:
        yield
    except sqlite3.Error as exc:
        raise StorageError(f"cannot read {what}: {exc}") from exc


def _one(conn: sqlite3.Connection, sql: str, params: tuple[object, ...] = ()) -> sqlite3.Row | None:
    with _reading("database"):
        row: sqlite3.Row | None = conn.execute(sql, params).fetchone()
    return row


def _all(conn: sqlite3.Connection, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    with _reading("database"):
        return conn.execute(sql, params).fetchall()


def parse_migrations(text: str) -> list[tuple[int, str, list[str]]]:
    """(number, name, statements) from schema.sql text, validated and in ascending order."""
    blocks: list[tuple[int, str, list[str]]] = []
    current: tuple[int, str] | None = None
    statements: list[str] = []
    buffer = ""

    def close_block() -> None:
        if current is None:
            return
        if _strip_comments(buffer):
            raise StorageError(f"migration {current[0]}: unterminated SQL statement (missing ';')")
        blocks.append((*current, statements))

    for line in text.splitlines(keepends=True):
        if line.startswith(MIGRATION_MARKER):
            close_block()
            number, _, name = line[len(MIGRATION_MARKER) :].strip().partition(" ")
            if not number.isdigit():
                raise StorageError(f"malformed migration marker: {line.strip()!r}")
            current, statements, buffer = (int(number), name.strip()), [], ""
            continue
        if current is None:
            continue  # header comments before the first migration
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    close_block()
    numbers = [n for n, _, _ in blocks]
    if numbers != sorted(set(numbers)):
        raise StorageError(f"migrations out of order or duplicated: {numbers}")
    return blocks


def _strip_comments(sql: str) -> str:
    return "".join(line for line in sql.splitlines() if not line.strip().startswith("--")).strip()


def _migrations() -> list[tuple[int, str, list[str]]]:
    text = resources.files("reglens.db").joinpath("schema.sql").read_text(encoding="utf-8")
    return parse_migrations(text)


def latest_migration() -> int:
    """The highest migration this code knows (the schema version after ``migrate``)."""
    return _migrations()[-1][0]


_CREATE_VERSION_TABLE = (
    "CREATE TABLE IF NOT EXISTS schema_version ("
    " version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
)
_HAS_VERSION_TABLE = (
    "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
)
_MAX_VERSION = "SELECT COALESCE(MAX(version), 0) FROM schema_version"
_RECORD_VERSION = "INSERT INTO schema_version (version, name, applied_at) VALUES (?, ?, ?)"


def schema_version(conn: sqlite3.Connection) -> int:
    """Highest applied migration, 0 for an empty database. Read-only."""
    with _reading("schema version"):
        if not conn.execute(_HAS_VERSION_TABLE).fetchone()[0]:
            return 0
        return int(conn.execute(_MAX_VERSION).fetchone()[0])


_DUPLICATE_VERSION_DATES = """
SELECT doc_id, version_date, COUNT(*) FROM document_versions
GROUP BY doc_id, version_date HAVING COUNT(*) > 1
"""


def _no_duplicate_version_dates(conn: sqlite3.Connection) -> None:
    """Migration 5 adds UNIQUE(doc_id, version_date): stop with a clear message (and change
    nothing) if stored data violates it, instead of failing on the index."""
    dupes = conn.execute(_DUPLICATE_VERSION_DATES).fetchall()
    if dupes:
        listed = ", ".join(f"{d[0]} {d[1]} ({d[2]} versions)" for d in dupes)
        raise StorageError(
            f"migration 5 needs one version per document date; resolve first: {listed}"
        )


_PRECHECKS = {5: _no_duplicate_version_dates}


def migrate(conn: sqlite3.Connection, target: int | None = None) -> int:
    """Apply pending migrations (up to ``target`` if given); returns how many were applied.

    The applied version is re-read inside each migration's transaction, so two processes
    migrating at once cannot both apply the same step.
    """
    with transaction(conn):
        conn.execute(_CREATE_VERSION_TABLE)
    applied = 0
    for number, name, statements in _migrations():
        if target is not None and number > target:
            break
        with transaction(conn):
            if int(conn.execute(_MAX_VERSION).fetchone()[0]) >= number:
                continue
            precheck = _PRECHECKS.get(number)
            if precheck is not None:
                precheck(conn)
            for statement in statements:
                conn.execute(statement)
            conn.execute(_RECORD_VERSION, (number, name, _utc_now()))
        logger.info("applied migration %d (%s)", number, name)
        applied += 1
    return applied


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _iso_utc(value: datetime) -> str:
    """Store datetimes as UTC ISO-8601 so TEXT ordering matches time ordering."""
    if value.tzinfo is None:
        raise StorageError("datetimes must be timezone-aware")
    return value.astimezone(UTC).isoformat()


def _rowid(cur: sqlite3.Cursor) -> int:
    if cur.lastrowid is None:
        raise StorageError("insert did not return a row id")
    return int(cur.lastrowid)


_TABLE_NAMES = "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"


def table_names(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in _all(conn, _TABLE_NAMES)]


_COUNT_SQL = {
    "documents": "SELECT COUNT(*) FROM documents",
    "document_versions": "SELECT COUNT(*) FROM document_versions",
    "paragraphs": "SELECT COUNT(*) FROM paragraphs",
    "queries": "SELECT COUNT(*) FROM queries",
    "query_citations": "SELECT COUNT(*) FROM query_citations",
    "eval_runs": "SELECT COUNT(*) FROM eval_runs",
    "change_records": "SELECT COUNT(*) FROM change_records",
    "paragraph_amendments": "SELECT COUNT(*) FROM paragraph_amendments",
    "fetch_log": "SELECT COUNT(*) FROM fetch_log",
    "parse_reports": "SELECT COUNT(*) FROM parse_reports",
    "change_label_history": "SELECT COUNT(*) FROM change_label_history",
    "monitor_runs": "SELECT COUNT(*) FROM monitor_runs",
    "monitor_checks": "SELECT COUNT(*) FROM monitor_checks",
}


TABLES = tuple(_COUNT_SQL)


def count_rows(conn: sqlite3.Connection, table: str) -> int:
    """Row count for a known table (names come from a fixed allowlist, never from input)."""
    sql = _COUNT_SQL.get(table)
    if sql is None:
        raise ValueError(f"unknown table: {table!r}")
    row = _one(conn, sql)
    return int(row[0]) if row else 0


# ------------------------------------------------------------------ documents and versions

_UPSERT_DOCUMENT = """
INSERT INTO documents
    (doc_id, title, source_url, format, issue_date, last_amended, content_sha256, ingested_at,
     doc_type, ref)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (doc_id) DO UPDATE SET
    title = excluded.title, source_url = excluded.source_url, format = excluded.format,
    issue_date = excluded.issue_date, last_amended = excluded.last_amended,
    content_sha256 = excluded.content_sha256, ingested_at = excluded.ingested_at,
    doc_type = excluded.doc_type, ref = excluded.ref
"""
_GET_DOCUMENT = "SELECT * FROM documents WHERE doc_id = ?"


def upsert_document(conn: sqlite3.Connection, doc: DocumentRow) -> None:
    with transaction(conn):
        conn.execute(
            _UPSERT_DOCUMENT,
            (
                doc.doc_id,
                doc.title,
                doc.source_url,
                doc.format,
                doc.issue_date.isoformat(),
                doc.last_amended.isoformat(),
                doc.content_sha256,
                _iso_utc(doc.ingested_at),
                doc.doc_type,
                doc.ref,
            ),
        )


def get_document(conn: sqlite3.Connection, doc_id: str) -> DocumentRow | None:
    row = _one(conn, _GET_DOCUMENT, (doc_id,))
    if row is None:
        return None
    return DocumentRow(
        doc_id=row["doc_id"],
        title=row["title"],
        source_url=row["source_url"],
        format=row["format"],
        issue_date=date.fromisoformat(row["issue_date"]),
        last_amended=date.fromisoformat(row["last_amended"]),
        content_sha256=row["content_sha256"],
        ingested_at=datetime.fromisoformat(row["ingested_at"]),
        doc_type=row["doc_type"],
        ref=row["ref"],
    )


_FIND_VERSION = "SELECT version_id FROM document_versions WHERE doc_id = ? AND content_sha256 = ?"
_CLEAR_CURRENT = "UPDATE document_versions SET is_current = 0 WHERE doc_id = ? AND is_current = 1"
_SET_CURRENT = "UPDATE document_versions SET is_current = 1 WHERE version_id = ?"
_INSERT_VERSION = """
INSERT INTO document_versions (doc_id, version_date, content_sha256, is_current,
    publication_date, effective_date, source_url, loaded_at)
VALUES (?, ?, ?, 1, ?, ?, ?, ?)
"""
_SET_DATE_SOURCE = (
    "UPDATE document_versions SET date_source = ? WHERE version_id = ? AND date_source IS NULL"
)
_SAME_DATE_OTHER_HASH = """
SELECT content_sha256 FROM document_versions
WHERE doc_id = ? AND version_date = ? AND content_sha256 <> ? LIMIT 1
"""
# Fill provenance on versions loaded before migration 3; never overwrite a stored value.
_FILL_VERSION = """
UPDATE document_versions SET
    publication_date = COALESCE(publication_date, ?),
    effective_date = COALESCE(effective_date, ?),
    source_url = COALESCE(source_url, ?)
WHERE version_id = ?
"""
_CURRENT_VERSION = "SELECT * FROM document_versions WHERE doc_id = ? AND is_current = 1"
_LIST_VERSIONS = "SELECT * FROM document_versions WHERE doc_id = ? ORDER BY version_id"
_VERSION_AS_OF = """
SELECT * FROM document_versions WHERE doc_id = ? AND version_date <= ?
ORDER BY version_date DESC, version_id DESC LIMIT 1
"""
_LATEST_VERSION = """
SELECT version_id FROM document_versions WHERE doc_id = ?
ORDER BY version_date DESC, version_id DESC LIMIT 1
"""


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


def add_document_version(
    conn: sqlite3.Connection,
    doc_id: str,
    version_date: date,
    content_sha256: str,
    *,
    publication_date: date | None = None,
    effective_date: date | None = None,
    source_url: str | None = None,
    date_source: DateSource | None = None,
) -> int:
    """Record a version and make it current. Re-adding a known hash returns its existing id
    (and fills provenance fields that are still NULL). Different content under a version date
    that is already stored raises VersionConflictError and changes nothing."""
    provenance = (_iso(publication_date), _iso(effective_date), source_url)
    with transaction(conn):
        existing = _one(conn, _FIND_VERSION, (doc_id, content_sha256))
        if existing is None:
            clash = conn.execute(
                _SAME_DATE_OTHER_HASH, (doc_id, version_date.isoformat(), content_sha256)
            ).fetchone()
            if clash is not None:
                raise VersionConflictError(
                    f"{doc_id}: content {content_sha256[:12]} differs from the version already "
                    f"stored for {version_date} ({str(clash[0])[:12]}); confirm last_amended in "
                    "sources.yaml"
                )
        conn.execute(_CLEAR_CURRENT, (doc_id,))
        if existing is not None:
            version_id = int(existing[0])
            conn.execute(_SET_CURRENT, (version_id,))
            conn.execute(_FILL_VERSION, (*provenance, version_id))
        else:
            cur = conn.execute(
                _INSERT_VERSION,
                (doc_id, version_date.isoformat(), content_sha256, *provenance, _utc_now()),
            )
            version_id = _rowid(cur)
        if date_source is not None:
            conn.execute(_SET_DATE_SOURCE, (date_source, version_id))
    return version_id


def _date_or_none(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _version(row: sqlite3.Row) -> VersionRow:
    return VersionRow(
        version_id=row["version_id"],
        doc_id=row["doc_id"],
        version_date=date.fromisoformat(row["version_date"]),
        content_sha256=row["content_sha256"],
        is_current=bool(row["is_current"]),
        publication_date=_date_or_none(row["publication_date"]),
        effective_date=_date_or_none(row["effective_date"]),
        source_url=row["source_url"],
        loaded_at=datetime.fromisoformat(row["loaded_at"]) if row["loaded_at"] else None,
        date_source=row["date_source"] if "date_source" in row.keys() else None,  # noqa: SIM118
    )


def get_current_version(conn: sqlite3.Connection, doc_id: str) -> VersionRow | None:
    row = _one(conn, _CURRENT_VERSION, (doc_id,))
    return _version(row) if row else None


def list_versions(conn: sqlite3.Connection, doc_id: str) -> list[VersionRow]:
    return [_version(r) for r in _all(conn, _LIST_VERSIONS, (doc_id,))]


def get_version_as_of(conn: sqlite3.Connection, doc_id: str, as_of: date) -> VersionRow | None:
    """The version in force on ``as_of``: latest version_date on or before it."""
    row = _one(conn, _VERSION_AS_OF, (doc_id, as_of.isoformat()))
    return _version(row) if row else None


def mark_latest_current(conn: sqlite3.Connection, doc_id: str) -> int | None:
    """Make the version with the latest version_date current (after loading older versions)."""
    with transaction(conn):
        row = conn.execute(_LATEST_VERSION, (doc_id,)).fetchone()
        if row is None:
            return None
        conn.execute(_CLEAR_CURRENT, (doc_id,))
        conn.execute(_SET_CURRENT, (int(row[0]),))
    return int(row[0])


# ------------------------------------------------------------------ paragraphs

_INSERT_PARAGRAPH = """
INSERT INTO paragraphs (doc_id, version_id, para_id, heading_path, text_sha256, source_url, text)
VALUES (?, ?, ?, ?, ?, ?, ?)
"""
_FIND_PARAGRAPH = (
    "SELECT para_pk, text, text_sha256 FROM paragraphs WHERE version_id = ? AND para_id = ?"
)
_FILL_TEXT = "UPDATE paragraphs SET text = ? WHERE para_pk = ? AND text IS NULL AND text_sha256 = ?"
_INSERT_AMENDMENT = """
INSERT OR IGNORE INTO paragraph_amendments
    (para_pk, footnote_id, action, instrument, instrument_date, effective_date, footnote_text)
VALUES (?, ?, ?, ?, ?, ?, ?)
"""
_LIST_AMENDMENTS = """
SELECT p.para_id, a.* FROM paragraph_amendments a JOIN paragraphs p USING (para_pk)
WHERE p.version_id = ? ORDER BY p.para_pk, a.amendment_pk
"""
_LIST_PARAGRAPHS = "SELECT * FROM paragraphs WHERE version_id = ? ORDER BY para_pk"
_GET_PARAGRAPH = (
    "SELECT * FROM paragraphs WHERE version_id = ? AND para_id = ? ORDER BY para_pk LIMIT 1"
)
_PARAGRAPH_AMENDMENTS = """
SELECT p.para_id, a.* FROM paragraph_amendments a JOIN paragraphs p USING (para_pk)
WHERE p.para_pk = ? ORDER BY a.amendment_pk
"""
_VERSIONS_ON = (
    "SELECT * FROM document_versions WHERE doc_id = ? AND version_date = ? ORDER BY version_id"
)


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _insert_amendments(conn: sqlite3.Connection, para_pk: int, p: Paragraph) -> int:
    """Insert a paragraph's amendment footnotes; returns how many were skipped as already stored
    (same paragraph and footnote id)."""
    skipped = 0
    for a in p.amendment_refs:
        cur = conn.execute(
            _INSERT_AMENDMENT,
            (
                para_pk,
                a.footnote_id,
                a.action,
                a.instrument,
                _iso(a.instrument_date),
                _iso(a.effective_date),
                a.text,
            ),
        )
        skipped += cur.rowcount == 0
    return skipped


def insert_paragraphs(
    conn: sqlite3.Connection,
    version_id: int,
    paragraphs: Sequence[Paragraph],
    *,
    store_text: bool = True,
) -> int:
    """Insert all paragraphs of one version (text and amendment footnotes) atomically."""
    with transaction(conn):
        for p in paragraphs:
            cur = conn.execute(
                _INSERT_PARAGRAPH,
                (
                    p.doc_id,
                    version_id,
                    p.para_id,
                    json.dumps(p.heading_path, ensure_ascii=False),
                    text_sha256(p.text),
                    p.source_url,
                    p.text if store_text else None,
                ),
            )
            if store_text and _insert_amendments(conn, _rowid(cur), p):
                logger.warning(
                    "%s §%s: repeated amendment footnote id; kept the first", p.doc_id, p.para_id
                )
    return len(paragraphs)


def backfill_paragraphs(
    conn: sqlite3.Connection, version_id: int, paragraphs: Sequence[Paragraph]
) -> int:
    """Fill text and amendments of rows stored before migration 3. Only rows whose stored
    text hash matches are filled, so a snapshot can never rewrite a different version's text.
    Returns how many paragraph texts were filled."""
    filled = 0
    with transaction(conn):
        for p in paragraphs:
            row = conn.execute(_FIND_PARAGRAPH, (version_id, p.para_id)).fetchone()
            if row is None:
                continue
            if row["text_sha256"] != text_sha256(p.text):
                logger.warning(
                    "%s §%s: snapshot text differs from stored hash; not filled",
                    p.doc_id,
                    p.para_id,
                )
                continue
            para_pk = int(row["para_pk"])
            if row["text"] is None:
                cur = conn.execute(_FILL_TEXT, (p.text, para_pk, text_sha256(p.text)))
                filled += cur.rowcount
            _insert_amendments(conn, para_pk, p)
    return filled


def _paragraph(r: sqlite3.Row) -> ParagraphRow:
    try:
        heading_path = json.loads(r["heading_path"])
    except (TypeError, ValueError) as exc:
        raise StorageError(f"paragraph {r['para_pk']}: corrupt heading_path") from exc
    return ParagraphRow(
        para_pk=r["para_pk"],
        doc_id=r["doc_id"],
        version_id=r["version_id"],
        para_id=r["para_id"],
        heading_path=heading_path,
        text_sha256=r["text_sha256"],
        source_url=r["source_url"],
        text=r["text"],
    )


def _amendment(r: sqlite3.Row) -> AmendmentRow:
    return AmendmentRow(
        para_id=r["para_id"],
        footnote_id=r["footnote_id"],
        action=r["action"],
        instrument=r["instrument"],
        instrument_date=_date_or_none(r["instrument_date"]),
        effective_date=_date_or_none(r["effective_date"]),
        footnote_text=r["footnote_text"],
    )


def list_paragraphs(conn: sqlite3.Connection, version_id: int) -> list[ParagraphRow]:
    return [_paragraph(r) for r in _all(conn, _LIST_PARAGRAPHS, (version_id,))]


def list_amendments(conn: sqlite3.Connection, version_id: int) -> list[AmendmentRow]:
    return [_amendment(r) for r in _all(conn, _LIST_AMENDMENTS, (version_id,))]


def get_paragraph(conn: sqlite3.Connection, version_id: int, para_id: str) -> ParagraphRow | None:
    """The first stored paragraph with this id in a version (first occurrence wins, as in
    chunking)."""
    row = _one(conn, _GET_PARAGRAPH, (version_id, para_id))
    return _paragraph(row) if row else None


def paragraph_amendments(conn: sqlite3.Connection, para_pk: int) -> list[AmendmentRow]:
    return [_amendment(r) for r in _all(conn, _PARAGRAPH_AMENDMENTS, (para_pk,))]


def list_versions_on(conn: sqlite3.Connection, doc_id: str, version_date: date) -> list[VersionRow]:
    """Every stored version with exactly this version date (normally zero or one)."""
    return [_version(r) for r in _all(conn, _VERSIONS_ON, (doc_id, version_date.isoformat()))]


# ------------------------------------------------------------------ fetch log and parse reports

_INSERT_FETCH = """
INSERT INTO fetch_log (doc_id, url, fetched_at, status, sha256, size_bytes, error)
VALUES (?, ?, ?, ?, ?, ?, ?)
"""
_LATEST_FETCH = (
    "SELECT * FROM fetch_log WHERE doc_id = ? ORDER BY fetched_at DESC, fetch_id DESC LIMIT 1"
)
_LATEST_FETCH_STATUS = """
SELECT * FROM fetch_log WHERE doc_id = ? AND status = ?
ORDER BY fetched_at DESC, fetch_id DESC LIMIT 1
"""
_INSERT_PARSE_REPORT = """
INSERT INTO parse_reports (doc_id, content_sha256, parsed_at, paragraphs, empty, unparsed,
    duplicate_ids, unresolved_refs, report_json)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_LATEST_PARSE_REPORT = """
SELECT * FROM parse_reports WHERE doc_id = ? ORDER BY parsed_at DESC, report_id DESC LIMIT 1
"""


def insert_fetch_log(conn: sqlite3.Connection, row: FetchLogRow) -> int:
    with transaction(conn):
        cur = conn.execute(
            _INSERT_FETCH,
            (
                row.doc_id,
                row.url,
                _iso_utc(row.fetched_at),
                row.status,
                row.sha256,
                row.size_bytes,
                row.error,
            ),
        )
    return _rowid(cur)


def latest_fetch(
    conn: sqlite3.Connection, doc_id: str, status: str | None = None
) -> FetchLogRow | None:
    """Latest fetch attempt for a document (optionally only attempts with ``status``)."""
    if status is None:
        row = _one(conn, _LATEST_FETCH, (doc_id,))
    else:
        row = _one(conn, _LATEST_FETCH_STATUS, (doc_id, status))
    if row is None:
        return None
    return FetchLogRow(
        doc_id=row["doc_id"],
        url=row["url"],
        fetched_at=datetime.fromisoformat(row["fetched_at"]),
        status=row["status"],
        sha256=row["sha256"],
        size_bytes=row["size_bytes"],
        error=row["error"],
    )


_FETCHED_DOCS = "SELECT DISTINCT doc_id FROM fetch_log ORDER BY doc_id"


def fetched_doc_ids(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in _all(conn, _FETCHED_DOCS)]


def insert_parse_report(conn: sqlite3.Connection, row: ParseReportRow) -> int:
    with transaction(conn):
        cur = conn.execute(
            _INSERT_PARSE_REPORT,
            (
                row.doc_id,
                row.content_sha256,
                _iso_utc(row.parsed_at),
                row.paragraphs,
                row.empty,
                row.unparsed,
                row.duplicate_ids,
                row.unresolved_refs,
                json.dumps(row.report, ensure_ascii=False, sort_keys=True),
            ),
        )
    return _rowid(cur)


def latest_parse_report(conn: sqlite3.Connection, doc_id: str) -> ParseReportRow | None:
    row = _one(conn, _LATEST_PARSE_REPORT, (doc_id,))
    if row is None:
        return None
    return ParseReportRow(
        doc_id=row["doc_id"],
        content_sha256=row["content_sha256"],
        parsed_at=datetime.fromisoformat(row["parsed_at"]),
        paragraphs=row["paragraphs"],
        empty=row["empty"],
        unparsed=row["unparsed"],
        duplicate_ids=row["duplicate_ids"],
        unresolved_refs=row["unresolved_refs"],
        report=json.loads(row["report_json"]),
    )


# ------------------------------------------------------------------ queries (audit log)

_INSERT_QUERY = """
INSERT INTO queries (query_id, asked_at, question, question_sha256, answer_text, refused,
    latency_ms, tokens_in, tokens_out, cost_inr, model_name, config_hash, confidence,
    status, error_type, as_of_date)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_INSERT_CITATION = """
INSERT INTO query_citations (query_id, doc_id, para_id, source_url, verified, version_date)
VALUES (?, ?, ?, ?, ?, ?)
"""
_GET_QUERY = "SELECT * FROM queries WHERE query_id = ?"
_LIST_CITATIONS = "SELECT * FROM query_citations WHERE query_id = ? ORDER BY rowid"


def log_query(conn: sqlite3.Connection, query: QueryRow, citations: Sequence[CitationRow]) -> str:
    """Write a query and its citations in one transaction; returns the query_id.

    A paragraph cited more than once is stored once (verified if any mention was verified).
    """
    query_id = query.query_id or uuid.uuid4().hex
    unique: dict[tuple[str, str], CitationRow] = {}
    for c in citations:
        key = (c.doc_id, c.para_id)
        prev = unique.get(key)
        unique[key] = c if prev is None or (c.verified and not prev.verified) else prev
    with transaction(conn):
        conn.execute(
            _INSERT_QUERY,
            (
                query_id,
                _iso_utc(query.asked_at),
                query.question,
                query.question_sha256,
                query.answer_text,
                int(query.refused),
                query.latency_ms,
                query.tokens_in,
                query.tokens_out,
                query.cost_inr,
                query.model_name,
                query.config_hash,
                query.confidence,
                query.status,
                query.error_type,
                query.as_of_date.isoformat() if query.as_of_date else None,
            ),
        )
        conn.executemany(
            _INSERT_CITATION,
            [
                (
                    query_id,
                    c.doc_id,
                    c.para_id,
                    c.source_url,
                    int(c.verified),
                    c.version_date.isoformat() if c.version_date else None,
                )
                for c in unique.values()
            ],
        )
    return query_id


_RECENT_QUERIES = "SELECT * FROM queries ORDER BY asked_at DESC, rowid DESC LIMIT ?"


def get_query(conn: sqlite3.Connection, query_id: str) -> QueryRow | None:
    r = _one(conn, _GET_QUERY, (query_id,))
    return _query_row(r) if r is not None else None


def list_recent_queries(conn: sqlite3.Connection, limit: int) -> list[QueryRow]:
    return [_query_row(r) for r in _all(conn, _RECENT_QUERIES, (max(1, limit),))]


def _query_row(r: sqlite3.Row) -> QueryRow:
    return QueryRow(
        query_id=r["query_id"],
        asked_at=datetime.fromisoformat(r["asked_at"]),
        question=r["question"],
        question_sha256=r["question_sha256"],
        answer_text=r["answer_text"],
        refused=bool(r["refused"]),
        latency_ms=r["latency_ms"],
        tokens_in=r["tokens_in"],
        tokens_out=r["tokens_out"],
        cost_inr=r["cost_inr"],
        model_name=r["model_name"],
        config_hash=r["config_hash"],
        confidence=r["confidence"],
        status=r["status"],
        error_type=r["error_type"],
        as_of_date=_date_or_none(r["as_of_date"]),
    )


def list_citations(conn: sqlite3.Connection, query_id: str) -> list[CitationRow]:
    return [
        CitationRow(
            doc_id=r["doc_id"],
            para_id=r["para_id"],
            source_url=r["source_url"],
            verified=bool(r["verified"]),
            version_date=_date_or_none(r["version_date"]),
        )
        for r in _all(conn, _LIST_CITATIONS, (query_id,))
    ]


# ------------------------------------------------------------------ eval runs

_INSERT_EVAL_RUN = """
INSERT INTO eval_runs (run_id, started_at, eval_set, split, model_name, config_hash, metrics_json)
VALUES (?, ?, ?, ?, ?, ?, ?)
"""
_GET_EVAL_RUN = "SELECT * FROM eval_runs WHERE run_id = ?"


def insert_eval_run(conn: sqlite3.Connection, run: EvalRunRow) -> str:
    run_id = run.run_id or uuid.uuid4().hex
    try:
        metrics_json = json.dumps(run.metrics, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise StorageError(f"eval metrics are not JSON-serialisable: {exc}") from exc
    with transaction(conn):
        conn.execute(
            _INSERT_EVAL_RUN,
            (
                run_id,
                _iso_utc(run.started_at),
                run.eval_set,
                run.split,
                run.model_name,
                run.config_hash,
                metrics_json,
            ),
        )
    return run_id


_RECENT_EVAL_RUNS = "SELECT * FROM eval_runs ORDER BY started_at DESC, rowid DESC LIMIT ?"


def get_eval_run(conn: sqlite3.Connection, run_id: str) -> EvalRunRow | None:
    r = _one(conn, _GET_EVAL_RUN, (run_id,))
    return _eval_row(r) if r is not None else None


def list_eval_runs(conn: sqlite3.Connection, limit: int) -> list[EvalRunRow]:
    return [_eval_row(r) for r in _all(conn, _RECENT_EVAL_RUNS, (max(1, limit),))]


def _eval_row(r: sqlite3.Row) -> EvalRunRow:
    return EvalRunRow(
        run_id=r["run_id"],
        started_at=datetime.fromisoformat(r["started_at"]),
        eval_set=r["eval_set"],
        split=r["split"],
        model_name=r["model_name"],
        config_hash=r["config_hash"],
        metrics=json.loads(r["metrics_json"]),
    )


# ------------------------------------------------------------------ change records

_INSERT_CHANGE = """
INSERT INTO change_records (doc_id, from_version_id, to_version_id, old_para_id, new_para_id,
    change_type, summary, effective_date, evidence_old, evidence_new, confidence, human_label,
    substantive, method, evidence_json, created_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_LIST_CHANGES = "SELECT * FROM change_records WHERE doc_id = ? ORDER BY change_id"
_LIST_PAIR_CHANGES = """
SELECT * FROM change_records WHERE doc_id = ? AND from_version_id = ? AND to_version_id = ?
ORDER BY change_id
"""
_GET_LABEL = "SELECT human_label FROM change_records WHERE change_id = ?"
_SET_LABEL = "UPDATE change_records SET human_label = ? WHERE change_id = ?"
_INSERT_HISTORY = """
INSERT INTO change_label_history (change_id, labelled_at, previous_label, new_label, reviewer, note)
VALUES (?, ?, ?, ?, ?, ?)
"""
_LIST_HISTORY = "SELECT * FROM change_label_history WHERE change_id = ? ORDER BY history_id"


def _change_params(row: ChangeRecordRow) -> tuple[object, ...]:
    return (
        row.doc_id,
        row.from_version_id,
        row.to_version_id,
        row.old_para_id,
        row.new_para_id,
        row.change_type,
        row.summary,
        row.effective_date.isoformat() if row.effective_date else None,
        row.evidence_old,
        row.evidence_new,
        row.confidence,
        row.human_label,
        None if row.substantive is None else int(row.substantive),
        row.method,
        json.dumps(row.evidence, ensure_ascii=False),
        _iso_utc(row.created_at) if row.created_at else _utc_now(),
    )


def insert_change_record(conn: sqlite3.Connection, row: ChangeRecordRow) -> int:
    with transaction(conn):
        cur = conn.execute(_INSERT_CHANGE, _change_params(row))
    return _rowid(cur)


def insert_change_records(conn: sqlite3.Connection, rows: Sequence[ChangeRecordRow]) -> int:
    """Insert several change records in ONE transaction: all are stored or none."""
    with transaction(conn):
        for row in rows:
            conn.execute(_INSERT_CHANGE, _change_params(row))
    return len(rows)


def _change(r: sqlite3.Row) -> ChangeRecordRow:
    return ChangeRecordRow(
        change_id=r["change_id"],
        doc_id=r["doc_id"],
        from_version_id=r["from_version_id"],
        to_version_id=r["to_version_id"],
        old_para_id=r["old_para_id"],
        new_para_id=r["new_para_id"],
        change_type=r["change_type"],
        summary=r["summary"],
        effective_date=_date_or_none(r["effective_date"]),
        evidence_old=r["evidence_old"],
        evidence_new=r["evidence_new"],
        confidence=r["confidence"],
        human_label=r["human_label"],
        substantive=None if r["substantive"] is None else bool(r["substantive"]),
        method=r["method"],
        evidence=json.loads(r["evidence_json"]),
        created_at=datetime.fromisoformat(r["created_at"]) if r["created_at"] else None,
    )


def list_pair_changes(
    conn: sqlite3.Connection, doc_id: str, from_version_id: int, to_version_id: int
) -> list[ChangeRecordRow]:
    return [
        _change(r) for r in _all(conn, _LIST_PAIR_CHANGES, (doc_id, from_version_id, to_version_id))
    ]


def correct_change(
    conn: sqlite3.Connection,
    change_id: int,
    new_label: ChangeType,
    reviewer: str,
    note: str | None = None,
) -> LabelHistoryRow:
    """Record a human correction: set human_label and append the history row atomically.
    The machine suggestion (change_type) is never overwritten."""
    entry = LabelHistoryRow(
        change_id=change_id,
        labelled_at=datetime.now(UTC),
        previous_label=None,
        new_label=new_label,
        reviewer=reviewer,
        note=note,
    )
    with transaction(conn):
        row = conn.execute(_GET_LABEL, (change_id,)).fetchone()
        if row is None:
            raise StorageError(f"no change record {change_id}")
        entry = entry.model_copy(update={"previous_label": row["human_label"]})
        conn.execute(_SET_LABEL, (entry.new_label, change_id))
        conn.execute(
            _INSERT_HISTORY,
            (
                change_id,
                _iso_utc(entry.labelled_at),
                entry.previous_label,
                entry.new_label,
                entry.reviewer,
                entry.note,
            ),
        )
    return entry


def list_label_history(conn: sqlite3.Connection, change_id: int) -> list[LabelHistoryRow]:
    return [
        LabelHistoryRow(
            change_id=r["change_id"],
            labelled_at=datetime.fromisoformat(r["labelled_at"]),
            previous_label=r["previous_label"],
            new_label=r["new_label"],
            reviewer=r["reviewer"],
            note=r["note"],
        )
        for r in _all(conn, _LIST_HISTORY, (change_id,))
    ]


def list_change_records(conn: sqlite3.Connection, doc_id: str) -> list[ChangeRecordRow]:
    return [_change(r) for r in _all(conn, _LIST_CHANGES, (doc_id,))]


# ------------------------------------------------------------------ monitoring

_RUNNING = (
    "SELECT run_id, COALESCE(heartbeat_at, started_at) AS seen FROM monitor_runs"
    " WHERE status = 'RUNNING'"
)
_HEARTBEAT = "UPDATE monitor_runs SET heartbeat_at = ? WHERE run_id = ? AND status = 'RUNNING'"
_START_RUN = """
INSERT INTO monitor_runs (started_at, status, trigger_kind) VALUES (?, 'RUNNING', ?)
"""
_INTERRUPT_RUN = """
UPDATE monitor_runs SET status = 'FAILED', finished_at = ?, error = ?
WHERE run_id = ? AND status = 'RUNNING'
"""
_FINISH_RUN = """
UPDATE monitor_runs SET status = ?, finished_at = ?, sources_total = ?, changed = ?, failed = ?,
    error = ?
WHERE run_id = ? AND status = 'RUNNING'
"""
_INSERT_CHECK = """
INSERT INTO monitor_checks (run_id, doc_id, url, checked_at, outcome, http_status, etag,
    last_modified, sha256, previous_sha256, archive_path, attempts, error)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_LAST_GOOD_CHECK = """
SELECT * FROM monitor_checks WHERE doc_id = ? AND outcome <> 'failed'
ORDER BY check_id DESC LIMIT 1
"""
_GET_RUN = "SELECT * FROM monitor_runs WHERE run_id = ?"
_LATEST_CHECKS = """
SELECT c.* FROM monitor_checks c
JOIN (SELECT doc_id, MAX(check_id) AS check_id FROM monitor_checks GROUP BY doc_id) m
  USING (doc_id, check_id)
ORDER BY c.doc_id
"""
_LAST_FINISHED_RUN = """
SELECT * FROM monitor_runs WHERE finished_at IS NOT NULL ORDER BY run_id DESC LIMIT 1
"""
_LAST_GOOD_RUN = """
SELECT * FROM monitor_runs WHERE status IN ('SUCCEEDED', 'PARTIAL') ORDER BY run_id DESC LIMIT 1
"""
_RECENT_RUNS = "SELECT * FROM monitor_runs ORDER BY run_id DESC LIMIT ?"
_RUN_CHECKS = "SELECT * FROM monitor_checks WHERE run_id = ? ORDER BY check_id"
INTERRUPTED = "interrupted: the process stopped before the run finished"


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _run(r: sqlite3.Row) -> MonitorRunRow:
    return MonitorRunRow(
        run_id=r["run_id"],
        started_at=datetime.fromisoformat(r["started_at"]),
        finished_at=_dt(r["finished_at"]),
        status=r["status"],
        trigger_kind=r["trigger_kind"],
        sources_total=r["sources_total"],
        changed=r["changed"],
        failed=r["failed"],
        error=r["error"],
    )


def _check(r: sqlite3.Row) -> MonitorCheckRow:
    return MonitorCheckRow(
        check_id=r["check_id"],
        run_id=r["run_id"],
        doc_id=r["doc_id"],
        url=r["url"],
        checked_at=datetime.fromisoformat(r["checked_at"]),
        outcome=r["outcome"],
        http_status=r["http_status"],
        etag=r["etag"],
        last_modified=r["last_modified"],
        sha256=r["sha256"],
        previous_sha256=r["previous_sha256"],
        archive_path=r["archive_path"],
        attempts=r["attempts"],
        error=r["error"],
    )


def start_monitor_run(
    conn: sqlite3.Connection, trigger: str, *, stale_after: timedelta, now: datetime
) -> int:
    """Open a RUNNING run. A RUNNING run with no sign of life (heartbeat, else start) for
    ``stale_after`` is closed as FAILED (interrupted) first; a live one means another run is
    active: MonitorBusyError."""
    if now.tzinfo is None:
        raise StorageError("datetimes must be timezone-aware")
    with transaction(conn):  # BEGIN IMMEDIATE: check and insert cannot interleave
        for row in conn.execute(_RUNNING).fetchall():
            age = now - datetime.fromisoformat(row["seen"])
            if age < timedelta(0):  # clock moved back: never reap what may be alive
                logger.warning("monitor run %d was seen in the future (clock skew)", row["run_id"])
            if age < stale_after:
                raise MonitorBusyError(f"monitor run {row['run_id']} is still running")
            conn.execute(_INTERRUPT_RUN, (_iso_utc(now), INTERRUPTED, row["run_id"]))
            logger.warning("monitor run %d was interrupted; marked FAILED", row["run_id"])
        cur = conn.execute(_START_RUN, (_iso_utc(now), trigger))
    return _rowid(cur)


def touch_monitor_run(conn: sqlite3.Connection, run_id: int, now: datetime) -> None:
    """Heartbeat: the run is alive (called after each source check)."""
    with transaction(conn):
        conn.execute(_HEARTBEAT, (_iso_utc(now), run_id))


def finish_monitor_run(conn: sqlite3.Connection, run: MonitorRunRow) -> None:
    if run.run_id is None or run.finished_at is None:
        raise StorageError("finish_monitor_run needs run_id and finished_at")
    with transaction(conn):
        cur = conn.execute(
            _FINISH_RUN,
            (
                run.status,
                _iso_utc(run.finished_at),
                run.sources_total,
                run.changed,
                run.failed,
                run.error,
                run.run_id,
            ),
        )
        if cur.rowcount != 1:
            raise StorageError(f"monitor run {run.run_id} is not RUNNING")


def insert_monitor_check(conn: sqlite3.Connection, row: MonitorCheckRow) -> int:
    with transaction(conn):
        cur = conn.execute(
            _INSERT_CHECK,
            (
                row.run_id,
                row.doc_id,
                row.url,
                _iso_utc(row.checked_at),
                row.outcome,
                row.http_status,
                row.etag,
                row.last_modified,
                row.sha256,
                row.previous_sha256,
                row.archive_path,
                row.attempts,
                row.error,
            ),
        )
    return _rowid(cur)


def last_good_check(conn: sqlite3.Connection, doc_id: str) -> MonitorCheckRow | None:
    """The latest successful check of a document (its validators and content hash)."""
    row = _one(conn, _LAST_GOOD_CHECK, (doc_id,))
    return _check(row) if row else None


def get_monitor_run(conn: sqlite3.Connection, run_id: int) -> MonitorRunRow | None:
    row = _one(conn, _GET_RUN, (run_id,))
    return _run(row) if row else None


def list_monitor_runs(conn: sqlite3.Connection, limit: int = 10) -> list[MonitorRunRow]:
    return [_run(r) for r in _all(conn, _RECENT_RUNS, (limit,))]


def latest_checks(conn: sqlite3.Connection) -> list[MonitorCheckRow]:
    """The most recent check of every monitored document."""
    return [_check(r) for r in _all(conn, _LATEST_CHECKS)]


def last_finished_run(conn: sqlite3.Connection) -> MonitorRunRow | None:
    row = _one(conn, _LAST_FINISHED_RUN)
    return _run(row) if row else None


def last_successful_run(conn: sqlite3.Connection) -> MonitorRunRow | None:
    """Latest run that completed at least partly (SUCCEEDED or PARTIAL)."""
    row = _one(conn, _LAST_GOOD_RUN)
    return _run(row) if row else None


def quick_check(conn: sqlite3.Connection) -> str:
    """SQLite's PRAGMA quick_check result ("ok" when the database structure is sound)."""
    row = _one(conn, "PRAGMA quick_check")
    return str(row[0]) if row else "no result"


def list_monitor_checks(conn: sqlite3.Connection, run_id: int) -> list[MonitorCheckRow]:
    return [_check(r) for r in _all(conn, _RUN_CHECKS, (run_id,))]


def backup(conn: sqlite3.Connection, dest: Path) -> None:
    """Consistent online copy via SQLite's backup API (safe while WAL is active).

    The copy is written to an owner-only ``.<name>.partial`` file created exclusively (never
    through a symlink), switched to a self-contained rollback journal, then renamed to
    ``dest``. A failed copy is kept as ``.<name>.failed`` (never deleted), so a retry works.
    """
    if dest.is_symlink() or dest.exists():
        raise StorageError(f"backup target already exists: {dest}")
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    partial = dest.with_name(f".{dest.name}.partial")
    try:
        fd = os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise StorageError(f"a previous backup left {partial.name}; move it away first") from exc
    os.close(fd)
    target: sqlite3.Connection | None = None
    try:
        target = sqlite3.connect(partial)
        conn.backup(target)
        # a single self-contained file (no -wal/-shm): it can be copied, hashed and opened
        # read-only; connect() switches a restored database back to WAL
        mode = target.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
        if str(mode).lower() != "delete":
            raise StorageError(f"backup journal mode is {mode}, not delete")
        target.close()
        target = None
        if dest.is_symlink() or dest.exists():
            raise StorageError(f"backup target appeared during the backup: {dest}")
        partial.replace(dest)
    except (sqlite3.Error, StorageError, OSError) as exc:
        if target is not None:
            target.close()
        if partial.exists():
            partial.replace(partial.with_name(f".{dest.name}.failed"))
        if isinstance(exc, StorageError):
            raise
        raise StorageError(f"backup failed ({type(exc).__name__})") from exc


def _harden(conn: sqlite3.Connection) -> None:
    """Defensive settings for opening a file that may not be ours (e.g. a backup to restore):
    schema functions and triggers marked unsafe are not run, corrupt cells are detected."""
    conn.execute("PRAGMA trusted_schema = OFF")
    conn.execute("PRAGMA cell_size_check = ON")
    defensive = getattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE", None)
    if defensive is not None:
        conn.setconfig(defensive, True)


def connect_readonly(path: Path) -> sqlite3.Connection:
    """Open an existing database file read-only (nothing is created or changed)."""
    if not path.is_file():
        raise StorageError(f"no database file at {path.name}")
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        _harden(conn)
    except sqlite3.Error as exc:
        raise StorageError(f"cannot open {path.name} read-only ({type(exc).__name__})") from exc
    conn.row_factory = sqlite3.Row
    return conn


def probe_exclusive(path: Path, timeout_s: float = 2.0) -> str:
    """Whether another process is using the database: "free", "busy" (an open write or
    exclusive transaction holds it) or "unreadable" (not a database / corrupt)."""
    try:
        conn = sqlite3.connect(path, timeout=timeout_s, autocommit=True)
    except sqlite3.Error:
        return "unreadable"
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("ROLLBACK")
        return "free"
    except sqlite3.OperationalError as exc:
        text = str(exc).lower()
        return "busy" if "locked" in text or "busy" in text else "unreadable"
    except sqlite3.DatabaseError:
        return "unreadable"
    finally:
        conn.close()


@dataclass(frozen=True)
class DbSummary:
    schema_version: int
    integrity: str  # "ok" or SQLite's first problem
    counts: dict[str, int]


_EXISTING_TABLES = "SELECT name FROM sqlite_master WHERE type = 'table'"
_SCHEMA_OBJECTS = (
    "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index', 'trigger', 'view')"
    " AND name NOT LIKE 'sqlite_%'"
)


def schema_objects(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """(type, name) of every table, index, trigger and view (SQLite internals excluded)."""
    return {(str(r[0]), str(r[1])) for r in _all(conn, _SCHEMA_OBJECTS)}


def expected_schema_objects(version: int) -> set[tuple[str, str]]:
    """The objects a database migrated by this code to ``version`` has."""
    conn = connect(":memory:")
    try:
        migrate(conn, target=version)
        return schema_objects(conn)
    finally:
        conn.close()


def summarize(conn: sqlite3.Connection) -> DbSummary:
    """Full integrity check, schema version and row counts of every known table present."""
    integrity = _one(conn, "PRAGMA integrity_check")
    present = {str(r[0]) for r in _all(conn, _EXISTING_TABLES)}
    counts = {t: count_rows(conn, t) for t in TABLES if t in present}
    return DbSummary(schema_version(conn), str(integrity[0]) if integrity else "no result", counts)


def live_monitor_run(conn: sqlite3.Connection, *, now: datetime, within: timedelta) -> int | None:
    """A RUNNING monitor run seen (heartbeat, else start) within ``within`` of ``now``."""
    if "monitor_runs" not in {str(r[0]) for r in _all(conn, _EXISTING_TABLES)}:
        return None
    for row in _all(conn, _RUNNING):
        seen = datetime.fromisoformat(row["seen"])
        if now - seen <= within:
            return int(row["run_id"])
    return None
