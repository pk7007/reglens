"""Tests for embeddings cache and hybrid retrieval (fake embeddings, in-memory Chroma)."""

import uuid
from datetime import date

import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding, Embeddings

from reglens.chunk import chunk_paragraphs
from reglens.config import Settings
from reglens.embed import PromptedEmbeddings, cached_embeddings, is_transient, with_retries
from reglens.errors import IndexNotReadyError
from reglens.models import Paragraph
from reglens.retrieve import HybridIndex, load_chunks, rrf, save_chunks, tokenize


class CountingEmbeddings(Embeddings):
    def __init__(self) -> None:
        self.inner = DeterministicFakeEmbedding(size=16)
        self.doc_calls: list[list[str]] = []
        self.query_calls: list[str] = []

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.doc_calls.append(list(texts))
        return self.inner.embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        self.query_calls.append(text)
        return self.inner.embed_query(text)


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(_env_file=None, data_dir=tmp_path, embedding_batch_size=2, candidate_k=5)


def _paras() -> list[Paragraph]:
    texts = {
        "38": "Periodic updation of KYC shall be carried out at least once every two years "
        "for high risk customers.",
        "39": "Video based customer identification process may be used with consent.",
        "40": "Officially valid documents include passport and driving licence.",
        "41": "Beneficial owner identification applies to companies and trusts.",
    }
    return [
        Paragraph(
            doc_id="KYC",
            para_id=pid,
            seq=i,
            heading_path=["Chapter VI"],
            text=text,
            source_url="https://rbi.org.in/x",
            version_date=date(2025, 6, 12),
        )
        for i, (pid, text) in enumerate(texts.items())
    ]


def test_rrf_scores_ties_and_weights() -> None:
    fused = rrf([["a", "b", "c"], ["b", "a", "d"]], k=60)
    assert [d for d, _ in fused][:2] == ["a", "b"]  # equal score; a wins on id tie-break
    assert fused[0][1] == pytest.approx(1 / 61 + 1 / 62)
    assert [d for d, _ in rrf([["a", "b"], ["b"]], k=1)] == ["b", "a"]
    assert [d for d, _ in rrf([["a"], ["b"]], weights=[1, 3])] == ["b", "a"]
    assert rrf([["a", "a", "b"]], k=60)[0] == ("a", pytest.approx(1 / 61))  # duplicate counted once
    assert rrf([]) == []
    with pytest.raises(ValueError):
        rrf([["a"]], weights=[1, 2])
    with pytest.raises(ValueError):
        rrf([["a"]], k=0)


def test_tokenize_drops_stopwords() -> None:
    assert tokenize("What is the KYC updation for High-Risk?") == [
        "kyc",
        "updation",
        "high",
        "risk",
    ]


def test_prompted_embeddings_format_and_batch(settings) -> None:
    inner = CountingEmbeddings()
    emb = PromptedEmbeddings(inner, settings)
    emb.embed_documents(["KYC > Ch\nbody one", "plain", "third"])
    assert [len(b) for b in inner.doc_calls] == [2, 1]  # batch size 2
    assert inner.doc_calls[0] == ["title: KYC > Ch | text: body one", "title: none | text: plain"]
    emb.embed_query("kyc interval")
    assert inner.query_calls == ["task: search result | query: kyc interval"]


def test_cache_hits_skip_the_api(settings) -> None:
    inner = CountingEmbeddings()
    emb = cached_embeddings(settings, inner=inner)
    first = emb.embed_documents(["alpha", "beta"])
    second = cached_embeddings(settings, inner=inner).embed_documents(["alpha", "beta", "gamma"])
    assert second[:2] == first
    assert sum(len(b) for b in inner.doc_calls) == 3  # gamma only on the second call
    emb.embed_query("q")
    emb.embed_query("q")
    assert len(inner.query_calls) == 1
    assert (settings.cache_dir / "embeddings" / "documents").is_dir()


def test_retries_only_transient_errors(settings) -> None:
    class Rate(Exception):
        code = 429

    class Auth(Exception):
        code = 403

    assert is_transient(Rate()) and is_transient(TimeoutError()) and not is_transient(Auth())
    calls = {"n": 0}

    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 2:
            raise Rate()
        return "ok"

    s = settings.model_copy(update={"llm_max_retries": 3})
    import reglens.embed as embed_mod

    original = embed_mod.wait_exponential
    embed_mod.wait_exponential = lambda **_: lambda state: 0  # no real sleeping
    try:
        assert with_retries(s, flaky, "t") == "ok" and calls["n"] == 2
        with pytest.raises(Auth):
            with_retries(s, lambda: (_ for _ in ()).throw(Auth()), "t")
    finally:
        embed_mod.wait_exponential = original


