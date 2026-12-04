"""P1: source monitoring, the write-once archive and version-date conflicts (mocked HTTP only).

Pages here are SYNTHETIC fixtures; URLs follow the approved registry's RBI hosts.
"""

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from reglens import cli
from reglens.archive import archive_bytes, verify_archive
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.errors import MonitorBusyError, StorageError
from reglens.monitor import MonitorEvent, run_monitor

KYC_URL = "https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13141"
CIC_URL = "https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=12926"
V1 = b"<html><body><h1>Synthetic KYC v1</h1>" + b"<p>x</p>" * 200 + b"</body></html>"
V2 = b"<html><body><h1>Synthetic KYC v2</h1>" + b"<p>y</p>" * 200 + b"</body></html>"
CIC = b"<html><body><h1>Synthetic CIC</h1>" + b"<p>z</p>" * 200 + b"</body></html>"
SOURCES = f"""\
documents:
- doc_id: KYC
  title: KYC Directions (synthetic)
  url: {KYC_URL}
  format: html
  issue_date: 2025-11-28
  last_amended: 2026-11-27
- doc_id: CIC
  title: CIC Directions (synthetic)
  url: {CIC_URL}
  format: html
  issue_date: 2025-11-28
  last_amended: 2026-07-01
"""
T0 = datetime(2026, 12, 4, 6, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


class Recorder:
    def __init__(self) -> None:
        self.events: list[MonitorEvent] = []

    def notify(self, event: MonitorEvent) -> None:
        self.events.append(event)


@pytest.fixture
def env(tmp_path: Path):
    s = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        fetch_backoff_s=0,
        fetch_delay_s=0,
        fetch_max_attempts=2,
        fetch_max_bytes=100_000,
    )
    s.data_dir.mkdir(parents=True)
    s.sources_file.write_text(SOURCES, encoding="utf-8")
    conn = repo.connect(s.db_path)
    repo.migrate(conn)
    yield s, conn
    conn.close()


def _run(s, conn, **kw):
    rec = Recorder()
    run, checks = run_monitor(s, conn, notifiers=[rec], clock=Clock(), sleep=lambda _s: None, **kw)
    return run, {c.doc_id: c for c in checks}, rec.events


def _processed(s, doc_id: str, content: bytes) -> None:
    """Simulate processing: the registry sha256 records what RegLens has processed."""
    line = "  last_amended: 2026-11-27" if doc_id == "KYC" else "  last_amended: 2026-07-01"
    text = s.sources_file.read_text(encoding="utf-8")
    text = text.replace(line, f"{line}\n  sha256: {hashlib.sha256(content).hexdigest()}", 1)
    s.sources_file.write_text(text, encoding="utf-8")


@respx.mock
def test_new_stays_new_until_processed_then_unchanged_then_changed(env) -> None:
    s, conn = env
    respx.get(KYC_URL).mock(return_value=httpx.Response(200, content=V1, headers={"etag": '"a"'}))
    respx.get(CIC_URL).mock(return_value=httpx.Response(200, content=CIC))
    run, checks, events = _run(s, conn)
    assert run.status == "SUCCEEDED" and (run.sources_total, run.changed) == (2, 2)
    assert checks["KYC"].outcome == "new" and checks["KYC"].etag == '"a"'
    assert {e.outcome for e in events} == {"new"}
    archived = s.data_dir / checks["KYC"].archive_path
    assert archived.read_bytes() == V1 and verify_archive(archived)

    # not processed yet: still "new" (and notified again) on the next run
    _, checks2, events2 = _run(s, conn, only=["KYC"])
    assert checks2["KYC"].outcome == "new" and [e.doc_id for e in events2] == ["KYC"]
    assert respx.calls.last.request.headers["If-None-Match"] == '"a"'
    assert len(list((s.raw_data_dir / "archive" / "KYC").iterdir())) == 1  # stored once

    _processed(s, "KYC", V1)
    run3, checks3, events3 = _run(s, conn, only=["KYC"])
    assert checks3["KYC"].outcome == "unchanged" and run3.changed == 0 and events3 == []

    respx.get(KYC_URL).mock(return_value=httpx.Response(200, content=V2))
    for _ in range(2):  # a change is reported on every run until it is processed
        _, checks4, events4 = _run(s, conn, only=["KYC"])
        kyc = checks4["KYC"]
        assert kyc.outcome == "changed" and [e.outcome for e in events4] == ["changed"]
        assert kyc.previous_sha256 == hashlib.sha256(V1).hexdigest()
        assert kyc.sha256 == hashlib.sha256(V2).hexdigest() and events4[0].url == KYC_URL
    assert len(list((s.raw_data_dir / "archive" / "KYC").iterdir())) == 2  # both kept
    # monitoring never touches the working raw file or stored versions
    assert not (s.raw_data_dir / "KYC.html").exists()
    assert repo.list_versions(conn, "KYC") == []


