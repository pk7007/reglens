"""P2: monitor worker loop, graceful stop, outbox notifications and the health report.

Mocked HTTP only; page bodies are SYNTHETIC fixtures.
"""

import json
import signal
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from reglens import cli, worker
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.health import check_health, render
from reglens.monitor import run_monitor
from reglens.notify import OutboxNotifier, outbox_path, read_outbox

URL = "https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13141"
PAGE = b"<html><body><h1>Synthetic KYC</h1>" + b"<p>x</p>" * 200 + b"</body></html>"
SOURCES = f"""\
documents:
- doc_id: KYC
  title: KYC Directions (synthetic)
  url: {URL}
  format: html
  issue_date: 2025-11-28
  last_amended: 2026-11-27
"""
NOW = datetime(2026, 12, 4, 6, 0, tzinfo=UTC)


@pytest.fixture
def s(tmp_path: Path) -> Settings:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        fetch_backoff_s=0,
        fetch_delay_s=0,
        fetch_max_attempts=1,
        monitor_interval_s=3600,
    )
    settings.data_dir.mkdir(parents=True)
    settings.sources_file.write_text(SOURCES, encoding="utf-8")
    return settings


def _migrated(s: Settings) -> None:
    conn = repo.connect(s.db_path)
    repo.migrate(conn)
    conn.close()


def test_loop_writes_state_and_stops_after_max_runs(s) -> None:
    calls: list[int] = []

    def once(beat) -> tuple[int | None, str]:
        beat()  # a per-source heartbeat
        calls.append(1)
        return len(calls), "SUCCEEDED"

    stop = threading.Event()
    waits: list[float] = []
    stop.wait = lambda t: waits.append(t)  # type: ignore[method-assign]
    assert worker.run_loop(s, stop=stop, max_runs=2, once=once) == 2
    state = worker.read_state(s)
    assert state is not None and state.ticks == 2 and state.last_run_id == 2
    assert state.last_status == "SUCCEEDED" and waits == [3600]


def test_stop_event_ends_the_loop_promptly(s) -> None:
    stop = threading.Event()
    stop.set()
    assert worker.run_loop(s, stop=stop, once=lambda _b: (None, "x")) == 0


def test_signal_handler_sets_the_stop_event() -> None:
    stop = threading.Event()
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        worker.install_signal_handlers(stop)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # type: ignore[operator]
        assert stop.is_set()
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


@respx.mock
def test_scheduled_run_notifies_the_outbox_and_busy_is_skipped(s) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, content=PAGE))
    run_id, status = worker._one_run(s, threading.Event(), lambda: None)
    assert status == "SUCCEEDED" and run_id
    (event,) = read_outbox(outbox_path(s))
    assert event["doc_id"] == "KYC" and event["outcome"] == "new" and event["url"] == URL
    conn = repo.connect(s.db_path)
    repo.start_monitor_run(conn, "manual", stale_after=timedelta(hours=1), now=datetime.now(UTC))
    conn.close()
    assert worker._one_run(s, threading.Event(), lambda: None) == (None, "SKIPPED_BUSY")


def test_run_errors_keep_the_worker_alive(s) -> None:
    s.sources_file.write_text("documents: [ {bad", encoding="utf-8")
    run_id, status = worker._one_run(s, threading.Event(), lambda: None)
    assert run_id is None and status.startswith("ERROR")


@respx.mock
def test_stop_between_sources_cancels_the_run(s) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, content=PAGE))
    stop = threading.Event()
    stop.set()
    _migrated(s)
    conn = repo.connect(s.db_path)
    run, checks = run_monitor(s, conn, stop=stop, sleep=lambda _s: None)
    conn.close()
    assert run.status == "CANCELLED" and checks == [] and "0 of 1" in (run.error or "")


def test_outbox_skips_corrupt_lines(s) -> None:
    path = outbox_path(s)
    path.parent.mkdir(parents=True)
    path.write_text('{"doc_id": "A"}\nnot json\n{"doc_id": "B"}\n', encoding="utf-8")
    assert [e["doc_id"] for e in read_outbox(path)] == ["A", "B"]
    assert read_outbox(path.with_name("none.jsonl")) == []
    assert OutboxNotifier(path).path == path


def test_health_levels(s) -> None:
    missing = check_health(s, now=NOW)
    assert missing.status == "fail" and missing.exit_code == 2
    _migrated(s)
    fresh = check_health(s, now=NOW)
    names = {c.name: c.level for c in fresh.checks}
    assert names["database"] == "ok" and names["monitor"] == "warn" and names["index"] == "warn"
    assert names["worker"] == "ok"  # not required here
    assert check_health(s, require_worker=True, now=NOW).status == "fail"


@respx.mock
def test_health_after_runs_backlog_overdue_and_worker(s) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, content=PAGE))
    _migrated(s)
    conn = repo.connect(s.db_path)
    run, _ = run_monitor(s, conn, sleep=lambda _s: None)
    conn.close()
    now = run.finished_at + timedelta(minutes=5)
    report = check_health(s, now=now)
    levels = {c.name: (c.level, c.detail) for c in report.checks}
    assert levels["monitor"][0] == "ok" and "KYC (new)" in levels["review backlog"][1]
    assert levels["review backlog"][0] == "warn"
    late = check_health(s, now=run.finished_at + timedelta(hours=3))
    assert "overdue" in render(late)
    # worker ticking -> ok; silent for long -> fail when required
    worker._write_state(
        s,
        worker.WorkerState(1, now.isoformat(), now.isoformat(), now.isoformat(), 1, "SUCCEEDED", 1),
    )
    assert {c.name: c.level for c in check_health(s, require_worker=True, now=now).checks}[
        "worker"
    ] == "ok"
    later = now + timedelta(hours=5)
    assert check_health(s, require_worker=True, now=later).status == "fail"


