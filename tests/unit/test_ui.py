"""Smoke tests for the Streamlit UI with Streamlit's AppTest and faked services (no network)."""

from datetime import date

import pytest

from reglens.ui import pasted_paragraphs

st_testing = pytest.importorskip("streamlit.testing.v1")


def test_pasted_paragraphs_ids_and_duplicates() -> None:
    paras = pasted_paragraphs("1. First para.\n\n(a) Clause text\n\nNo number here\n\n1. Again")
    assert [p.para_id for p in paras] == ["1", "a", "P3", "1#4"]
    assert paras[1].text == "(a) Clause text"


def test_ui_renders_answer_with_citations(monkeypatch, tmp_path) -> None:
    from pydantic import SecretStr

    from reglens import config, generate, service
    from reglens.generate import Generation
    from reglens.models import Answer, Citation
    from reglens.service import AskResult

    settings = config.Settings(
        _env_file=None, data_dir=tmp_path, question_hash_key=SecretStr("k" * 40)
    )
    (tmp_path / "sources.yaml").write_text("documents: []\n", encoding="utf-8")
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(service, "load_index", lambda s: object())
    monkeypatch.setattr(generate, "chat_model", lambda *a, **k: object())
    answer = Answer(
        text="Two years [KYC §42(1)].",
        citations=[Citation(doc_id="KYC", para_id="42(1)", url="https://rbi.org.in/x")],
        refused=False,
        confidence=0.8,
    )
    gen = Generation(answer, [], [], {"KYC": date(2025, 6, 12)})
    monkeypatch.setattr(service, "ask", lambda *a, **k: AskResult(gen, None, "q1"))

    import reglens.ui as ui

    at = st_testing.AppTest.from_file(ui.__file__, default_timeout=30)
    at.run()
    assert not at.exception
    at.text_area[0].input("How often for high risk customers?")
    at.button[0].click().run()
    assert not at.exception
    shown = " ".join(m.value for m in at.markdown)
    assert "[KYC §42(1)]" in shown and "version 2025-06-12" in shown
    assert any("Two years" in s.value for s in at.success)
    assert any("Informational only" in c.value for c in at.caption)


def test_md_escape_neutralises_links_and_images() -> None:
    from reglens.ui import md_escape

    out = md_escape("See ![x](http://evil/?q=1) and [a](b) <b>")
    assert "![" not in out and "](" not in out and "<b>" not in out
