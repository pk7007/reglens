"""Write-once, content-addressed archive of original source bytes (PR-02).

Every distinct download is kept at data/raw/archive/<doc_id>/<sha256>.<ext> and never
overwritten, so the original bytes behind any stored version can be produced later. The name
is the SHA-256 of the content, so a file can be re-verified at any time.
"""

import hashlib
import logging
import re
from pathlib import Path
from typing import Literal

from reglens.config import Settings
from reglens.errors import StorageError
from reglens.models import DOC_ID_PATTERN
from reglens.sources import atomic_write_bytes

logger = logging.getLogger(__name__)

Ext = Literal["html", "pdf"]
_DOC_ID = re.compile(DOC_ID_PATTERN)


def archive_dir(settings: Settings, doc_id: str) -> Path:
    if not _DOC_ID.fullmatch(doc_id):
        raise ValueError(f"invalid doc_id: {doc_id!r}")
    root = (settings.raw_data_dir / "archive").resolve()
    path = (root / doc_id).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"archive path escapes the archive: {doc_id!r}")
    return path


def archive_bytes(settings: Settings, doc_id: str, content: bytes, ext: Ext) -> tuple[Path, str]:
    """Store content once; returns (path, sha256). An existing file with the same name is
    verified, never rewritten."""
    if ext not in ("html", "pdf"):
        raise ValueError(f"unsupported archive extension: {ext!r}")
    digest = hashlib.sha256(content).hexdigest()
    path = archive_dir(settings, doc_id) / f"{digest}.{ext}"
    if path.exists():
        if verify_archive(path) is False:
            raise StorageError(f"archived file {path.name} does not match its hash (tampered?)")
        return path, digest
    try:
        atomic_write_bytes(path, content)
    except OSError as exc:
        raise StorageError(f"cannot archive {doc_id}: {exc}") from exc
    if verify_archive(path) is False:  # a concurrent writer can only write the same bytes
        raise StorageError(f"archived file {path.name} failed verification after writing")
    logger.info("%s: archived %s (%d bytes)", doc_id, path.name[:16], len(content))
    count = sum(1 for _ in path.parent.iterdir())
    if count > settings.archive_warn_files:  # e.g. a page whose bytes change on every request
        logger.warning(
            "%s: %d archived copies (more than %d); check whether the page embeds volatile content",
            doc_id,
            count,
            settings.archive_warn_files,
        )
    return path, digest


def relative_archive_path(settings: Settings, path: Path) -> str:
    """The archive path relative to the data directory (as stored in the database)."""
    try:
        return path.resolve().relative_to(settings.data_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()  # raw dir configured outside data_dir: keep the full path


def verify_archive(path: Path) -> bool:
    """True when the file's SHA-256 equals the hash in its name."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise StorageError(f"cannot read archived file {path.name}: {exc}") from exc
    return hashlib.sha256(data).hexdigest() == path.stem
