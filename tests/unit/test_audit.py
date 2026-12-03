"""Tests for reglens.audit: query and eval-run logging (in-memory SQLite, no network)."""

import logging
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr

from reglens import audit
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.errors import ConfigError
from reglens.models import Answer, Citation
from reglens.privacy import question_digest

KEY = SecretStr("k" * 64)
QUESTION = "What is the KYC periodic updation interval for high-risk customers?"
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = repo.connect(":memory:")
    repo.migrate(c)
    yield c
    c.close()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(_env_file=None, data_dir=tmp_path, question_hash_key=KEY)


def _answer(**overrides: object) -> Answer:
    base: dict[str, object] = {
        "text": "Every two years [KYC §38(1)].",
        "citations": [
            Citation(doc_id="KYC", para_id="38(1)", url="https://rbi.org.in/x"),
            Citation(doc_id="KYC", para_id="38(2)", url="https://rbi.org.in/x"),
        ],
        "refused": False,
        "confidence": 0.8,
        "latency_ms": 1500,
        "tokens_in": 1200,
        "tokens_out": 90,
        "cost_inr": 0.04,
    }
    base.update(overrides)
    return Answer.model_validate(base)


def test_log_answer_writes_query_and_citations_once(conn, settings) -> None:
    qid = audit.log_answer(
        conn,
        settings,
        QUESTION,
        _answer(),
        model_name="fake-model",
        verified={("KYC", "38(1)")},
        asked_at=NOW,
    )
    assert repo.count_rows(conn, "queries") == 1
    row = repo.get_query(conn, qid)
    assert row is not None
    assert row.status == "ok" and row.error_type is None
    assert row.question is None  # STORE_QUESTION_TEXT off by default
    assert row.question_sha256 == question_digest(QUESTION, KEY)
    assert row.tokens_in == 1200 and row.cost_inr == pytest.approx(0.04)
    assert row.config_hash == settings.config_hash()
    cits = repo.list_citations(conn, qid)
    assert [(c.para_id, c.verified) for c in cits] == [("38(1)", True), ("38(2)", False)]


def test_question_text_stored_only_when_enabled(conn, settings) -> None:
    s = settings.model_copy(update={"store_question_text": True})
    qid = audit.log_answer(conn, s, QUESTION, _answer(), model_name="m", asked_at=NOW)
    row = repo.get_query(conn, qid)
    assert row is not None and row.question == QUESTION


def test_missing_key_writes_nothing(conn, tmp_path) -> None:
    s = Settings(_env_file=None, data_dir=tmp_path)
    with pytest.raises(ConfigError):
        audit.log_answer(conn, s, QUESTION, _answer(), model_name="m", asked_at=NOW)
    assert repo.count_rows(conn, "queries") == 0


def test_refusal_logged_without_citations(conn, settings) -> None:
    refusal = _answer(text="Not covered in the indexed RBI documents.", citations=[], refused=True)
    qid = audit.log_answer(conn, settings, QUESTION, refusal, model_name="m", asked_at=NOW)
    row = repo.get_query(conn, qid)
    assert row is not None and row.refused is True
    assert repo.list_citations(conn, qid) == []


def test_audited_success_logs_once(conn, settings) -> None:
    calls: list[str] = []

    def generate(question: str) -> Answer:
        calls.append(question)
        return _answer()

    answer, qid = audit.audited(conn, settings, QUESTION, generate, model_name="m")
    assert calls == [QUESTION]
    assert answer.text.startswith("Every two years")
    assert repo.count_rows(conn, "queries") == 1
    assert repo.count_rows(conn, "query_citations") == 2
    row = repo.get_query(conn, qid)
    assert row is not None and row.status == "ok" and row.latency_ms is not None


def test_failed_generation_logs_error_row_only(conn, settings) -> None:
    def generate(question: str) -> Answer:
        raise TimeoutError("model timed out")

    with pytest.raises(TimeoutError):
        audit.audited(conn, settings, QUESTION, generate, model_name="m")
    assert repo.count_rows(conn, "queries") == 1
    assert repo.count_rows(conn, "query_citations") == 0
    (row,) = repo.list_recent_queries(conn, 5)
    assert row.status == "error" and row.error_type == "TimeoutError"
    assert row.answer_text is None and row.refused is False
    assert row.tokens_in is None and row.cost_inr is None


