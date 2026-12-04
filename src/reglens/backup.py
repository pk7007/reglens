"""Verified backup and restore of the SQLite store (data/reglens.db).

- ``create_backup``: an online copy (SQLite backup API, safe while the worker writes) into an
  owner-only file, then a full integrity check of the copy and a manifest next to it
  (<backup>.manifest.json): sha256, size, schema version, row counts, time.
- ``verify_backup``: the file matches its manifest (hash, size), opens read-only with defensive
  settings, passes ``PRAGMA integrity_check``, has the manifest's schema version and row counts,
  and contains exactly the tables, indexes, triggers and views this code creates (a backup with
  an extra trigger or view is refused).
- ``restore_backup``: refuses while the worker or a monitor run is live (``force`` overrides
  that check) and, always, while another connection holds a write lock. It takes a maintenance
  lock (monitor runs are refused meanwhile), verifies the backup, copies it beside the live
  database (owner-only, fsynced) and checks the copy's hash, moves the live database and its
  -wal/-shm files to data/pre-restore/<UTC time>/ (never deleted), swaps the copy in and
  re-checks the hash. Any failure, including an interrupt, puts the original files back.

The manifest detects corruption and accidental edits, not tampering: anyone who can change a
backup can change its manifest. Restore only backups you made yourself.

Not covered: the Chroma index (rebuild with ``reglens index``) and data/raw/archive (copy the
folder; files are write-once and named by their sha256).
"""

import hashlib
import json
import logging
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from reglens import __version__
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.errors import StorageError
from reglens.sources import atomic_write_bytes
from reglens.worker import is_alive, read_state

logger = logging.getLogger(__name__)

