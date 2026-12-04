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
    fetch_deadline_s: float = Field(default=300.0, ge=10, le=3600)  # one source, retries incl.
    archive_warn_files: int = Field(default=200, ge=10)  # warn when one document has more
    # monitoring: a RUNNING monitor run older than this is treated as interrupted (process died)
    monitor_stale_after_s: float = Field(default=3600.0, ge=60, le=86_400)
    # worker: seconds between scheduled monitor runs (polite polling; RBI pages change rarely)
    monitor_interval_s: float = Field(default=3600.0, ge=300, le=7 * 86_400)
    # notifications: append monitor events to data/monitor/outbox.jsonl (for email/webhook later)
    monitor_outbox: bool = True

    # SQLite audit store (ADR-002). Raw question text is stored only when explicitly enabled.
    db_file: str = Field(default="reglens.db", pattern=r"^[A-Za-z0-9_.-]+\.db$")
    store_question_text: bool = False
    question_hash_key: SecretStr | None = None

    # Chunking and retrieval (ADR-001)
    chunk_max_chars: int = Field(default=1500, ge=200, le=8000)
    # verbatim source text shown under an answer, per cited paragraph (longer text is cut)
    source_text_max_chars: int = Field(default=2000, ge=200, le=20000)
    retrieval_mode: Literal["rrf", "ensemble", "vector", "bm25"] = "rrf"
    top_k: int = Field(default=5, ge=1, le=20)
    candidate_k: int = Field(default=20, ge=1, le=100)  # per retriever, before fusion
    rrf_k: int = Field(default=60, ge=1)
    chroma_collection: str = Field(default="reglens", pattern=r"^[a-zA-Z0-9_-]{3,63}$")
    # index every stored version (from data/versions snapshots), so questions can be asked
    # "as of" a past date; off = only the current parsed version is indexed
    index_all_versions: bool = True

    # Gemini models (names verified against ai.google.dev docs on 2026-12-03; see ADR-001)
    embedding_model: str = "gemini-embedding-2"
    embedding_dim: int = Field(default=768, ge=128, le=3072)
    embedding_batch_size: int = Field(default=45, ge=1, le=100)
    embed_requests_per_minute: int = Field(default=90, ge=1)  # free tier allows 100/min
    embedding_doc_template: str = "title: {title} | text: {text}"
    embedding_query_template: str = "task: search result | query: {text}"
    chat_model: str = "gemini-3.5-flash-lite"
    verify_model: str = "gemini-3.5-flash-lite"
    llm_timeout_s: float = Field(default=60.0, gt=0)
    llm_max_retries: int = Field(default=5, ge=1, le=10)
    chat_requests_per_minute: float = Field(default=10.0, gt=0)  # shared by answer + verify
    llm_max_wait_s: float = Field(default=60.0, ge=1, le=300)
    llm_temperature: float = Field(default=0.0, ge=0, le=2)
    max_output_tokens: int = Field(default=800, ge=64, le=8192)
    verify_max_output_tokens: int = Field(default=600, ge=64, le=8192)
    # Paid-tier prices in USD per 1M tokens (ai.google.dev/pricing, 2026-12-03) and FX rate.
    price_in_usd_per_m: float = Field(default=0.30, ge=0)
    price_out_usd_per_m: float = Field(default=2.50, ge=0)
    embed_price_usd_per_m: float = Field(default=0.20, ge=0)
    usd_to_inr: float = Field(default=88.0, gt=0)

    # Refusal: refuse when the best retrieved relevance is below this (calibrated on dev only).
    refusal_threshold: float = Field(default=0.6865, ge=0, le=1)  # eval/calibration.json (dev)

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
    def monitor_dir(self) -> Path:
        return self.data_dir / "monitor"

    @property
    def maintenance_lock(self) -> Path:
        """Present while a restore runs: monitor runs are refused until it is gone."""
        return self.data_dir / ".maintenance.lock"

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
