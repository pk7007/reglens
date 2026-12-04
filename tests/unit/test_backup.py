"""P3: verified backup, verify and restore, incl. corrupt-and-restore. Synthetic rows only."""

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from reglens import backup, cli, worker
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.db.records import DocumentRow
from reglens.errors import StorageError
from reglens.health import check_health

NOW = datetime(2026, 12, 4, 6, 0, tzinfo=UTC)
URL = "https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13141"


@pytest.fixture
def s(tmp_path: Path) -> Settings:
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    conn = repo.connect(settings.db_path)
    repo.migrate(conn)
    for n in range(3):
        repo.upsert_document(
            conn,
            DocumentRow(
                doc_id=f"DOC{n}",
                title=f"Synthetic document {n}",
                source_url=URL,
                format="html",
                issue_date=date(2025, 1, 1),
                last_amended=date(2026, 1, 1),
                ingested_at=NOW,
            ),
        )
    conn.close()
    return settings


def _made(s: Settings) -> Path:
    dest = s.data_dir.parent / "made.db"
    backup.create_backup(s, dest)
    return dest


def _counts(path: Path) -> dict[str, int]:
    conn = repo.connect_readonly(path)
    try:
        return repo.summarize(conn).counts
    finally:
        conn.close()


def test_backup_writes_a_manifest_and_verifies(s, tmp_path) -> None:
    dest = tmp_path / "bk" / "reglens.db"
    made = backup.create_backup(s, dest)
    assert made.ok and made.summary is not None and made.summary.integrity == "ok"
    manifest = json.loads(backup.manifest_path(dest).read_text(encoding="utf-8"))
    assert manifest["counts"]["documents"] == 3
    assert manifest["schema_version"] == repo.latest_migration()
    assert manifest["sha256"] == backup.file_sha256(dest)
    assert backup.verify_backup(dest).ok
    # a self-contained file: verifying creates no -wal / -shm and never changes the backup
    assert not Path(f"{dest}-wal").exists() and backup.file_sha256(dest) == manifest["sha256"]


def test_backup_refuses_the_live_path_and_a_missing_database(s, tmp_path) -> None:
    with pytest.raises(ValueError):
        backup.create_backup(s, s.db_path)
    empty = Settings(_env_file=None, data_dir=tmp_path / "none")
    with pytest.raises(StorageError):
        backup.create_backup(empty, tmp_path / "x.db")


