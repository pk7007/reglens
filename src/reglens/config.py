"""Central settings, read from environment variables and .env via pydantic-settings.

Use ``get_settings()`` everywhere; never read ``os.environ`` directly. Secrets are
``SecretStr`` so they are masked in str/repr/model_dump output and logs.
"""

import hashlib
import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class Settings(BaseSettings):
    """Application settings. Each field maps to the upper-case env var of the same name."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    gemini_api_key: SecretStr | None = None
    log_level: LogLevel = "INFO"
    random_seed: int = 42
    data_dir: Path = Field(default=PROJECT_ROOT / "data")

    # Polite fetching of RBI documents
    user_agent: str = Field(default="RegLens/0.1 (regulatory research prototype)", min_length=3)
    fetch_timeout_s: float = Field(default=30.0, gt=0)
    fetch_max_attempts: int = Field(default=4, ge=1, le=10)
    fetch_backoff_s: float = Field(default=2.0, ge=0)
    fetch_max_wait_s: float = Field(default=60.0, ge=0, le=300)
    fetch_delay_s: float = Field(default=3.0, ge=0)
    fetch_max_bytes: int = Field(default=30_000_000, gt=0)

    # SQLite audit store (ADR-002). Raw question text is stored only when explicitly enabled.
    db_file: str = Field(default="reglens.db", pattern=r"^[A-Za-z0-9_.-]+\.db$")
    store_question_text: bool = False
    question_hash_key: SecretStr | None = None

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("gemini_api_key", "question_hash_key", mode="before")
    @classmethod
    def _blank_key_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("data_dir", mode="after")
    @classmethod
    def _anchor_data_dir(cls, value: Path) -> Path:
        """Resolve relative paths against the project root, not the working directory."""
        return value if value.is_absolute() else PROJECT_ROOT / value

    @property
    def raw_data_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def processed_data_dir(self) -> Path:
        return self.data_dir / "processed"

    @property
    def sources_file(self) -> Path:
        return self.data_dir / "sources.yaml"

    @property
    def db_path(self) -> Path:
        return self.data_dir / self.db_file

    @property
    def index_dir(self) -> Path:
        return self.data_dir / "index"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    def config_hash(self) -> str:
        """16-hex fingerprint of all non-secret settings, stamped on queries and eval runs."""
        public = self.model_dump(mode="json", exclude=secret_field_names())
        payload = json.dumps(public, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()[:16]

    def require_gemini_key(self) -> str:
        """Return the raw Gemini API key, or raise if it is not configured.

        Pass the result straight to the SDK client; never log or format it.
        """
        if self.gemini_api_key is None:
            raise RuntimeError("GEMINI_API_KEY is not set; add it to .env (see .env.example).")
        return self.gemini_api_key.get_secret_value()

    def log_summary(self) -> None:
        """Log non-secret settings; secrets are reported only as set/unset."""
        logger.info(
            "settings loaded: log_level=%s random_seed=%s data_dir=%s gemini_api_key=%s",
            self.log_level,
            self.random_seed,
            self.data_dir,
            "set" if self.gemini_api_key else "unset",
        )


def secret_field_names() -> set[str]:
    """Names of all SecretStr settings; these never enter config_hash or logs."""
    return {
        name
        for name, field in Settings.model_fields.items()
        if SecretStr in getattr(field.annotation, "__args__", (field.annotation,))
    }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings (cached; call ``cache_clear()`` in tests)."""
    return Settings()
