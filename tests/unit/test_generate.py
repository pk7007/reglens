"""Tests for cited generation, verification and ask() with fake chat models (no network)."""

import uuid
from collections.abc import Iterator
from datetime import date

import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from pydantic import SecretStr

from reglens import service
from reglens.chunk import Chunk, chunk_paragraphs
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.embed import cached_embeddings
from reglens.errors import GenerationError
from reglens.generate import (
    DISCLAIMER,
    REFUSAL,
    Generation,
    generate,
    render,
    validate_citations,
    validate_question,
)
from reglens.models import Paragraph
from reglens.retrieve import Hit, HybridIndex, SearchResult
from reglens.verify import parse_verdicts, split_claims, verify


def _chunk(para_id: str, text: str) -> Chunk:
    para = Paragraph(
        doc_id="KYC",
        para_id=para_id,
        seq=0,
        heading_path=["Chapter VI"],
        text=text,
        source_url=f"https://rbi.org.in/kyc#{para_id}",
        version_date=date(2025, 6, 12),
    )
    return chunk_paragraphs([para], 1500)[0]


HITS = [
    Hit(_chunk("38(1)", "Periodic updation every two years for high risk customers."), 0.03, 0.8),
    Hit(_chunk("38(2)", "Periodic updation every ten years for low risk customers."), 0.02, 0.7),
]
RESULT = SearchResult(hits=HITS, max_relevance=0.8, mode="rrf")


def fake(*texts: str, tokens: tuple[int, int] = (1000, 50)) -> GenericFakeChatModel:
    messages: Iterator[AIMessage] = iter(
        AIMessage(
            content=t,
            usage_metadata={
                "input_tokens": tokens[0],
                "output_tokens": tokens[1],
                "total_tokens": sum(tokens),
            },
        )
        for t in texts
    )
    return GenericFakeChatModel(messages=messages)


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        question_hash_key=SecretStr("k" * 40),
        refusal_threshold=0.5,
        price_in_usd_per_m=0.30,
        price_out_usd_per_m=2.50,
        usd_to_inr=88.0,
    )


def test_grounded_answer_keeps_citations_and_costs(settings) -> None:
    llm = fake("High risk customers are updated every two years [KYC §38(1)].")
    gen = generate(settings, "How often for high risk?", RESULT, llm)
    a = gen.answer
    assert not a.refused and [c.para_id for c in a.citations] == ["38(1)"]
    assert a.citations[0].url == "https://rbi.org.in/kyc#38(1)"
    assert (a.tokens_in, a.tokens_out) == (1000, 50)
    assert a.cost_inr == pytest.approx((1000 * 0.30 + 50 * 2.50) / 1e6 * 88)
    assert a.confidence == 0.8 and a.latency_ms is not None
    out = render(gen)
    assert "[KYC §38(1)] https://rbi.org.in/kyc#38(1) (version 2025-06-12)" in out
    assert DISCLAIMER in out


def test_low_relevance_refuses_without_calling_the_model(settings) -> None:
    low = SearchResult(hits=HITS, max_relevance=0.2, mode="rrf")
    gen = generate(settings, "crypto mining rules?", low, fake())  # empty fake would fail if called
    assert gen.answer.refused and gen.answer.text.startswith(REFUSAL)
    assert "Closest paragraphs: [KYC §38(1)], [KYC §38(2)]." in gen.answer.text
    assert gen.answer.citations == [] and gen.answer.tokens_in is None
    assert "Indexed versions: KYC 2025-06-12" in render(gen)


def test_model_refusal_is_a_refusal(settings) -> None:
    gen = generate(settings, "q?", RESULT, fake(REFUSAL))
    assert gen.answer.refused and gen.answer.tokens_in == 1000


def test_invalid_citation_dropped_and_logged(settings, caplog) -> None:
    llm = fake("Every two years [KYC §38(1)] [KYC §99]. Also [CIC §1].")
    gen = generate(settings, "q?", RESULT, llm)
    assert gen.invalid_citations == ["[KYC §99]", "[CIC §1]"]
    assert "§99" not in gen.answer.text and "CIC" not in gen.answer.text
    assert [c.para_id for c in gen.answer.citations] == ["38(1)"]
    assert "dropped 2 invalid citation" in caplog.text


def test_no_valid_citation_becomes_refusal(settings) -> None:
    gen = generate(settings, "q?", RESULT, fake("It is two years [KYC §77]."))
    assert gen.answer.refused and gen.invalid_citations == ["[KYC §77]"]


def test_model_error_is_typed(settings) -> None:
    class Broken(GenericFakeChatModel):
        def _generate(self, *args, **kwargs):  # type: ignore[override]
            raise TimeoutError("slow")

    with pytest.raises(GenerationError, match="TimeoutError"):
        generate(settings, "q?", RESULT, Broken(messages=iter([])))


def test_validate_question_and_citations() -> None:
    assert validate_question("  what   is KYC? ") == "what is KYC?"
    for bad in ["", "a", "x" * 1001]:
        with pytest.raises(ValueError):
            validate_question(bad)
    text, cites, invalid = validate_citations("A [KYC §38(1)] [KYC §38(1)] .", HITS)
    assert len(cites) == 1 and invalid == [] and text.endswith("].")


