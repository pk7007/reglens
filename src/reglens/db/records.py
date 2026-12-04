"""Typed rows for the SQLite store. The repository converts these to and from SQL rows."""

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from reglens.models import DOC_ID_PATTERN, SHA256_PATTERN, AmendmentAction, DocType

ChangeType = Literal[
    "added",
    "removed",
    "modified",
    "tightened",
    "relaxed",
    "renumbered",
    "replaced",
    "clarification",
    "formatting",
    "effective_date_change",
]
EvalSplit = Literal["dev", "heldout", "all"]


class _Row(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DocumentRow(_Row):
    doc_id: str
    title: str
    source_url: str
    format: Literal["html", "pdf"]
    issue_date: date
    last_amended: date
    content_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)
    ingested_at: datetime
    doc_type: DocType | None = None
    ref: str | None = None


DateSource = Literal["registry", "rbi_text"]


class VersionRow(_Row):
    version_id: int
    doc_id: str
    version_date: date
    content_sha256: str
    is_current: bool
    publication_date: date | None = None
    effective_date: date | None = None  # only from source text or the user-confirmed registry
    source_url: str | None = None
    loaded_at: datetime | None = None
    date_source: DateSource | None = None  # where version_date came from; None = unknown


class ParagraphRow(_Row):
    para_pk: int
    doc_id: str
    version_id: int
    para_id: str
    heading_path: list[str]
    text_sha256: str
    source_url: str
    text: str | None = None  # NULL only for rows loaded before migration 3


class QueryRow(_Row):
    query_id: str | None = None  # assigned by the repository when None
    asked_at: datetime
    question: str | None = None
    question_sha256: str = Field(pattern=SHA256_PATTERN)
    answer_text: str | None
    refused: bool
    latency_ms: int | None = Field(default=None, ge=0)
    tokens_in: int | None = Field(default=None, ge=0)
    tokens_out: int | None = Field(default=None, ge=0)
    cost_inr: float | None = Field(default=None, ge=0)
    model_name: str | None = None
    config_hash: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    status: Literal["ok", "error"] = "ok"
    error_type: str | None = None
    as_of_date: date | None = None  # the date the answer was asked "as of" (None = current)

    @model_validator(mode="after")
    def _error_rows_have_no_answer(self) -> "QueryRow":
        if self.status == "error" and (self.answer_text is not None or not self.error_type):
            raise ValueError("an error row needs error_type and no answer_text")
        return self


class CitationRow(_Row):
    doc_id: str
    para_id: str
    source_url: str
    verified: bool
    version_date: date | None = None  # the stored version the paragraph was cited from


class EvalRunRow(_Row):
    run_id: str | None = None  # assigned by the repository when None
    started_at: datetime
    eval_set: str
    split: EvalSplit
    model_name: str
    config_hash: str
    metrics: dict[str, Any]


class ChangeRecordRow(_Row):
    change_id: int | None = None
    doc_id: str
    from_version_id: int
    to_version_id: int
    old_para_id: str | None
    new_para_id: str | None
    change_type: ChangeType
    summary: str
    effective_date: date | None
    evidence_old: str | None
    evidence_new: str | None
    confidence: float | None = Field(default=None, ge=0, le=1)  # rule strength, not calibrated
    human_label: ChangeType | None = None
    substantive: bool | None = None
    method: Literal["rules", "llm", "human"] = "rules"
    evidence: list[str] = Field(default_factory=list)
    created_at: datetime | None = None

    @model_validator(mode="after")
    def _some_paragraph(self) -> "ChangeRecordRow":
        if self.old_para_id is None and self.new_para_id is None:
            raise ValueError("old_para_id or new_para_id is required")
        return self


class AmendmentRow(_Row):
    """An amendment footnote exactly as stated in the source document."""

    para_id: str
    footnote_id: str
    action: AmendmentAction
    instrument: str | None
    instrument_date: date | None
    effective_date: date | None
    footnote_text: str


FetchStatus = Literal["new", "changed", "unchanged", "failed"]


class FetchLogRow(_Row):
    doc_id: str = Field(pattern=DOC_ID_PATTERN)
    url: str
    fetched_at: datetime
    status: FetchStatus
    sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)
    size_bytes: int | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, max_length=500)

    @field_validator("error", mode="before")
    @classmethod
    def _one_line(cls, value: object) -> object:
        # Server-influenced text: collapse control characters so it cannot forge log lines.
        return " ".join(value.split()) if isinstance(value, str) else value

    @model_validator(mode="after")
    def _error_iff_failed(self) -> "FetchLogRow":
        if (self.status == "failed") != (self.error is not None):
            raise ValueError("error is required exactly when status is 'failed'")
        return self


class ParseReportRow(_Row):
    doc_id: str
    content_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)
    parsed_at: datetime
    paragraphs: int = Field(ge=0)
    empty: int = Field(ge=0)
    unparsed: int = Field(ge=0)
    duplicate_ids: int = Field(ge=0)
    unresolved_refs: int = Field(ge=0)
    report: dict[str, Any]


class LabelHistoryRow(_Row):
    change_id: int
    labelled_at: datetime
    previous_label: ChangeType | None
    new_label: ChangeType
    reviewer: str = Field(min_length=1, max_length=80)
    note: str | None = Field(default=None, max_length=1000)


MonitorStatus = Literal["PENDING", "RUNNING", "SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"]
CheckOutcome = Literal["new", "changed", "unchanged", "not_modified", "failed"]


class MonitorRunRow(_Row):
    run_id: int | None = None
    started_at: datetime
    finished_at: datetime | None = None
    status: MonitorStatus
    trigger_kind: Literal["manual", "schedule"]
    sources_total: int = Field(default=0, ge=0)
    changed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    error: str | None = Field(default=None, max_length=500)


class MonitorCheckRow(_Row):
    """One source check in a monitor run (an official RBI URL and what was found there)."""

    check_id: int | None = None
    run_id: int
    doc_id: str = Field(pattern=DOC_ID_PATTERN)
    url: str
    checked_at: datetime
    outcome: CheckOutcome
    http_status: int | None = None
    etag: str | None = Field(default=None, max_length=500)
    last_modified: str | None = Field(default=None, max_length=100)
    sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)
    previous_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)
    archive_path: str | None = None
    attempts: int = Field(default=1, ge=1)
    error: str | None = Field(default=None, max_length=500)
