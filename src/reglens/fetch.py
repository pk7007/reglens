"""Polite HTTP fetch of RBI documents into data/raw.

Only https URLs on RBI hosts are fetched (checked on every redirect hop). Requests carry a
fixed user-agent, a timeout and a size cap; 429, 5xx, timeouts and connection errors are
retried with exponential backoff. The HTML page is preferred; the PDF is the fallback.
"""

import hashlib
import logging
import re
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, Field
from tenacity import (
    RetryCallState,
    RetryError,
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from reglens.config import Settings
from reglens.db.records import FetchLogRow, FetchStatus
from reglens.errors import FetchError, RegLensError
from reglens.models import SourceDoc, check_allowed_url
from reglens.sources import atomic_write_bytes, load_sources, update_sha256

logger = logging.getLogger(__name__)

MIN_HTML_BYTES = 1000
MAX_REDIRECTS = 5
RETRYABLE = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
Format = Literal["html", "pdf"]


class _RetryableStatus(Exception):
    """429 or 5xx response: worth retrying. Carries the server's Retry-After, if any."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _parse_retry_after(value: str | None) -> float | None:
    """Seconds from a numeric Retry-After header; HTTP-date forms are ignored."""
    try:
        return max(0.0, float(value)) if value else None
    except ValueError:
        return None


def _parse_length(value: str | None) -> int:
    try:
        return int(value) if value else 0
    except ValueError:
        return 0  # malformed header: rely on the streaming cap


class FetchResult(BaseModel):
    doc_id: str
    url: str
    format: Format
    path: Path
    sha256: str
    size_bytes: int


class FetchSummary(BaseModel):
    ok: list[FetchResult]
    failed: list[str]
    attempts: list[FetchLogRow] = Field(default_factory=list)  # one per document, for fetch_log


def _status(previous: str | None, digest: str) -> FetchStatus:
    if previous is None:
        return "new"
    return "unchanged" if previous == digest else "changed"


def _check_hop(request: httpx.Request) -> None:
    try:
        check_allowed_url(str(request.url))
    except ValueError as exc:
        raise FetchError(f"blocked request to non-RBI URL: {request.url.host}") from exc


def make_client(settings: Settings) -> httpx.Client:
    """httpx client with timeout, user-agent and a per-hop RBI host check."""
    return httpx.Client(
        timeout=settings.fetch_timeout_s,
        headers={"User-Agent": settings.user_agent},
        follow_redirects=True,
        max_redirects=MAX_REDIRECTS,
        event_hooks={"request": [_check_hop]},
    )


_HEADER_VALUE = re.compile(r"^[ -~]{1,500}$")


def safe_header_value(value: str) -> bool:
    """Printable ASCII only (no CR, LF or NUL): safe to echo back as a request header."""
    return bool(_HEADER_VALUE.fullmatch(value))


class Got(BaseModel):
    """One HTTP GET outcome: 200 with content, or 304 (not modified) with no content."""

    status: Literal[200, 304]
    content: bytes = b""
    etag: str | None = None
    last_modified: str | None = None
    attempts: int = 1


def _get_once(
    client: httpx.Client,
    url: str,
    max_bytes: int,
    headers: dict[str, str] | None = None,
    deadline: float | None = None,
) -> Got:
    with client.stream("GET", url, headers=headers or {}) as response:
        if response.status_code == 429 or response.status_code >= 500:
            raise _RetryableStatus(
                f"HTTP {response.status_code}",
                _parse_retry_after(response.headers.get("retry-after")),
            )
        validators = {  # stored and echoed next time, so only well-formed values are kept
            k: v if v and safe_header_value(v) else None
            for k, v in (
                ("etag", response.headers.get("etag")),
                ("last_modified", response.headers.get("last-modified")),
            )
        }
        if response.status_code == 304 and headers:  # only meaningful for a conditional GET
            return Got(status=304, **validators)
        if response.status_code != 200:
            raise FetchError(f"HTTP {response.status_code} for {url}")
        declared = _parse_length(response.headers.get("content-length"))
        if declared > max_bytes:
            raise FetchError(f"response too large ({declared} bytes) for {url}")
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise FetchError(f"response exceeded {max_bytes} bytes for {url}")
            if deadline is not None and time.monotonic() > deadline:  # slow-drip body
                raise FetchError(f"deadline exceeded while reading {url}")
            chunks.append(chunk)
        return Got(status=200, content=b"".join(chunks), **validators)


def _wait_strategy(settings: Settings) -> Callable[[RetryCallState], float]:
    """Exponential backoff, but honour the server's Retry-After (capped) when it is longer."""
    backoff = wait_exponential(multiplier=settings.fetch_backoff_s, max=settings.fetch_max_wait_s)

    def wait(state: RetryCallState) -> float:
        delay = backoff(state)
        exc = state.outcome.exception() if state.outcome else None
        if isinstance(exc, _RetryableStatus) and exc.retry_after is not None:
            delay = max(delay, min(exc.retry_after, settings.fetch_max_wait_s))
        return delay

    return wait


def _log_retry(url: str) -> Callable[[RetryCallState], None]:
    def log(state: RetryCallState) -> None:
        exc = state.outcome.exception() if state.outcome else None
        logger.warning("retrying %s (attempt %d): %s", url, state.attempt_number, exc)

    return log


def _retrying(url: str, settings: Settings, sleep: Callable[[float], None]) -> Retrying:
    return Retrying(
        stop=stop_after_attempt(settings.fetch_max_attempts),
        wait=_wait_strategy(settings),
        retry=retry_if_exception_type((_RetryableStatus, *RETRYABLE)),
        before_sleep=_log_retry(url),
        sleep=sleep,
        reraise=False,
    )


def _download(
    client: httpx.Client,
    url: str,
    settings: Settings,
    sleep: Callable[[float], None] = time.sleep,
) -> bytes:
    """Unconditional GET with retries (the fetch command)."""
    return conditional_get(client, url, settings, sleep=sleep).content


def conditional_get(
    client: httpx.Client,
    url: str,
    settings: Settings,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Got:
    """GET with If-None-Match / If-Modified-Since when validators are known; same retries,
    backoff, Retry-After, size cap and RBI-host checks as a normal fetch."""
    headers: dict[str, str] = {}
    if etag and safe_header_value(etag):
        headers["If-None-Match"] = etag
    if last_modified and safe_header_value(last_modified):
        headers["If-Modified-Since"] = last_modified
    retrying = _retrying(url, settings, sleep)
    deadline = time.monotonic() + settings.fetch_deadline_s  # whole check, retries included
    try:
        for attempt in retrying:
            if time.monotonic() > deadline:
                raise FetchError(f"deadline of {settings.fetch_deadline_s:g}s exceeded for {url}")
            with attempt:
                got = _get_once(client, url, settings.fetch_max_bytes, headers, deadline)
                return got.model_copy(update={"attempts": attempt.retry_state.attempt_number})
    except RetryError as exc:
        raise FetchError(f"gave up on {url}: {exc.last_attempt.exception()}") from exc
    except httpx.HTTPError as exc:
        raise FetchError(f"HTTP error for {url}: {exc}") from exc
    raise FetchError(f"no attempt made for {url}")  # pragma: no cover


def validate_content(content: bytes, fmt: Format, url: str) -> None:
    """Reject a download that is not plausibly the document (wrong type or too small)."""
    if fmt == "pdf" and not content.startswith(b"%PDF"):
        raise FetchError(f"not a PDF: {url}")
    if fmt == "html" and (len(content) < MIN_HTML_BYTES or b"<html" not in content[:2000].lower()):
        raise FetchError(f"HTML page too small or not HTML: {url}")


def _candidates(doc: SourceDoc) -> list[tuple[str, Format]]:
    html = [(str(doc.url), "html")]
    pdf = [(str(doc.pdf_url), "pdf")] if doc.pdf_url else []
    pairs: list[tuple[str, Format]] = html + pdf if doc.format == "html" else pdf + html
    return pairs


def fetch_document(
    doc: SourceDoc, settings: Settings, client: httpx.Client | None = None
) -> FetchResult:
    """Download one document (HTML first, PDF fallback) into data/raw/<doc_id>.<ext>."""
    errors: list[str] = []
    owned = client is None
    client = client or make_client(settings)
    try:
        for url, fmt in _candidates(doc):
            try:
                content = _download(client, url, settings)
                validate_content(content, fmt, url)
            except FetchError as exc:
                logger.warning("%s: %s failed: %s", doc.doc_id, fmt, exc)
                errors.append(f"{fmt}: {exc}")
                continue
            path = settings.raw_data_dir / f"{doc.doc_id}.{fmt}"
            try:
                atomic_write_bytes(path, content)
            except OSError as exc:
                raise FetchError(f"{doc.doc_id}: cannot write {path.name}: {exc}") from exc
            digest = hashlib.sha256(content).hexdigest()
            logger.info(
                "%s: saved %s (%d bytes, sha256 %s)", doc.doc_id, fmt, len(content), digest[:12]
            )
            return FetchResult(
                doc_id=doc.doc_id,
                url=url,
                format=fmt,
                path=path,
                sha256=digest,
                size_bytes=len(content),
            )
    finally:
        if owned:
            client.close()
    raise FetchError(f"{doc.doc_id}: all sources failed: {'; '.join(errors)}")


def fetch_all(
    settings: Settings,
    only: Iterable[str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> FetchSummary:
    """Fetch every (or the selected) document in sources.yaml, pausing between documents."""
    docs = load_sources(settings.sources_file)
    if only is not None:
        wanted = set(only)
        unknown = wanted - {d.doc_id for d in docs}
        if unknown:
            raise FetchError(f"unknown doc_id(s): {sorted(unknown)}")
        docs = [d for d in docs if d.doc_id in wanted]
    summary = FetchSummary(ok=[], failed=[])
    with make_client(settings) as client:
        for i, doc in enumerate(docs):
            if i:
                sleep(settings.fetch_delay_s)
            started = datetime.now(UTC)
            try:
                result = fetch_document(doc, settings, client)
                update_sha256(settings.sources_file, doc.doc_id, result.sha256)
            except (RegLensError, OSError) as exc:  # one bad doc must not abort the batch
                logger.error("%s: %s", doc.doc_id, exc)
                summary.failed.append(doc.doc_id)
                summary.attempts.append(
                    FetchLogRow(
                        doc_id=doc.doc_id,
                        url=str(doc.url),
                        fetched_at=started,
                        status="failed",
                        error=f"{type(exc).__name__}: {exc}"[:500],
                    )
                )
                continue
            summary.ok.append(result)
            status = _status(doc.sha256, result.sha256)
            if status == "changed":
                logger.warning("%s: source content changed since last fetch", doc.doc_id)
            summary.attempts.append(
                FetchLogRow(
                    doc_id=doc.doc_id,
                    url=result.url,
                    fetched_at=started,
                    status=status,
                    sha256=result.sha256,
                    size_bytes=result.size_bytes,
                )
            )
    return summary