def test_split_claims() -> None:
    claims = split_claims("Two years [KYC §38(1)]. Ten years [KYC §38(2)] [KYC §38(1)]. Tail.")
    assert [c.citations for c in claims] == [
        [("KYC", "38(1)")],
        [("KYC", "38(2)"), ("KYC", "38(1)")],
        [],
    ]
    assert claims[2].text == "Tail."


def test_parse_verdicts_requires_one_per_claim() -> None:
    ok = (
        '```json\n{"verdicts": [{"claim": 1, "supported": true},'
        ' {"claim": 2, "supported": false}]}\n```'
    )
    assert parse_verdicts(ok, 2) is not None
    assert parse_verdicts('{"verdicts": [{"claim": 1, "supported": true}]}', 2) is None
    assert parse_verdicts("not json", 1) is None
    assert parse_verdicts('{"verdicts": [{"claim": 1, "supported": "maybe"}]}', 1) is None


def _gen(settings, text: str) -> Generation:
    return generate(settings, "q?", RESULT, fake(text))


def test_unsupported_claim_removed(settings) -> None:
    gen = _gen(settings, "Two years [KYC §38(1)]. Five years for medium risk [KYC §38(2)].")
    verdicts = (
        '{"verdicts": [{"claim": 1, "supported": true, "reason": "stated"},'
        ' {"claim": 2, "supported": false, "reason": "medium risk not in source"}]}'
    )
    ver = verify(settings, gen, fake(verdicts, tokens=(400, 30)))
    assert ver.faithfulness == 0.5
    assert ver.answer.text == "Two years [KYC §38(1)]."
    assert [c.para_id for c in ver.answer.citations] == ["38(1)"]
    assert ver.verified_citations == {("KYC", "38(1)")}
    assert ver.answer.tokens_in == 1400 and ver.answer.tokens_out == 80
    assert ver.removed == ["Five years for medium risk [KYC §38(2)]."]


def test_invalid_verifier_output_flags_unverified(settings, caplog) -> None:
    gen = _gen(settings, "Two years [KYC §38(1)].")
    ver = verify(settings, gen, fake("I think it is fine"))
    assert ver.faithfulness is None and ver.answer.text == gen.answer.text
    assert ver.claims[0].supported is None and "unverified" in caplog.text


def test_all_claims_unsupported_becomes_refusal(settings) -> None:
    gen = _gen(settings, "Three years [KYC §38(1)].")
    ver = verify(settings, gen, fake('{"verdicts": [{"claim": 1, "supported": false}]}'))
    assert ver.answer.refused and ver.faithfulness == 0.0


def test_refused_answer_is_not_verified(settings) -> None:
    gen = generate(settings, "q?", SearchResult(HITS, 0.1, "rrf"), fake())
    assert verify(settings, gen, fake()).answer.refused


def _index(settings) -> HybridIndex:
    chunks = [h.chunk for h in HITS]
    idx = HybridIndex(
        settings,
        chunks,
        cached_embeddings(settings, inner=DeterministicFakeEmbedding(size=16)),
        persist=False,
        collection_name=f"t{uuid.uuid4().hex[:12]}",
    )
    idx.sync()
    return idx


def test_ask_logs_one_row_with_verified_flags(settings) -> None:
    s = settings.model_copy(update={"refusal_threshold": 0.0})
    conn = repo.connect(":memory:")
    repo.migrate(conn)
    llm = fake("Two years [KYC §38(1)]. Ten years [KYC §38(2)].")
    verifier = fake(
        '{"verdicts": [{"claim": 1, "supported": true}, {"claim": 2, "supported": true}]}'
    )
    result = service.ask(s, "periodic updation interval?", _index(s), llm, verifier, conn)
    assert result.query_id and not result.answer.refused
    assert repo.count_rows(conn, "queries") == 1
    cits = repo.list_citations(conn, result.query_id)
    assert {(c.para_id, c.verified) for c in cits} == {("38(1)", True), ("38(2)", True)}
    assert DISCLAIMER in result.render() and "version 2025-06-12" in result.render()


def test_ask_failure_logs_error_row(settings) -> None:
    s = settings.model_copy(update={"refusal_threshold": 0.0})
    conn = repo.connect(":memory:")
    repo.migrate(conn)

    class Broken(GenericFakeChatModel):
        def _generate(self, *args, **kwargs):  # type: ignore[override]
            raise ConnectionError("down")

    with pytest.raises(GenerationError):
        service.ask(s, "periodic updation?", _index(s), Broken(messages=iter([])), None, conn)
    (row,) = repo.list_recent_queries(conn, 5)
    assert row.status == "error" and row.error_type == "GenerationError"


def test_unverified_answer_is_flagged_in_render(settings) -> None:
    gen = _gen(settings, "Two years [KYC §38(1)].")
    ver = verify(settings, gen, fake("not json"))
    text = service.AskResult(gen, ver, "q").render()
    assert "claims are unverified" in text
    from reglens.eval_run import ask_outcome

    out = ask_outcome(service.AskResult(gen, ver, "q"))
    assert out.judged_claims == 1 and out.supported_claims == 0  # unverified = not supported
