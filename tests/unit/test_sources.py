"""Tests for reglens.sources (sources.yaml loading and validation)."""

from pathlib import Path

import pytest

from reglens.config import PROJECT_ROOT, get_settings
from reglens.errors import SourceConfigError
from reglens.sources import load_sources, update_sha256

VALID = """\
documents:
  - doc_id: KYC
    title: Reserve Bank of India (Commercial Banks - Know Your Customer) Directions, 2025
    ref: RBI/DOR/2025-26/169
    url: https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13141
    pdf_url: https://rbidocs.rbi.org.in/rdocs/notification/PDFs/169MD.PDF
    format: html
    issue_date: 2025-11-28
    last_amended: 2026-11-27
  - doc_id: CB_CREDIT
    title: Credit Facilities
    url: https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13156
    format: html
    issue_date: 2025-11-28
    last_amended: 2026-10-01
    scope_chapter: III
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "sources.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_valid(tmp_path: Path) -> None:
    docs = load_sources(_write(tmp_path, VALID))
    assert [d.doc_id for d in docs] == ["KYC", "CB_CREDIT"]
    assert docs[0].sha256 is None
    assert docs[1].scope_chapter == "III"
    assert str(docs[0].issue_date) == "2025-11-28"


def test_committed_sources_file_is_valid() -> None:
    assert get_settings().sources_file == PROJECT_ROOT / "data" / "sources.yaml"
    docs = load_sources(PROJECT_ROOT / "data" / "sources.yaml")
    assert {d.doc_id for d in docs} == {"KYC", "CB_CREDIT", "CIC"}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13141", "https://evil.example/x"),
        ("https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13141", "http://rbi.org.in/x"),
        ("doc_id: KYC", "doc_id: kyc bad"),
        (
            "format: html\n    issue_date: 2025-11-28\n    last_amended: 2026-11-27",
            "format: docx\n    issue_date: 2025-11-28\n    last_amended: 2026-11-27",
        ),
        ("last_amended: 2026-11-27", "last_amended: 2024-01-01"),
    ],
    ids=["foreign-host", "plain-http", "bad-doc-id", "bad-format", "amended-before-issue"],
)
def test_invalid_rejected(tmp_path: Path, old: str, new: str) -> None:
    with pytest.raises(SourceConfigError):
        load_sources(_write(tmp_path, VALID.replace(old, new, 1)))


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pw@rbi.org.in/x",
        "https://rbi.org.in:8443/x",
        "https://rbi.org.in.evil.com/x",
        "https://evilrbi.org.in/x",
    ],
)
def test_url_tricks_rejected(tmp_path: Path, url: str) -> None:
    text = VALID.replace("https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13141", url, 1)
    with pytest.raises(SourceConfigError):
        load_sources(_write(tmp_path, text))


def test_unknown_field_rejected(tmp_path: Path) -> None:
    with pytest.raises(SourceConfigError):
        load_sources(_write(tmp_path, VALID.replace("format: html", "format: html\n    x: 1", 1)))


def test_duplicate_doc_id_rejected(tmp_path: Path) -> None:
    with pytest.raises(SourceConfigError, match="duplicate"):
        load_sources(_write(tmp_path, VALID.replace("doc_id: CB_CREDIT", "doc_id: KYC")))


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(SourceConfigError, match="not found"):
        load_sources(tmp_path / "nope.yaml")


def test_malformed_yaml(tmp_path: Path) -> None:
    with pytest.raises(SourceConfigError):
        load_sources(_write(tmp_path, "documents: [unclosed"))


def test_update_sha256_round_trip(tmp_path: Path) -> None:
    path = _write(tmp_path, "# keep me\n" + VALID)
    digest = "a" * 64
    update_sha256(path, "CB_CREDIT", digest)
    docs = {d.doc_id: d for d in load_sources(path)}
    assert docs["CB_CREDIT"].sha256 == digest
    assert docs["KYC"].sha256 is None
    assert path.read_text(encoding="utf-8").startswith("# keep me")


def test_update_sha256_rejects_bad_digest(tmp_path: Path) -> None:
    with pytest.raises(SourceConfigError, match="sha256"):
        update_sha256(_write(tmp_path, VALID), "KYC", "not-a-hash")


def test_update_sha256_unknown_doc(tmp_path: Path) -> None:
    with pytest.raises(SourceConfigError, match="unknown"):
        update_sha256(_write(tmp_path, VALID), "NOPE", "b" * 64)
