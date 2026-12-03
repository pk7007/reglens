"""Tests for reglens.fetch. All HTTP is mocked with respx; no network."""

import hashlib
from pathlib import Path

import httpx
import pytest
import respx

from reglens.config import Settings
from reglens.errors import FetchError
from reglens.fetch import fetch_all, fetch_document
from reglens.models import SourceDoc
from reglens.sources import load_sources

HTML_URL = "https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=13141"
PDF_URL = "https://rbidocs.rbi.org.in/rdocs/notification/PDFs/169MD.PDF"
HTML_BODY = b"<html><body><h1>Know Your Customer</h1>" + b"<p>x</p>" * 200 + b"</body></html>"
PDF_BODY = b"%PDF-1.7\n" + b"0" * 2000

SOURCES = f"""\
# header
documents:
- doc_id: KYC
  title: KYC Directions
  url: {HTML_URL}
  pdf_url: {PDF_URL}
  format: html
  issue_date: 2025-11-28
  last_amended: 2026-11-27
- doc_id: CIC
  title: CIC Directions
  url: https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=12926
  format: html
  issue_date: 2025-11-28
  last_amended: 2026-07-01
"""


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        fetch_backoff_s=0,
        fetch_delay_s=0,
        fetch_max_attempts=3,
        fetch_max_bytes=100_000,
    )


@pytest.fixture
def sources_path(settings: Settings) -> Path:
    settings.data_dir.mkdir(parents=True)
    settings.sources_file.write_text(SOURCES, encoding="utf-8")
    return settings.sources_file


def _kyc(sources_path: Path) -> SourceDoc:
    return load_sources(sources_path)[0]


@respx.mock
def test_fetch_html_success(settings: Settings, sources_path: Path) -> None:
    route = respx.get(HTML_URL).mock(
        return_value=httpx.Response(200, content=HTML_BODY, headers={"content-type": "text/html"})
    )
    result = fetch_document(_kyc(sources_path), settings)
    assert result.path == settings.raw_data_dir / "KYC.html"
    assert result.path.read_bytes() == HTML_BODY
    assert result.sha256 == hashlib.sha256(HTML_BODY).hexdigest()
    assert result.format == "html"
    sent = route.calls.last.request
    assert sent.headers["user-agent"] == settings.user_agent


@respx.mock
@pytest.mark.parametrize("status", [429, 500, 503])
def test_retries_then_succeeds(settings: Settings, sources_path: Path, status: int) -> None:
    route = respx.get(HTML_URL).mock(
        side_effect=[
            httpx.Response(status),
            httpx.Response(200, content=HTML_BODY, headers={"content-type": "text/html"}),
        ]
    )
    assert fetch_document(_kyc(sources_path), settings).format == "html"
    assert route.call_count == 2


@respx.mock
def test_timeout_retried(settings: Settings, sources_path: Path) -> None:
    route = respx.get(HTML_URL).mock(
        side_effect=[
            httpx.ReadTimeout("slow"),
            httpx.Response(200, content=HTML_BODY, headers={"content-type": "text/html"}),
        ]
    )
    fetch_document(_kyc(sources_path), settings)
    assert route.call_count == 2


@respx.mock
def test_falls_back_to_pdf(settings: Settings, sources_path: Path) -> None:
    html = respx.get(HTML_URL).mock(return_value=httpx.Response(503))
    respx.get(PDF_URL).mock(
        return_value=httpx.Response(
            200, content=PDF_BODY, headers={"content-type": "application/pdf"}
        )
    )
    result = fetch_document(_kyc(sources_path), settings)
    assert html.call_count == settings.fetch_max_attempts
    assert result.format == "pdf"
    assert result.path.name == "KYC.pdf"


@respx.mock
def test_all_fail_raises(settings: Settings, sources_path: Path) -> None:
    respx.get(HTML_URL).mock(return_value=httpx.Response(500))
    respx.get(PDF_URL).mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(FetchError, match="KYC"):
        fetch_document(_kyc(sources_path), settings)
    assert not (settings.raw_data_dir / "KYC.html").exists()


