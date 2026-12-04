"""Monitor notifications beyond the log: a JSON-lines outbox (data/monitor/outbox.jsonl).

Each event a person should look at (new or changed document, failed check) is appended as one
JSON object. An email or webhook sender can read the outbox later; no provider or credentials
are configured here.

- Each event is ONE os.write on an O_APPEND descriptor, then fsync: lines from two processes
  never interleave, and an event survives a hard kill once notify() returns.
- The file is owner-only (0600 on POSIX). When it passes OUTBOX_MAX_BYTES it is renamed to
  outbox-<UTC timestamp>.jsonl (kept, never deleted) and a new file is started.
- Readers only read the end of the file, so a large outbox cannot exhaust memory.
"""

import json
import logging
import os
from collections import deque
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from reglens.config import Settings
from reglens.monitor import LogNotifier, MonitorEvent, Notifier

logger = logging.getLogger(__name__)

OUTBOX_MAX_BYTES = 5_000_000
TAIL_BYTES = 256_000  # enough for the last few hundred events


class OutboxNotifier:
    def __init__(self, path: Path, max_bytes: int = OUTBOX_MAX_BYTES) -> None:
        self.path = path
        self.max_bytes = max_bytes

    def notify(self, event: MonitorEvent) -> None:
        record = {"queued_at": datetime.now(UTC).isoformat(), **asdict(event)}
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._rotate_if_full()
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)

    def _rotate_if_full(self) -> None:
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return
        if size < self.max_bytes:
            return
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        target = self.path.with_name(f"{self.path.stem}-{stamp}.jsonl")
        try:
            self.path.rename(target)  # kept for the record; a fresh outbox starts
            logger.info("outbox rotated to %s", target.name)
        except FileNotFoundError:  # another process rotated it first
            pass


def outbox_path(settings: Settings) -> Path:
    return settings.monitor_dir / "outbox.jsonl"


def default_notifiers(settings: Settings) -> list[Notifier]:
    notifiers: list[Notifier] = [LogNotifier()]
    if settings.monitor_outbox:
        notifiers.append(OutboxNotifier(outbox_path(settings)))
    return notifiers


def read_outbox(path: Path, limit: int = 20) -> list[dict[str, object]]:
    """The most recent ``limit`` events, read from the end of the file (corrupt or partial
    lines are skipped)."""
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - TAIL_BYTES))
            tail = handle.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return []
    lines = tail.splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]  # the first line may be cut in the middle
    events: deque[dict[str, object]] = deque(maxlen=limit)
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            logger.warning("%s: unreadable event skipped", path.name)
            continue
        if isinstance(item, dict):
            events.append(item)
    return list(events)


__all__ = ["OutboxNotifier", "default_notifiers", "outbox_path", "read_outbox"]
