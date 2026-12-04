"""Answer presentation: verbatim source text kept apart from the AI summary (C4).

For each citation the stored paragraph of the exact version that was indexed is looked up, with
the document's title, type and reference, the version's publication date and any effective date
the source states (registry value or amendment footnote). Nothing is inferred: a date that is not
stated is shown as "not stated". The stored text is used only when exactly one stored version has
the indexed version date and its paragraph contains every retrieved part; otherwise the retrieved
index text is shown and marked as such.
"""

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Literal
from urllib.parse import quote

from reglens.config import Settings
from reglens.db import repository as repo
from reglens.db.records import AmendmentRow
from reglens.errors import StorageError
from reglens.generate import DISCLAIMER, Generation, render
from reglens.models import check_allowed_url
from reglens.retrieve import Hit

logger = logging.getLogger(__name__)

TextOrigin = Literal["database", "index"]
NOT_STATED = "not stated in the indexed source"
SUMMARY_HEADING = "AI summary (an interpretation of the source text below, not the regulation):"
SOURCES_HEADING = "Source text (verbatim from the indexed RBI document):"
CUT_MARK = "[...] (cut; see the source)"
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


@dataclass(frozen=True)
class SourceView:
    """One cited paragraph as stored, with the dates the source itself states."""

    doc_id: str
    para_id: str
    url: str
    version_date: date | None
    text: str
    text_origin: TextOrigin
    truncated: bool = False
    title: str | None = None
    doc_type: str | None = None
    ref: str | None = None
    publication_date: date | None = None
    registry_effective_date: date | None = None
    amendments: tuple[AmendmentRow, ...] = field(default_factory=tuple)
    # the date the answer applies to (as-of date, else the day it was asked): a stated
    # effective date after it is labelled "not yet in force"
    reference_date: date | None = None

    @property
    def effective_dates(self) -> list[tuple[date, str]]:
        """Effective dates stated in the source, each with where it was stated."""
        stated: list[tuple[date, str]] = []
        if self.registry_effective_date:
            stated.append((self.registry_effective_date, "registry"))
        for a in self.amendments:
            if a.effective_date:
                stated.append((a.effective_date, f"amendment footnote {a.footnote_id}"))
        return stated

    @property
    def kind(self) -> str:
        """Document type and reference, e.g. "master direction, DOR.X.1" ("" when unknown)."""
        doc_type = self.doc_type.replace("_", " ") if self.doc_type else None
        return ", ".join(x for x in (doc_type, self.ref) if x)

    @property
    def effective_text(self) -> str:
        ref = self.reference_date

        def one(d: date, where: str) -> str:
            pending = ref is not None and d > ref
            return f"{d} ({where}" + (f"; not yet in force on {ref})" if pending else ")")

        return "; ".join(one(d, w) for d, w in self.effective_dates) or NOT_STATED

    @property
    def not_yet_in_force(self) -> bool:
        ref = self.reference_date
        return ref is not None and any(d > ref for d, _ in self.effective_dates)


def safe_url(url: str) -> str | None:
    """The URL percent-encoded for display when it is plain https on an RBI host, else None."""
    try:
        check_allowed_url(url)
    except ValueError:
        return None
    return quote(url, safe=":/?=&%#.-_~")


def footnote_line(a: AmendmentRow) -> str:
    dated = f"dated {a.instrument_date}" if a.instrument_date else None
    by = " ".join(x for x in (a.instrument, dated) if x)
    return f"Footnote {a.footnote_id}: {a.action}" + (f" by {by}" if by else "")


def _squash(text: str) -> str:
    return " ".join(text.split())


def _parts(hits: list[Hit], doc_id: str, para_id: str) -> list[str]:
    chunks = sorted(
        (h.chunk for h in hits if (h.chunk.doc_id, h.chunk.para_id) == (doc_id, para_id)),
        key=lambda c: c.part,
    )
    return [c.text for c in chunks]


