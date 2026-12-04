"""C1 provenance: migration 3, paragraph text, amendment refs, dates, fetch log, parse reports.

All documents and amendments here are SYNTHETIC fixtures, not real RBI content.
"""

import sqlite3
from datetime import UTC, date, datetime

import pytest

from reglens import cli, versions
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.db.records import FetchLogRow, ParseReportRow
from reglens.models import AmendmentRef, Paragraph, SourceDoc

SHA_A, SHA_B = "a" * 64, "b" * 64
VD = date(2026, 1, 15)


def _doc(**kw) -> SourceDoc:
    base = {
        "doc_id": "SYN",
        "title": "Synthetic Directions",
        "ref": "RBI/SYN/1",
        "url": "https://rbi.org.in/scripts/x.aspx?id=1",
        "format": "html",
        "issue_date": date(2025, 1, 1),
        "last_amended": VD,
    }
    return SourceDoc.model_validate(base | kw)


AMEND = AmendmentRef(
    footnote_id="fn1",
    action="substituted",
    effective_date=date(2025, 12, 1),
    instrument="RBI/SYN/2025-26/9",
    instrument_date=date(2025, 11, 20),
    text="Substituted vide circular RBI/SYN/2025-26/9 dated November 20, 2025, w.e.f. Dec 1, 2025.",
)


def _paras() -> list[Paragraph]:
    common = {"doc_id": "SYN", "heading_path": ["Ch I"], "source_url": "https://rbi.org.in/x"}
    return [
        Paragraph(para_id="1", seq=0, text="Synthetic rule one.", version_date=VD, **common),
        Paragraph(
            para_id="2",
            seq=1,
            text="Synthetic rule two.",
            version_date=VD,
            amendment_refs=[AMEND],
            **common,
        ),
    ]


