"""P4: as-of Q&A over several stored versions, and future-effective labelling.

All documents, versions and dates here are SYNTHETIC fixtures (not real RBI text).
"""

import uuid
from datetime import date
from types import SimpleNamespace

import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding, Embeddings
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from pydantic import SecretStr

from reglens import service
from reglens.chunk import Chunk, chunk_paragraphs
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.db.records import AmendmentRow
from reglens.models import Paragraph
from reglens.present import SourceView
from reglens.retrieve import HybridIndex

OLD, NEW = date(2023, 4, 1), date(2025, 6, 12)
TODAY = date(2026, 12, 4)


class CountingEmbeddings(Embeddings):
    def __init__(self) -> None:
        self.inner = DeterministicFakeEmbedding(size=16)
        self.queries: list[str] = []

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self.inner.embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        self.queries.append(text)
        return self.inner.embed_query(text)


def _para(doc: str, pid: str, text: str, version: date) -> Paragraph:
    return Paragraph(
        doc_id=doc,
        para_id=pid,
        seq=0,
        heading_path=["Synthetic"],
        text=text,
        source_url="https://rbi.org.in/synthetic",
        version_date=version,
    )


def _chunks(paras: list[Paragraph], suffix: str = "") -> list[Chunk]:
    return [
        c.model_copy(update={"chunk_id": c.chunk_id + suffix})
        for c in chunk_paragraphs(paras, 1500)
    ]


CHUNKS = (
    _chunks(
        [_para("KYC", "38", "Periodic updation of KYC every two years (synthetic old).", OLD)],
        f"@{OLD}",
    )
    + _chunks([_para("KYC", "38", "Periodic updation of KYC every year (synthetic new).", NEW)])
    + _chunks([_para("CIC", "1", "Credit information companies report data monthly.", NEW)])
)


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        question_hash_key=SecretStr("k" * 40),
        refusal_threshold=0.0,
        candidate_k=5,
    )


def _index(settings: Settings, emb: Embeddings | None = None) -> HybridIndex:
    idx = HybridIndex(
        settings,
        CHUNKS,
        emb or DeterministicFakeEmbedding(size=16),
        persist=False,
        collection_name=f"t{uuid.uuid4().hex[:12]}",
    )
    idx.sync()
    return idx


def _texts(result) -> set[str]:
    return {h.chunk.text for h in result.hits}


def test_default_search_uses_only_the_latest_version(settings) -> None:
    result = _index(settings).search("periodic updation of KYC")
    assert all("synthetic old" not in t for t in _texts(result))
    assert result.versions == {"KYC": NEW, "CIC": NEW} and result.not_in_force == ()


@pytest.mark.parametrize("mode", ["rrf", "vector", "bm25"])
def test_as_of_searches_the_version_in_force(settings, mode) -> None:
    result = _index(settings).search("periodic updation of KYC", mode=mode, as_of=date(2024, 1, 1))
    assert {h.chunk.version_date for h in result.hits} == {OLD}
    assert result.versions == {"KYC": OLD} and result.not_in_force == ("CIC",)
    exact = _index(settings).search("periodic updation", mode=mode, as_of=NEW)
    assert {h.chunk.version_date for h in exact.hits} == {NEW}  # effective on its own date


def test_nothing_in_force_makes_no_model_call(settings) -> None:
    emb = CountingEmbeddings()
    idx = _index(settings, emb)
    emb.queries.clear()
    result = idx.search("periodic updation", as_of=date(2020, 1, 1))
    assert result.hits == [] and result.max_relevance == 0.0 and emb.queries == []
    assert result.not_in_force == ("CIC", "KYC")


def test_ensemble_falls_back_to_rrf_when_versions_are_filtered(settings) -> None:
    idx = _index(settings)
    for as_of in (None, date(2024, 1, 1)):  # a multi-version index filters even by default
        result = idx.search("periodic updation", mode="ensemble", as_of=as_of)
        assert result.mode == "rrf"
        assert {h.chunk.version_date for h in result.hits} == {OLD if as_of else NEW}


@pytest.mark.parametrize("mode", ["vector", "bm25", "rrf"])
def test_default_search_never_returns_old_versions_in_any_mode(settings, mode) -> None:
    result = _index(settings).search("periodic updation of KYC synthetic old", mode=mode)
    assert result.hits and all(h.chunk.version_date == NEW for h in result.hits)


def test_many_near_duplicate_versions_do_not_starve_the_in_force_one(settings) -> None:
    text = "Periodic updation of KYC every two years (synthetic)."
    dates = [date(2010 + n, 1, 1) for n in range(8)]
    chunks = [
        c
        for n, d in enumerate(dates)
        for c in _chunks(
            [_para("KYC", str(p), f"{text} clause {p}", d) for p in range(4)],
            "" if n == len(dates) - 1 else f"@{d}",
        )
    ]
    idx = HybridIndex(
        settings.model_copy(update={"candidate_k": 2}),
        chunks,
        DeterministicFakeEmbedding(size=16),
        persist=False,
        collection_name=f"t{uuid.uuid4().hex[:12]}",
    )
    idx.sync()
    result = idx.search(text, mode="vector", as_of=date(2012, 6, 1))
    assert len(result.hits) == 2 and {h.chunk.version_date for h in result.hits} == {dates[2]}


