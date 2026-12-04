"""Pydantic records shared across the pipeline."""

from datetime import date
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

ALLOWED_HOSTS = frozenset({"rbi.org.in", "www.rbi.org.in", "rbidocs.rbi.org.in"})
SHA256_PATTERN = r"^[0-9a-f]{64}$"
DOC_ID_PATTERN = r"^[A-Z][A-Z0-9_]{1,31}$"
DocType = Literal["master_direction", "master_circular", "circular", "notification"]
# RBI paragraph ids such as 38(1), 3(a)(ii), I-A, 41#2 (duplicate suffix); no spaces or newlines.
PARA_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9()#.\-]{0,63}$"


def check_allowed_url(url: str) -> str:
    """Raise ValueError unless url is https on an RBI host."""
    parsed = urlparse(url)
    try:
        port = parsed.port
    except ValueError:
        port = -1
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() not in ALLOWED_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or "\\" in url
    ):
        raise ValueError(f"URL must be plain https on {sorted(ALLOWED_HOSTS)}")
    return url


class SourceDoc(BaseModel):
    """One RBI source document entry from data/sources.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_id: str = Field(pattern=DOC_ID_PATTERN)
    title: str = Field(min_length=3)
    ref: str | None = None
    url: HttpUrl
    pdf_url: HttpUrl | None = None
    format: Literal["html", "pdf"]
    issue_date: date
    last_amended: date
    scope_chapter: str | None = Field(default=None, pattern=r"^[IVXL]+A?$")
    doc_type: DocType | None = None
    # Only set when the RBI text states it and the user confirmed it; never inferred.
    effective_date: date | None = None
    sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)

    @field_validator("url", "pdf_url")
    @classmethod
    def _rbi_only(cls, value: HttpUrl | None) -> HttpUrl | None:
        if value is not None:
            check_allowed_url(str(value))
        return value

    @model_validator(mode="after")
    def _dates_ordered(self) -> "SourceDoc":
        if self.last_amended < self.issue_date:
            raise ValueError("last_amended is before issue_date")
        return self


class SourcesFile(BaseModel):
    """Top-level structure of data/sources.yaml."""

    model_config = ConfigDict(extra="forbid")

    documents: list[SourceDoc]

    @model_validator(mode="after")
    def _unique_ids(self) -> "SourcesFile":
        ids = [d.doc_id for d in self.documents]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate doc_id: {dupes}")
        return self


AmendmentAction = Literal["inserted", "substituted", "deleted", "amended", "renumbered", "other"]


class AmendmentRef(BaseModel):
    """An amendment footnote attached to a paragraph."""

    model_config = ConfigDict(frozen=True)

    footnote_id: str
    action: AmendmentAction
    effective_date: date | None = None
    instrument: str | None = None
    instrument_date: date | None = None
    text: str


class Paragraph(BaseModel):
    """One citable paragraph of an RBI document: the unit cited as [DOC_ID §para_id]."""

    model_config = ConfigDict(frozen=True)

    doc_id: str
    para_id: str
    seq: int = Field(ge=0)
    chapter: str | None = None
    heading_path: list[str]
    text: str = Field(min_length=1)
    footnotes: list[str] = Field(default_factory=list)
    amendment_refs: list[AmendmentRef] = Field(default_factory=list)
    source_url: str
    version_date: date


class Citation(BaseModel):
    """A citation in an answer, rendered as [DOC_ID §para_id]."""

    model_config = ConfigDict(frozen=True)

    doc_id: str = Field(pattern=DOC_ID_PATTERN)
    para_id: str = Field(pattern=PARA_ID_PATTERN)
    url: str


class Answer(BaseModel):
    """A generated (or refused) answer, as in PROJECT_BRIEF §8."""

    model_config = ConfigDict(frozen=True)

    text: str
    citations: list[Citation] = Field(default_factory=list)
    refused: bool
    confidence: float | None = Field(default=None, ge=0, le=1)
    latency_ms: int | None = Field(default=None, ge=0)
    tokens_in: int | None = Field(default=None, ge=0)
    tokens_out: int | None = Field(default=None, ge=0)
    cost_inr: float | None = Field(default=None, ge=0)
