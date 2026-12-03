"""Tests for reglens.db.repository on an in-memory SQLite database (no network, no files)."""

import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from reglens.db import repository as repo
from reglens.db.records import (
    ChangeRecordRow,
    CitationRow,
    DocumentRow,
    EvalRunRow,
    QueryRow,
)
from reglens.errors import StorageError
from reglens.models import Paragraph

SHA_A = "a" * 64
SHA_B = "b" * 64
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = repo.connect(":memory:")
    repo.migrate(c)
    yield c
    c.close()


def _doc(doc_id: str = "KYC") -> DocumentRow:
    return DocumentRow(
        doc_id=doc_id,
        title="KYC Directions",
        source_url="https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13141",
        format="html",
        issue_date=date(2025, 11, 28),
        last_amended=date(2026, 11, 27),
        content_sha256=SHA_A,
        ingested_at=NOW,
    )


def _para(pid: str, seq: int = 0) -> Paragraph:
    return Paragraph(
        doc_id="KYC",
        para_id=pid,
        seq=seq,
        chapter="I",
        heading_path=["Chapter I", "A. Short Title"],
        text=f"{pid} text",
        source_url="https://rbi.org.in/x",
        version_date=date(2026, 11, 27),
    )


def _query(**overrides: object) -> QueryRow:
    base = {
        "asked_at": NOW,
        "question": None,
        "question_sha256": SHA_A,
        "answer_text": "Answer [KYC §1]",
        "refused": False,
        "latency_ms": 1200,
        "tokens_in": 900,
        "tokens_out": 120,
        "cost_inr": 0.05,
        "model_name": "test-model",
        "config_hash": "c" * 16,
        "confidence": 0.8,
    }
    base.update(overrides)
    return QueryRow.model_validate(base)


# ------------------------------------------------------------------ migrations


def test_migrations_idempotent() -> None:
    c = repo.connect(":memory:")
    first = repo.migrate(c)
    second = repo.migrate(c)
    assert first >= 1
    assert second == 0
    assert repo.schema_version(c) == first
    c.close()


def test_expected_tables(conn: sqlite3.Connection) -> None:
    tables = repo.table_names(conn)
    assert {
        "schema_version",
        "documents",
        "document_versions",
        "paragraphs",
        "queries",
        "query_citations",
        "eval_runs",
        "change_records",
    } <= set(tables)


def test_file_db_uses_wal_and_foreign_keys(tmp_path: Path) -> None:
    c = repo.connect(tmp_path / "reglens.db")
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert repo.migrate(c) >= 1
    c.close()
    c2 = repo.connect(tmp_path / "reglens.db")
    assert repo.migrate(c2) == 0  # second run on the same file is a no-op
    c2.close()


# ------------------------------------------------------------------ documents and versions


def test_document_upsert_and_read(conn: sqlite3.Connection) -> None:
    repo.upsert_document(conn, _doc())
    repo.upsert_document(conn, _doc().model_copy(update={"title": "Renamed"}))
    got = repo.get_document(conn, "KYC")
    assert got is not None and got.title == "Renamed"
    assert got.issue_date == date(2025, 11, 28)
    assert repo.get_document(conn, "NOPE") is None


def test_versions_single_current(conn: sqlite3.Connection) -> None:
    repo.upsert_document(conn, _doc())
    v1 = repo.add_document_version(conn, "KYC", date(2026, 7, 1), SHA_A)
    v2 = repo.add_document_version(conn, "KYC", date(2026, 11, 27), SHA_B)
    current = repo.get_current_version(conn, "KYC")
    assert current is not None and current.version_id == v2
    assert [v.version_id for v in repo.list_versions(conn, "KYC")] == [v1, v2]
    assert repo.add_document_version(conn, "KYC", date(2026, 11, 27), SHA_B) == v2  # same hash


def test_paragraphs_inserted_with_hash(conn: sqlite3.Connection) -> None:
    repo.upsert_document(conn, _doc())
    v = repo.add_document_version(conn, "KYC", date(2026, 11, 27), SHA_A)
    assert repo.insert_paragraphs(conn, v, [_para("1"), _para("1(1)", 1)]) == 2
    rows = repo.list_paragraphs(conn, v)
    assert [r.para_id for r in rows] == ["1", "1(1)"]
    assert rows[0].heading_path == ["Chapter I", "A. Short Title"]
    assert len(rows[0].text_sha256) == 64


# ------------------------------------------------------------------ foreign keys and rollback


def test_foreign_key_enforced(conn: sqlite3.Connection) -> None:
    with pytest.raises(StorageError):
        repo.add_document_version(conn, "UNKNOWN", date(2026, 1, 1), SHA_A)


