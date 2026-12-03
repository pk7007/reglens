"""Load, validate and update data/sources.yaml."""

import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from reglens.errors import SourceConfigError
from reglens.models import SHA256_PATTERN, SourceDoc, SourcesFile

logger = logging.getLogger(__name__)


def _read_text(path: Path) -> str:
    if not path.is_file():
        raise SourceConfigError(f"sources file not found: {path}")
    return path.read_text(encoding="utf-8")


def _parse_raw(text: str, path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SourceConfigError(f"malformed YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise SourceConfigError(f"{path} must contain a mapping with a 'documents' list")
    return raw


def load_sources(path: Path) -> list[SourceDoc]:
    """Return the validated documents listed in a sources.yaml file."""
    raw = _parse_raw(_read_text(path), path)
    try:
        parsed = SourcesFile.model_validate(raw)
    except ValidationError as exc:
        raise SourceConfigError(f"invalid {path.name}: {exc}") from exc
    logger.debug("loaded %d sources from %s", len(parsed.documents), path)
    return parsed.documents


def update_sha256(path: Path, doc_id: str, digest: str) -> None:
    """Record a document's SHA-256 in sources.yaml atomically.

    The leading comment block is kept; comments inside the body are not (yaml re-dump).
    """
    if not re.fullmatch(SHA256_PATTERN, digest):
        raise SourceConfigError("digest must be a lowercase hex sha256")
    text = _read_text(path)
    header = "".join(text.splitlines(keepends=True)[: _header_len(text)])
    raw = _parse_raw(text, path)
    entries = raw.get("documents") or []
    entry = next((e for e in entries if isinstance(e, dict) and e.get("doc_id") == doc_id), None)
    if entry is None:
        raise SourceConfigError(f"unknown doc_id: {doc_id}")
    entry["sha256"] = digest
    try:
        SourcesFile.model_validate(raw)  # never write an invalid file
    except ValidationError as exc:
        raise SourceConfigError(f"invalid {path.name} after update: {exc}") from exc
    body = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, width=120)
    atomic_write_bytes(path, (header + body).encode("utf-8"))
    logger.info("recorded sha256 for %s", doc_id)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write via a temp file in the same folder, then rename; readers never see partial data."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _header_len(text: str) -> int:
    count = 0
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            count += 1
        else:
            break
    return count