@respx.mock
def test_404_not_retried(settings: Settings, sources_path: Path) -> None:
    route = respx.get(HTML_URL).mock(return_value=httpx.Response(404))
    respx.get(PDF_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(FetchError):
        fetch_document(_kyc(sources_path), settings)
    assert route.call_count == 1


@respx.mock
def test_redirect_off_allowlist_blocked(settings: Settings, sources_path: Path) -> None:
    respx.get(HTML_URL).mock(
        return_value=httpx.Response(302, headers={"location": "https://evil.example/steal"})
    )
    evil = respx.get("https://evil.example/steal").mock(return_value=httpx.Response(200))
    respx.get(PDF_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(FetchError):
        fetch_document(_kyc(sources_path), settings)
    assert evil.call_count == 0


@respx.mock
def test_oversize_rejected(settings: Settings, sources_path: Path) -> None:
    big = b"<html>" + b"x" * 200_000
    respx.get(HTML_URL).mock(
        return_value=httpx.Response(200, content=big, headers={"content-type": "text/html"})
    )
    respx.get(PDF_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(FetchError):
        fetch_document(_kyc(sources_path), settings)


@respx.mock
def test_wrong_content_rejected(settings: Settings, sources_path: Path) -> None:
    respx.get(HTML_URL).mock(
        return_value=httpx.Response(200, content=b"short", headers={"content-type": "text/html"})
    )
    respx.get(PDF_URL).mock(
        return_value=httpx.Response(200, content=HTML_BODY, headers={"content-type": "text/html"})
    )
    with pytest.raises(FetchError):
        fetch_document(_kyc(sources_path), settings)


@respx.mock
def test_fetch_all_records_hashes_and_waits(settings: Settings, sources_path: Path) -> None:
    respx.get(HTML_URL).mock(
        return_value=httpx.Response(200, content=HTML_BODY, headers={"content-type": "text/html"})
    )
    respx.get("https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=12926").mock(
        return_value=httpx.Response(500)
    )
    sleeps: list[float] = []
    results = fetch_all(settings, sleep=sleeps.append)
    assert [r.doc_id for r in results.ok] == ["KYC"]
    assert results.failed == ["CIC"]
    assert len(sleeps) == 1
    docs = {d.doc_id: d for d in load_sources(sources_path)}
    assert docs["KYC"].sha256 == hashlib.sha256(HTML_BODY).hexdigest()
    assert docs["CIC"].sha256 is None


@respx.mock
def test_fetch_all_only_filter(settings: Settings, sources_path: Path) -> None:
    respx.get(HTML_URL).mock(
        return_value=httpx.Response(200, content=HTML_BODY, headers={"content-type": "text/html"})
    )
    results = fetch_all(settings, only=["KYC"], sleep=lambda _s: None)
    assert [r.doc_id for r in results.ok] == ["KYC"]


def test_fetch_all_unknown_only(settings: Settings, sources_path: Path) -> None:
    with pytest.raises(FetchError, match="unknown"):
        fetch_all(settings, only=["NOPE"], sleep=lambda _s: None)


@respx.mock
@pytest.mark.parametrize("error", [httpx.Response(429), httpx.ReadTimeout("slow")])
def test_retries_exhausted(settings: Settings, sources_path: Path, error: object) -> None:
    route = respx.get(HTML_URL).mock(side_effect=[error] * settings.fetch_max_attempts)
    respx.get(PDF_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(FetchError):
        fetch_document(_kyc(sources_path), settings)
    assert route.call_count == settings.fetch_max_attempts


@respx.mock
def test_retry_after_honoured_and_capped(settings: Settings) -> None:
    from reglens.fetch import _download, make_client

    s = settings.model_copy(
        update={"fetch_backoff_s": 0.5, "fetch_max_wait_s": 10, "fetch_max_attempts": 4}
    )
    respx.get(HTML_URL).mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "7"}),
            httpx.Response(503, headers={"retry-after": "999"}),
            httpx.Response(503),
            httpx.Response(200, content=HTML_BODY),
        ]
    )
    waits: list[float] = []
    with make_client(s) as client:
        assert _download(client, HTML_URL, s, sleep=waits.append) == HTML_BODY
    assert waits[0] == 7  # Retry-After beats the 0.5 s backoff
    assert waits[1] == 10  # capped at fetch_max_wait_s
    assert 0 < waits[2] <= 10  # plain exponential backoff


@respx.mock
def test_malformed_content_length_uses_stream_cap(settings: Settings, sources_path: Path) -> None:
    respx.get(HTML_URL).mock(
        return_value=httpx.Response(
            200, content=HTML_BODY, headers={"content-type": "text/html", "content-length": "abc"}
        )
    )
    assert fetch_document(_kyc(sources_path), settings).format == "html"


@respx.mock
def test_declared_oversize_rejected(settings: Settings, sources_path: Path) -> None:
    route = respx.get(HTML_URL).mock(
        return_value=httpx.Response(200, headers={"content-length": str(10**9)}, content=b"")
    )
    respx.get(PDF_URL).mock(return_value=httpx.Response(404))
    with pytest.raises(FetchError):
        fetch_document(_kyc(sources_path), settings)
    assert route.call_count == 1


@respx.mock
def test_write_failure_does_not_abort_batch(
    settings: Settings, sources_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.get(HTML_URL).mock(
        return_value=httpx.Response(200, content=HTML_BODY, headers={"content-type": "text/html"})
    )
    respx.get("https://rbi.org.in/scripts/BS_ViewMasDirections.aspx?id=12926").mock(
        return_value=httpx.Response(200, content=HTML_BODY, headers={"content-type": "text/html"})
    )
    real = __import__("reglens.fetch", fromlist=["atomic_write_bytes"]).atomic_write_bytes

    def flaky(path: Path, data: bytes) -> None:
        if path.name == "KYC.html":
            raise OSError("disk full")
        real(path, data)

    monkeypatch.setattr("reglens.fetch.atomic_write_bytes", flaky)
    results = fetch_all(settings, sleep=lambda _s: None)
    assert results.failed == ["KYC"]
    assert [r.doc_id for r in results.ok] == ["CIC"]