def test_paragraph_doc_mismatch_rejected(conn: sqlite3.Connection) -> None:
    repo.upsert_document(conn, _doc())
    v = repo.add_document_version(conn, "KYC", date(2026, 11, 27), SHA_A)
    stranger = _para("1").model_copy(update={"doc_id": "CIC"})
    with pytest.raises(StorageError):
        repo.insert_paragraphs(conn, v, [stranger])


def test_failed_write_rolls_back(conn: sqlite3.Connection) -> None:
    repo.upsert_document(conn, _doc())
    v = repo.add_document_version(conn, "KYC", date(2026, 11, 27), SHA_A)
    with pytest.raises(StorageError):
        repo.insert_paragraphs(conn, v, [_para("1"), _para("1")])  # duplicate para_id
    assert repo.list_paragraphs(conn, v) == []


def test_query_and_citations_atomic(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    cit = CitationRow(doc_id="KYC", para_id="1", source_url="https://rbi.org.in/x", verified=True)
    # Break only the citation insert: the query row written just before must be rolled back.
    monkeypatch.setattr(repo, "_INSERT_CITATION", "INSERT INTO missing_table VALUES (?,?,?,?,?)")
    with pytest.raises(StorageError):
        repo.log_query(conn, _query(), [cit])
    assert repo.count_rows(conn, "queries") == 0
    assert repo.count_rows(conn, "query_citations") == 0


def test_duplicate_citations_stored_once(conn: sqlite3.Connection) -> None:
    url = "https://rbi.org.in/x"
    cits = [
        CitationRow(doc_id="KYC", para_id="1", source_url=url, verified=False),
        CitationRow(doc_id="KYC", para_id="1", source_url=url, verified=True),
    ]
    qid = repo.log_query(conn, _query(), cits)
    assert [(c.para_id, c.verified) for c in repo.list_citations(conn, qid)] == [("1", True)]


def test_naive_datetime_rejected(conn: sqlite3.Connection) -> None:
    with pytest.raises(StorageError, match="timezone"):
        repo.log_query(conn, _query(asked_at=datetime(2026, 12, 3, 10, 0)), [])
    assert repo.count_rows(conn, "queries") == 0


def test_datetimes_stored_as_utc(conn: sqlite3.Connection) -> None:
    from datetime import timedelta, timezone

    ist = timezone(timedelta(hours=5, minutes=30))
    qid = repo.log_query(conn, _query(asked_at=datetime(2026, 12, 3, 15, 30, tzinfo=ist)), [])
    got = repo.get_query(conn, qid)
    assert got is not None and got.asked_at == NOW and got.asked_at.utcoffset() == timedelta(0)


def test_schema_version_is_read_only() -> None:
    c = repo.connect(":memory:")
    assert repo.schema_version(c) == 0
    assert repo.table_names(c) == []
    c.close()


def test_readding_old_hash_makes_it_current(conn: sqlite3.Connection) -> None:
    repo.upsert_document(conn, _doc())
    v1 = repo.add_document_version(conn, "KYC", date(2026, 7, 1), SHA_A)
    repo.add_document_version(conn, "KYC", date(2026, 11, 27), SHA_B)
    assert repo.add_document_version(conn, "KYC", date(2026, 7, 1), SHA_A) == v1
    current = repo.get_current_version(conn, "KYC")
    assert current is not None and current.version_id == v1
    assert sum(v.is_current for v in repo.list_versions(conn, "KYC")) == 1


def test_eval_metrics_must_be_json(conn: sqlite3.Connection) -> None:
    run = EvalRunRow(
        started_at=NOW,
        eval_set="smoke",
        split="dev",
        model_name="m",
        config_hash="c",
        metrics={"hit_at_5": float("nan")},
    )
    with pytest.raises(StorageError, match="JSON"):
        repo.insert_eval_run(conn, run)


def test_change_record_needs_a_paragraph() -> None:
    with pytest.raises(ValueError):
        ChangeRecordRow(
            doc_id="KYC",
            from_version_id=1,
            to_version_id=2,
            old_para_id=None,
            new_para_id=None,
            change_type="added",
            summary="s",
            effective_date=None,
            evidence_old=None,
            evidence_new=None,
        )


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("-- migration: 1 a\nCREATE TABLE t (x INTEGER)\n", "unterminated"),
        ("-- migration: x a\nCREATE TABLE t (x INTEGER);\n", "malformed"),
        ("-- migration: 2 a\nSELECT 1;\n-- migration: 1 b\nSELECT 1;\n", "order"),
        ("-- migration: 1 a\nSELECT 1;\n-- migration: 1 b\nSELECT 1;\n", "order"),
    ],
)
def test_bad_migration_files_rejected(text: str, match: str) -> None:
    with pytest.raises(StorageError, match=match):
        repo.parse_migrations(text)