def _index(settings) -> HybridIndex:
    chunks = chunk_paragraphs(_paras(), settings.chunk_max_chars)
    idx = HybridIndex(
        settings,
        chunks,
        cached_embeddings(settings, inner=DeterministicFakeEmbedding(size=16)),
        persist=False,
        collection_name=f"t{uuid.uuid4().hex[:12]}",
    )
    idx.sync()
    return idx


@pytest.mark.parametrize("mode", ["rrf", "ensemble", "vector", "bm25"])
def test_search_modes_return_distinct_paragraphs(settings, mode) -> None:
    result = _index(settings).search("periodic updation high risk customers", mode=mode, top_k=3)
    assert result.mode == mode and 1 <= len(result.hits) <= 3
    assert len({h.chunk.para_id for h in result.hits}) == len(result.hits)
    assert 0.0 <= result.max_relevance <= 1.0
    if mode == "bm25":
        assert result.hits[0].chunk.para_id == "38"


def test_rrf_mode_prefers_keyword_match(settings) -> None:
    hits = _index(settings).search("video based customer identification", mode="rrf").hits
    assert "39" in [h.chunk.para_id for h in hits[:2]]


def test_sync_is_idempotent_and_removes_stale(settings) -> None:
    idx = _index(settings)
    assert idx.sync() == (0, 0)
    fewer = HybridIndex(
        settings,
        list(idx.chunks.values())[:2],
        idx.vectors.embeddings,
        persist=False,
        collection_name=idx.vectors._collection.name,
    )
    assert fewer.sync() == (0, 2)


def test_search_rejects_bad_input(settings) -> None:
    idx = _index(settings)
    with pytest.raises(ValueError):
        idx.search("   ")
    with pytest.raises(ValueError):
        idx.search("x", mode="magic")
    with pytest.raises(IndexNotReadyError):
        HybridIndex(settings, [], DeterministicFakeEmbedding(size=4), persist=False)


def test_chunks_file_round_trip(settings, tmp_path) -> None:
    chunks = chunk_paragraphs(_paras(), 1500)
    save_chunks(chunks, tmp_path / "chunks.jsonl")
    assert load_chunks(tmp_path / "chunks.jsonl") == chunks
    with pytest.raises(IndexNotReadyError):
        load_chunks(tmp_path / "none.jsonl")


def test_transient_detection_follows_cause_chain_and_throttles(settings) -> None:
    class Sdk(Exception):
        code = 429

    wrapped = RuntimeError("wrapped")
    wrapped.__cause__ = Sdk()
    assert is_transient(wrapped)
    clock = {"t": 0.0}
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock["t"] += seconds

    s = settings.model_copy(update={"embed_requests_per_minute": 3})
    emb = PromptedEmbeddings(CountingEmbeddings(), s, sleep=sleep, clock=lambda: clock["t"])
    emb.embed_documents(["a", "b"])  # 2 of 3 used
    emb.embed_documents(["c", "d"])  # separate call must wait for the window to clear
    assert len(slept) == 1 and 60.0 <= slept[0] <= 61.0
    emb.embed_query("q")  # 2 used in the new window; 1 more fits
    assert len(slept) == 1


def test_sync_replaces_vectors_when_text_changes(settings) -> None:
    idx = _index(settings)
    changed = [
        c.model_copy(update={"text": c.text + " Amended.", "content_hash": "x" * 64})
        if c.para_id == "38"
        else c
        for c in idx.chunks.values()
    ]
    again = HybridIndex(
        settings,
        changed,
        idx.vectors.embeddings,
        persist=False,
        collection_name=idx.vectors._collection.name,
    )
    assert again.sync() == (1, 1)  # same id, new text: removed and re-added
    assert again.sync() == (0, 0)


def test_load_chunks_corrupt_file(tmp_path) -> None:
    path = tmp_path / "chunks.jsonl"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(IndexNotReadyError, match="corrupt"):
        load_chunks(path)
