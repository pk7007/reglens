"""Paragraph-preserving chunker (framework-independent; ADR-001).

Rules: one paragraph never shares a chunk with another (so chunks never cross sections); a
paragraph longer than ``max_chars`` is split at sub-clause markers, then sentences, then
words. Each chunk's indexed text is prefixed with its heading path and citation id.
"""

import hashlib
import json
import logging
import re
from collections.abc import Iterable, Iterator
from datetime import date
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from reglens.errors import ParseError
from reglens.models import DOC_ID_PATTERN, PARA_ID_PATTERN, Paragraph

logger = logging.getLogger(__name__)

# "(a) ", "(ii) ", "(1) " preceded by whitespace or ';'/':' -> a sub-clause boundary.
_SUBCLAUSE = re.compile(r"(?<=[\s;:])(?=\((?:[a-z]{1,2}|[ivxl]{1,5}|\d{1,2})\)\s)")
_SENTENCE = re.compile(r"(?<=[.;:])\s+(?=[A-Z(])")


class Chunk(BaseModel):
    """One indexed unit; ``text`` is the paragraph text, ``index_text`` adds the headings."""

    model_config = ConfigDict(frozen=True)

    chunk_id: str
    doc_id: str = Field(pattern=DOC_ID_PATTERN)
    para_id: str = Field(pattern=PARA_ID_PATTERN)
    part: int = Field(ge=0)
    heading_path: list[str]
    text: str = Field(min_length=1)
    content_hash: str
    source_url: str
    version_date: date

    @property
    def title(self) -> str:
        return " > ".join([self.doc_id, *self.heading_path])

    @property
    def index_text(self) -> str:
        return f"{self.title}\n[{self.doc_id} §{self.para_id}] {self.text}"

    def metadata(self) -> dict[str, str | int]:
        """Flat metadata for Chroma/LangChain Documents (scalars only)."""
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "para_id": self.para_id,
            "part": self.part,
            "heading_path": json.dumps(self.heading_path, ensure_ascii=False),
            "source_url": self.source_url,
            "version_date": self.version_date.isoformat(),
            "content_hash": self.content_hash,
        }


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _pack(pieces: Iterable[str], max_chars: int) -> list[str]:
    """Greedily join consecutive pieces up to max_chars (pieces are already <= max_chars)."""
    out: list[str] = []
    buf = ""
    for piece in pieces:
        piece = piece.strip()
        if not piece:
            continue
        candidate = f"{buf} {piece}" if buf else piece
        if len(candidate) <= max_chars:
            buf = candidate
        else:
            if buf:
                out.append(buf)
            buf = piece
    if buf:
        out.append(buf)
    return out


def _hard_split(text: str, max_chars: int) -> list[str]:
    words = text.split()
    return _pack(
        (w[i : i + max_chars] for w in words for i in range(0, len(w), max_chars)), max_chars
    )


def split_text(text: str, max_chars: int) -> list[str]:
    """Split one paragraph's text at sub-clauses, then sentences, then words."""
    text = " ".join(text.split())
    if len(text) <= max_chars:
        return [text]
    pieces: list[str] = []
    for clause in _SUBCLAUSE.split(text):
        if len(clause) <= max_chars:
            pieces.append(clause)
            continue
        for sentence in _SENTENCE.split(clause):
            pieces.extend(
                [sentence] if len(sentence) <= max_chars else _hard_split(sentence, max_chars)
            )
    return _pack(pieces, max_chars)


def chunk_paragraph(paragraph: Paragraph, max_chars: int) -> list[Chunk]:
    parts = split_text(paragraph.text, max_chars)
    return [
        Chunk(
            chunk_id=f"{paragraph.doc_id}:{paragraph.para_id}:{i}",
            doc_id=paragraph.doc_id,
            para_id=paragraph.para_id,
            part=i,
            heading_path=paragraph.heading_path,
            text=part,
            content_hash=content_hash(part),
            source_url=paragraph.source_url,
            version_date=paragraph.version_date,
        )
        for i, part in enumerate(parts)
    ]


def chunk_paragraphs(paragraphs: Iterable[Paragraph], max_chars: int) -> list[Chunk]:
    chunks: list[Chunk] = []
    seen: set[str] = set()
    for paragraph in paragraphs:
        for chunk in chunk_paragraph(paragraph, max_chars):
            if chunk.chunk_id in seen:
                logger.warning("duplicate chunk id skipped: %s", chunk.chunk_id)
                continue
            seen.add(chunk.chunk_id)
            chunks.append(chunk)
    return chunks


def read_paragraphs(path: Path) -> Iterator[Paragraph]:
    """Stream validated paragraphs from a parser JSONL file."""
    try:
        with path.open(encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    yield Paragraph.model_validate_json(line)
                except ValidationError as exc:
                    raise ParseError(f"{path.name}:{lineno}: invalid paragraph record") from exc
    except OSError as exc:
        raise ParseError(f"cannot read {path}: {exc}") from exc