def test_corrupt_database_is_a_failure(s) -> None:
    s.db_path.write_bytes(b"this is not a sqlite database" * 100)
    report = check_health(s, now=NOW)
    assert report.status == "fail" and report.checks[0].name == "database"


def test_cli_health_json(s, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    _migrated(s)
    code = cli.main(["health", "--json"])
    data = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 1 and data["status"] == "warn"
    assert {c["name"] for c in data["checks"]} >= {"database", "monitor", "worker", "index"}


def test_cli_monitor_loop_runs_once(s, monkeypatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    seen: dict[str, object] = {}

    def fake_loop(settings, *, stop, max_runs):
        seen.update(max_runs=max_runs, stop=stop)
        return 1

    monkeypatch.setattr(worker, "run_loop", fake_loop)
    monkeypatch.setattr(worker, "install_signal_handlers", lambda stop: None)
    assert cli.main(["monitor", "loop", "--max-runs", "1"]) == 0
    assert seen["max_runs"] == 1


def test_ui_health_tab_renders(s, monkeypatch) -> None:
    st_testing = pytest.importorskip("streamlit.testing.v1")
    from pydantic import SecretStr

    from reglens import config

    settings = s.model_copy(update={"question_hash_key": SecretStr("k" * 40)})
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    _migrated(settings)
    import reglens.ui as ui

    at = st_testing.AppTest.from_file(ui.__file__, default_timeout=30)
    at.run()
    assert not at.exception
    assert any("System health" in w.value for w in at.warning)


@respx.mock
def test_heartbeat_after_every_source(s) -> None:
    two = SOURCES + SOURCES.replace("doc_id: KYC", "doc_id: KYC2").split("documents:\n")[1]
    s.sources_file.write_text(two, encoding="utf-8")
    respx.get(URL).mock(return_value=httpx.Response(200, content=PAGE))
    beats: list[int] = []
    _migrated(s)
    conn = repo.connect(s.db_path)
    run_monitor(s, conn, sleep=lambda _s: None, on_progress=lambda: beats.append(1))
    conn.close()
    assert len(beats) == 2


def test_last_good_run_id_survives_skipped_ticks_and_max_runs_is_validated(s) -> None:
    results = iter([(7, "SUCCEEDED"), (None, "SKIPPED_BUSY")])
    stop = threading.Event()
    stop.wait = lambda t: None  # type: ignore[method-assign]
    worker.run_loop(s, stop=stop, max_runs=2, once=lambda _b: next(results))
    state = worker.read_state(s)
    assert state is not None
    assert state.last_run_id == 7 and state.last_status == "SKIPPED_BUSY"
    with pytest.raises(ValueError):
        worker.run_loop(s, max_runs=0)


def test_stop_arriving_while_saving_starts_no_run(s, monkeypatch) -> None:
    stop = threading.Event()
    real = worker._write_state

    def write_then_stop(settings, state):
        real(settings, state)
        stop.set()

    monkeypatch.setattr(worker, "_write_state", write_then_stop)
    ran: list[int] = []
    assert worker.run_loop(s, stop=stop, once=lambda _b: ran.append(1) or (1, "x")) == 0
    assert ran == []


def test_erroring_worker_is_a_warning_and_a_crashing_probe_is_a_failure(s, monkeypatch) -> None:
    from reglens import health

    _migrated(s)
    worker._write_state(
        s,
        worker.WorkerState(1, NOW.isoformat(), NOW.isoformat(), NOW.isoformat(), None,
                           "ERROR StorageError", 3),
    )  # fmt: skip
    levels = {c.name: c.level for c in check_health(s, now=NOW).checks}
    assert levels["worker"] == "warn"

    def boom(*_a, **_k):
        raise KeyError("bug")

    monkeypatch.setattr(health, "check_health", boom)
    crashed = health.safe_check_health(s)
    assert crashed.status == "fail" and crashed.exit_code == 2
    assert "KeyError" in crashed.checks[0].detail and "bug" not in crashed.checks[0].detail


def test_outbox_rotation_and_tail_read(s) -> None:
    from reglens import notify
    from reglens.monitor import MonitorEvent

    path = outbox_path(s)
    box = OutboxNotifier(path, max_bytes=300)
    for n in range(5):
        box.notify(MonitorEvent(n, "KYC", "changed", URL, "a" * 64, None, None))
    rotated = [f for f in path.parent.iterdir() if f.name.startswith("outbox-")]
    assert rotated and path.is_file()  # older events kept in a rotated file, never deleted
    total = sum(len(read_outbox(f, limit=100)) for f in [path, *rotated])
    assert total == 5
    # a big file is read from its tail only, skipping the cut first line
    big = path.with_name("big.jsonl")
    big.write_text("".join(json.dumps({"n": i}) + "\n" for i in range(40_000)), encoding="utf-8")
    assert big.stat().st_size > notify.TAIL_BYTES
    tail = read_outbox(big, limit=3)
    assert [e["n"] for e in tail] == [39_997, 39_998, 39_999]
