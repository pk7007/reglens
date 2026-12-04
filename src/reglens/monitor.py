"""Source monitoring: one idempotent pass over the approved RBI sources (PR-01 core).

A run is a row in monitor_runs (RUNNING -> SUCCEEDED / PARTIAL / FAILED / CANCELLED); each
source check is a row in monitor_checks with the official URL, HTTP status, validators, content
hash, the previous hash and the archived copy. Only one run may be RUNNING (a unique index);
a RUNNING run left by a dead process is closed as FAILED (interrupted) by the next run.

A check uses a conditional GET (If-None-Match / If-Modified-Since) when validators are known.
The content hash is compared with the PROCESSED hash (sources.yaml sha256, set when the
document is fetched for processing): "changed" / "new" therefore stays reported, and notified,
on every run until a person processes the change, so a missed notice is never lost. Every 200
response is archived write-once (archive.py). Monitoring only DETECTS and records: it never
overwrites data/raw/<doc_id>.*, the registry or stored versions; processing a detected change
(parse, register, re-index) stays an explicit step, so polling can never create versions.
"""

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import httpx

from reglens.archive import archive_bytes, relative_archive_path
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.db.records import CheckOutcome, MonitorCheckRow, MonitorRunRow, MonitorStatus
from reglens.errors import FetchError, MonitorBusyError, StorageError
from reglens.fetch import Got, conditional_get, make_client, validate_content
from reglens.models import SourceDoc
from reglens.sources import load_sources

logger = logging.getLogger(__name__)

Clock = Callable[[], datetime]
ATTENTION: frozenset[CheckOutcome] = frozenset({"new", "changed", "failed"})


@dataclass(frozen=True)
class MonitorEvent:
    """Something a person should look at: a new or changed document, or a failed check."""

    run_id: int
    doc_id: str
    outcome: CheckOutcome
    url: str
    sha256: str | None
    previous_sha256: str | None
    error: str | None


class Notifier(Protocol):
    def notify(self, event: MonitorEvent) -> None: ...


class LogNotifier:
    """Default notifier: a WARNING log line per event. Email / webhook notifiers can implement
    the same protocol later (credentials from the environment only)."""

    def notify(self, event: MonitorEvent) -> None:
        if event.outcome == "failed":
            logger.warning(
                "monitor: %s check FAILED (%s): %s", event.doc_id, event.url, event.error
            )
        else:
            logger.warning(
                "monitor: %s is %s at %s (sha256 %s -> %s); process it: reglens parse",
                event.doc_id,
                event.outcome.upper(),
                event.url,
                (event.previous_sha256 or "none")[:12],
                (event.sha256 or "")[:12],
            )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _primary(doc: SourceDoc) -> tuple[str, Literal["html", "pdf"]]:
    if doc.format == "pdf" and doc.pdf_url:
        return str(doc.pdf_url), "pdf"
    return str(doc.url), "html"


def _one_line(exc: BaseException) -> str:
    return " ".join(f"{type(exc).__name__}: {exc}".split())[:500]


def check_source(
    settings: Settings,
    conn: repo.Connection,
    client: httpx.Client,
    doc: SourceDoc,
    run_id: int,
    *,
    clock: Clock = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
) -> MonitorCheckRow:
    """Check one source and record the result (never raises on network, parse or archive
    problems of this source)."""
    url, ext = _primary(doc)
    previous = repo.last_good_check(conn, doc.doc_id)  # validators + last seen content
    processed = doc.sha256  # what RegLens has processed; None = never processed
    base = {"run_id": run_id, "doc_id": doc.doc_id, "url": url, "previous_sha256": processed}
    try:
        got: Got = conditional_get(
            client,
            url,
            settings,
            etag=previous.etag if previous else None,
            last_modified=previous.last_modified if previous else None,
            sleep=sleep,
        )
        if got.status == 304:
            if previous is None or previous.sha256 is None:  # pragma: no cover - guarded below
                raise FetchError(f"304 without a known earlier response for {url}")
            seen, archive_path = previous.sha256, previous.archive_path
            etag = got.etag or previous.etag
            last_modified = got.last_modified or previous.last_modified
        else:
            validate_content(got.content, ext, url)
            path, seen = archive_bytes(settings, doc.doc_id, got.content, ext)
            archive_path = relative_archive_path(settings, path)
            same = previous is not None and previous.sha256 == seen
            # a server that omits validators on an unchanged page keeps the earlier ones
            etag = got.etag or (previous.etag if same and previous else None)
            last_modified = got.last_modified or (
                previous.last_modified if same and previous else None
            )
        outcome: CheckOutcome
        if processed is None:
            outcome = "new"  # not processed yet: stays "new" until it is
        elif seen != processed:
            outcome = "changed"  # pending until processed
        else:
            outcome = "not_modified" if got.status == 304 else "unchanged"
        if outcome in ("new", "changed") and archive_path is None:
            raise StorageError(f"{doc.doc_id}: no archived copy of the detected content")
        row = MonitorCheckRow(
            **base,
            checked_at=clock(),
            outcome=outcome,
            http_status=got.status,
            etag=etag,
            last_modified=last_modified,
            sha256=seen,
            archive_path=archive_path,
            attempts=got.attempts,
        )
    except (FetchError, StorageError, ValueError, httpx.HTTPError) as exc:  # this source only
        row = MonitorCheckRow(**base, checked_at=clock(), outcome="failed", error=_one_line(exc))
    row = row.model_copy(update={"check_id": repo.insert_monitor_check(conn, row)})
    logger.info("monitor: %s %s", doc.doc_id, row.outcome)
    return row