def test_trigger_body_kept_as_one_statement() -> None:
    text = (
        "-- migration: 1 t\nCREATE TABLE a (x INTEGER);\n"
        "CREATE TRIGGER g BEFORE INSERT ON a BEGIN\n  SELECT RAISE(ABORT, 'no');\nEND;\n"
    )
    ((_, _, statements),) = repo.parse_migrations(text)
    assert len(statements) == 2 and statements[1].endswith("END;")


# ------------------------------------------------------------------ queries, evals, changes


def test_log_and_read_query(conn: sqlite3.Connection) -> None:
    cits = [
        CitationRow(doc_id="KYC", para_id="1", source_url="https://rbi.org.in/x", verified=True),
        CitationRow(doc_id="KYC", para_id="2", source_url="https://rbi.org.in/x", verified=False),
    ]
    qid = repo.log_query(conn, _query(), cits)
    got = repo.get_query(conn, qid)
    assert got is not None
    assert got.refused is False and got.question is None and got.cost_inr == pytest.approx(0.05)
    assert [(c.para_id, c.verified) for c in repo.list_citations(conn, qid)] == [
        ("1", True),
        ("2", False),
    ]


def test_sql_injection_text_stored_literally(conn: sqlite3.Connection) -> None:
    nasty = "x'); DROP TABLE queries; --"
    qid = repo.log_query(conn, _query(question=nasty, answer_text=nasty), [])
    got = repo.get_query(conn, qid)
    assert got is not None and got.question == nasty
    assert "queries" in repo.table_names(conn)


def test_eval_run_round_trip(conn: sqlite3.Connection) -> None:
    run = EvalRunRow(
        started_at=NOW,
        eval_set="smoke",
        split="dev",
        model_name="test-model",
        config_hash="c" * 16,
        metrics={"hit_at_5": 0.9, "refusal_accuracy": 1.0},
    )
    rid = repo.insert_eval_run(conn, run)
    got = repo.get_eval_run(conn, rid)
    assert got is not None and got.metrics == {"hit_at_5": 0.9, "refusal_accuracy": 1.0}


def test_eval_run_bad_split_rejected() -> None:
    with pytest.raises(ValueError):
        EvalRunRow(
            started_at=NOW,
            eval_set="qa",
            split="train",
            model_name="m",
            config_hash="c",
            metrics={},
        )


def test_change_record_round_trip(conn: sqlite3.Connection) -> None:
    repo.upsert_document(conn, _doc())
    v1 = repo.add_document_version(conn, "KYC", date(2026, 7, 1), SHA_A)
    v2 = repo.add_document_version(conn, "KYC", date(2026, 11, 27), SHA_B)
    row = ChangeRecordRow(
        doc_id="KYC",
        from_version_id=v1,
        to_version_id=v2,
        old_para_id="5(1)(v)",
        new_para_id="5(1)(v)",
        change_type="tightened",
        summary="Certified copy definition expanded",
        effective_date=date(2026, 9, 18),
        evidence_old="old text",
        evidence_new="new text",
        confidence=0.7,
        human_label=None,
    )
    cid = repo.insert_change_record(conn, row)
    (got,) = repo.list_change_records(conn, "KYC")
    assert got.change_id == cid and got.change_type == "tightened"


def test_change_record_unknown_version_rejected(conn: sqlite3.Connection) -> None:
    repo.upsert_document(conn, _doc())
    row = ChangeRecordRow(
        doc_id="KYC",
        from_version_id=998,
        to_version_id=999,
        old_para_id=None,
        new_para_id="1",
        change_type="added",
        summary="s",
        effective_date=None,
        evidence_old=None,
        evidence_new="n",
        confidence=0.5,
        human_label=None,
    )
    with pytest.raises(StorageError):
        repo.insert_change_record(conn, row)


def test_count_rows_rejects_unknown_table(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError):
        repo.count_rows(conn, "queries; DROP TABLE queries")


# ------------------------------------------------------------------ guard: SQL only in repository


def test_no_sql_outside_repository() -> None:
    src = Path(__file__).resolve().parents[2] / "src" / "reglens"
    pattern = re.compile(r"\.(execute|executemany|executescript)\(|import sqlite3")
    offenders = [
        str(p.relative_to(src))
        for p in src.rglob("*.py")
        if p.name != "repository.py" and pattern.search(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_chroma_is_embedded_only() -> None:
    """AUDIT.md suppresses ChromaDB server advisories: guard that no server API is used."""
    from pathlib import Path

    src = Path(__file__).resolve().parents[2] / "src" / "reglens"
    for path in src.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for banned in ("HttpClient", "AsyncHttpClient", "chromadb.Client(", "trust_remote_code"):
            assert banned not in text, f"{path.name} uses {banned}"
