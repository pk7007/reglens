"""Version store: several versions per document, queryable as of a date.

SQLite (through the repository) holds documents, versions (with publication / effective date and
source URL), paragraph text and hashes, and amendment footnotes; a JSONL snapshot of each version
is also kept under data/processed/versions/<doc_id>/.
"""

import logging
from datetime import date
from pathlib import Path

from reglens.align import Alignment, Para, align
from reglens.chunk import read_paragraphs
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.db.records import DocumentRow
from reglens.errors import StorageError
from reglens.models import Paragraph, SourceDoc

logger = logging.getLogger(__name__)


def snapshot_path(settings: Settings, doc_id: str, version_date: date) -> Path:
    return settings.processed_data_dir / "versions" / doc_id / f"{version_date.isoformat()}.jsonl"


def register_version(
    conn: repo.Connection,
    settings: Settings,
    doc: SourceDoc,
    paragraphs: list[Paragraph],
    *,
    version_date: date,
    content_sha256: str,
) -> int:
    """Store one version (idempotent by content hash) and its paragraph snapshot."""
    from datetime import UTC, datetime

    from reglens.parse import write_jsonl

    if any(p.doc_id != doc.doc_id for p in paragraphs):
        raise StorageError("paragraphs belong to another document")
    repo.upsert_document(
        conn,
        DocumentRow(
            doc_id=doc.doc_id,
            title=doc.title,
            source_url=str(doc.url),
            format=doc.format,
            issue_date=doc.issue_date,
            last_amended=doc.last_amended,
            content_sha256=content_sha256,
            ingested_at=datetime.now(UTC),
            doc_type=doc.doc_type,
            ref=doc.ref,
        ),
    )
    known = {v.content_sha256: v.version_id for v in repo.list_versions(conn, doc.doc_id)}
    version_id = repo.add_document_version(
        conn,
        doc.doc_id,
        version_date,
        content_sha256,
        publication_date=version_date,
        effective_date=doc.effective_date,  # registry value only; NULL when not stated
        source_url=str(doc.url),
    )
    first: dict[str, Paragraph] = {}
    for p in paragraphs:
        first.setdefault(p.para_id, p)
    unique = list(first.values())
    if content_sha256 not in known:
        repo.insert_paragraphs(conn, version_id, unique)
    else:
        filled = repo.backfill_paragraphs(conn, version_id, unique)
        if filled:
            logger.info("%s: backfilled text for %d paragraphs", doc.doc_id, filled)
    path = snapshot_path(settings, doc.doc_id, version_date)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_jsonl(paragraphs, path)
    repo.mark_latest_current(conn, doc.doc_id)
    state = "already stored" if content_sha256 in known else "registered"
    logger.info("version %s %s %s (id=%d)", doc.doc_id, version_date, state, version_id)
    return version_id


def paragraphs_as_of(
    conn: repo.Connection, settings: Settings, doc_id: str, as_of: date
) -> tuple[date, list[Paragraph]]:
    version = repo.get_version_as_of(conn, doc_id, as_of)
    if version is None:
        raise StorageError(f"no version of {doc_id} on or before {as_of}")
    path = snapshot_path(settings, doc_id, version.version_date)
    return version.version_date, list(read_paragraphs(path))


def diff(
    conn: repo.Connection, settings: Settings, doc_id: str, old: date, new: date
) -> tuple[date, date, list[Alignment]]:
    """Align the versions in force on two dates (deterministic; no AI)."""
    if old > new:
        raise StorageError(f"old date {old} is after new date {new}")
    old_date, old_paras = paragraphs_as_of(conn, settings, doc_id, old)
    new_date, new_paras = paragraphs_as_of(conn, settings, doc_id, new)

    def view(paras: list[Paragraph]) -> list[Para]:
        first: dict[str, Paragraph] = {}
        for p in paras:  # first occurrence wins, as in chunk.chunk_paragraphs
            first.setdefault(p.para_id, p)
        return [Para(p.para_id, p.text, p.seq) for p in first.values()]

    return old_date, new_date, align(view(old_paras), view(new_paras))
