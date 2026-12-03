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
