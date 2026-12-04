"""Monitor worker: runs a monitor pass every MONITOR_INTERVAL_S without any browser session.

Run it under a process supervisor (Docker restart policy, systemd, Task Scheduler):
    python -m reglens.cli monitor loop

- SIGTERM / SIGINT stop it gracefully: the current source check finishes, the run is closed,
  then the process exits (no run is left RUNNING by a live process).
- A run refused because another is active (MonitorBusyError) is skipped, not an error.
- An unexpected error in one run is logged and the loop continues with the next tick; it is
  also visible in monitor_runs and in the health check.
- The worker writes data/monitor/worker.json (pid, last tick, last run, next run) atomically
  after every tick, which `reglens health` and the container health check read.
"""

import json
import logging
import os
import signal
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from reglens.config import Settings
from reglens.db import repository as repo
from reglens.errors import MonitorBusyError, RegLensError
from reglens.monitor import run_monitor
from reglens.notify import default_notifiers
from reglens.sources import atomic_write_bytes

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkerState:
    pid: int
    started_at: str
    last_tick_at: str
    next_run_at: str
    last_run_id: int | None
    last_status: str
    ticks: int
    stopped_at: str | None = None  # set on a graceful exit: the worker is no longer live

    @property
    def stopped(self) -> bool:
        return self.stopped_at is not None


def state_path(settings: Settings) -> Path:
    return settings.monitor_dir / "worker.json"


def is_alive(settings: Settings, last_tick: datetime, now: datetime) -> bool:
    """Whether a worker that last ticked at ``last_tick`` should still be considered running.

    The worker writes its state at the start and end of a run AND after every source, so the
    longest silent gap is one interval, or one source (deadline + polite delay) during a run.
    """
    if last_tick.tzinfo is None:  # written by hand or an old version: read as UTC
        last_tick = last_tick.replace(tzinfo=UTC)
    interval = timedelta(seconds=settings.monitor_interval_s)
    slack = timedelta(seconds=settings.fetch_deadline_s + settings.fetch_delay_s + 60)
    return now - last_tick <= max(interval, slack) + slack


def read_state(settings: Settings) -> WorkerState | None:
    path = state_path(settings)
    if not path.is_file():
        return None
    try:
        return WorkerState(**json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("unreadable worker state %s: %s", path.name, type(exc).__name__)
        return None


def _write_state(settings: Settings, state: WorkerState) -> None:
    atomic_write_bytes(state_path(settings), json.dumps(asdict(state)).encode("utf-8"))


def run_loop(
    settings: Settings,
    *,
    stop: threading.Event | None = None,
    max_runs: int | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    once: Callable[[Callable[[], None]], tuple[int | None, str]] | None = None,
) -> int:
    """Run monitor passes until stopped (or ``max_runs`` ticks). Returns the number of ticks.
    The state file is refreshed when a run starts, after EVERY source check (heartbeat) and
    when the run ends, so liveness never depends on how long a whole run takes."""
    if max_runs is not None and max_runs < 1:
        raise ValueError("max_runs must be at least 1")
    stop = stop or threading.Event()
    interval = settings.monitor_interval_s
    started = clock().isoformat()
    tick = once or (lambda beat: _one_run(settings, stop, beat))
    ticks = 0
    last_run: int | None = None
    last_status = "STARTING"

    def save(status: str, *, stopping: bool = False) -> None:
        now = clock()
        _write_state(
            settings,
            WorkerState(
                pid=os.getpid(),
                started_at=started,
                last_tick_at=now.isoformat(),
                next_run_at=(now + timedelta(seconds=interval)).isoformat(),
                last_run_id=last_run,
                last_status=status,
                ticks=ticks,
                stopped_at=now.isoformat() if stopping else None,
            ),
        )

    while not stop.is_set():
        save("RUNNING")
        if stop.is_set():  # a stop that arrived while saving: do not start a run
            break
        run_id, status = tick(lambda: save("RUNNING"))
        ticks += 1
        if run_id is not None:  # keep the last real run across skipped / failed ticks
            last_run = run_id
        last_status = status
        save(status)
        if max_runs is not None and ticks >= max_runs:
            break
        stop.wait(interval)  # returns early on stop: shutdown is prompt
    try:
        save(
            last_status, stopping=True
        )  # a clean exit: health and restore stop treating the worker as live
    except OSError as exc:
        logger.warning("could not record the worker stop: %s", type(exc).__name__)
    logger.info("monitor worker stopped after %d tick(s)", ticks)
    return ticks


def _one_run(
    settings: Settings, stop: threading.Event, heartbeat: Callable[[], None]
) -> tuple[int | None, str]:
    conn = repo.connect(settings.db_path)
    try:
        repo.migrate(conn)
        run, _ = run_monitor(
            settings,
            conn,
            trigger="schedule",
            notifiers=default_notifiers(settings),
            stop=stop,
            on_progress=heartbeat,
        )
        return run.run_id, run.status
    except MonitorBusyError as exc:
        logger.info("skipped: %s", exc)
        return None, "SKIPPED_BUSY"
    except (RegLensError, ValueError, OSError) as exc:  # keep the worker alive; visible in health
        logger.error("monitor run failed: %s", type(exc).__name__, exc_info=True)
        return None, f"ERROR {type(exc).__name__}"
    finally:
        conn.close()


def install_signal_handlers(stop: threading.Event) -> None:
    """SIGINT / SIGTERM (and Ctrl+Break on Windows) set the stop event; main thread only.
    On Windows a SIGTERM from another process is not delivered gracefully: use Ctrl+C or
    Ctrl+Break there. Under Docker (Linux) SIGTERM is graceful."""

    def handler(_signum: int, _frame: object) -> None:
        stop.set()  # only this: logging is not safe inside a signal handler

    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    for sig in signals:
        signal.signal(sig, handler)


__all__ = ["WorkerState", "install_signal_handlers", "read_state", "run_loop", "state_path"]
