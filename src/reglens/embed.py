"""Embeddings: Gemini via langchain-google-genai, behind a content-hash cache (ADR-001).

``gemini-embedding-2`` takes task intent as a prompt prefix rather than ``task_type``
(ai.google.dev embeddings docs, checked 2026-12-03), so documents and queries are formatted
with the templates in config. Vectors are cached in data/cache/embeddings by SHA-256 of the
formatted text, model and dimension (LangChain CacheBackedEmbeddings, JSON-serialised; no
pickle), so unchanged text is never re-embedded.
"""

import hashlib
import logging
import time
from collections import deque
from collections.abc import Callable

import httpx
from langchain_classic.embeddings import CacheBackedEmbeddings
from langchain_classic.storage import LocalFileStore
from langchain_core.embeddings import Embeddings
from tenacity import Retrying, retry_if_exception, stop_after_attempt, wait_exponential

from reglens.config import Settings
from reglens.errors import QuotaExhaustedError

logger = logging.getLogger(__name__)

_TRANSIENT_CODES = {408, 429, 500, 502, 503, 504}


def _chain(exc: BaseException, limit: int = 5) -> list[BaseException]:
    out: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and len(out) < limit:
        out.append(current)
        current = current.__cause__
    return out


def is_daily_quota(exc: BaseException) -> bool:
    """A 429 for a per-day quota (Gemini free tier): it resets daily, so never retry it."""
    for current in _chain(exc):
        text = str(current)
        if "RESOURCE_EXHAUSTED" in text and ("PerDay" in text or "per day" in text.lower()):
            return True
    return False


def is_transient(exc: BaseException) -> bool:
    """Retry network errors, timeouts, rate limits and 5xx; never auth, bad requests or a
    daily quota.

    Follows the __cause__ chain, because LangChain wraps SDK errors in its own exception.
    """
    if is_daily_quota(exc):
        return False
    seen = 0
    current: BaseException | None = exc
    while current is not None and seen < 5:
        if isinstance(current, httpx.TransportError | TimeoutError | ConnectionError):
            return True
        code = getattr(current, "code", None) or getattr(current, "status_code", None)
        if isinstance(code, int) and code in _TRANSIENT_CODES:
            return True
        current, seen = current.__cause__, seen + 1
    return False


def with_retries[T](settings: Settings, call: Callable[[], T], what: str) -> T:
    """Run call() with exponential backoff on transient errors (bounded by config)."""
    retrying = Retrying(
        retry=retry_if_exception(is_transient),
        stop=stop_after_attempt(settings.llm_max_retries),
        wait=wait_exponential(multiplier=2, min=2, max=settings.llm_max_wait_s),
        reraise=True,
        before_sleep=lambda state: logger.warning(
            "%s failed (%s); retry %d",
            what,
            type(state.outcome.exception()).__name__,
            state.attempt_number,
        ),
    )
    try:
        return retrying(call)
    except Exception as exc:
        if is_daily_quota(exc):
            raise QuotaExhaustedError(f"{what}: provider daily quota exhausted") from exc
        raise


class PromptedEmbeddings(Embeddings):
    """Formats texts with the document/query templates, then calls the inner model with retries.

    A document text's first line is used as its title (Chunk.index_text puts the heading path
    there); the rest is the body.
    """

    def __init__(
        self,
        inner: Embeddings,
        settings: Settings,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.inner = inner
        self.settings = settings
        self._sleep = sleep
        self._clock = clock
        self._sent: deque[tuple[float, int]] = deque()  # (time, items) in the last minute

    def _throttle(self, items: int) -> None:
        """Sliding 60 s window so calls across batches stay under the per-minute quota."""
        limit = self.settings.embed_requests_per_minute
        while True:
            now = self._clock()
            while self._sent and now - self._sent[0][0] >= 60.0:
                self._sent.popleft()
            used = sum(n for _, n in self._sent)
            if not self._sent or used + items <= limit:
                self._sent.append((now, items))
                return
            wait = 60.0 - (now - self._sent[0][0]) + 0.5
            logger.info("embedding quota: waiting %.1fs", wait)
            self._sleep(wait)

    def _doc(self, text: str) -> str:
        title, _, body = text.partition("\n")
        if not body:
            title, body = "none", title
        return self.settings.embedding_doc_template.format(title=title, text=body)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        formatted = [self._doc(t) for t in texts]
        vectors: list[list[float]] = []
        size = self.settings.embedding_batch_size
        for start in range(0, len(formatted), size):
            batch = formatted[start : start + size]
            self._throttle(len(batch))
            vectors.extend(
                with_retries(self.settings, lambda b=batch: self.inner.embed_documents(b), "embed")
            )
        logger.info("embedded %d documents with %s", len(texts), self.settings.embedding_model)
        return vectors

    def embed_query(self, text: str) -> list[float]:
        query = self.settings.embedding_query_template.format(text=text)
        self._throttle(1)
        return with_retries(self.settings, lambda: self.inner.embed_query(query), "embed query")


def gemini_embeddings(settings: Settings) -> Embeddings:
    """The real Gemini embedding model (needs GEMINI_API_KEY). Not used in unit tests."""
    from langchain_google_genai import GoogleGenerativeAIEmbeddings

    return GoogleGenerativeAIEmbeddings(
        model=settings.embedding_model,
        google_api_key=settings.gemini_api_key,
        output_dimensionality=settings.embedding_dim,
        request_options={"timeout": settings.llm_timeout_s},
    )


def cached_embeddings(settings: Settings, inner: Embeddings | None = None) -> Embeddings:
    """Prompted, retried and cached embeddings; pass ``inner`` (a fake) in tests."""
    if inner is None:
        settings.require_gemini_key()
        inner = gemini_embeddings(settings)
    templates = f"{settings.embedding_doc_template}|{settings.embedding_query_template}"
    fingerprint = hashlib.sha256(templates.encode("utf-8")).hexdigest()[:8]
    namespace = f"{settings.embedding_model}-{settings.embedding_dim}-{fingerprint}-"
    root = settings.cache_dir / "embeddings"
    return CacheBackedEmbeddings.from_bytes_store(
        PromptedEmbeddings(inner, settings),
        LocalFileStore(root / "documents"),
        namespace=namespace,
        batch_size=settings.embedding_batch_size,
        query_embedding_cache=LocalFileStore(root / "queries"),
        key_encoder="sha256",
    )