@respx.mock
def test_not_modified_carries_hash_and_validators_forward(env) -> None:
    s, conn = env
    respx.get(KYC_URL).mock(
        return_value=httpx.Response(200, content=V1, headers={"last-modified": "Wed, 1 Dec 2026"})
    )
    _processed(s, "KYC", V1)
    _run(s, conn, only=["KYC"])
    respx.get(KYC_URL).mock(return_value=httpx.Response(304))
    run, checks, events = _run(s, conn, only=["KYC"])
    kyc = checks["KYC"]
    assert kyc.outcome == "not_modified" and kyc.http_status == 304
    assert kyc.sha256 == hashlib.sha256(V1).hexdigest() and kyc.last_modified == "Wed, 1 Dec 2026"
    assert respx.calls.last.request.headers["If-Modified-Since"] == "Wed, 1 Dec 2026"
    assert run.status == "SUCCEEDED" and events == []
    # a 200 for the same content without validators keeps the earlier ones
    respx.get(KYC_URL).mock(return_value=httpx.Response(200, content=V1))
    _, checks2, _ = _run(s, conn, only=["KYC"])
    assert checks2["KYC"].outcome == "unchanged"
    assert checks2["KYC"].last_modified == "Wed, 1 Dec 2026"


@respx.mock
def test_pending_change_survives_a_304(env) -> None:
    s, conn = env
    _processed(s, "KYC", V1)
    respx.get(KYC_URL).mock(return_value=httpx.Response(200, content=V2, headers={"etag": '"b"'}))
    _run(s, conn, only=["KYC"])
    respx.get(KYC_URL).mock(return_value=httpx.Response(304))
    _, checks, events = _run(s, conn, only=["KYC"])
    assert checks["KYC"].outcome == "changed" and checks["KYC"].archive_path
    assert [e.outcome for e in events] == ["changed"]


@respx.mock
def test_unsafe_validators_are_not_stored_or_sent(env) -> None:
    s, conn = env
    respx.get(KYC_URL).mock(
        return_value=httpx.Response(200, content=V1, headers={"etag": "\x01bad"})
    )
    _, checks, _ = _run(s, conn, only=["KYC"])
    assert checks["KYC"].etag is None
    _run(s, conn, only=["KYC"])
    assert "If-None-Match" not in respx.calls.last.request.headers


@respx.mock
def test_registry_hash_is_the_baseline_before_any_check(env) -> None:
    s, conn = env
    text = SOURCES.replace(
        "  last_amended: 2026-11-27",
        f"  last_amended: 2026-11-27\n  sha256: {hashlib.sha256(V1).hexdigest()}",
    )
    s.sources_file.write_text(text, encoding="utf-8")
    respx.get(KYC_URL).mock(return_value=httpx.Response(200, content=V1))
    _, checks, _ = _run(s, conn, only=["KYC"])
    assert checks["KYC"].outcome == "unchanged"


@respx.mock
def test_failures_are_recorded_and_retried_next_run(env) -> None:
    s, conn = env
    respx.get(KYC_URL).mock(return_value=httpx.Response(503))
    respx.get(CIC_URL).mock(return_value=httpx.Response(200, content=CIC))
    run, checks, events = _run(s, conn)
    assert run.status == "PARTIAL" and run.failed == 1
    kyc = checks["KYC"]
    assert kyc.outcome == "failed" and "503" in (kyc.error or "") and kyc.sha256 is None
    assert ("KYC", "failed") in {(e.doc_id, e.outcome) for e in events}
    # a tiny page is rejected as not the document
    respx.get(KYC_URL).mock(return_value=httpx.Response(200, content=b"<html>oops</html>"))
    run2, checks2, _ = _run(s, conn, only=["KYC"])
    assert run2.status == "FAILED" and "too small" in (checks2["KYC"].error or "")
    # the next successful run treats it as new (no good check before)
    respx.get(KYC_URL).mock(return_value=httpx.Response(200, content=V1))
    _, checks3, _ = _run(s, conn, only=["KYC"])
    assert checks3["KYC"].outcome == "new"


