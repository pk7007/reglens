"""Tests for the version store: several versions, as-of queries, and version diffs."""

from datetime import date

import pytest

from reglens import versions
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.errors import StorageError
from reglens.models import Paragraph, SourceDoc

DOC = SourceDoc(
    doc_id="KYC",
    title="Master Direction KYC",
    url="https://rbi.org.in/x",
    format="html",
    issue_date=date(2016, 2, 25),
    last_amended=date(2025, 6, 12),
)


def _p(pid: str, text: str, seq: int, vd: date) -> Paragraph:
    return Paragraph(
        doc_id="KYC",
        para_id=pid,
        seq=seq,
        heading_path=["Ch"],
        text=text,
        source_url="https://rbi.org.in/x",
        version_date=vd,
    )


V1, V2 = date(2023, 1, 1), date(2025, 6, 12)
OLD = [
    _p("1", "Records shall be preserved for at least five years.", 0, V1),
    _p("2", "The bank shall not open benami accounts.", 1, V1),
]
NEW = [
    _p("1", "Records shall be preserved for at least ten years.", 0, V2),
    _p("3", "Banks shall report cyber incidents within six hours of detection.", 1, V2),
]


@pytest.fixture
def env(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    conn = repo.connect(":memory:")
    repo.migrate(conn)
    yield settings, conn
    conn.close()


def test_versions_as_of_and_current(env) -> None:
    settings, conn = env
    v2 = versions.register_version(
        conn, settings, DOC, NEW, version_date=V2, content_sha256="b" * 64
    )
    v1 = versions.register_version(
        conn, settings, DOC, OLD, version_date=V1, content_sha256="a" * 64
    )
    assert repo.get_current_version(conn, "KYC").version_id == v2  # older load does not win
    assert repo.get_version_as_of(conn, "KYC", date(2024, 1, 1)).version_id == v1
    assert repo.get_version_as_of(conn, "KYC", date(2022, 1, 1)) is None
    vd, paras = versions.paragraphs_as_of(conn, settings, "KYC", date(2025, 12, 1))
    assert vd == V2 and [p.para_id for p in paras] == ["1", "3"]
    with pytest.raises(StorageError):
        versions.paragraphs_as_of(conn, settings, "KYC", date(2000, 1, 1))


def test_register_is_idempotent(env, caplog) -> None:
    caplog.set_level("INFO")
    settings, conn = env
    a = versions.register_version(
        conn, settings, DOC, OLD, version_date=V1, content_sha256="a" * 64
    )
    b = versions.register_version(
        conn, settings, DOC, OLD, version_date=V1, content_sha256="a" * 64
    )
    assert a == b and repo.count_rows(conn, "paragraphs") == 2
    assert "already stored" in caplog.text


def test_diff_between_dates(env) -> None:
    settings, conn = env
    versions.register_version(conn, settings, DOC, OLD, version_date=V1, content_sha256="a" * 64)
    versions.register_version(conn, settings, DOC, NEW, version_date=V2, content_sha256="b" * 64)
    old_d, new_d, result = versions.diff(conn, settings, "KYC", V1, V2)
    assert (old_d, new_d) == (V1, V2)
    assert [(a.kind, a.old_ids, a.new_ids) for a in result] == [
        ("modified", ("1",), ("1",)),
        ("removed", ("2",), ()),
        ("added", (), ("3",)),
    ]


def test_foreign_paragraphs_rejected(env) -> None:
    settings, conn = env
    bad = [OLD[0].model_copy(update={"doc_id": "CIC"})]
    with pytest.raises(StorageError):
        versions.register_version(
            conn, settings, DOC, bad, version_date=V1, content_sha256="a" * 64
        )


def test_diff_rejects_reversed_dates(env) -> None:
    settings, conn = env
    with pytest.raises(StorageError, match="after"):
        versions.diff(conn, settings, "KYC", V2, V1)
