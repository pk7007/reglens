"""Application services shared by the CLI and the UI: build and load the index, ask."""

import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel

from reglens.audit import audited
from reglens.chunk import Chunk, chunk_paragraphs, read_paragraphs
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.embed import cached_embeddings
from reglens.errors import IndexNotReadyError, ParseError, StorageError
from reglens.generate import Generation, generate, validate_question
from reglens.models import Answer
from reglens.present import SourceView, cited_sources, render_answer
from reglens.retrieve import HybridIndex, SearchResult, chunks_path, load_chunks, save_chunks
from reglens.sources import load_sources
from reglens.verify import Verification, verify
from reglens.versions import snapshot_path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IndexStats:
    chunks_per_doc: dict[str, int]
    paragraphs_per_doc: dict[str, int]
    added: int
    removed: int


def collect_chunks(settings: Settings) -> tuple[list[Chunk], dict[str, int]]:
    """Chunk every parsed document listed in data/sources.yaml, plus (INDEX_ALL_VERSIONS) every
    other stored version of it from its snapshot, so questions can be asked as of a past date.

    The current version keeps its chunk ids; an older version's ids end in ``@<version date>``.
    """
    chunks: list[Chunk] = []
    paragraphs: dict[str, int] = {}
    for doc in load_sources(settings.sources_file):
        path = settings.processed_data_dir / f"{doc.doc_id}.jsonl"
        if not path.is_file():
            raise IndexNotReadyError(f"{path.name} missing (run: reglens parse)")
        paras = list(read_paragraphs(path))
        paragraphs[doc.doc_id] = len(paras)
        chunks.extend(chunk_paragraphs(paras, settings.chunk_max_chars))
        if settings.index_all_versions and paras:
            chunks.extend(_older_versions(settings, doc.doc_id, paras[0].version_date))
    return chunks, paragraphs


def _older_versions(settings: Settings, doc_id: str, current: date) -> list[Chunk]:
    """Chunks of every stored version of ``doc_id`` other than ``current`` (none without a
    database). A version whose snapshot is missing or unreadable is skipped with a warning."""
    if not settings.db_path.is_file():
        return []
    try:
        conn = repo.connect_readonly(settings.db_path)
    except StorageError as exc:
        logger.warning("older versions not indexed: %s", type(exc).__name__)
        return []
    try:
        versions = [v for v in repo.list_versions(conn, doc_id) if v.version_date != current]
    except StorageError as exc:  # e.g. a database without the versions table yet
        logger.warning("%s: older versions not indexed (%s)", doc_id, type(exc).__name__)
        return []
    finally:
        conn.close()
    out: list[Chunk] = []
    for v in versions:
        path = snapshot_path(settings, doc_id, v.version_date)
        try:
            paras = [p for p in read_paragraphs(path) if p.version_date == v.version_date]
        except ParseError as exc:
            logger.warning("%s %s: snapshot not indexed (%s)", doc_id, v.version_date, exc)
            continue
        suffix = f"@{v.version_date.isoformat()}"
        out.extend(
            c.model_copy(update={"chunk_id": c.chunk_id + suffix})
            for c in chunk_paragraphs(paras, settings.chunk_max_chars)
        )
        logger.info("%s: version %s indexed (%d paragraphs)", doc_id, v.version_date, len(paras))
    return out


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
    as_of: date | None = None
    versions: dict[str, date] = field(default_factory=dict)  # version searched per document
    not_in_force: tuple[str, ...] = ()  # documents with no stored version on or before as_of

    @property
    def scope(self) -> str:
        """One line naming the versions searched (shown with every as-of answer)."""
        if self.as_of is None:
            return ""
        searched = ", ".join(f"{d} version {v}" for d, v in sorted(self.versions.items()))
        line = (
            f"As of {self.as_of}: searched {searched or 'no document'}"
            " (version dates as recorded in the registry, not verified effective dates)"
        )
        if self.not_in_force:
            line += f"; no stored version in force: {', '.join(self.not_in_force)}"
        return line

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
        if self.scope:
            text = f"{self.scope}\n{text}"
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
    *,
    as_of: date | None = None,
    today: date | None = None,
) -> AskResult:
    """Retrieve, generate, verify and log one question (exactly one queries row).

    With ``as_of``, only the version of each document in force on that date is searched (and
    a document with no version yet is left out); the date is logged with the answer and each
    citation records the version it came from."""
    question = validate_question(question)
    today = today or date.today()
    if as_of is not None and as_of > today:
        raise ValueError("the as-of date cannot be in the future (no future versions are known)")
    state: dict[str, object] = {}

    def run(q: str) -> Answer:
        result = index.search(q, as_of=as_of)
        state["search"] = result
        gen = generate(settings, q, result, llm)
        state["gen"] = gen
        if verifier is None or gen.answer.refused:
            return gen.answer
        ver = verify(settings, gen, verifier)
        state["ver"] = ver
        return ver.answer

    def verified() -> set[tuple[str, str]]:
        ver = state.get("ver")
        return ver.verified_citations if isinstance(ver, Verification) else set()

    def searched() -> dict[str, date]:
        result = state.get("search")
        return result.versions if isinstance(result, SearchResult) else {}

    _, query_id = audited(
        conn,
        settings,
        question,
        run,
        model_name=settings.chat_model,
        verified=verified,
        as_of=as_of,
        versions=searched,
    )
    gen = state["gen"]
    ver = state.get("ver")
    if not isinstance(gen, Generation):  # unreachable: audited re-raises generation errors
        raise RuntimeError("generation state missing")
    checked = ver if isinstance(ver, Verification) else None
    final = checked.answer if checked else gen.answer
    shown = Generation(final, gen.hits, gen.invalid_citations, gen.version_dates)
    search = state.get("search")
    return AskResult(
        gen,
        checked,
        query_id,
        cited_sources(conn, settings, shown, reference_date=as_of or today),
        as_of=as_of,
        versions=search.versions if isinstance(search, SearchResult) else {},
        not_in_force=search.not_in_force if isinstance(search, SearchResult) else (),
    )
