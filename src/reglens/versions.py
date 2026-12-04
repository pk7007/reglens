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
from reglens.classify import ChangeSuggestion, classify_changes
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.db.records import ChangeRecordRow, DocumentRow, VersionRow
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
        date_source="registry",  # version_date is sources.yaml last_amended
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


def _first(paras: list[Paragraph]) -> dict[str, Paragraph]:
    first: dict[str, Paragraph] = {}
    for p in paras:  # first occurrence wins, as in chunk.chunk_paragraphs
        first.setdefault(p.para_id, p)
    return first


def _effective(p: Paragraph) -> date | None:
    """Latest effective date stated in the paragraph's amendment footnotes (never inferred)."""
    return max((a.effective_date for a in p.amendment_refs if a.effective_date), default=None)


def change_report(
    conn: repo.Connection, settings: Settings, doc_id: str, old: date, new: date
) -> tuple[VersionRow, VersionRow, list[ChangeSuggestion]]:
    """Align the versions in force on two dates and classify each change with rules (no AI)."""
    if old > new:
        raise StorageError(f"old date {old} is after new date {new}")
    v_old = repo.get_version_as_of(conn, doc_id, old)
    v_new = repo.get_version_as_of(conn, doc_id, new)
    if v_old is None or v_new is None:
        raise StorageError(f"no version of {doc_id} on or before {old if v_old is None else new}")
    _, old_paras = paragraphs_as_of(conn, settings, doc_id, old)
    _, new_paras = paragraphs_as_of(conn, settings, doc_id, new)
    o, n = _first(old_paras), _first(new_paras)
    alignments = align(
        [Para(p.para_id, p.text, p.seq) for p in o.values()],
        [Para(p.para_id, p.text, p.seq) for p in n.values()],
    )
    suggestions = classify_changes(
        alignments,
        {k: p.text for k, p in o.items()},
        {k: p.text for k, p in n.items()},
        old_effective={k: _effective(p) for k, p in o.items()},
        new_effective={k: _effective(p) for k, p in n.items()},
    )
    return v_old, v_new, suggestions


def save_changes(
    conn: repo.Connection,
    doc_id: str,
    v_old: VersionRow,
    v_new: VersionRow,
    suggestions: list[ChangeSuggestion],
) -> int:
    """Store machine suggestions for a version pair once; returns how many were stored (0 when
    the pair was already stored, so human labels on earlier rows are never duplicated)."""
    if repo.list_pair_changes(conn, doc_id, v_old.version_id, v_new.version_id):
        logger.info(
            "%s %s -> %s: changes already stored", doc_id, v_old.version_date, v_new.version_date
        )
        return 0
    rows = [
        ChangeRecordRow(
            doc_id=doc_id,
            from_version_id=v_old.version_id,
            to_version_id=v_new.version_id,
            old_para_id=", ".join(s.old_ids) or None,
            new_para_id=", ".join(s.new_ids) or None,
            change_type=s.change_type,
            summary="; ".join(s.evidence) or s.change_type,
            effective_date=s.effective_date,
            evidence_old=s.old_text or None,
            evidence_new=s.new_text or None,
            confidence=s.confidence,
            substantive=s.substantive,
            method=s.method,
            evidence=list(s.evidence),
        )
        for s in suggestions
    ]
    return repo.insert_change_records(conn, rows)  # one transaction: all rows or none