_CHUNK = 1 << 20
_HEX64 = re.compile(r"[0-9a-f]{64}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(_CHUNK):
            digest.update(block)
    return digest.hexdigest()


def manifest_path(backup: Path) -> Path:
    return backup.with_name(backup.name + ".manifest.json")


def _clean(text: str, limit: int = 200) -> str:
    """Text read from a database file, safe for one log line."""
    return _CONTROL.sub(" ", text)[:limit]


@dataclass(frozen=True)
class Manifest:
    created_at: str
    sha256: str
    size: int
    schema_version: int
    counts: dict[str, int]
    reglens_version: str

    def __post_init__(self) -> None:
        if not isinstance(self.sha256, str) or not _HEX64.fullmatch(self.sha256):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        ints = [self.size, self.schema_version, *self.counts.values()]
        if not isinstance(self.counts, dict) or not all(type(n) is int and n >= 0 for n in ints):
            raise ValueError("size, schema version and counts must be non-negative integers")


@dataclass
class BackupCheck:
    path: Path
    problems: list[str] = field(default_factory=list)
    summary: repo.DbSummary | None = None
    manifest: Manifest | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


def _inspect(path: Path) -> tuple[repo.DbSummary, set[tuple[str, str]]]:
    conn = repo.connect_readonly(path)
    try:
        return repo.summarize(conn), repo.schema_objects(conn)
    finally:
        conn.close()


def _schema_problems(summary: repo.DbSummary, objects: set[tuple[str, str]]) -> list[str]:
    latest = repo.latest_migration()
    if summary.schema_version > latest:
        return [f"schema version {summary.schema_version} is newer than this code ({latest})"]
    if summary.schema_version < 1:
        return ["no RegLens schema in the file"]
    expected = repo.expected_schema_objects(summary.schema_version)
    extra = sorted(f"{t} {_clean(n, 60)}" for t, n in objects - expected)
    missing = sorted(f"{t} {n}" for t, n in expected - objects)
    problems = []
    if extra:
        problems.append(f"objects this code never creates: {', '.join(extra[:5])}")
    if missing:
        problems.append(f"missing schema objects: {', '.join(missing[:5])}")
    return problems


def create_backup(settings: Settings, dest: Path) -> BackupCheck:
    """Back up the live database to ``dest`` (must not exist), check it and write a manifest."""
    if not settings.db_path.is_file():
        raise StorageError(f"no database at {settings.db_path.name}")
    if dest.resolve() == settings.db_path.resolve():
        raise ValueError("the backup target is the live database")
    conn = repo.connect(settings.db_path)
    try:
        repo.backup(conn, dest)
    finally:
        conn.close()
    summary, objects = _inspect(dest)
    manifest = Manifest(
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        sha256=file_sha256(dest),
        size=dest.stat().st_size,
        schema_version=summary.schema_version,
        counts=summary.counts,
        reglens_version=__version__,
    )
    data = json.dumps(asdict(manifest), indent=2, sort_keys=True).encode("utf-8")
    atomic_write_bytes(manifest_path(dest), data)
    check = BackupCheck(dest, summary=summary, manifest=manifest)
    if summary.integrity != "ok":
        check.problems.append(f"integrity check failed: {_clean(summary.integrity)}")
    check.problems.extend(_schema_problems(summary, objects))
    return check


def _read_manifest(path: Path) -> Manifest:
    raw = json.loads(manifest_path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("manifest is not an object")
    return Manifest(**raw)


def verify_backup(path: Path) -> BackupCheck:
    """Check a backup file against its manifest and the schema; every problem is listed."""
    check = BackupCheck(path)
    if not path.is_file():
        check.problems.append("backup file not found")
        return check
    try:
        check.manifest = _read_manifest(path)
    except FileNotFoundError:
        check.problems.append(f"no manifest ({manifest_path(path).name})")
    except (OSError, ValueError, TypeError) as exc:
        check.problems.append(f"unreadable manifest ({type(exc).__name__})")
    m = check.manifest
    if m is not None:
        if path.stat().st_size != m.size:
            check.problems.append("size differs from the manifest")
        if file_sha256(path) != m.sha256:
            check.problems.append("sha256 differs from the manifest (file changed since backup)")
    try:
        check.summary, objects = _inspect(path)
    except StorageError as exc:
        check.problems.append(f"cannot open: {_clean(str(exc))}")
        return check
    s = check.summary
    if s.integrity != "ok":
        check.problems.append(f"integrity check failed: {_clean(s.integrity)}")
    if m is not None:
        if s.schema_version != m.schema_version:
            check.problems.append(
                f"schema version {s.schema_version} differs from the manifest {m.schema_version}"
            )
        if s.counts != m.counts:
            names = set(s.counts) | set(m.counts)
            diff = sorted(t for t in names if s.counts.get(t) != m.counts.get(t))
            check.problems.append(f"row counts differ from the manifest: {', '.join(diff)}")
    check.problems.extend(_schema_problems(s, objects))
    return check


def _activity(settings: Settings, now: datetime) -> str | None:
    """Why restoring now is unsafe because of a live worker or monitor run, or None."""
    state = read_state(settings)
    if state is not None and not state.stopped:
        try:
            tick = datetime.fromisoformat(state.last_tick_at)
        except ValueError:
            return "the worker state is unreadable; stop the worker, then use --force"
        if is_alive(settings, tick, now):
            return f"the monitor worker (pid {state.pid}) looks live; stop it first"
    if settings.db_path.is_file():
        try:
            conn = repo.connect_readonly(settings.db_path)
        except StorageError:
            return None  # an unreadable live database is exactly what restore is for
        try:
            window = timedelta(seconds=settings.monitor_stale_after_s)
            run_id = repo.live_monitor_run(conn, now=now, within=window)
        except (StorageError, ValueError, TypeError):
            run_id = None  # corrupt rows: the busy-lock probe still guards a live writer
        finally:
            conn.close()
        if run_id is not None:
            return f"monitor run {run_id} is RUNNING; wait for it or stop the worker"
    return None


@dataclass(frozen=True)
class RestoreResult:
    restored_from: Path
    moved_aside: list[Path]
    pre_restore_dir: Path | None


def _move_back(moved: list[tuple[Path, Path]]) -> list[Path]:
    """Return moved-aside files to their places; returns the ones that could not be moved."""
    stuck: list[Path] = []
    for original, aside in reversed(moved):
        try:
            aside.replace(original)
        except OSError:
            stuck.append(aside)
    return stuck


def _rollback_error(moved: list[tuple[Path, Path]], reason: str) -> StorageError:
    stuck = _move_back(moved)
    if stuck:
        names = ", ".join(p.name for p in stuck)
        return StorageError(
            f"restore failed ({reason}) and the live database is NOT back in place: move "
            f"{names} from {stuck[0].parent} back to {moved[0][0].parent} by hand"
        )
    return StorageError(f"restore failed ({reason}); the live database is unchanged")


def _stage(src: Path, staged: Path, expected: str) -> None:
    """Copy the backup to an exclusively created owner-only file, fsync it, check its hash."""
    fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
        shutil.copyfileobj(inp, out, _CHUNK)
        out.flush()
        os.fsync(out.fileno())
    if file_sha256(staged) != expected:
        raise StorageError("the copied backup does not match its manifest")


def restore_backup(
    settings: Settings,
    src: Path,
    *,
    force: bool = False,
    now: datetime | None = None,
) -> RestoreResult:
    """Replace the live database with a verified backup; the old files are kept, not deleted."""
    now = now or datetime.now(UTC)
    db = settings.db_path
    if src.resolve() == db.resolve():
        raise ValueError("the backup to restore is the live database")
    if not force and (reason := _activity(settings, now)):
        raise StorageError(f"restore refused: {reason} (or pass --force)")
    if db.is_file() and repo.probe_exclusive(db) == "busy":
        raise StorageError(
            "restore refused: another process is writing to the database; stop the worker, "
            "the UI and the API first"
        )
    check = verify_backup(src)
    if not check.ok or check.manifest is None:
        problems = "; ".join(check.problems) or "no manifest"
        raise StorageError(f"restore refused, backup failed verification: {problems}")
    expected = check.manifest.sha256
    db.parent.mkdir(parents=True, exist_ok=True)
    lock = settings.maintenance_lock
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise StorageError(f"another restore is running ({lock.name} exists)") from exc
    os.close(fd)
    try:
        return _swap(settings, src, expected, now)
    finally:
        lock.unlink(missing_ok=True)  # our own lock file, created above


def _swap(settings: Settings, src: Path, expected: str, now: datetime) -> RestoreResult:
    db = settings.db_path
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    staged = db.with_name(f".{db.name}.restore-{stamp}")
    try:
        _stage(src, staged, expected)
    except (OSError, StorageError) as exc:
        reason = type(exc).__name__ if isinstance(exc, OSError) else str(exc)
        raise StorageError(
            f"restore failed ({reason}); the live database is unchanged"
            + (f"; the partial copy is kept as {staged.name}" if staged.exists() else "")
        ) from exc
    live = [p for p in (db, Path(f"{db}-wal"), Path(f"{db}-shm")) if p.exists()]
    aside_dir = settings.data_dir / "pre-restore" / stamp
    moved: list[tuple[Path, Path]] = []
    try:
        if live:
            aside_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
            for path in live:
                path.replace(aside_dir / path.name)
                moved.append((path, aside_dir / path.name))
        staged.replace(db)
        if file_sha256(db) != expected:
            db.replace(staged)  # keep the bad copy for inspection
            raise _rollback_error(moved, "the restored database does not match the manifest")
    except StorageError:
        raise
    except OSError as exc:
        raise _rollback_error(
            moved, f"{type(exc).__name__}; close the UI and any other process using it"
        ) from exc
    except BaseException:  # interrupted (Ctrl+C): never leave the store without a database
        if db.exists() and not staged.exists() and moved:
            db.replace(staged)
        _move_back(moved)
        raise
    logger.warning(
        "database restored from %s; previous files kept in %s",
        src.name,
        aside_dir.name if live else "(none: there was no live database)",
    )
    return RestoreResult(src, [aside for _, aside in moved], aside_dir if live else None)


__all__ = [
    "BackupCheck",
    "Manifest",
    "RestoreResult",
    "create_backup",
    "file_sha256",
    "manifest_path",
    "restore_backup",
    "verify_backup",
]
