"""Hybrid retrieval: Chroma vectors + BM25 over the same chunks, fused with our own RRF.

LangChain supplies the vector store (langchain-chroma), the BM25 retriever
(langchain-community) and EnsembleRetriever (langchain-classic, weighted RRF, kept for the
parity comparison). ``rrf`` is ours, so fusion is deterministic and unit-tested (ADR-001).
"""

import json
import logging
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

from reglens.chunk import Chunk
from reglens.config import Settings
from reglens.errors import IndexNotReadyError

if TYPE_CHECKING:
    from langchain_community.retrievers import BM25Retriever

logger = logging.getLogger(__name__)

_TOKEN = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "shall",
        "that",
        "the",
        "this",
        "to",
        "under",
        "was",
        "were",
        "which",
        "will",
        "with",
        "what",
        "when",
        "who",
        "how",
        "does",
        "do",
        "any",
    ]
)


def tokenize(text: str) -> list[str]:
    """BM25 tokens: lower-case alphanumerics without stopwords."""
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOPWORDS]


def rrf(
    rankings: Sequence[Sequence[str]], k: int = 60, weights: Sequence[float] | None = None
) -> list[tuple[str, float]]:
    """Reciprocal Rank Fusion: score(d) = sum_i w_i / (k + rank_i(d)), ranks from 1.

    Duplicates within one ranking count once (first rank). Ties break by best single rank, then
    by id, so the result is deterministic.
    """
    if k < 1:
        raise ValueError("k must be >= 1")
    weights = list(weights) if weights is not None else [1.0] * len(rankings)
    if len(weights) != len(rankings):
        raise ValueError("one weight per ranking is required")
    scores: dict[str, float] = {}
    best: dict[str, int] = {}
    for ranking, weight in zip(rankings, weights, strict=True):
        seen: set[str] = set()
        for rank, doc_id in enumerate(ranking, 1):
            if doc_id in seen:
                continue
            seen.add(doc_id)
            scores[doc_id] = scores.get(doc_id, 0.0) + weight / (k + rank)
            best[doc_id] = min(best.get(doc_id, rank), rank)
    return sorted(scores.items(), key=lambda item: (-item[1], best[item[0]], item[0]))


def to_document(chunk: Chunk) -> Document:
    return Document(page_content=chunk.index_text, metadata=chunk.metadata(), id=chunk.chunk_id)


@dataclass(frozen=True)
class Hit:
    """One retrieved chunk with its fused score and (if known) vector relevance in [0, 1]."""

    chunk: Chunk
    score: float
    relevance: float | None


@dataclass(frozen=True)
class SearchResult:
    hits: list[Hit]
    max_relevance: float  # best vector relevance among candidates: the refusal signal
    mode: str
    as_of: date | None = None  # None: the latest indexed version of every document
    versions: dict[str, date] = field(default_factory=dict)  # version searched per document
    not_in_force: tuple[str, ...] = ()  # documents with no indexed version on or before as_of