def test_structured_log_line_without_question_text(conn, settings, caplog) -> None:
    caplog.set_level(logging.INFO, logger="reglens.audit")
    audit.log_answer(conn, settings, QUESTION, _answer(), model_name="m", asked_at=NOW)
    (record,) = [r for r in caplog.records if r.name == "reglens.audit"]
    assert "query_id=" in record.getMessage() and "cost_inr=0.04" in record.getMessage()
    assert "KYC periodic" not in caplog.text
    assert "k" * 64 not in caplog.text


def test_record_eval_run(conn, settings) -> None:
    rid = audit.record_eval_run(
        conn,
        settings,
        eval_set="smoke",
        split="dev",
        model_name="fake-model",
        metrics={"hit_at_5": 0.92, "refusal_accuracy": 1.0, "n": 15},
        started_at=NOW,
    )
    run = repo.get_eval_run(conn, rid)
    assert run is not None
    assert run.metrics["hit_at_5"] == 0.92
    assert run.config_hash == settings.config_hash()
    assert [r.run_id for r in repo.list_eval_runs(conn, 5)] == [rid]


def test_config_hash_ignores_secrets_and_tracks_settings(tmp_path) -> None:
    a = Settings(_env_file=None, data_dir=tmp_path, question_hash_key=KEY)
    b = Settings(_env_file=None, data_dir=tmp_path, question_hash_key=SecretStr("z" * 64))
    c = Settings(_env_file=None, data_dir=tmp_path, fetch_timeout_s=99)
    assert a.config_hash() == b.config_hash()
    assert a.config_hash() != c.config_hash()
    assert len(a.config_hash()) == 16


def test_failure_log_error_does_not_mask_generation_error(conn, settings, monkeypatch) -> None:
    def boom(*args: object, **kwargs: object) -> str:
        raise audit.StorageError("database is locked")

    monkeypatch.setattr(audit, "log_failure", boom)

    def generate(question: str) -> Answer:
        raise TimeoutError("model timed out")

    with pytest.raises(TimeoutError):
        audit.audited(conn, settings, QUESTION, generate, model_name="m")


def test_storage_error_after_answer_fails_open(conn, settings, monkeypatch, caplog) -> None:
    def boom(*args: object, **kwargs: object) -> str:
        raise audit.StorageError("disk I/O error")

    monkeypatch.setattr(audit, "log_answer", boom)
    answer, qid = audit.audited(conn, settings, QUESTION, lambda q: _answer(), model_name="m")
    assert qid is None and answer.text.startswith("Every two years")
    assert "audit write failed" in caplog.text


def test_asked_at_is_taken_before_generation(conn, settings, monkeypatch) -> None:
    times = iter([NOW, datetime(2030, 1, 1, tzinfo=UTC)])
    monkeypatch.setattr(audit, "_now", lambda: next(times))
    _, qid = audit.audited(conn, settings, QUESTION, lambda q: _answer(), model_name="m")
    row = repo.get_query(conn, qid)
    assert row is not None and row.asked_at == NOW


def test_secret_fields_are_derived_from_annotations() -> None:
    from reglens.config import secret_field_names

    assert secret_field_names() == {"gemini_api_key", "question_hash_key"}


@pytest.mark.parametrize("para_id", ["38(1)\nINFO forged", "", "a b", "x" * 80])
def test_citation_rejects_unsafe_para_ids(para_id: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Citation(doc_id="KYC", para_id=para_id, url="https://rbi.org.in/x")


def test_error_row_requires_error_type_and_no_answer() -> None:
    from pydantic import ValidationError

    from reglens.db.records import QueryRow

    base = {"asked_at": NOW, "question_sha256": "a" * 64, "refused": False, "status": "error"}
    with pytest.raises(ValidationError):
        QueryRow(**base, answer_text="x", error_type="E")
    with pytest.raises(ValidationError):
        QueryRow(**base, answer_text=None)
    assert QueryRow(**base, answer_text=None, error_type="E").status == "error"