def _status(total: int, failed: int) -> MonitorStatus:
    if failed == 0:
        return "SUCCEEDED"
    return "FAILED" if failed == total else "PARTIAL"


def run_monitor(
    settings: Settings,
    conn: repo.Connection,
    *,
    trigger: Literal["manual", "schedule"] = "manual",
    client: httpx.Client | None = None,
    notifiers: Sequence[Notifier] = (LogNotifier(),),
    only: Sequence[str] | None = None,
    clock: Clock = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
    stop: threading.Event | None = None,
    on_progress: Callable[[], None] | None = None,
) -> tuple[MonitorRunRow, list[MonitorCheckRow]]:
    """One monitor pass over the registry (or the selected doc_ids). Raises MonitorBusyError
    when another run is active; any other failure closes the run as FAILED (or CANCELLED on
    interrupt) before re-raising, so no run is left RUNNING by a live process."""
    docs = load_sources(settings.sources_file)
    if only is not None:
        wanted = set(only)
        if not wanted:
            raise ValueError("no doc_id given")
        unknown = wanted - {d.doc_id for d in docs}
        if unknown:
            raise ValueError(f"unknown doc_id(s): {sorted(unknown)}")
        docs = [d for d in docs if d.doc_id in wanted]
    if settings.maintenance_lock.exists():
        raise MonitorBusyError("maintenance in progress (database restore); run skipped")
    started = clock()
    run_id = repo.start_monitor_run(
        conn, trigger, stale_after=timedelta(seconds=settings.monitor_stale_after_s), now=started
    )
    checks: list[MonitorCheckRow] = []
    owned = client is None
    http = client or make_client(settings)
    cancelled = False
    try:
        for i, doc in enumerate(docs):
            if stop is not None and stop.is_set():  # graceful shutdown between sources
                cancelled = True
                break
            if i:
                sleep(settings.fetch_delay_s)  # polite pause between sources
            checks.append(check_source(settings, conn, http, doc, run_id, clock=clock, sleep=sleep))
            repo.touch_monitor_run(conn, run_id, clock())  # heartbeat: this run is alive
            if on_progress is not None:
                on_progress()
    except BaseException as exc:
        status: MonitorStatus = "CANCELLED" if isinstance(exc, KeyboardInterrupt) else "FAILED"
        try:
            _close(conn, run_id, trigger, started, clock(), status, docs, checks, _one_line(exc))
        except StorageError as close_exc:  # never hide the original failure
            logger.error("monitor run %d could not be closed: %s", run_id, close_exc)
        raise
    finally:
        if owned:
            http.close()
    failed = sum(c.outcome == "failed" for c in checks)
    status = "CANCELLED" if cancelled else _status(len(docs), failed)
    error = f"stopped after {len(checks)} of {len(docs)} sources" if cancelled else None
    run = _close(conn, run_id, trigger, started, clock(), status, docs, checks, error)
    for c in checks:
        if c.outcome in ATTENTION:
            event = MonitorEvent(
                run_id, c.doc_id, c.outcome, c.url, c.sha256, c.previous_sha256, c.error
            )
            for n in notifiers:
                try:
                    n.notify(event)
                except Exception as exc:  # noqa: BLE001 - a notifier must never break monitoring
                    logger.error("notifier %s failed: %s", type(n).__name__, type(exc).__name__)
    return run, checks


def _close(
    conn: repo.Connection,
    run_id: int,
    trigger: Literal["manual", "schedule"],
    started: datetime,
    finished: datetime,
    status: MonitorStatus,
    docs: Sequence[SourceDoc],
    checks: Sequence[MonitorCheckRow],
    error: str | None,
) -> MonitorRunRow:
    run = MonitorRunRow(
        run_id=run_id,
        started_at=started,
        finished_at=finished,
        status=status,
        trigger_kind=trigger,
        sources_total=len(docs),
        changed=sum(c.outcome in ("new", "changed") for c in checks),
        failed=sum(c.outcome == "failed" for c in checks),
        error=error,
    )
    repo.finish_monitor_run(conn, run)
    logger.info(
        "monitor run %d %s: %d sources, %d new/changed, %d failed",
        run_id,
        status,
        run.sources_total,
        run.changed,
        run.failed,
    )
    return run


__all__ = ["LogNotifier", "MonitorEvent", "Notifier", "check_source", "run_monitor"]
