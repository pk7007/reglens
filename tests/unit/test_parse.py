"""Tests for reglens.parse against a saved synthetic RBI-style HTML fixture (no network)."""

import json
from datetime import date
from pathlib import Path

import pytest

from reglens.errors import ParseError
from reglens.models import SourceDoc
from reglens.parse import parse_document, parse_html, write_jsonl

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "rbi_sample.html"


def _doc(scope: str | None = None) -> SourceDoc:
    return SourceDoc(
        doc_id="SAMPLE",
        title="Sample Directions",
        url="https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=1",
        format="html",
        issue_date=date(2025, 11, 28),
        last_amended=date(2026, 7, 1),
        scope_chapter=scope,
    )


@pytest.fixture(scope="module")
def result():
    return parse_html(FIXTURE.read_bytes(), _doc())


@pytest.fixture(scope="module")
def paras(result):
    return {p.para_id: p for p in result.paragraphs}


def test_paragraph_ids_follow_numbering(paras) -> None:
    for pid in [
        "1",
        "2",
        "3",
        "3(1)",
        "3(1)(i)",
        "3(1)(ii)",
        "3(1)(ii)(a)",
        "3(1)(ii)(b)",
        "3(1)(iia)",
        "3(2)",
        "4",
        "4(1)",
        "4(1)(h)",
        "4(1)(i)",
        "4(2)",
        "4A",
        "5",
    ]:
        assert pid in paras, pid


def test_heading_styled_paragraph_number(paras) -> None:
    assert paras["6"].text == "6. Heading-styled paragraph title"
    assert paras["6(1)"].heading_path[-1] == "6. Heading-styled paragraph title"
    assert "6(2)" in paras


def test_restarted_list_nests(paras) -> None:
    assert paras["6(1)(ii)(b)(i)"].text == "(i) nested roman under b"
    assert paras["6(1)(ii)(b)(ii)"].text == "(ii) nested roman two"
    assert "6(1)(i)" in paras and "6(1)(i)#2" not in paras


def test_letter_i_after_h_is_alpha(paras) -> None:
    assert "letter here" in paras["4(1)(i)"].text
    assert not any(pid.startswith("4(1)(i)(") for pid in paras)


def test_heading_paths(paras) -> None:
    assert paras["1"].heading_path == ["Chapter I – Preliminary", "A. Short Title and Commencement"]
    assert paras["3(1)(ii)(a)"].heading_path == ["Chapter I – Preliminary", "B. Definitions"]
    assert paras["4(1)"].heading_path == [
        "Chapter IIA: Digital Lending",
        "4. Due diligence requirements with respect to LSPs",
    ]
    assert paras["1"].chapter == "I"
    assert paras["4"].chapter == "IIA"
    assert paras["5"].chapter == "III"


def test_introduction_paragraph(paras) -> None:
    intro = [p for p in paras.values() if p.chapter == "INTRO"]
    assert len(intro) == 1
    assert intro[0].para_id == "INTRO-1"
    assert intro[0].heading_path == ["Introduction"]


def test_unnumbered_text_merged_into_previous(paras) -> None:
    assert "Explanation: control includes" in paras["3(1)(ii)(b)"].text


def test_text_after_heading_starts_own_paragraph(paras) -> None:
    assert "Example text" not in paras["4A"].text
    (example,) = [p for p in paras.values() if p.text.startswith("Example text")]
    assert example.para_id == "CHIIA-1"
    assert example.heading_path == ["Chapter IIA: Digital Lending", "Illustrative Examples"]


def test_ordinary_superscript_kept(paras) -> None:
    assert "5 th day" in paras["2"].text
    assert paras["2"].amendment_refs == []


def test_footnote_before_content_does_not_block_text() -> None:
    from reglens.parse import Block, parse_blocks

    blocks = [
        Block("footnote", "1 stray note", anchor="F0", number="0"),
        Block("chapter_head", "Chapter I - Preliminary"),
        Block("text", "1. Text that must still be parsed after a stray early footnote."),
    ]
    result = parse_blocks(blocks, _doc())
    assert [p.para_id for p in result.paragraphs] == ["1"]
    assert result.report.unparsed == 0


def test_chapter_word_in_prose_is_not_a_chapter() -> None:
    from reglens.parse import _chapter_id

    assert _chapter_id("Chapter involving lending") is None
    assert _chapter_id("Chapter XIII A – Capital Markets") == "XIIIA"
    assert _chapter_id("Chapter-I Preliminary") == "I"


def test_instrument_needs_whole_word_vide() -> None:
    from reglens.parse import parse_amendment

    ref = parse_amendment("1", "Inserted to provide clarity for banks.")
    assert ref.instrument is None


def test_table_rows_attached(paras) -> None:
    assert "Category | Limit" in paras["4(2)"].text
    assert "Small | ₹ 10,000" in paras["4(2)"].text


def test_footnote_markers_removed_from_text(paras) -> None:
    assert paras["3(1)(iia)"].text.startswith("(iia) “Debit Hold”")
    assert paras["4(2)"].text.startswith("(2) A bank shall report")


def test_amendment_refs(paras) -> None:
    (ref,) = paras["3(1)(iia)"].amendment_refs
    assert ref.action == "inserted"
    assert ref.effective_date == date(2025, 12, 29)
    assert (
        ref.instrument
        == "Reserve Bank of India (Commercial Banks – Sample) Amendment Directions, 2025"
    )
    assert ref.instrument_date == date(2025, 12, 29)
    assert ref.footnote_id == "1"

    (sub,) = paras["4(2)"].amendment_refs
    assert sub.action == "substituted"
    assert sub.effective_date == date(2026, 10, 1)
    assert sub.instrument and "Governance" in sub.instrument

    (deleted,) = paras["4A"].amendment_refs
    assert deleted.action == "deleted"
    assert deleted.instrument is None
    assert paras["3(1)(iia)"].footnotes[0].startswith("Inserted with effect")


