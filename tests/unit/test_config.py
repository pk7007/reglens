"""Tests for reglens.config (pydantic-settings)."""

import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from reglens.config import PROJECT_ROOT, Settings, get_settings

FAKE_KEY = "AIzaFAKE-test-key-0123456789"


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for name in ("GEMINI_API_KEY", "LOG_LEVEL", "RANDOM_SEED", "DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=None)


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(monkeypatch)
    assert s.gemini_api_key is None
    assert s.log_level == "INFO"
    assert s.random_seed == 42
    assert s.data_dir == PROJECT_ROOT / "data"
    assert s.raw_data_dir == s.data_dir / "raw"
    assert s.processed_data_dir == s.data_dir / "processed"


def test_reads_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    s = _settings(
        monkeypatch,
        GEMINI_API_KEY=FAKE_KEY,
        LOG_LEVEL="debug",
        RANDOM_SEED="7",
        DATA_DIR=str(tmp_path),
    )
    assert s.gemini_api_key is not None
    assert s.gemini_api_key.get_secret_value() == FAKE_KEY
    assert s.log_level == "DEBUG"
    assert s.random_seed == 7
    assert s.raw_data_dir == tmp_path / "raw"


def test_reads_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("GEMINI_API_KEY", "LOG_LEVEL", "RANDOM_SEED", "DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(f"GEMINI_API_KEY={FAKE_KEY}\nRANDOM_SEED=3\n", encoding="utf-8")
    s = Settings(_env_file=env_file)
    assert s.gemini_api_key is not None
    assert s.gemini_api_key.get_secret_value() == FAKE_KEY
    assert s.random_seed == 3


def test_relative_data_dir_anchored_to_project_root(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(monkeypatch, DATA_DIR="data")
    assert s.data_dir == PROJECT_ROOT / "data"


def test_blank_api_key_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _settings(monkeypatch, GEMINI_API_KEY="  ").gemini_api_key is None


@pytest.mark.parametrize(("name", "value"), [("LOG_LEVEL", "LOUD"), ("RANDOM_SEED", "abc")])
def test_invalid_values_rejected(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    with pytest.raises(ValidationError):
        _settings(monkeypatch, **{name: value})


def test_require_gemini_key_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(monkeypatch)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        s.require_gemini_key()


def test_require_gemini_key_present(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(monkeypatch, GEMINI_API_KEY=FAKE_KEY)
    assert s.require_gemini_key() == FAKE_KEY


def test_api_key_never_in_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    s = _settings(monkeypatch, GEMINI_API_KEY=FAKE_KEY)
    caplog.set_level(logging.DEBUG)
    logger = logging.getLogger("reglens.test")
    logger.info("settings: %s", s)
    logger.info("settings repr: %r", s)
    logger.info("settings dump: %s", s.model_dump())
    logger.info("settings json: %s", s.model_dump_json())
    s.log_summary()
    assert caplog.records, "expected log output"
    assert FAKE_KEY not in caplog.text
    assert FAKE_KEY not in str(s)
    assert FAKE_KEY not in repr(s)


def test_api_key_not_in_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError) as exc:
        _settings(monkeypatch, GEMINI_API_KEY=FAKE_KEY, RANDOM_SEED="abc")
    assert FAKE_KEY not in str(exc.value)


def test_cli_main_logs_without_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from reglens import cli

    get_settings.cache_clear()
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    caplog.set_level(logging.INFO)
    try:
        assert cli.main([]) == 0
    finally:
        get_settings.cache_clear()
    assert "gemini_api_key=set" in caplog.text
    assert FAKE_KEY not in caplog.text


def test_env_example_lists_every_key() -> None:
    example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    keys = {
        line.split("=", 1)[0].strip()
        for line in example.splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    expected = {name.upper() for name in Settings.model_fields}
    assert keys == expected


def test_get_settings_cached() -> None:
    get_settings.cache_clear()
    assert get_settings() is get_settings()