@respx.mock
def test_timeout_is_a_failed_check(env) -> None:
    s, conn = env
    respx.get(KYC_URL).mock(side_effect=httpx.ConnectTimeout("slow"))
    run, checks, _ = _run(s, conn, only=["KYC"])
    assert run.status == "FAILED" and checks["KYC"].outcome == "failed"


def test_only_one_run_at_a_time_and_interrupted_runs_recover(env) -> None:
    s, conn = env
    stale = timedelta(hours=1)
    first = repo.start_monitor_run(conn, "schedule", stale_after=stale, now=T0)
    with pytest.raises(MonitorBusyError):
        repo.start_monitor_run(conn, "manual", stale_after=stale, now=T0 + timedelta(minutes=5))
    # the process died: two hours later the stale run is closed and a new one starts
    second = repo.start_monitor_run(conn, "manual", stale_after=stale, now=T0 + timedelta(hours=2))
    old = repo.get_monitor_run(conn, first)
    assert old.status == "FAILED" and old.error == repo.INTERRUPTED and old.finished_at
    assert repo.get_monitor_run(conn, second).status == "RUNNING"


@respx.mock
def test_crash_mid_run_closes_the_run(env, monkeypatch) -> None:
    from reglens import monitor

    s, conn = env

    def boom(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(monitor, "check_source", boom)
    with pytest.raises(KeyboardInterrupt):
        _run(s, conn)
    (run,) = repo.list_monitor_runs(conn)
    assert run.status == "CANCELLED" and run.finished_at is not None


@respx.mock
def test_broken_notifier_does_not_break_monitoring(env) -> None:
    s, conn = env
    respx.get(KYC_URL).mock(return_value=httpx.Response(200, content=V1))

    class Broken:
        def notify(self, event: MonitorEvent) -> None:
            raise RuntimeError("smtp down")

    run, _ = run_monitor(
        s, conn, notifiers=[Broken()], only=["KYC"], clock=Clock(), sleep=lambda _s: None
    )
    assert run.status == "SUCCEEDED"


def test_unknown_doc_id_is_rejected(env) -> None:
    s, conn = env
    with pytest.raises(ValueError, match="unknown"):
        run_monitor(s, conn, only=["NOPE"])
    assert repo.list_monitor_runs(conn) == []  # rejected before a run was opened


def test_archive_is_write_once_and_detects_tampering(env) -> None:
    s, _ = env
    path, digest = archive_bytes(s, "KYC", V1, "html")
    assert path.name == f"{digest}.html" and archive_bytes(s, "KYC", V1, "html")[0] == path
    path.write_bytes(V2)  # tampered on disk
    assert verify_archive(path) is False
    with pytest.raises(StorageError, match="does not match"):
        archive_bytes(s, "KYC", V1, "html")
    with pytest.raises(ValueError):
        archive_bytes(s, "../x", V1, "html")


@respx.mock
def test_cli_monitor_run_and_status(env, capsys, monkeypatch) -> None:
    s, _ = env
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    monkeypatch.setattr("reglens.monitor.time.sleep", lambda _s: None)
    respx.get(KYC_URL).mock(return_value=httpx.Response(200, content=V1))
    respx.get(CIC_URL).mock(return_value=httpx.Response(500))
    assert cli.main(["monitor", "run"]) == 1  # PARTIAL is not success
    assert cli.main(["monitor", "status"]) == 0
    out = capsys.readouterr().out
    assert "PARTIAL" in out and "KYC new" in out and "CIC failed" in out and KYC_URL in out


def test_migration_5_keeps_versions(tmp_path) -> None:
    conn = repo.connect(tmp_path / "v4.db")
    repo.migrate(conn, target=4)
    from reglens.db.records import DocumentRow

    repo.upsert_document(
        conn,
        DocumentRow(
            doc_id="KYC",
            title="KYC (synthetic)",
            source_url=KYC_URL,
            format="html",
            issue_date=T0.date(),
            last_amended=T0.date(),
            ingested_at=T0,
        ),
    )
    repo.add_document_version(conn, "KYC", T0.date(), "a" * 64)
    assert repo.migrate(conn, target=5) == 1
    (v,) = repo.list_versions(conn, "KYC")
    assert v.content_sha256 == "a" * 64 and v.date_source is None  # unknown, not guessed
    assert repo.count_rows(conn, "monitor_runs") == 0
    conn.close()


def test_heartbeat_keeps_a_slow_run_alive_and_naive_time_is_refused(env) -> None:
    s, conn = env
    stale = timedelta(hours=1)
    run_id = repo.start_monitor_run(conn, "schedule", stale_after=stale, now=T0)
    repo.touch_monitor_run(conn, run_id, T0 + timedelta(minutes=90))  # still working
    with pytest.raises(MonitorBusyError):
        repo.start_monitor_run(conn, "manual", stale_after=stale, now=T0 + timedelta(hours=2))
    with pytest.raises(StorageError, match="timezone"):
        repo.start_monitor_run(conn, "manual", stale_after=stale, now=datetime(2026, 12, 4))
    # a clock that moved back never reaps a possibly live run
    with pytest.raises(MonitorBusyError):
        repo.start_monitor_run(conn, "manual", stale_after=stale, now=T0 - timedelta(days=1))


def test_close_failure_does_not_hide_the_original_error(env, monkeypatch) -> None:
    from reglens import monitor

    s, conn = env

    def boom(*_a, **_k):
        raise RuntimeError("original")

    def cannot_close(*_a, **_k):
        raise StorageError("database is locked")

    monkeypatch.setattr(monitor, "check_source", boom)
    monkeypatch.setattr(repo, "finish_monitor_run", cannot_close)
    with pytest.raises(RuntimeError, match="original"):
        _run(s, conn)


def test_empty_doc_list_is_rejected(env) -> None:
    s, conn = env
    with pytest.raises(ValueError, match="no doc_id"):
        run_monitor(s, conn, only=[])


def test_migration_5_refuses_duplicate_version_dates(tmp_path) -> None:
    conn = repo.connect(tmp_path / "dupes.db")
    repo.migrate(conn, target=4)
    conn.execute(
        "INSERT INTO documents (doc_id, title, source_url, format, issue_date, last_amended,"
        " ingested_at) VALUES ('KYC','t','u','html','2020-01-01','2020-01-01',"
        " '2020-01-01T00:00:00+00:00')"
    )  # test-only SQL: builds a legacy v4 database that violates the new rule
    for digest in ("a" * 64, "b" * 64):
        conn.execute(
            "INSERT INTO document_versions (doc_id, version_date, content_sha256, is_current)"
            " VALUES ('KYC', '2026-11-27', ?, 0)",
            (digest,),
        )
    conn.commit()
    with pytest.raises(StorageError, match="KYC 2026-11-27"):
        repo.migrate(conn)
    assert repo.schema_version(conn) == 4  # nothing applied
    conn.close()


def test_slow_body_hits_the_deadline(env, monkeypatch) -> None:
    from reglens import fetch

    s, _ = env
    clock = iter([0.0, 0.0, 1_000.0, 1_000.0, 1_000.0])
    monkeypatch.setattr(fetch.time, "monotonic", lambda: next(clock))
    transport = httpx.MockTransport(lambda r: httpx.Response(200, content=V1))
    with httpx.Client(transport=transport) as client, pytest.raises(Exception, match="deadline"):
        fetch.conditional_get(client, KYC_URL, s, sleep=lambda _s: None)


def test_archive_edge_cases(env, tmp_path, caplog) -> None:
    from reglens.archive import relative_archive_path

    s, _ = env
    with pytest.raises(ValueError, match="extension"):
        archive_bytes(s, "KYC", V1, "exe")  # type: ignore[arg-type]
    few = s.model_copy(update={"archive_warn_files": 10})
    for n in range(11):
        archive_bytes(few, "KYC", V1 + str(n).encode(), "html")
    assert "archived copies" in caplog.text  # a page whose bytes keep changing is flagged
    outside = tmp_path / "elsewhere" / "x.html"
    assert relative_archive_path(s, outside) == outside.as_posix()