def _fake(text: str) -> GenericFakeChatModel:
    usage = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
    return GenericFakeChatModel(messages=iter([AIMessage(content=text, usage_metadata=usage)]))


def test_ask_as_of_logs_the_date_and_the_cited_version(settings) -> None:
    conn = repo.connect(":memory:")
    repo.migrate(conn)
    result = service.ask(
        settings,
        "how often is periodic updation of KYC?",
        _index(settings),
        _fake("Every two years [KYC §38]."),
        None,
        conn,
        as_of=date(2024, 1, 1),
        today=TODAY,
    )
    assert not result.answer.refused and result.query_id
    assert result.scope.startswith(
        "As of 2024-01-01: searched KYC version 2023-04-01 (version dates"
    )
    assert "no stored version in force: CIC" in result.scope
    assert result.render().startswith("As of 2024-01-01")
    row = repo.get_query(conn, result.query_id)
    assert row is not None and row.as_of_date == date(2024, 1, 1)
    (cit,) = repo.list_citations(conn, result.query_id)
    assert (cit.para_id, cit.version_date) == ("38", OLD)


def test_ask_rejects_a_future_as_of_and_current_answers_log_no_date(settings) -> None:
    conn = repo.connect(":memory:")
    repo.migrate(conn)
    idx = _index(settings)
    with pytest.raises(ValueError, match="future"):
        service.ask(
            settings,
            "periodic updation of KYC?",
            idx,
            _fake("x"),
            None,
            conn,
            as_of=date(2027, 1, 1),
            today=TODAY,
        )
    assert repo.count_rows(conn, "queries") == 0  # refused before any work or logging
    result = service.ask(
        settings, "periodic updation of KYC?", idx, _fake("Yearly [KYC §38]."), None, conn
    )
    assert result.scope == ""
    row = repo.get_query(conn, result.query_id or "")
    assert row is not None and row.as_of_date is None
    (cit,) = repo.list_citations(conn, result.query_id or "")
    assert cit.version_date == NEW


def test_future_effective_dates_are_labelled() -> None:
    footnote = AmendmentRow(
        para_id="38",
        footnote_id="3",
        action="substituted",
        instrument=None,
        instrument_date=None,
        effective_date=date(2027, 4, 1),
        footnote_text="Substituted, effective April 1, 2027 (synthetic).",
    )
    view = SourceView(
        "KYC",
        "38",
        "https://rbi.org.in/x",
        NEW,
        "text",
        "database",
        amendments=(footnote,),
        reference_date=TODAY,
    )
    assert view.not_yet_in_force
    assert (
        "2027-04-01 (amendment footnote 3; not yet in force on 2026-12-04)" in view.effective_text
    )
    past = SourceView("KYC", "38", "u", NEW, "t", "database", amendments=(footnote,))
    assert not past.not_yet_in_force and "not yet" not in past.effective_text


def test_collect_chunks_adds_older_versions_with_suffixed_ids(settings, monkeypatch) -> None:
    from reglens.versions import snapshot_path

    settings = settings.model_copy(update={"data_dir": settings.data_dir})
    settings.sources_file.write_text(
        "documents:\n- doc_id: KYC\n  title: KYC (synthetic)\n"
        "  url: https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=1\n  format: html\n"
        "  issue_date: 2023-04-01\n  last_amended: 2025-06-12\n",
        encoding="utf-8",
    )
    current = _para("KYC", "38", "Yearly (synthetic new).", NEW)
    old = _para("KYC", "38", "Two years (synthetic old).", OLD)
    settings.processed_data_dir.mkdir(parents=True, exist_ok=True)
    (settings.processed_data_dir / "KYC.jsonl").write_text(
        current.model_dump_json() + "\n", encoding="utf-8"
    )
    snap = snapshot_path(settings, "KYC", OLD)
    snap.parent.mkdir(parents=True)
    snap.write_text(old.model_dump_json() + "\n", encoding="utf-8")
    missing_snapshot = date(2024, 1, 1)
    settings.db_path.write_bytes(b"")  # a database exists; its rows are faked below
    versions = [SimpleNamespace(version_date=d) for d in (OLD, missing_snapshot, NEW)]
    monkeypatch.setattr(repo, "connect_readonly", lambda _p: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(repo, "list_versions", lambda _c, _d: versions)

    chunks, paragraphs = service.collect_chunks(settings)
    ids = {c.chunk_id: c.version_date for c in chunks}
    assert ids == {"KYC:38:0": NEW, f"KYC:38:0@{OLD}": OLD}  # missing snapshot skipped
    assert paragraphs == {"KYC": 1}
    off = settings.model_copy(update={"index_all_versions": False})
    assert [c.chunk_id for c in service.collect_chunks(off)[0]] == ["KYC:38:0"]


def test_migration_6_adds_as_of_columns_to_an_existing_database(tmp_path) -> None:
    conn = repo.connect(tmp_path / "v5.db")
    repo.migrate(conn, target=5)
    assert repo.migrate(conn) == 1 and repo.schema_version(conn) == repo.latest_migration()
    conn.close()