@pytest.fixture
def env(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    conn = repo.connect(":memory:")
    repo.migrate(conn)
    yield settings, conn
    conn.close()


def _v2_db_with_rows() -> sqlite3.Connection:
    """A schema-v2 database filled the way pre-migration-3 code wrote it (test-only raw SQL)."""
    conn = repo.connect(":memory:")
    assert repo.migrate(conn, target=2) == 2
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO documents VALUES ('SYN', 'Synthetic', 'https://rbi.org.in/x', 'html',"
        " '2025-01-01', ?, NULL, ?)",
        (VD.isoformat(), now),
    )
    conn.execute(
        "INSERT INTO document_versions (doc_id, version_date, content_sha256, is_current)"
        " VALUES ('SYN', ?, ?, 1)",
        (VD.isoformat(), SHA_A),
    )
    for p in _paras():
        conn.execute(
            "INSERT INTO paragraphs (doc_id, version_id, para_id, heading_path, text_sha256,"
            " source_url) VALUES ('SYN', 1, ?, '[]', ?, ?)",
            (p.para_id, repo.text_sha256(p.text), p.source_url),
        )
    conn.commit()
    return conn


def test_migration_3_preserves_v2_rows() -> None:
    conn = _v2_db_with_rows()
    before = {t: repo.count_rows(conn, t) for t in ("documents", "document_versions", "paragraphs")}
    assert repo.migrate(conn) >= 1 and repo.schema_version(conn) >= 3
    after = {t: repo.count_rows(conn, t) for t in before}
    assert before == after == {"documents": 1, "document_versions": 1, "paragraphs": 2}
    (v,) = repo.list_versions(conn, "SYN")
    assert v.effective_date is None and v.publication_date is None  # unknown stays NULL
    assert all(p.text is None for p in repo.list_paragraphs(conn, v.version_id))


def test_register_version_stores_text_amendments_and_dates(env) -> None:
    settings, conn = env
    vid = versions.register_version(
        conn, settings, _doc(), _paras(), version_date=VD, content_sha256=SHA_A
    )
    (v,) = repo.list_versions(conn, "SYN")
    assert v.publication_date == VD
    assert v.effective_date is None  # never guessed
    assert v.source_url == "https://rbi.org.in/scripts/x.aspx?id=1"
    texts = {p.para_id: p.text for p in repo.list_paragraphs(conn, vid)}
    assert texts == {"1": "Synthetic rule one.", "2": "Synthetic rule two."}
    (a,) = repo.list_amendments(conn, vid)
    assert (a.para_id, a.action, a.instrument) == ("2", "substituted", "RBI/SYN/2025-26/9")
    assert a.effective_date == date(2025, 12, 1) and a.instrument_date == date(2025, 11, 20)
    doc = repo.get_document(conn, "SYN")
    assert doc is not None and doc.ref == "RBI/SYN/1" and doc.doc_type is None


def test_effective_date_only_from_registry(env) -> None:
    settings, conn = env
    doc = _doc(doc_type="master_direction", effective_date=date(2026, 2, 1))
    versions.register_version(conn, settings, doc, _paras(), version_date=VD, content_sha256=SHA_A)
    (v,) = repo.list_versions(conn, "SYN")
    assert v.effective_date == date(2026, 2, 1) and v.publication_date == VD
    assert repo.get_document(conn, "SYN").doc_type == "master_direction"


def test_rejects_unknown_doc_type() -> None:
    with pytest.raises(ValueError):
        _doc(doc_type="press_release")


def test_reload_backfills_text_on_upgraded_database(tmp_path) -> None:
    conn = _v2_db_with_rows()
    repo.migrate(conn)
    settings = Settings(_env_file=None, data_dir=tmp_path)
    vid = versions.register_version(
        conn, settings, _doc(), _paras(), version_date=VD, content_sha256=SHA_A
    )
    assert repo.count_rows(conn, "paragraphs") == 2  # no duplicates
    assert all(p.text for p in repo.list_paragraphs(conn, vid))
    assert len(repo.list_amendments(conn, vid)) == 1
    (v,) = repo.list_versions(conn, "SYN")
    assert v.publication_date == VD
    versions.register_version(
        conn, settings, _doc(), _paras(), version_date=VD, content_sha256=SHA_A
    )
    assert len(repo.list_amendments(conn, vid)) == 1  # idempotent


def test_fetch_log_and_latest(env) -> None:
    _, conn = env
    t0, t1 = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
    repo.insert_fetch_log(
        conn,
        FetchLogRow(
            doc_id="SYN",
            url="https://rbi.org.in/x",
            fetched_at=t0,
            status="new",
            sha256=SHA_A,
            size_bytes=10,
        ),
    )
    repo.insert_fetch_log(
        conn,
        FetchLogRow(
            doc_id="SYN",
            url="https://rbi.org.in/x",
            fetched_at=t1,
            status="failed",
            error="HTTP 500",
        ),
    )
    last = repo.latest_fetch(conn, "SYN")
    assert last is not None and last.status == "failed" and last.error == "HTTP 500"
    ok = repo.latest_fetch(conn, "SYN", status="new")
    assert ok is not None and ok.sha256 == SHA_A
    assert repo.latest_fetch(conn, "NONE") is None
    with pytest.raises(ValueError):
        FetchLogRow(doc_id="SYN", url="u", fetched_at=t0, status="failed")  # error required


def test_parse_report_round_trip(env) -> None:
    _, conn = env
    row = ParseReportRow(
        doc_id="SYN",
        content_sha256=SHA_A,
        parsed_at=datetime(2026, 1, 1, tzinfo=UTC),
        paragraphs=2,
        empty=0,
        unparsed=1,
        duplicate_ids=1,
        unresolved_refs=0,
        report={"unparsed_samples": ["x"]},
    )
    repo.insert_parse_report(conn, row)
    got = repo.latest_parse_report(conn, "SYN")
    assert got == row


def test_fetch_all_records_attempt_status(tmp_path, monkeypatch) -> None:
    from reglens import fetch

    s = Settings(_env_file=None, data_dir=tmp_path)
    s.sources_file.parent.mkdir(parents=True, exist_ok=True)
    s.sources_file.write_text(
        "documents:\n"
        "- doc_id: AAA\n  title: Synthetic A\n  url: https://rbi.org.in/a\n  format: html\n"
        "  issue_date: 2025-01-01\n  last_amended: 2025-01-01\n  sha256: " + SHA_A + "\n"
        "- doc_id: BBB\n  title: Synthetic B\n  url: https://rbi.org.in/b\n  format: html\n"
        "  issue_date: 2025-01-01\n  last_amended: 2025-01-01\n"
        "- doc_id: CCC\n  title: Synthetic C\n  url: https://rbi.org.in/c\n  format: html\n"
        "  issue_date: 2025-01-01\n  last_amended: 2025-01-01\n  sha256: " + SHA_A + "\n",
        encoding="utf-8",
    )
    digests = {"AAA": SHA_A, "BBB": SHA_B}

    def fake(doc, settings, client=None):
        if doc.doc_id == "CCC":
            raise fetch.FetchError("CCC: all candidates failed (HTTP 404)")
        return fetch.FetchResult(
            doc_id=doc.doc_id,
            url=str(doc.url),
            format="html",
            path=tmp_path / "x",
            sha256=digests[doc.doc_id],
            size_bytes=5,
        )

    monkeypatch.setattr(fetch, "fetch_document", fake)
    summary = fetch.fetch_all(s, sleep=lambda _s: None)
    status = {a.doc_id: a.status for a in summary.attempts}
    assert status == {"AAA": "unchanged", "BBB": "new", "CCC": "failed"}
    failed = next(a for a in summary.attempts if a.doc_id == "CCC")
    assert "404" in (failed.error or "")


def test_cli_fetch_parse_and_status_persist(tmp_path, monkeypatch, caplog) -> None:
    from reglens import fetch

    s = Settings(_env_file=None, data_dir=tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    attempt = FetchLogRow(
        doc_id="SYN",
        url="https://rbi.org.in/x",
        fetched_at=datetime.now(UTC),
        status="changed",
        sha256=SHA_B,
        size_bytes=3,
    )
    monkeypatch.setattr(
        fetch,
        "fetch_all",
        lambda settings, only=None: fetch.FetchSummary(ok=[], failed=[], attempts=[attempt]),
    )
    assert cli.main(["fetch"]) == 0
    caplog.set_level("INFO")
    assert cli.main(["db", "status"]) == 0
    assert "SYN: last fetch changed" in caplog.text


def test_backfill_skips_mismatched_snapshot(tmp_path, caplog) -> None:
    conn = _v2_db_with_rows()
    repo.migrate(conn)
    changed = _paras()
    changed[1] = changed[1].model_copy(update={"text": "Different synthetic text."})
    assert repo.backfill_paragraphs(conn, 1, changed) == 1  # only §1 matches its stored hash
    texts = {p.para_id: p.text for p in repo.list_paragraphs(conn, 1)}
    assert texts == {"1": "Synthetic rule one.", "2": None}
    assert repo.list_amendments(conn, 1) == []  # §2 amendments not attached to other text
    assert "differs from stored hash" in caplog.text


def test_backfill_keeps_original_loaded_at(tmp_path) -> None:
    conn = _v2_db_with_rows()
    repo.migrate(conn)
    settings = Settings(_env_file=None, data_dir=tmp_path)
    versions.register_version(
        conn, settings, _doc(), _paras(), version_date=VD, content_sha256=SHA_A
    )
    (v,) = repo.list_versions(conn, "SYN")
    assert v.loaded_at is None  # unknown for pre-migration rows, never set to "now"


def test_repeated_footnote_id_logged(env, caplog) -> None:
    settings, conn = env
    paras = _paras()
    paras[1] = paras[1].model_copy(update={"amendment_refs": [AMEND, AMEND]})
    vid = versions.register_version(
        conn, settings, _doc(), paras, version_date=VD, content_sha256=SHA_A
    )
    assert len(repo.list_amendments(conn, vid)) == 1
    assert "repeated amendment footnote id" in caplog.text


def test_fetch_error_is_single_line() -> None:
    row = FetchLogRow(
        doc_id="SYN",
        url="u",
        fetched_at=datetime.now(UTC),
        status="failed",
        error="bad\nINFO forged line\r\tx",
    )
    assert row.error == "bad INFO forged line x"
    with pytest.raises(ValueError):
        FetchLogRow(doc_id="../x", url="u", fetched_at=datetime.now(UTC), status="new")


def test_cli_parse_stores_report_and_status_warns(tmp_path, monkeypatch, caplog) -> None:
    from pathlib import Path

    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "rbi_sample.html"
    s = Settings(_env_file=None, data_dir=tmp_path)
    s.raw_data_dir.mkdir(parents=True)
    (s.raw_data_dir / "SAMPLE.html").write_bytes(fixture.read_bytes())
    s.sources_file.write_text(
        "documents:\n- doc_id: SAMPLE\n  title: Sample\n"
        "  url: https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=1\n"
        "  format: html\n  issue_date: 2025-11-28\n  last_amended: 2026-07-01\n"
        "- doc_id: GONE\n  title: Missing raw file\n"
        "  url: https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=2\n"
        "  format: html\n  issue_date: 2025-11-28\n  last_amended: 2026-07-01\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["parse", "--doc", "SAMPLE"]) == 0
    conn = repo.connect(s.db_path)
    report = repo.latest_parse_report(conn, "SAMPLE")
    conn.close()
    assert report is not None and report.paragraphs > 0
    caplog.clear()
    caplog.set_level("INFO")
    assert cli.main(["db", "status"]) == 0
    gone = [r for r in caplog.records if r.getMessage().startswith("GONE:")]
    assert gone and gone[0].levelname == "WARNING" and "raw file MISSING" in gone[0].getMessage()


def test_storage_failure_is_not_fatal(tmp_path, monkeypatch, caplog) -> None:
    from reglens import fetch
    from reglens.errors import StorageError

    s = Settings(_env_file=None, data_dir=tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    attempt = FetchLogRow(doc_id="SYN", url="u", fetched_at=datetime.now(UTC), status="new")
    monkeypatch.setattr(
        fetch,
        "fetch_all",
        lambda settings, only=None: fetch.FetchSummary(ok=[], failed=[], attempts=[attempt]),
    )

    def broken(conn, row):
        raise StorageError("database is locked")

    monkeypatch.setattr(repo, "insert_fetch_log", broken)
    assert cli.main(["fetch"]) == 0
    assert "could not record fetch log" in caplog.text


def test_db_status_on_schema_v2(tmp_path, monkeypatch, caplog) -> None:
    s = Settings(_env_file=None, data_dir=tmp_path)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    conn = repo.connect(s.db_path)
    repo.migrate(conn, target=2)
    conn.close()
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    caplog.set_level("INFO")
    assert cli.main(["db", "status"]) == 0
    assert "'fetch_log': 'n/a'" in caplog.text and "last fetch" not in caplog.text