def _cut(text: str, limit: int) -> tuple[str, bool]:
    """Cut at the last whitespace before the limit (never mid-word)."""
    if len(text) <= limit:
        return text, False
    head = text[:limit]
    space = head.rfind(" ")
    return (head[:space] if space > limit // 2 else head).rstrip(), True


def cited_sources(
    conn: repo.Connection | None,
    settings: Settings,
    gen: Generation,
    reference_date: date | None = None,
) -> list[SourceView]:
    """A SourceView per distinct citation of the answer, in citation order. Never raises on
    storage problems (unreadable or corrupt rows): the retrieved index text is used instead."""
    views: list[SourceView] = []
    seen: set[tuple[str, str]] = set()
    for c in gen.answer.citations:
        if (c.doc_id, c.para_id) in seen:
            continue
        seen.add((c.doc_id, c.para_id))
        version_date = gen.version_dates.get(c.doc_id)
        parts = _parts(gen.hits, c.doc_id, c.para_id)
        view = None
        try:
            view = _stored(conn, settings, c.doc_id, c.para_id, c.url, version_date, parts)
        except (StorageError, ValueError) as exc:  # ValueError: a corrupt stored value
            logger.warning(
                "%s §%s: source lookup failed (%s)", c.doc_id, c.para_id, type(exc).__name__
            )
        if view is None:
            text, cut = _cut(" ".join(parts), settings.source_text_max_chars)
            view = SourceView(c.doc_id, c.para_id, c.url, version_date, text, "index", cut)
        views.append(replace(view, reference_date=reference_date))
    return views


def _stored(
    conn: repo.Connection | None,
    settings: Settings,
    doc_id: str,
    para_id: str,
    url: str,
    version_date: date | None,
    parts: list[str],
) -> SourceView | None:
    """The paragraph as stored for the exact indexed version, or None when it cannot be
    matched unambiguously to the retrieved text."""
    if conn is None or version_date is None or not parts:
        return None
    versions = repo.list_versions_on(conn, doc_id, version_date)
    if len(versions) != 1:
        if versions:
            logger.warning(
                "%s: %d versions dated %s; none chosen", doc_id, len(versions), version_date
            )
        return None
    version = versions[0]
    para = repo.get_paragraph(conn, version.version_id, para_id)
    if para is None or not para.text:
        return None
    stored = _squash(para.text)
    if any(_squash(part) not in stored for part in parts):
        logger.warning("%s §%s: stored text differs from the indexed text", doc_id, para_id)
        return None
    doc = repo.get_document(conn, doc_id)
    text, cut = _cut(para.text, settings.source_text_max_chars)
    return SourceView(
        doc_id=doc_id,
        para_id=para_id,
        url=url,
        version_date=version_date,
        text=text,
        text_origin="database",
        truncated=cut,
        title=doc.title if doc else None,
        doc_type=doc.doc_type if doc else None,
        ref=doc.ref if doc else None,
        publication_date=version.publication_date,
        registry_effective_date=version.effective_date,
        amendments=tuple(repo.paragraph_amendments(conn, para.para_pk)),
    )


def _plain(text: str) -> str:
    """Terminal-safe: no control characters (stored text is untrusted)."""
    return _CONTROL.sub(" ", text)


def _source_lines(v: SourceView) -> list[str]:
    head = f"[{v.doc_id} §{v.para_id}]"
    if v.title:
        head += f" {v.title}" + (f" ({v.kind})" if v.kind else "")
    published = v.publication_date or NOT_STATED
    lines = [
        head,
        f"  version {v.version_date or 'unknown'} | published {published} | "
        f"effective {v.effective_text}",
    ]
    lines.extend(f"  {footnote_line(a)}" for a in v.amendments)
    origin = "" if v.text_origin == "database" else " (retrieved index text; may be partial)"
    lines.append(f'  "{v.text}' + (f' {CUT_MARK}"' if v.truncated else '"') + origin)
    lines.append(f"  {safe_url(v.url) or '(source URL not shown: not an RBI https URL)'}")
    return [_plain(x) for x in lines]


def render_answer(gen: Generation, sources: list[SourceView]) -> str:
    """Plain text: AI summary, then the verbatim source text with dates, then the disclaimer.
    A refusal has no summary and no source text."""
    if gen.answer.refused or not sources:
        return render(gen)
    lines = [SUMMARY_HEADING, _plain(gen.answer.text), "", SOURCES_HEADING]
    for v in sources:
        lines.extend(_source_lines(v))
    lines.append(f"{DISCLAIMER}.")
    return "\n".join(lines)


__all__ = ["SourceView", "cited_sources", "footnote_line", "render_answer", "safe_url"]
