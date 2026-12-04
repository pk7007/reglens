"""Audit log of answers and eval runs (ADR-002).

One call per event writes both the SQLite rows (through the repository, in one transaction) and
one structured log line, so the two never disagree and nothing is written twice. The question is
stored as a keyed HMAC digest; its text is stored only when STORE_QUESTION_TEXT is on, and it is
never logged.
"""

import logging
import time
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, date, datetime
from typing import Any

from reglens.config import Settings
from reglens.db import repository as repo
from reglens.db.records import CitationRow, EvalRunRow, EvalSplit, QueryRow
from reglens.errors import StorageError
from reglens.models import Answer
from reglens.privacy import question_digest

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


def log_answer(
    conn: repo.Connection,
    settings: Settings,
    question: str,
    answer: Answer,
    *,
    model_name: str,
    verified: Collection[tuple[str, str]] | None = None,
    asked_at: datetime | None = None,
    as_of: date | None = None,
    versions: Mapping[str, date] | None = None,
) -> str:
    """Record a completed answer (or refusal) and its citations; returns the query_id.

    ``as_of`` is the date asked about (None = current); ``versions`` the version date searched
    per document, stored on each citation."""
    digest = question_digest(question, settings.question_hash_key)  # fails before any write
    checked = set(verified or ())
    row = QueryRow(
        asked_at=asked_at or _now(),
        question=question if settings.store_question_text else None,
        question_sha256=digest,
        answer_text=answer.text,
        refused=answer.refused,
        latency_ms=answer.latency_ms,
        tokens_in=answer.tokens_in,
        tokens_out=answer.tokens_out,
        cost_inr=answer.cost_inr,
        model_name=model_name,
        config_hash=settings.config_hash(),
        confidence=answer.confidence,
        as_of_date=as_of,
    )
    versions = versions or {}
    citations = [
        CitationRow(
            doc_id=c.doc_id,
            para_id=c.para_id,
            source_url=c.url,
            verified=(c.doc_id, c.para_id) in checked,
            version_date=versions.get(c.doc_id),
        )
        for c in answer.citations
    ]
    query_id = repo.log_query(conn, row, citations)
    logger.info(
        "query_logged query_id=%s status=ok refused=%s latency_ms=%s tokens_in=%s tokens_out=%s "
        "cost_inr=%s model=%s config_hash=%s as_of=%s sources=%s",
        query_id,
        answer.refused,
        answer.latency_ms,
        answer.tokens_in,
        answer.tokens_out,
        answer.cost_inr,
        model_name,
        row.config_hash,
        as_of or "-",
        ",".join(f"{c.doc_id}§{c.para_id}" for c in answer.citations) or "-",
    )
    return query_id


def log_failure(
    conn: repo.Connection,
    settings: Settings,
    question: str,
    error: BaseException,
    *,
    model_name: str,
    latency_ms: int | None = None,
    asked_at: datetime | None = None,
    as_of: date | None = None,
) -> str:
    """Record a failed generation as an error row: no answer, no citations, no token counts."""
    row = QueryRow(
        asked_at=asked_at or _now(),
        question=question if settings.store_question_text else None,
        question_sha256=question_digest(question, settings.question_hash_key),
        answer_text=None,
        refused=False,
        latency_ms=latency_ms,
        model_name=model_name,
        config_hash=settings.config_hash(),
        status="error",
        error_type=type(error).__name__,
        as_of_date=as_of,
    )
    query_id = repo.log_query(conn, row, [])
    logger.warning(
        "query_logged query_id=%s status=error error_type=%s latency_ms=%s model=%s",
        query_id,
        row.error_type,
        latency_ms,
        model_name,
    )
    return query_id


def audited(
    conn: repo.Connection,
    settings: Settings,
    question: str,
    generate: Callable[[str], Answer],
    *,
    model_name: str,
    verified: Callable[[], Collection[tuple[str, str]]] | None = None,
    as_of: date | None = None,
    versions: Callable[[], Mapping[str, date]] | None = None,
) -> tuple[Answer, str | None]:
    """Run generate(question) and log exactly one row: the answer, or an error row on failure.

    Fails open on storage errors: a database problem is logged at ERROR and never hides the
    answer or the original generation error (query_id is then None). Configuration errors
    (missing QUESTION_HASH_KEY) fail closed, before any tokens are spent.
    """
    question_digest(question, settings.question_hash_key)  # config check before spending tokens
    asked_at = _now()
    started = time.perf_counter()
    try:
        answer = generate(question)
    except Exception as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        try:
            log_failure(
                conn,
                settings,
                question,
                exc,
                model_name=model_name,
                latency_ms=elapsed,
                asked_at=asked_at,
                as_of=as_of,
            )
        except StorageError as log_exc:
            logger.error("audit write failed for error row: %s", type(log_exc).__name__)
        raise
    if answer.latency_ms is None:
        elapsed = int((time.perf_counter() - started) * 1000)
        answer = answer.model_copy(update={"latency_ms": elapsed})
    try:
        query_id = log_answer(
            conn,
            settings,
            question,
            answer,
            model_name=model_name,
            verified=verified() if verified else None,
            asked_at=asked_at,
            as_of=as_of,
            versions=versions() if versions else None,
        )
    except StorageError as log_exc:
        logger.error("audit write failed; answer returned unlogged: %s", type(log_exc).__name__)
        return answer, None
    return answer, query_id


def record_eval_run(
    conn: repo.Connection,
    settings: Settings,
    *,
    eval_set: str,
    split: EvalSplit,
    model_name: str,
    metrics: Mapping[str, Any],
    started_at: datetime | None = None,
) -> str:
    """Store one evaluation run with its metrics and the current config hash."""
    run = EvalRunRow(
        started_at=started_at or _now(),
        eval_set=eval_set,
        split=split,
        model_name=model_name,
        config_hash=settings.config_hash(),
        metrics=dict(metrics),
    )
    run_id = repo.insert_eval_run(conn, run)
    logger.info(
        "eval_run_logged run_id=%s eval_set=%s split=%s model=%s config_hash=%s metrics=%s",
        run_id,
        eval_set,
        split,
        model_name,
        run.config_hash,
        run.metrics,
    )
    return run_id
