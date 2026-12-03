"""Tests for reglens.cli (fetch_all is patched; no network)."""

import pytest

from reglens import cli
from reglens.config import Settings
from reglens.errors import FetchError
from reglens.fetch import FetchSummary


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))


def test_no_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([]) == 0
    assert "fetch" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("summary", "code"),
    [(FetchSummary(ok=[], failed=[]), 0), (FetchSummary(ok=[], failed=["KYC"]), 1)],
)
def test_fetch_exit_codes(
    monkeypatch: pytest.MonkeyPatch, summary: FetchSummary, code: int
) -> None:
    seen: dict[str, list[str] | None] = {}

    def fake(settings: Settings, only: list[str] | None = None) -> FetchSummary:
        seen["only"] = only
        return summary

    monkeypatch.setattr("reglens.fetch.fetch_all", fake)
    assert cli.main(["fetch", "--doc", "KYC"]) == code
    assert seen["only"] == ["KYC"]


def test_fetch_error_exit_two(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(settings: Settings, only: list[str] | None = None) -> FetchSummary:
        raise FetchError("unknown doc_id(s): ['X']")

    monkeypatch.setattr("reglens.fetch.fetch_all", boom)
    assert cli.main(["fetch", "--doc", "X"]) == 2


def _sources(tmp_path, scope: str = "") -> Settings:
    from pathlib import Path

    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "rbi_sample.html"
    s = Settings(_env_file=None, data_dir=tmp_path)
    s.raw_data_dir.mkdir(parents=True)
    (s.raw_data_dir / "SAMPLE.html").write_bytes(fixture.read_bytes())
    s.sources_file.write_text(
        "documents:\n- doc_id: SAMPLE\n  title: Sample\n"
        "  url: https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=1\n"
        "  format: html\n  issue_date: 2025-11-28\n  last_amended: 2026-07-01\n" + scope,
        encoding="utf-8",
    )
    return s


def test_parse_command_writes_jsonl_and_report(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    s = _sources(tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["parse"]) == 0
    assert (s.processed_data_dir / "SAMPLE.jsonl").is_file()
    assert (s.processed_data_dir / "SAMPLE.report.json").is_file()


def test_parse_command_failure_and_unknown(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    s = _sources(tmp_path, scope="  scope_chapter: XX\n")
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["parse", "--doc", "SAMPLE"]) == 1
    assert cli.main(["parse", "--doc", "NOPE"]) == 2


def test_db_migrate_twice_and_status(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    s = Settings(_env_file=None, data_dir=tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["db", "status"]) == 0
    assert not s.db_path.exists()  # status never creates the database
    assert cli.main(["db", "migrate"]) == 0
    assert cli.main(["db", "migrate"]) == 0
    assert cli.main(["db", "status"]) == 0
    assert s.db_path.is_file()


def test_db_show_lists_recent_rows_without_question_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    from pydantic import SecretStr

    from reglens import audit
    from reglens.db import repository as repo
    from reglens.models import Answer

    s = Settings(_env_file=None, data_dir=tmp_path, question_hash_key=SecretStr("k" * 40))
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["db", "show"]) == 0
    assert not s.db_path.exists()  # show never creates the database
    assert cli.main(["db", "migrate"]) == 0
    conn = repo.connect(s.db_path)
    try:
        ans = Answer(text="Not covered in the indexed RBI documents.", refused=True)
        audit.log_answer(conn, s, "secret question text", ans, model_name="fake")
        audit.record_eval_run(
            conn, s, eval_set="smoke", split="dev", model_name="fake", metrics={"n": 1}
        )
    finally:
        conn.close()
    caplog.set_level("INFO", logger="reglens.cli")
    assert cli.main(["db", "show", "--last", "3"]) == 0
    assert "refused=True" in caplog.text and "set=smoke" in caplog.text
    assert "secret question text" not in caplog.text
