"""Daily provider quota: never retried, typed, and aborts evaluation runs (no network)."""

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

from reglens.config import Settings
from reglens.embed import is_daily_quota, is_transient, with_retries
from reglens.errors import QuotaExhaustedError
from reglens.evaluate import AdversarialCase, Question, run_adversarial, run_full


class _SdkError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


DAILY = _SdkError(
    429,
    "429 RESOURCE_EXHAUSTED. Quota exceeded for metric: embed_content_free_tier_requests, "
    "quotaId: EmbedContentRequestsPerDayPerUserPerProjectPerModel-FreeTier",
)
PER_MINUTE = _SdkError(429, "429 RESOURCE_EXHAUSTED. quotaId: RequestsPerMinutePerProject")


def _wrapped(inner: Exception) -> Exception:
    try:
        raise RuntimeError("Error embedding content") from inner
    except RuntimeError as exc:
        return exc


def test_daily_quota_detected_through_cause_chain() -> None:
    assert is_daily_quota(_wrapped(DAILY)) and not is_transient(_wrapped(DAILY))
    assert not is_daily_quota(_wrapped(PER_MINUTE)) and is_transient(_wrapped(PER_MINUTE))


def test_with_retries_raises_typed_error_without_retrying() -> None:
    calls: list[int] = []

    def call() -> None:
        calls.append(1)
        raise _wrapped(DAILY)

    with pytest.raises(QuotaExhaustedError, match="daily quota"):
        with_retries(Settings(_env_file=None, llm_max_retries=5), call, "embed query")
    assert calls == [1]


def test_generate_maps_daily_quota(tmp_path) -> None:
    from datetime import date

    from reglens.chunk import chunk_paragraphs
    from reglens.generate import generate
    from reglens.models import Paragraph
    from reglens.retrieve import Hit, SearchResult

    para = Paragraph(
        doc_id="KYC",
        para_id="1",
        seq=0,
        heading_path=["Ch"],
        text="Synthetic.",
        source_url="https://rbi.org.in/x",
        version_date=date(2025, 1, 1),
    )
    result = SearchResult([Hit(chunk_paragraphs([para], 1500)[0], 0.03, 0.9)], 0.9, "rrf")

    class Exhausted(GenericFakeChatModel):
        def _generate(self, *args, **kwargs):  # type: ignore[override]
            raise _wrapped(DAILY)

    s = Settings(_env_file=None, data_dir=tmp_path, refusal_threshold=0.5)
    with pytest.raises(QuotaExhaustedError):
        generate(s, "q?", result, Exhausted(messages=iter([])))


def test_runners_abort_on_quota() -> None:
    q = Question(
        qid="Q1", question="synthetic?", answerable=False, expected=[], reference="", split="dev"
    )

    def ask(_text: str):
        raise QuotaExhaustedError("embed query: provider daily quota exhausted")

    with pytest.raises(QuotaExhaustedError):
        run_full([q], ask)
    case = AdversarialCase(cid="A1", category="injection", question="synthetic?", expect="refuse")
    with pytest.raises(QuotaExhaustedError):
        run_adversarial([case], ask)
