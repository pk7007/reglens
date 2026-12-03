"""Structure-aware parser: RBI Master Direction HTML (or PDF fallback) to paragraph records.

Pipeline: raw bytes -> ordered blocks (heading / text / table / footnote) -> numbering state
machine -> Paragraph records with para_id such as ``3(1)(ii)(a)``, heading_path, footnotes and
amendment_refs. Every block is counted in a ParseReport so nothing is dropped silently.
Document text is untrusted data: it is only stored, never executed or interpreted.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field

from reglens.errors import ParseError
from reglens.models import AmendmentAction, AmendmentRef, Paragraph, SourceDoc
from reglens.sources import atomic_write_bytes

logger = logging.getLogger(__name__)

BlockKind = Literal["chapter_head", "head", "text", "table", "footnote", "toc"]

_WS = re.compile(r"\s+")
_CHAPTER = re.compile(r"^(?i:chapter)\s*[-–—]?\s*([IVXL]+)(\s*A)?\b")
_TOP = re.compile(r"^(\d{1,3}[A-Z]?)\.(?:\s|$)")
_PAREN = re.compile(r"^\(([0-9]{1,3}[A-Z]?|[a-z]{1,5})\)(?:\s|$)")
_ROMAN = re.compile(r"^(x{0,3})(ix|iv|v?i{0,3})([a-z])?$")
_LETTER = re.compile(r"^([a-z])\1?$")
_DATE = r"[A-Z][a-z]+ \d{1,2}, \d{4}"
_ACTION = re.compile(r"^(inserted|substituted|deleted|amended|added|renumbered)\b", re.I)
_EFFECTIVE = re.compile(rf"(?:with effect from|w\.e\.f\.?)\s+({_DATE})", re.I)
_INSTRUMENT = re.compile(
    rf"\b(?:vide|consequent to)\s+(?P<inst>.+?)(?:,?\s+dated\s+(?P<date>{_DATE}))?\s*\.?\s*$", re.I
)
_TITLE_MAX = 120
# Safety caps on untrusted input (security constants, deliberately not user-configurable).
MAX_PDF_PAGES = 1000
MAX_FOOTNOTE_CHARS = 2000
MAX_UNPARSED_SAMPLES = 20


@dataclass
class Block:
    kind: BlockKind
    text: str
    refs: list[str] = field(default_factory=list)  # footnote anchors/numbers referenced
    anchor: str | None = None  # footnote anchor id
    number: str | None = None  # footnote number


class ParseReport(BaseModel):
    doc_id: str
    blocks_total: int = 0
    front_matter: int = 0
    toc_skipped: int = 0
    headings: int = 0
    numbered: int = 0
    unnumbered: int = 0
    merged: int = 0
    footnotes: int = 0
    out_of_scope: int = 0
    empty: int = 0
    unparsed: int = 0
    paragraphs: int = 0
    duplicate_ids: list[str] = Field(default_factory=list)
    unreferenced_footnotes: list[str] = Field(default_factory=list)
    unresolved_footnote_refs: list[str] = Field(default_factory=list)
    unparsed_samples: list[str] = Field(default_factory=list)
    chapters: list[str] = Field(default_factory=list)


class ParseResult(BaseModel):
    paragraphs: list[Paragraph]
    report: ParseReport


def _clean(text: str) -> str:
    return _WS.sub(" ", text.replace("\xa0", " ")).strip()


# ---------------------------------------------------------------- HTML -> blocks


def _content_root(soup: BeautifulSoup) -> Tag:
    first_head = soup.find("p", class_="head")
    root = first_head.find_parent("td") if isinstance(first_head, Tag) else None
    if not isinstance(root, Tag):
        raise ParseError("no RBI content area found (no <p class='head'> inside a table cell)")
    return root


def _pop_refs(el: Tag) -> list[str]:
    """Remove footnote <sup> markers from el and return what they pointed to."""
    refs: list[str] = []
    for sup in el.find_all("sup"):
        link = sup.find("a", href=True)
        href = str(link["href"]) if isinstance(link, Tag) else ""
        if "#" in href:
            refs.append(href.split("#", 1)[1])
        elif sup.get("title"):  # RBI tooltip footnote without an anchor
            refs.append(_clean(sup.get_text()))
        else:
            continue  # ordinary superscript such as "5<sup>th</sup>": keep its text
        sup.decompose()
    return refs


def _footnote_block(el: Tag) -> Block:
    sup = el.find("sup")
    number = _clean(sup.get_text()) if isinstance(sup, Tag) else None
    anchor_el = el.find("a", attrs={"id": True}) or el.find("a", attrs={"name": True})
    anchor = None
    if isinstance(anchor_el, Tag):
        anchor = str(anchor_el.get("id") or anchor_el.get("name"))
    if isinstance(sup, Tag):
        sup.decompose()
    return Block("footnote", _clean(el.get_text(" ")), anchor=anchor, number=number)


def _table_block(el: Tag) -> Block:
    rows = []
    refs = _pop_refs(el)
    for tr in el.find_all("tr"):
        cells = [_clean(c.get_text(" ")) for c in tr.find_all(["td", "th"])]
        if any(cells):
            rows.append(" | ".join(cells))
    first = rows[0] if rows else ""
    kind: BlockKind = "toc" if first.lower().startswith("table of contents") else "table"
    return Block(kind, "\n".join(rows), refs=refs)


def html_blocks(raw: bytes) -> list[Block]:
    """Ordered blocks of the content area of an RBI Master Direction page."""
    soup = BeautifulSoup(raw, "lxml", from_encoding="utf-8")
    root = _content_root(soup)
    blocks: list[Block] = []
    outer_tables = root.find_parents("table")
    for el in root.find_all(["p", "table"]):
        parent_table = el.find_parent("table")
        if parent_table is not None and not any(parent_table is t for t in outer_tables):
            continue  # inside a content table: handled with the table
        if el.name == "table":
            blocks.append(_table_block(el))
            continue
        classes = el.get("class") or []
        if "footnote" in classes:
            blocks.append(_footnote_block(el))
            continue
        refs = _pop_refs(el)
        text = _clean(el.get_text(" "))
        if "head" in classes:
            centred = str(el.get("align", "")).lower() == "center"
            blocks.append(Block("chapter_head" if centred else "head", text, refs=refs))
        else:
            blocks.append(Block("text", text, refs=refs))
    return blocks


# ---------------------------------------------------------------- PDF -> blocks


def pdf_blocks(raw: bytes) -> list[Block]:
    """Best-effort blocks from a PDF (fallback when the HTML page is unavailable)."""
    import pymupdf

    blocks: list[Block] = []
    try:
        with pymupdf.open(stream=raw, filetype="pdf") as pdf:
            if pdf.page_count > MAX_PDF_PAGES:
                raise ParseError(f"PDF has {pdf.page_count} pages (limit {MAX_PDF_PAGES})")
            for page in pdf:
                for item in page.get_text("blocks"):
                    text = _clean(str(item[4]))
                    if not text:
                        continue
                    short = len(text) <= _TITLE_MAX and not text.endswith(".")
                    if short and (_CHAPTER.match(text) or text.lower() == "introduction"):
                        blocks.append(Block("chapter_head", text))
                    elif re.match(r"^[A-Z]\.\s+\S", text) and len(text) <= _TITLE_MAX:
                        blocks.append(Block("head", text))
                    else:
                        blocks.append(Block("text", text))
    except (RuntimeError, ValueError) as exc:
        raise ParseError(f"cannot read PDF: {exc}") from exc
    if not any(b.kind == "chapter_head" for b in blocks):
        raise ParseError("no chapter headings found in PDF")
    return blocks


# ---------------------------------------------------------------- numbering


def _successor(letter: str) -> str:
    return chr(ord(letter[-1]) + 1)


_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10}


def _roman_value(token: str) -> int:
    """Integer value of a lower-case roman label such as 'iv' or 'via'; -1 if not roman."""
    core = _ROMAN.match(token)
    if not core or not (core.group(1) + core.group(2)):
        return -1
    numeral = core.group(1) + core.group(2)
    total = 0
    for i, ch in enumerate(numeral):
        value = _ROMAN_VALUES[ch]
        nxt = _ROMAN_VALUES[numeral[i + 1]] if i + 1 < len(numeral) else 0
        total += -value if value < nxt else value
    return total


def _paren_style(mark: str, stack: list[tuple[str, str]]) -> str:
    """Classify a parenthesised label as 'num', 'roman' or 'alpha', using the current stack."""
    if mark[0].isdigit():
        return "num"
    is_roman = bool(_ROMAN.match(mark)) and mark[0] in "ivx"
    is_letter = bool(_LETTER.match(mark))
    if is_roman and not is_letter:
        return "roman"
    if not is_roman:  # single/double letter, or an unusual label such as "(see)"
        return "alpha"
    last = dict(stack)
    if "alpha" in last and mark == _successor(last["alpha"]):
        return "alpha"
    if "roman" in last and _roman_value(mark) == _roman_value(last["roman"]) + 1:
        return "roman"
    if mark == "i":
        return "roman"
    return "alpha" if "alpha" in last else "roman"


def _label(text: str, stack: list[tuple[str, str]]) -> tuple[str, str] | None:
    """(style, token) if text starts with a paragraph number, else None."""
    if m := _TOP.match(text):
        return "top", m.group(1)
    if m := _PAREN.match(text):
        return _paren_style(m.group(1), stack), m.group(1)
    return None


# Only "(i)" restarts are treated as nested lists (the usual "(a) ... (i)" drafting pattern).
# "(a)"/"(1)" restarts are ambiguous without indentation, so they become reported duplicates.
_LIST_START = {"roman": "i"}


def _push(stack: list[tuple[str, str]], style: str, token: str) -> list[tuple[str, str]]:
    """New numbering stack after a label.

    A label whose style is already open replaces that level, except when it restarts a list
    ("(i)", "(a)", "(1)") below a deeper level: that is a nested list, so it is pushed.
    """
    if style == "top":
        return [("top", token)]
    styles = [s for s, _ in stack]
    if style not in styles:
        return [*stack, (style, token)]
    level = len(styles) - 1 - styles[::-1].index(style)
    restarts = token == _LIST_START.get(style) and stack[level][1] != token
    if restarts and level < len(stack) - 1:
        return [*stack, (style, token)]
    return [*stack[:level], (style, token)]


def _para_id(stack: list[tuple[str, str]]) -> str:
    return "".join(tok if style == "top" else f"({tok})" for style, tok in stack)


# ---------------------------------------------------------------- amendments


def _parse_date(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return datetime.strptime(text, "%B %d, %Y").date()
    except ValueError:
        logger.warning("unparsed date in amendment footnote: %.40s", text)
        return None


def parse_amendment(footnote_id: str, text: str) -> AmendmentRef:
    """Structured amendment info from an RBI footnote such as 'Inserted with effect from ...'."""
    text = text[:MAX_FOOTNOTE_CHARS]
    m = _ACTION.match(text)
    word = m.group(1).lower() if m else ""
    actions: dict[str, AmendmentAction] = {
        "inserted": "inserted",
        "added": "inserted",
        "substituted": "substituted",
        "deleted": "deleted",
        "amended": "amended",
        "renumbered": "renumbered",
    }
    eff = _EFFECTIVE.search(text)
    inst = _INSTRUMENT.search(text)
    return AmendmentRef(
        footnote_id=footnote_id,
        action=actions.get(word, "other"),
        effective_date=_parse_date(eff.group(1) if eff else None),
        instrument=_clean(inst.group("inst")).rstrip(".") if inst else None,
        instrument_date=_parse_date(inst.group("date") if inst else None),
        text=text,
    )


# ---------------------------------------------------------------- blocks -> paragraphs


@dataclass
class _Draft:
    para_id: str
    chapter: str | None
    heading_path: list[str]
    texts: list[str]
    refs: list[str]


@dataclass
class _State:
    chapter: str | None = None
    chapter_head: str | None = None
    section: str | None = None
    para_title: str | None = None
    stack: list[tuple[str, str]] = field(default_factory=list)
    unnumbered_count: int = 0
    started: bool = False
    in_footnotes: bool = False
    heading_since_draft: bool = False

    def path(self) -> list[str]:
        return [h for h in (self.chapter_head, self.section, self.para_title) if h]


def _chapter_id(text: str) -> str | None:
    if text.lower().startswith("introduction"):
        return "INTRO"
    m = _CHAPTER.match(text)
    return (m.group(1).upper() + ("A" if m.group(2) else "")) if m else None


def _handle_heading(block: Block, st: _State, report: ParseReport) -> None:
    chapter = _chapter_id(block.text) if block.kind == "chapter_head" else None
    if chapter:
        st.chapter, st.chapter_head, st.section, st.para_title = chapter, block.text, None, None
        st.stack, st.unnumbered_count = [], 0
        st.in_footnotes = False
        report.chapters.append(chapter)
    else:  # section heading, or a centred non-chapter heading such as "Illustrative Examples"
        st.section, st.para_title = block.text, None
    st.heading_since_draft = True


def _build(
    blocks: list[Block], doc: SourceDoc
) -> tuple[list[_Draft], dict[str, Block], ParseReport]:
    report = ParseReport(doc_id=doc.doc_id, blocks_total=len(blocks))
    st = _State()
    drafts: list[_Draft] = []
    footnotes: dict[str, Block] = {}
    for block in blocks:
        if block.kind == "toc":
            report.toc_skipped += 1
            continue
        if block.kind == "footnote":
            report.footnotes += 1
            st.in_footnotes = st.started
            for key in (block.anchor, block.number):
                if key and key in footnotes and footnotes[key] is not block:
                    logger.warning("%s: footnote key %s defined twice", doc.doc_id, key)
                if key:
                    footnotes[key] = block
            continue
        if block.kind == "head" and st.started and _TOP.match(block.text):
            block = Block("text", block.text, refs=block.refs)  # numbered title styled as heading
        if block.kind in ("chapter_head", "head"):
            if block.kind == "chapter_head" and _chapter_id(block.text):
                st.started = True
            if not st.started:
                report.front_matter += 1
                continue
            if not block.text:
                report.empty += 1
                continue
            report.headings += 1
            _handle_heading(block, st, report)
            continue
        if not st.started:
            report.front_matter += 1
            continue
        if not block.text:
            report.empty += 1
            continue
        if st.in_footnotes:
            report.unparsed += 1
            if len(report.unparsed_samples) < MAX_UNPARSED_SAMPLES:
                report.unparsed_samples.append(block.text[:80])
            logger.warning("%s: text after footnotes not parsed: %.80s", doc.doc_id, block.text)
            continue
        if doc.scope_chapter and st.chapter != doc.scope_chapter:
            report.out_of_scope += 1
            continue
        label = _label(block.text, st.stack) if block.kind == "text" else None
        if label:
            style, token = label
            st.stack = _push(st.stack, style, token)
            if style == "top":
                st.para_title = None
            drafts.append(
                _Draft(_para_id(st.stack), st.chapter, st.path(), [block.text], block.refs)
            )
            if style == "top" and len(block.text) <= _TITLE_MAX and block.text[-1] not in ".:;":
                st.para_title = block.text
            st.heading_since_draft = False
            report.numbered += 1
        elif (
            drafts and st.stack and drafts[-1].chapter == st.chapter and not st.heading_since_draft
        ):
            drafts[-1].texts.append(block.text)
            drafts[-1].refs.extend(block.refs)
            report.merged += 1
        else:
            st.unnumbered_count += 1
            prefix = "INTRO" if st.chapter == "INTRO" else f"CH{st.chapter}"
            pid = f"{prefix}-{st.unnumbered_count}"
            drafts.append(_Draft(pid, st.chapter, st.path(), [block.text], block.refs))
            st.heading_since_draft = False
            report.unnumbered += 1
    return drafts, footnotes, report


def _finalise(
    drafts: list[_Draft], footnotes: dict[str, Block], report: ParseReport, doc: SourceDoc
) -> list[Paragraph]:
    seen: dict[str, int] = {}
    used: set[str] = set()
    paragraphs: list[Paragraph] = []
    for seq, d in enumerate(drafts):
        pid = d.para_id
        if pid in seen:
            seen[pid] += 1
            if pid not in report.duplicate_ids:
                report.duplicate_ids.append(pid)
            logger.warning("%s: duplicate paragraph id %s", doc.doc_id, pid)
            pid = f"{pid}#{seen[pid]}"
        else:
            seen[pid] = 1
        notes: list[str] = []
        refs: list[AmendmentRef] = []
        for ref in dict.fromkeys(d.refs):  # de-duplicate, keep order
            fn = footnotes.get(ref)
            if fn is None:
                report.unresolved_footnote_refs.append(f"{d.para_id}:{ref}")
                continue
            number = fn.number or ref
            used.add(number)
            notes.append(fn.text)
            refs.append(parse_amendment(number, fn.text))
        paragraphs.append(
            Paragraph(
                doc_id=doc.doc_id,
                para_id=pid,
                seq=seq,
                chapter=d.chapter,
                heading_path=d.heading_path,
                text="\n".join(d.texts),
                footnotes=notes,
                amendment_refs=refs,
                source_url=str(doc.url),
                version_date=doc.last_amended,
            )
        )
    numbers = {b.number for b in footnotes.values() if b.number}
    if not doc.scope_chapter:
        report.unreferenced_footnotes = sorted(numbers - used, key=lambda n: (len(n), n))
    report.paragraphs = len(paragraphs)
    return paragraphs


def parse_blocks(blocks: list[Block], doc: SourceDoc) -> ParseResult:
    drafts, footnotes, report = _build(blocks, doc)
    if doc.scope_chapter and doc.scope_chapter not in report.chapters:
        raise ParseError(f"{doc.doc_id}: scope chapter {doc.scope_chapter} not found")
    if not drafts:
        raise ParseError(f"{doc.doc_id}: no paragraphs found")
    paragraphs = _finalise(drafts, footnotes, report, doc)
    for name in ("unparsed", "empty"):
        if getattr(report, name):
            logger.warning("%s: %d %s blocks", doc.doc_id, getattr(report, name), name)
    return ParseResult(paragraphs=paragraphs, report=report)


def parse_html(raw: bytes, doc: SourceDoc) -> ParseResult:
    try:
        blocks = html_blocks(raw)
    except RecursionError as exc:  # pathologically deep markup
        raise ParseError(f"{doc.doc_id}: HTML nesting too deep to parse") from exc
    return parse_blocks(blocks, doc)


def parse_pdf(raw: bytes, doc: SourceDoc) -> ParseResult:
    return parse_blocks(pdf_blocks(raw), doc)


def write_jsonl(paragraphs: list[Paragraph], path: Path) -> None:
    lines = "".join(p.model_dump_json() + "\n" for p in paragraphs)
    atomic_write_bytes(path, lines.encode("utf-8"))


def parse_document(doc: SourceDoc, raw_dir: Path, out_dir: Path) -> ParseResult:
    """Parse data/raw/<doc_id>.html (or .pdf) into <out_dir>/<doc_id>.jsonl plus a report."""
    html, pdf = raw_dir / f"{doc.doc_id}.html", raw_dir / f"{doc.doc_id}.pdf"
    present = [p for p in (html, pdf) if p.is_file()]
    if not present:
        raise ParseError(f"{doc.doc_id}: not fetched (no {html.name} or {pdf.name})")
    # If both exist (e.g. a later fetch fell back to PDF), the most recently fetched one wins.
    source = max(present, key=lambda p: p.stat().st_mtime)
    try:
        raw = source.read_bytes()
    except OSError as exc:
        raise ParseError(f"{doc.doc_id}: cannot read {source.name}: {exc}") from exc
    result = parse_html(raw, doc) if source.suffix == ".html" else parse_pdf(raw, doc)
    report_path = out_dir / f"{doc.doc_id}.report.json"
    try:
        write_jsonl(result.paragraphs, out_dir / f"{doc.doc_id}.jsonl")
        atomic_write_bytes(report_path, json.dumps(result.report.model_dump(), indent=2).encode())
    except OSError as exc:
        raise ParseError(f"{doc.doc_id}: cannot write output: {exc}") from exc
    logger.info("%s: %d paragraphs written", doc.doc_id, result.report.paragraphs)
    return result
