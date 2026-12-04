"""Application services shared by the CLI and the UI: build and load the index, ask."""

import logging
from collections import Counter
from dataclasses import dataclass, field

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel

from reglens.audit import audited
from reglens.chunk import Chunk, chunk_paragraphs, read_paragraphs
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.embed import cached_embeddings
from reglens.errors import IndexNotReadyError
from reglens.generate import Generation, generate, validate_question
from reglens.models import Answer
from reglens.present import SourceView, cited_sources, render_answer
from reglens.retrieve import HybridIndex, chunks_path, load_chunks, save_chunks
from reglens.sources import load_sources
from reglens.verify import Verification, verify

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IndexStats:
    chunks_per_doc: dict[str, int]
    paragraphs_per_doc: dict[str, int]
    added: int
    removed: int


def collect_chunks(settings: Settings) -> tuple[list[Chunk], dict[str, int]]:
    """Chunk every parsed document listed in data/sources.yaml."""
    chunks: list[Chunk] = []
    paragraphs: dict[str, int] = {}
    for doc in load_sources(settings.sources_file):
        path = settings.processed_data_dir / f"{doc.doc_id}.jsonl"
        if not path.is_file():
            raise IndexNotReadyError(f"{path.name} missing (run: reglens parse)")
        paras = list(read_paragraphs(path))
        paragraphs[doc.doc_id] = len(paras)
        chunks.extend(chunk_paragraphs(paras, settings.chunk_max_chars))
    return chunks, paragraphs


def build_index(settings: Settings, embeddings: Embeddings | None = None) -> IndexStats:
    """Chunk, save data/index/chunks.jsonl, embed (cached) and sync Chroma."""
    chunks, paragraphs = collect_chunks(settings)
    save_chunks(chunks, chunks_path(settings))
    index = HybridIndex(settings, chunks, embeddings or cached_embeddings(settings))
    added, removed = index.sync()
    per_doc = dict(Counter(c.doc_id for c in chunks))
    logger.info("index built: chunks=%s paragraphs=%s", per_doc, paragraphs)
    return IndexStats(per_doc, paragraphs, added, removed)


def load_index(settings: Settings, embeddings: Embeddings | None = None) -> HybridIndex:
    """Open the persisted index (chunks.jsonl + Chroma) without re-embedding documents."""
    chunks = load_chunks(chunks_path(settings))
    return HybridIndex(settings, chunks, embeddings or cached_embeddings(settings))


@dataclass
class AskResult:
    """Everything the CLI/UI shows for one question."""

    generation: Generation
    verification: Verification | None
    query_id: str | None
    sources: list[SourceView] = field(default_factory=list)  # verbatim text per citation

    @property
    def answer(self) -> Answer:
        return self.verification.answer if self.verification else self.generation.answer

    @property
    def shown(self) -> Generation:
        """The generation with the final (verified) answer."""
        gen = self.generation
        return Generation(self.answer, gen.hits, gen.invalid_citations, gen.version_dates)

    def render(self) -> str:
        text = render_answer(self.shown, self.sources)
        ver = self.verification
        if ver and any(c.supported is None for c in ver.claims):
            text += "\nWarning: claim verification was unavailable; claims are unverified."
        return text


def ask(
    settings: Settings,
    question: str,
    index: HybridIndex,
    llm: BaseChatModel,
    verifier: BaseChatModel | None,
    conn: repo.Connection,
) -> AskResult:
    """Retrieve, generate, verify and log one question (exactly one queries row)."""
    question = validate_question(question)
    state: dict[str, object] = {}

    def run(q: str) -> Answer:
        gen = generate(settings, q, index.search(q), llm)
        state["gen"] = gen
        if verifier is None or gen.answer.refused:
            return gen.answer
        ver = verify(settings, gen, verifier)
        state["ver"] = ver
        return ver.answer

    def verified() -> set[tuple[str, str]]:
        ver = state.get("ver")
        return ver.verified_citations if isinstance(ver, Verification) else set()

    _, query_id = audited(
        conn, settings, question, run, model_name=settings.chat_model, verified=verified
    )
    gen = state["gen"]
    ver = state.get("ver")
    if not isinstance(gen, Generation):  # unreachable: audited re-raises generation errors
        raise RuntimeError("generation state missing")
    checked = ver if isinstance(ver, Verification) else None
    final = checked.answer if checked else gen.answer
    shown = Generation(final, gen.hits, gen.invalid_citations, gen.version_dates)
    return AskResult(gen, checked, query_id, cited_sources(conn, settings, shown))