def test_verify_lists_every_problem(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    m = backup.manifest_path(dest)
    data = json.loads(m.read_text(encoding="utf-8"))
    data["counts"]["documents"] = 99
    m.write_text(json.dumps(data), encoding="utf-8")
    assert any("row counts differ" in p for p in backup.verify_backup(dest).problems)

    m.write_text("not json", encoding="utf-8")
    assert any("unreadable manifest" in p for p in backup.verify_backup(dest).problems)
    m.unlink()
    assert any("no manifest" in p for p in backup.verify_backup(dest).problems)
    assert backup.verify_backup(tmp_path / "missing.db").problems == ["backup file not found"]


def test_tampered_or_corrupt_backup_fails(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    raw = bytearray(dest.read_bytes())
    raw[200:4000] = b"\x00" * 3800  # damage the page area
    dest.write_bytes(bytes(raw))
    problems = backup.verify_backup(dest).problems
    assert any("sha256 differs" in p for p in problems)
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a database" * 500)
    assert backup.verify_backup(garbage).ok is False


def test_backup_from_newer_code_is_flagged(s, tmp_path, monkeypatch) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    monkeypatch.setattr(repo, "latest_migration", lambda: 1)
    assert any("newer than this code" in p for p in backup.verify_backup(dest).problems)


def test_corrupt_live_database_is_restored(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    expected = _counts(dest)
    s.db_path.write_bytes(b"corrupted by a disk fault" * 400)
    assert check_health(s, now=NOW).checks[0].level == "fail"

    result = backup.restore_backup(s, dest, now=NOW)

    assert _counts(s.db_path) == expected
    assert check_health(s, now=NOW).checks[0].level == "ok"
    assert result.pre_restore_dir is not None
    kept = result.pre_restore_dir / s.db_path.name
    assert kept.read_bytes().startswith(b"corrupted")  # old file moved aside, never deleted
    assert backup.verify_backup(dest).ok  # the backup itself is untouched


def test_restore_into_an_empty_data_dir(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    fresh = Settings(_env_file=None, data_dir=tmp_path / "fresh")
    result = backup.restore_backup(fresh, dest, now=NOW)
    assert result.pre_restore_dir is None and _counts(fresh.db_path)["documents"] == 3


def test_restore_refuses_while_the_worker_or_a_run_is_live(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    before = backup.file_sha256(s.db_path)
    tick = NOW.isoformat()
    worker._write_state(s, worker.WorkerState(42, tick, tick, tick, None, "SUCCEEDED", 1))
    with pytest.raises(StorageError, match="worker"):
        backup.restore_backup(s, dest, now=NOW)
    assert backup.file_sha256(s.db_path) == before

    worker.state_path(s).write_text("{}", encoding="utf-8")  # unreadable state: ignored
    conn = repo.connect(s.db_path)
    repo.start_monitor_run(conn, "manual", stale_after=timedelta(hours=1), now=NOW)
    conn.close()
    with pytest.raises(StorageError, match="RUNNING"):
        backup.restore_backup(s, dest, now=NOW + timedelta(minutes=1))
    # --force overrides a live run (the backup predates it, so no run is restored)
    backup.restore_backup(s, dest, now=NOW + timedelta(minutes=1), force=True)
    assert _counts(s.db_path)["monitor_runs"] == 0


def test_restore_refuses_a_bad_backup_and_the_live_path(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    backup.manifest_path(dest).unlink()
    before = backup.file_sha256(s.db_path)
    with pytest.raises(StorageError, match="failed verification"):
        backup.restore_backup(s, dest, now=NOW)
    with pytest.raises(ValueError):
        backup.restore_backup(s, s.db_path, now=NOW)
    assert backup.file_sha256(s.db_path) == before


def test_failed_swap_puts_the_original_back(s, tmp_path, monkeypatch) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    original = s.db_path.read_bytes()
    real = backup.file_sha256

    def lies_about_the_swapped_file(path: Path) -> str:
        return "0" * 64 if path == s.db_path else real(path)

    monkeypatch.setattr(backup, "file_sha256", lies_about_the_swapped_file)
    with pytest.raises(StorageError, match="unchanged"):
        backup.restore_backup(s, dest, now=NOW)
    assert s.db_path.read_bytes() == original
    assert not s.maintenance_lock.exists()
    assert list(s.data_dir.glob(".reglens.db.restore-*"))  # the bad copy is kept, not deleted


def test_locked_live_database_is_left_in_place(s, tmp_path, monkeypatch) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    original = s.db_path.read_bytes()
    real_replace = Path.replace

    def locked(self: Path, target):
        if self == s.db_path:
            raise PermissionError("in use")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", locked)
    with pytest.raises(StorageError, match="close the UI"):
        backup.restore_backup(s, dest, now=NOW)
    monkeypatch.undo()
    assert s.db_path.read_bytes() == original


def test_cli_backup_verify_restore(s, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    dest = tmp_path / "cli" / "bk.db"
    assert cli.main(["db", "backup", "--to", str(dest)]) == 0
    assert cli.main(["db", "verify", "--from", str(dest)]) == 0
    assert cli.main(["db", "verify"]) == 2
    assert cli.main(["db", "restore", "--from", str(dest)]) == 0
    backup.manifest_path(dest).unlink()
    assert cli.main(["db", "verify", "--from", str(dest)]) == 1
    assert cli.main(["db", "restore", "--from", str(dest)]) == 2


def test_busy_live_database_is_refused_even_with_force(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    holder = sqlite3.connect(s.db_path, autocommit=True)
    holder.execute("BEGIN IMMEDIATE")  # another process mid-write
    try:
        with pytest.raises(StorageError, match="another process is writing"):
            backup.restore_backup(s, dest, now=NOW, force=True)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert repo.probe_exclusive(s.db_path) == "free"
    garbage = tmp_path / "g.db"
    garbage.write_bytes(b"nope" * 1000)
    assert repo.probe_exclusive(garbage) == "unreadable"


def test_backup_with_an_extra_trigger_is_refused(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    conn = sqlite3.connect(dest)
    conn.execute("CREATE TRIGGER evil AFTER INSERT ON queries BEGIN DELETE FROM queries; END")
    conn.commit()
    conn.close()
    m = backup.manifest_path(dest)  # an attacker can rewrite the manifest too
    data = json.loads(m.read_text(encoding="utf-8"))
    data.update(sha256=backup.file_sha256(dest), size=dest.stat().st_size)
    m.write_text(json.dumps(data), encoding="utf-8")
    problems = backup.verify_backup(dest).problems
    assert problems and "trigger evil" in problems[0]
    with pytest.raises(StorageError, match="failed verification"):
        backup.restore_backup(s, dest, now=NOW)


def test_manifest_fields_are_validated(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    m = backup.manifest_path(dest)
    good = json.loads(m.read_text(encoding="utf-8"))
    for bad in ({"sha256": good["sha256"].upper()}, {"size": "12"}, {"counts": {"x": -1}}):
        m.write_text(json.dumps({**good, **bad}), encoding="utf-8")
        assert any("unreadable manifest" in p for p in backup.verify_backup(dest).problems)
    m.write_text(json.dumps({**good, "size": good["size"] + 1}), encoding="utf-8")
    assert "size differs from the manifest" in backup.verify_backup(dest).problems


def test_a_leftover_partial_backup_is_reported_not_overwritten(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    (tmp_path / ".bk.db.partial").write_bytes(b"half")
    with pytest.raises(StorageError, match="move it away"):
        backup.create_backup(s, dest)
    assert (tmp_path / ".bk.db.partial").read_bytes() == b"half" and not dest.exists()


def test_stopped_or_naive_worker_state_does_not_block(s, tmp_path) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    tick = NOW.isoformat()
    stopped = worker.WorkerState(1, tick, tick, tick, 3, "SUCCEEDED", 2, stopped_at=tick)
    worker._write_state(s, stopped)
    backup.restore_backup(s, dest, now=NOW)  # a cleanly stopped worker is not live
    naive = NOW.replace(tzinfo=None).isoformat()
    worker._write_state(s, worker.WorkerState(1, naive, naive, naive, None, "SUCCEEDED", 1))
    with pytest.raises(StorageError, match="looks live"):  # naive time read as UTC, no crash
        backup.restore_backup(s, dest, now=NOW)
    level = {c.name: c.level for c in check_health(s, now=NOW).checks}["worker"]
    assert level == "ok"


def test_maintenance_lock_blocks_monitor_runs(s) -> None:
    from reglens.errors import MonitorBusyError
    from reglens.monitor import run_monitor

    s.sources_file.write_text("documents: []\n", encoding="utf-8")
    s.maintenance_lock.write_text("", encoding="utf-8")
    conn = repo.connect(s.db_path)
    try:
        with pytest.raises(MonitorBusyError, match="maintenance"):
            run_monitor(s, conn)
    finally:
        conn.close()
    with pytest.raises(StorageError, match="another restore"):
        backup.restore_backup(s, _made(s), now=NOW, force=True)
    assert s.maintenance_lock.exists()  # another restore's lock is left alone


def test_failed_move_back_is_reported_honestly(s, tmp_path, monkeypatch) -> None:
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    real_replace = Path.replace

    def broken(self: Path, target):
        if target == s.db_path or "pre-restore" in str(self) and target.parent == s.data_dir:
            raise PermissionError("in use")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", broken)
    with pytest.raises(StorageError, match="NOT back in place"):
        backup.restore_backup(s, dest, now=NOW)


def test_cli_restore_force(s, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    dest = tmp_path / "bk.db"
    backup.create_backup(s, dest)
    tick = NOW.isoformat()
    now_tick = datetime.now(UTC).isoformat()
    worker._write_state(s, worker.WorkerState(1, tick, now_tick, tick, None, "SUCCEEDED", 1))
    assert cli.main(["db", "restore", "--from", str(dest)]) == 2
    assert cli.main(["db", "restore", "--from", str(dest), "--force"]) == 0