def test_metadata(paras) -> None:
    p = paras["1"]
    assert p.doc_id == "SAMPLE"
    assert p.source_url == "https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=1"
    assert p.version_date == date(2026, 7, 1)


def test_duplicate_id_kept_and_reported(result, paras) -> None:
    assert "5#2" in paras
    assert result.report.duplicate_ids == ["5"]


def test_report_accounts_for_every_block(result) -> None:
    r = result.report
    assert r.blocks_total == (
        r.headings
        + r.numbered
        + r.unnumbered
        + r.merged
        + r.footnotes
        + r.toc_skipped
        + r.front_matter
        + r.out_of_scope
        + r.empty
        + r.unparsed
    )
    assert r.unparsed == 0
    assert r.front_matter == 3  # date, "Previous Versions", title
    assert r.toc_skipped == 1
    assert r.footnotes == 4
    assert r.unreferenced_footnotes == ["9"]
    assert r.unresolved_footnote_refs == []
    assert r.paragraphs == len(result.paragraphs)


def test_navigation_and_footer_ignored(result) -> None:
    text = " ".join(p.text for p in result.paragraphs)
    assert "Navigation" not in text
    assert "Footer" not in text


def test_scope_chapter_filters(paras) -> None:
    scoped = parse_html(FIXTURE.read_bytes(), _doc(scope="IIA"))
    ids = {p.para_id for p in scoped.paragraphs}
    assert ids == {pid for pid, p in paras.items() if p.chapter == "IIA"}
    assert scoped.report.out_of_scope > 0
    assert scoped.report.paragraphs == len(ids)


def test_unknown_scope_chapter_raises() -> None:
    with pytest.raises(ParseError, match="chapter"):
        parse_html(FIXTURE.read_bytes(), _doc(scope="XX"))


def test_no_content_raises() -> None:
    with pytest.raises(ParseError):
        parse_html(b"<html><body><p>nothing here</p></body></html>", _doc())


def test_write_jsonl_round_trip(result, tmp_path: Path) -> None:
    out = tmp_path / "SAMPLE.jsonl"
    write_jsonl(result.paragraphs, out)
    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(result.paragraphs)
    first = json.loads(lines[0])
    assert {"doc_id", "para_id", "heading_path", "text", "amendment_refs", "version_date"} <= set(
        first
    )


def test_parse_document_reads_raw_and_writes(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    (raw_dir / "SAMPLE.html").write_bytes(FIXTURE.read_bytes())
    out_dir = tmp_path / "processed"
    result = parse_document(_doc(), raw_dir, out_dir)
    assert (out_dir / "SAMPLE.jsonl").is_file()
    assert result.report.paragraphs > 10


def test_parse_document_missing_raw(tmp_path: Path) -> None:
    with pytest.raises(ParseError, match="not fetched"):
        parse_document(_doc(), tmp_path, tmp_path / "out")


def _pdf(lines: list[str]) -> bytes:
    import pymupdf

    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for i, line in enumerate(lines):
            page.insert_text((72, 72 + 40 * i), line)
        return pdf.tobytes()


def test_parse_pdf_fallback(tmp_path: Path) -> None:
    from reglens.parse import parse_pdf

    raw = _pdf(
        [
            "Chapter I - Preliminary",
            "A. Short Title",
            "1. These Directions apply.",
            "(1) A bank shall comply.",
        ]
    )
    result = parse_pdf(raw, _doc())
    ids = [p.para_id for p in result.paragraphs]
    assert ids == ["1", "1(1)"]
    assert result.paragraphs[1].heading_path == ["Chapter I - Preliminary", "A. Short Title"]

    (tmp_path / "SAMPLE.pdf").write_bytes(raw)
    assert parse_document(_doc(), tmp_path, tmp_path / "out").report.paragraphs == 2


@pytest.mark.parametrize("raw", [b"%PDF-broken", None])
def test_parse_pdf_rejects_bad_input(raw: bytes | None) -> None:
    from reglens.parse import parse_pdf

    data = raw if raw is not None else _pdf(["no chapters here"])
    with pytest.raises(ParseError):
        parse_pdf(data, _doc())


def test_unusual_labels_do_not_crash() -> None:
    from reglens.parse import Block, parse_blocks

    blocks = [
        Block("chapter_head", "Chapter I - Preliminary"),
        Block(
            "text", "1. Title text that is long enough to be a normal paragraph of the document."
        ),
        Block("text", "(1) first"),
        Block("text", "(ii) roman two"),
        Block("text", "(see) an odd label after a roman level"),
        Block("text", "(ab) another odd label"),
        Block("text", "(iii) roman three"),
    ]
    ids = [p.para_id for p in parse_blocks(blocks, _doc()).paragraphs]
    assert "1(1)(ii)(see)" in ids
    assert ids[-1] == "1(1)(iii)"


def test_roman_value() -> None:
    from reglens.parse import _roman_value

    assert [_roman_value(t) for t in ("i", "iv", "ix", "xiv", "via")] == [1, 4, 9, 14, 6]
    assert _roman_value("see") == -1
    assert _roman_value("ab") == -1