class HybridIndex:
    """Chroma + BM25 over one list of chunks."""

    def __init__(
        self,
        settings: Settings,
        chunks: list[Chunk],
        embeddings: Embeddings,
        *,
        persist: bool = True,
        collection_name: str | None = None,
    ) -> None:
        from langchain_chroma import Chroma

        if not chunks:
            raise IndexNotReadyError("no chunks to index (run: reglens parse, then reglens index)")
        self.settings = settings
        self.chunks = {c.chunk_id: c for c in chunks}
        self.documents = [to_document(c) for c in chunks]
        self.vectors = Chroma(
            collection_name=collection_name or settings.chroma_collection,
            embedding_function=embeddings,
            persist_directory=str(settings.index_dir / "chroma") if persist else None,
            collection_configuration={"hnsw": {"space": "cosine"}},
        )
        dates: dict[str, set[date]] = {}
        for c in chunks:
            dates.setdefault(c.doc_id, set()).add(c.version_date)
        self.version_dates = {d: sorted(v) for d, v in dates.items()}
        self.max_versions = max(len(v) for v in self.version_dates.values())
        # BM25 is built per version view (term statistics of that view only, so a paragraph
        # repeated across versions does not skew IDF); the latest view is the default index
        self._bm25_views: dict[frozenset[tuple[str, date]], BM25Retriever] = {}
        self._bm25_lock = threading.Lock()
        self.bm25 = self._bm25_for(self.view(None)[0])

    def view(self, as_of: date | None = None) -> tuple[dict[str, date], tuple[str, ...]]:
        """The version of each document searched: the latest one on or before ``as_of``
        (the latest indexed one when None), plus the documents with no version in force."""
        view: dict[str, date] = {}
        missing: list[str] = []
        for doc_id, dates in self.version_dates.items():
            in_force = [d for d in dates if as_of is None or d <= as_of]
            if in_force:
                view[doc_id] = in_force[-1]
            else:
                missing.append(doc_id)
        return view, tuple(sorted(missing))

    def _bm25_for(self, view: dict[str, date]) -> "BM25Retriever":
        """The BM25 retriever over exactly the chunks of ``view`` (built once, thread-safe)."""
        from langchain_community.retrievers import BM25Retriever

        key = frozenset(view.items())
        with self._bm25_lock:
            retriever = self._bm25_views.get(key)
            if retriever is None:
                docs = [
                    d
                    for d in self.documents
                    if view.get(d.metadata["doc_id"])
                    == self.chunks[d.metadata["chunk_id"]].version_date
                ]
                retriever = BM25Retriever.from_documents(
                    docs, k=self.settings.candidate_k, preprocess_func=tokenize
                )
                self._bm25_views[key] = retriever
            return retriever

    def sync(self) -> tuple[int, int]:
        """Upsert all chunks into Chroma and delete stale ids; returns (upserted, deleted)."""
        stored = self.vectors.get(include=["metadatas"])
        current = {
            cid: (meta or {}).get("content_hash")
            for cid, meta in zip(stored["ids"], stored["metadatas"], strict=True)
        }
        # stale = removed chunks, or chunks whose text changed under the same id
        stale = sorted(
            cid
            for cid, digest in current.items()
            if cid not in self.chunks or digest != self.chunks[cid].content_hash
        )
        if stale:
            self.vectors.delete(ids=stale)
        existing = set(current) - set(stale)
        missing = [d for d in self.documents if d.id not in existing]
        if missing:
            self.vectors.add_documents(missing, ids=[d.id for d in missing])
        logger.info(
            "index synced: %d chunks, %d added, %d stale removed",
            len(self.chunks),
            len(missing),
            len(stale),
        )
        return len(missing), len(stale)

    def _vector(self, query: str, k: int) -> list[tuple[str, float]]:
        # Cosine distance d = 1 - cos in [0, 2]; relevance = cos clipped to [0, 1].
        pairs = self.vectors.similarity_search_with_score(query, k=k)
        return [(doc.metadata["chunk_id"], max(0.0, min(1.0, 1.0 - dist))) for doc, dist in pairs]

    def _keyword(self, query: str) -> list[str]:
        return [doc.metadata["chunk_id"] for doc in self.bm25.invoke(query)]

    def _ensemble(self, query: str, k: int) -> list[str]:
        from langchain_classic.retrievers import EnsembleRetriever

        vector_retriever = self.vectors.as_retriever(search_kwargs={"k": k})
        ensemble = EnsembleRetriever(
            retrievers=[vector_retriever, self.bm25],
            weights=[0.5, 0.5],
            c=self.settings.rrf_k,
            id_key="chunk_id",
        )
        return [doc.metadata["chunk_id"] for doc in ensemble.invoke(query)]

    def search(
        self,
        query: str,
        mode: str | None = None,
        top_k: int | None = None,
        *,
        as_of: date | None = None,
    ) -> SearchResult:
        """Top-k distinct paragraphs for the query using the configured (or given) mode,
        searching only the version of each document in force on ``as_of`` (default: latest)."""
        query = query.strip()
        if not query:
            raise ValueError("empty query")
        mode = mode or self.settings.retrieval_mode
        if mode not in ("vector", "bm25", "rrf", "ensemble"):
            raise ValueError(f"unknown retrieval mode: {mode}")
        top_k = top_k or self.settings.top_k
        k = self.settings.candidate_k
        view, missing = self.view(as_of)
        if not view:  # nothing in force on that date: no model call at all
            return SearchResult([], 0.0, mode, as_of, {}, missing)
        # one indexed version per document and all in force: no filtering (the original path)
        filtered = self.max_versions > 1 or bool(missing)
        if filtered and mode == "ensemble":
            logger.warning("ensemble mode cannot filter versions; using rrf for this search")
            mode = "rrf"

        def allowed(chunk_id: str) -> bool:
            chunk = self.chunks.get(chunk_id)
            return chunk is not None and view.get(chunk.doc_id) == chunk.version_date

        if filtered:
            # widen until k chunks of the searched versions are found (or every chunk was seen),
            # so chunks of other versions can never crowd the in-force ones out
            wide = min(len(self.chunks), k * (self.max_versions + 1))
            while True:
                vector = [(c, r) for c, r in self._vector(query, wide) if allowed(c)][:k]
                if len(vector) >= k or wide >= len(self.chunks):
                    break
                wide = min(len(self.chunks), wide * 2)
        else:
            vector = self._vector(query, k)  # always run: relevance for the refusal gate
        relevance = dict(vector)

        def keyword() -> list[str]:
            if not filtered or not missing and view == self.view(None)[0]:
                return self._keyword(query)
            return [d.metadata["chunk_id"] for d in self._bm25_for(view).invoke(query)]

        if mode == "vector":
            ranked = [(cid, score) for cid, score in vector]
        elif mode == "bm25":
            ranked = [(cid, 1.0 / (r + 1)) for r, cid in enumerate(keyword())]
        elif mode == "rrf":
            ranked = rrf([[c for c, _ in vector], keyword()], k=self.settings.rrf_k)
        else:
            ranked = [(cid, 1.0 / (r + 1)) for r, cid in enumerate(self._ensemble(query, k))]
        hits: list[Hit] = []
        seen: set[tuple[str, str]] = set()
        for chunk_id, score in ranked:
            chunk = self.chunks.get(chunk_id)
            if chunk is None or (chunk.doc_id, chunk.para_id) in seen:
                continue
            seen.add((chunk.doc_id, chunk.para_id))
            hits.append(Hit(chunk, score, relevance.get(chunk_id)))
            if len(hits) == top_k:
                break
        # refusal signal: best vector relevance among the paragraphs actually used
        best = max((h.relevance or 0.0 for h in hits), default=0.0)
        return SearchResult(
            hits=hits,
            max_relevance=best,
            mode=mode,
            as_of=as_of,
            versions=view,
            not_in_force=missing,
        )


def chunks_path(settings: Settings) -> Path:
    return settings.index_dir / "chunks.jsonl"


def save_chunks(chunks: list[Chunk], path: Path) -> None:
    from reglens.sources import atomic_write_bytes

    payload = "".join(c.model_dump_json() + "\n" for c in chunks).encode("utf-8")
    atomic_write_bytes(path, payload)


def load_chunks(path: Path) -> list[Chunk]:
    if not path.is_file():
        raise IndexNotReadyError(f"no chunk file at {path} (run: reglens index)")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise IndexNotReadyError(f"cannot read {path}: {exc}") from exc
    try:
        return [Chunk.model_validate(json.loads(line)) for line in lines if line.strip()]
    except (json.JSONDecodeError, ValueError) as exc:  # ValidationError is a ValueError
        raise IndexNotReadyError(f"{path.name} is corrupt (rerun: reglens index)") from exc
