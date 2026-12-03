"""Tests for reglens.chunk: paragraph-preserving chunks that never cross sections."""

from datetime import date

import pytest

from reglens.chunk import chunk_paragraph, chunk_paragraphs, read_paragraphs, split_text
from reglens.errors import ParseError
from reglens.models import Paragraph


def _para(para_id: str, text: str, heading: list[str], seq: int = 0) -> Paragraph:
    return Paragraph(
        doc_id="KYC",
        para_id=para_id,
        seq=seq,
        heading_path=heading,
        text=text,
        source_url="https://rbi.org.in/x",
        version_date=date(2025, 6, 12),
    )


TWO_SECTIONS = [
    _para("37", "Banks shall carry out periodic updation.", ["Chapter VI", "Periodic Updation"], 0),
    _para("38", "Short tail of section one.", ["Chapter VI", "Periodic Updation"], 1),
    _para("39", "Customer due diligence starts here.", ["Chapter VII", "Enhanced CDD"], 2),
]


def test_chunks_never_cross_sections() -> None:
    chunks = chunk_paragraphs(TWO_SECTIONS, max_chars=1500)
    assert [c.para_id for c in chunks] == ["37", "38", "39"]  # short paragraphs never merged
    assert chunks[2].heading_path == ["Chapter VII", "Enhanced CDD"]
    assert "Periodic Updation" not in chunks[2].index_text
    assert chunks[0].index_text.startswith("KYC > Chapter VI > Periodic Updation\n[KYC §37] ")


def test_long_paragraph_splits_at_subclauses() -> None:
    clause = "the regulated entity shall verify the customer record " * 3
    text = f"Banks shall: (a) {clause}; (b) {clause}; (c) {clause}."
    chunks = chunk_paragraph(_para("40", text, ["Ch"]), max_chars=200)
    assert len(chunks) >= 3
    assert all(len(c.text) <= 200 for c in chunks)
    assert {c.para_id for c in chunks} == {"40"}
    assert [c.chunk_id for c in chunks][:2] == ["KYC:40:0", "KYC:40:1"]
    assert chunks[1].text.startswith("(b)")
    assert " ".join(c.text for c in chunks).split() == text.split()  # nothing lost


def test_split_text_falls_back_to_words_and_short_text_is_untouched() -> None:
    assert split_text("  one   two  ", 200) == ["one two"]
    parts = split_text("word " * 100, 50)
    assert all(len(p) <= 50 for p in parts) and " ".join(parts).split() == ["word"] * 100
    assert all(len(p) <= 10 for p in split_text("x" * 35, 10))


def test_content_hash_is_stable_and_text_sensitive() -> None:
    a = chunk_paragraph(TWO_SECTIONS[0], 1500)[0]
    b = chunk_paragraph(TWO_SECTIONS[0], 1500)[0]
    c = chunk_paragraph(TWO_SECTIONS[1], 1500)[0]
    assert a.content_hash == b.content_hash != c.content_hash
    assert a.metadata()["heading_path"] == '["Chapter VI", "Periodic Updation"]'


def test_read_paragraphs_round_trip_and_bad_line(tmp_path) -> None:
    path = tmp_path / "KYC.jsonl"
    path.write_text("".join(p.model_dump_json() + "\n" for p in TWO_SECTIONS), encoding="utf-8")
    assert [p.para_id for p in read_paragraphs(path)] == ["37", "38", "39"]
    path.write_text('{"doc_id": "KYC"}\n', encoding="utf-8")
    with pytest.raises(ParseError, match="KYC.jsonl:1"):
        list(read_paragraphs(path))
    with pytest.raises(ParseError):
        list(read_paragraphs(tmp_path / "missing.jsonl"))
