"""System health: one report that the CLI, the UI and the container health check share.

Each check is ok / warn / fail with a one-line detail. Overall status is the worst check:
- fail: the database cannot be opened or is corrupt, or the worker (when required) is not alive.
- warn: no successful monitor run within 2 intervals, failed sources, pending new/changed
  documents awaiting processing, a missing index.
Nothing here calls RBI or the model provider.
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from reglens.config import Settings
from reglens.db import repository as repo
from reglens.errors import StorageError
from reglens.worker import read_state

logger = logging.getLogger(__name__)

Level = Literal["ok", "warn", "fail"]
_RANK = {"ok": 0, "warn": 1, "fail": 2}


@dataclass(frozen=True)
class Check:
    name: str
    level: Level
    detail: str


@dataclass
class HealthReport:
    checks: list[Check] = field(default_factory=list)

    @property
    def status(self) -> Level:
        return max((c.level for c in self.checks), key=_RANK.__getitem__, default="ok")

    @property
    def exit_code(self) -> int:
        return _RANK[self.status]

    def add(self, name: str, level: Level, detail: str) -> None:
        self.checks.append(Check(name, level, detail))

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "checks": [{"name": c.name, "level": c.level, "detail": c.detail} for c in self.checks],
        }


def _age(now: datetime, then: datetime) -> str:
    minutes = int((now - then).total_seconds() // 60)
    return f"{minutes} min ago" if minutes < 120 else f"{minutes // 60} h ago"


def check_health(
    settings: Settings, *, require_worker: bool = False, now: datetime | None = None
) -> HealthReport:
    now = now or datetime.now(UTC)
    report = HealthReport()
    interval = timedelta(seconds=settings.monitor_interval_s)
    if not settings.db_path.is_file():
        report.add("database", "fail", f"{settings.db_path.name} missing (run: reglens db migrate)")
        return report
    try:
        conn = repo.connect(settings.db_path)
    except StorageError as exc:
        logger.error("health: cannot open database: %s", exc)
        report.add("database", "fail", f"cannot open ({type(exc).__name__}; see log)")
        return report
    try:
        _database(report, conn)
        if report.status == "fail":
            return report
        _monitor(report, conn, now, interval)
    except StorageError as exc:
        logger.error("health: database read failed: %s", exc)
        report.add("database", "fail", f"read failed ({type(exc).__name__}; see log)")
        return report
    finally:
        conn.close()
    _worker(report, settings, now, interval, require_worker)
    chunks = settings.index_dir / "chunks.jsonl"
    report.add(
        "index",
        "ok" if chunks.is_file() else "warn",
        "chunks.jsonl present" if chunks.is_file() else "no index (run: reglens index)",
    )
    return report


def _database(report: HealthReport, conn: repo.Connection) -> None:
    result = repo.quick_check(conn)
    version = repo.schema_version(conn)
    if result != "ok":
        report.add("database", "fail", f"quick_check: {result[:200]}")
    elif version < 5:
        report.add("database", "warn", f"schema v{version}; run: reglens db migrate")
    else:
        report.add("database", "ok", f"schema v{version}, quick_check ok")


def _monitor(
    report: HealthReport, conn: repo.Connection, now: datetime, interval: timedelta
) -> None:
    good = repo.last_successful_run(conn)
    last = repo.last_finished_run(conn)
    if good is None or good.finished_at is None:
        report.add("monitor", "warn", "no successful monitor run yet (run: reglens monitor run)")
    else:
        stale = now - good.finished_at > 2 * interval
        report.add(
            "monitor",
            "warn" if stale else "ok",
            f"last successful run {good.run_id} {good.status}, {_age(now, good.finished_at)}"
            + (" (overdue)" if stale else ""),
        )
    if last is not None and last.status in ("FAILED", "CANCELLED"):
        report.add("last run", "warn", f"run {last.run_id} {last.status}: {last.error or ''}")
    latest = repo.latest_checks(conn)
    failed = [c.doc_id for c in latest if c.outcome == "failed"]
    pending = [f"{c.doc_id} ({c.outcome})" for c in latest if c.outcome in ("new", "changed")]
    report.add(
        "sources",
        "warn" if failed else "ok",
        f"{len(latest)} monitored; failing: {', '.join(failed) or 'none'}",
    )
    report.add(
        "review backlog",
        "warn" if pending else "ok",
        f"awaiting processing: {', '.join(pending) or 'none'}",
    )


def _worker(
    report: HealthReport,
    settings: Settings,
    now: datetime,
    interval: timedelta,
    required: bool,
) -> None:
    state = read_state(settings)
    if state is None:
        report.add("worker", "fail" if required else "ok", "no worker state (not running here)")
        return
    try:
        tick = datetime.fromisoformat(state.last_tick_at)
    except ValueError:
        report.add("worker", "fail" if required else "warn", "unreadable last tick")
        return
    # the worker writes its state at the start and end of a run AND after every source, so the
    # longest silent gap is one interval, or one source (deadline + polite delay) during a run
    slack = timedelta(seconds=settings.fetch_deadline_s + settings.fetch_delay_s + 60)
    alive = now - tick <= max(interval, slack) + slack
    level: Level = "ok" if alive else ("fail" if required else "warn")
    if alive and state.last_status.startswith("ERROR"):
        level = "warn"  # alive, but its last run failed
    report.add(
        "worker",
        level,
        f"pid {state.pid}, last tick {_age(now, tick)} ({state.last_status}),"
        f" next run {state.next_run_at[:16]}",
    )


def safe_check_health(settings: Settings, *, require_worker: bool = False) -> HealthReport:
    """check_health that never raises: an unexpected error is itself a failure (exit 2), so a
    health probe can never read a crash as "only a warning"."""
    try:
        return check_health(settings, require_worker=require_worker)
    except Exception as exc:  # noqa: BLE001 - a probe must report, not crash
        logger.exception("health check crashed")
        report = HealthReport()
        report.add("health", "fail", f"check crashed ({type(exc).__name__}; see log)")
        return report


def render(report: HealthReport) -> str:
    lines = [f"health: {report.status.upper()}"]
    lines += [f"  [{c.level.upper():4}] {c.name}: {c.detail}" for c in report.checks]
    return "\n".join(lines)


__all__ = ["Check", "HealthReport", "check_health", "render", "safe_check_health"]
