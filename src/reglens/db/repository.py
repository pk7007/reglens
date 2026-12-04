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
import sqlite3
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from importlib import resources
from pathlib import Path

from reglens.db.records import (
    ChangeRecordRow,
    CitationRow,
    DocumentRow,
    EvalRunRow,
    ParagraphRow,
    QueryRow,
    VersionRow,
)
from reglens.errors import StorageError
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


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations; returns how many were applied (0 when up to date).

    The applied version is re-read inside each migration's transaction, so two processes
    migrating at once cannot both apply the same step.
    """
    with transaction(conn):
        conn.execute(_CREATE_VERSION_TABLE)
    applied = 0
    for number, name, statements in _migrations():
        with transaction(conn):
            if int(conn.execute(_MAX_VERSION).fetchone()[0]) >= number:
                continue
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
    (doc_id, title, source_url, format, issue_date, last_amended, content_sha256, ingested_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (doc_id) DO UPDATE SET
    title = excluded.title, source_url = excluded.source_url, format = excluded.format,
    issue_date = excluded.issue_date, last_amended = excluded.last_amended,
    content_sha256 = excluded.content_sha256, ingested_at = excluded.ingested_at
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
    )


_FIND_VERSION = "SELECT version_id FROM document_versions WHERE doc_id = ? AND content_sha256 = ?"
_CLEAR_CURRENT = "UPDATE document_versions SET is_current = 0 WHERE doc_id = ? AND is_current = 1"
_SET_CURRENT = "UPDATE document_versions SET is_current = 1 WHERE version_id = ?"
_INSERT_VERSION = """
INSERT INTO document_versions (doc_id, version_date, content_sha256, is_current)
VALUES (?, ?, ?, 1)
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


def add_document_version(
    conn: sqlite3.Connection, doc_id: str, version_date: date, content_sha256: str
) -> int:
    """Record a version and make it current. Re-adding a known hash returns its existing id."""
    with transaction(conn):
        existing = _one(conn, _FIND_VERSION, (doc_id, content_sha256))
        conn.execute(_CLEAR_CURRENT, (doc_id,))
        if existing is not None:
            version_id = int(existing[0])
            conn.execute(_SET_CURRENT, (version_id,))
        else:
            cur = conn.execute(_INSERT_VERSION, (doc_id, version_date.isoformat(), content_sha256))
            version_id = _rowid(cur)
    return version_id


def _version(row: sqlite3.Row) -> VersionRow:
    return VersionRow(
        version_id=row["version_id"],
        doc_id=row["doc_id"],
        version_date=date.fromisoformat(row["version_date"]),
        content_sha256=row["content_sha256"],
        is_current=bool(row["is_current"]),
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
INSERT INTO paragraphs (doc_id, version_id, para_id, heading_path, text_sha256, source_url)
VALUES (?, ?, ?, ?, ?, ?)
"""
_LIST_PARAGRAPHS = "SELECT * FROM paragraphs WHERE version_id = ? ORDER BY para_pk"


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def insert_paragraphs(
    conn: sqlite3.Connection, version_id: int, paragraphs: Sequence[Paragraph]
) -> int:
    """Insert all paragraphs of one version atomically; returns the number inserted."""
    rows = [
        (
            p.doc_id,
            version_id,
            p.para_id,
            json.dumps(p.heading_path, ensure_ascii=False),
            text_sha256(p.text),
            p.source_url,
        )
        for p in paragraphs
    ]
    with transaction(conn):
        conn.executemany(_INSERT_PARAGRAPH, rows)
    return len(rows)


def list_paragraphs(conn: sqlite3.Connection, version_id: int) -> list[ParagraphRow]:
    return [
        ParagraphRow(
            para_pk=r["para_pk"],
            doc_id=r["doc_id"],
            version_id=r["version_id"],
            para_id=r["para_id"],
            heading_path=json.loads(r["heading_path"]),
            text_sha256=r["text_sha256"],
            source_url=r["source_url"],
        )
        for r in _all(conn, _LIST_PARAGRAPHS, (version_id,))
    ]


# ------------------------------------------------------------------ queries (audit log)

_INSERT_QUERY = """
INSERT INTO queries (query_id, asked_at, question, question_sha256, answer_text, refused,
    latency_ms, tokens_in, tokens_out, cost_inr, model_name, config_hash, confidence,
    status, error_type)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_INSERT_CITATION = """
INSERT INTO query_citations (query_id, doc_id, para_id, source_url, verified)
VALUES (?, ?, ?, ?, ?)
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
            ),
        )
        conn.executemany(
            _INSERT_CITATION,
            [
                (query_id, c.doc_id, c.para_id, c.source_url, int(c.verified))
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
    )


def list_citations(conn: sqlite3.Connection, query_id: str) -> list[CitationRow]:
    return [
        CitationRow(
            doc_id=r["doc_id"],
            para_id=r["para_id"],
            source_url=r["source_url"],
            verified=bool(r["verified"]),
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
    change_type, summary, effective_date, evidence_old, evidence_new, confidence, human_label)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_LIST_CHANGES = "SELECT * FROM change_records WHERE doc_id = ? ORDER BY change_id"


def insert_change_record(conn: sqlite3.Connection, row: ChangeRecordRow) -> int:
    with transaction(conn):
        cur = conn.execute(
            _INSERT_CHANGE,
            (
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
            ),
        )
    return _rowid(cur)


def list_change_records(conn: sqlite3.Connection, doc_id: str) -> list[ChangeRecordRow]:
    return [
        ChangeRecordRow(
            change_id=r["change_id"],
            doc_id=r["doc_id"],
            from_version_id=r["from_version_id"],
            to_version_id=r["to_version_id"],
            old_para_id=r["old_para_id"],
            new_para_id=r["new_para_id"],
            change_type=r["change_type"],
            summary=r["summary"],
            effective_date=date.fromisoformat(r["effective_date"]) if r["effective_date"] else None,
            evidence_old=r["evidence_old"],
            evidence_new=r["evidence_new"],
            confidence=r["confidence"],
            human_label=r["human_label"],
        )
        for r in _all(conn, _LIST_CHANGES, (doc_id,))
    ]


def backup(conn: sqlite3.Connection, dest: Path) -> None:
    """Consistent online copy via SQLite's backup API (safe while WAL is active)."""
    if dest.exists():
        raise StorageError(f"backup target already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    target = sqlite3.connect(dest)
    try:
        conn.backup(target)
    except sqlite3.Error as exc:
        raise StorageError(f"backup failed: {exc}") from exc
    finally:
        target.close()
    dest.chmod(0o600)  # owner-only on POSIX; on Windows this only clears read-only
