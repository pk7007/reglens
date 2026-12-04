"""C4: verbatim source text separated from the AI summary, with stated dates only.

All documents and paragraphs are SYNTHETIC fixtures, not real RBI text.
"""

from datetime import date

import pytest

from reglens import present
from reglens.chunk import chunk_paragraphs
from reglens.config import Settings
from reglens.db import repository as repo
from reglens.errors import StorageError
from reglens.generate import DISCLAIMER, Generation
from reglens.models import AmendmentRef, Answer, Citation, Paragraph, SourceDoc
from reglens.retrieve import Hit
from reglens.versions import register_version

VD = date(2025, 6, 1)
URL = "https://rbi.org.in/syn"
LONG = "The regulated entity shall preserve the records for at least ten years. " * 3


def _para(pid: str, text: str, eff: date | None = None) -> Paragraph:
    refs = (
        [
            AmendmentRef(
                footnote_id="7",
                action="substituted",
                effective_date=eff,
                instrument="Synthetic circular 12",
                instrument_date=date(2025, 3, 1),
                text="synthetic footnote",
            )
        ]
        if eff
        else []
    )
    return Paragraph(
        doc_id="SYN",
        para_id=pid,
        seq=int(pid),
        heading_path=["Ch"],
        text=text,
        source_url=URL,
        version_date=VD,
        amendment_refs=refs,
    )


PARAS = [_para("1", LONG, eff=date(2025, 7, 1)), _para("2", "The bank may obtain a declaration.")]
DOC = SourceDoc(
    doc_id="SYN",
    title="Synthetic Directions",
    ref="SYN.REF.1",
    url=URL,
    format="html",
    issue_date=date(2020, 1, 1),
    last_amended=VD,
    doc_type="master_direction",
)


def _gen(*pids: str, max_chars: int = 1500, refused: bool = False) -> Generation:
    chunks = chunk_paragraphs([p for p in PARAS if p.para_id in pids], max_chars)
    hits = [Hit(c, 1.0, 0.9) for c in chunks]
    cites = [] if refused else [Citation(doc_id="SYN", para_id=p, url=URL) for p in pids]
    answer = Answer(text="Summary [SYN §1].", citations=cites, refused=refused, confidence=0.9)
    return Generation(answer, hits, [], {"SYN": VD})


@pytest.fixture
def env(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path)
    conn = repo.connect(s.db_path)
    repo.migrate(conn)
    register_version(conn, s, DOC, PARAS, version_date=VD, content_sha256="c" * 64)
    yield s, conn
    conn.close()


def test_stored_source_has_verbatim_text_metadata_and_stated_dates(env) -> None:
    s, conn = env
    (v,) = present.cited_sources(conn, s, _gen("1"))
    assert v.text_origin == "database" and v.text == LONG and not v.truncated
    assert (v.title, v.doc_type, v.ref) == ("Synthetic Directions", "master_direction", "SYN.REF.1")
    assert v.publication_date == VD and v.registry_effective_date is None
    assert v.effective_dates == [(date(2025, 7, 1), "amendment footnote 7")]


def test_no_effective_date_is_shown_as_not_stated(env) -> None:
    s, conn = env
    gen = _gen("2")
    (v,) = present.cited_sources(conn, s, gen)
    assert v.effective_dates == []
    text = present.render_answer(gen, [v])
    assert f"effective {present.NOT_STATED}" in text


def test_render_separates_summary_from_source_text(env) -> None:
    s, conn = env
    gen = _gen("1")
    text = present.render_answer(gen, present.cited_sources(conn, s, gen))
    summary_at = text.index(present.SUMMARY_HEADING)
    sources_at = text.index(present.SOURCES_HEADING)
    assert summary_at < text.index("Summary [SYN §1].") < sources_at
    assert f'"{LONG}"' in text  # verbatim, quoted
    assert "Synthetic Directions (master direction, SYN.REF.1)" in text
    assert "version 2025-06-01 | published 2025-06-01" in text
    assert "effective 2025-07-01 (amendment footnote 7)" in text
    assert "Footnote 7: substituted by Synthetic circular 12 dated 2025-03-01" in text
    assert text.rstrip().endswith(f"{DISCLAIMER}.")


def test_long_paragraph_is_cut_and_marked(env) -> None:
    _, conn = env
    s = Settings(_env_file=None, data_dir=env[0].data_dir, source_text_max_chars=200)
    gen = _gen("1")
    (v,) = present.cited_sources(conn, s, gen)
    assert v.truncated and len(v.text) <= 200
    assert "[...] (cut; see the source)" in present.render_answer(gen, [v])


def test_falls_back_to_index_text_without_database(env) -> None:
    s, _ = env
    gen = _gen("1", max_chars=200)  # paragraph split into parts: all parts are joined in order
    (v,) = present.cited_sources(None, s, gen)
    assert v.text_origin == "index" and v.title is None
    assert " ".join(v.text.split()) == " ".join(LONG.split())
    assert "retrieved index text; may be partial" in present.render_answer(gen, [v])


def test_mismatched_stored_text_is_not_shown_as_the_source(env) -> None:
    s, conn = env
    other = _para("1", "A different synthetic paragraph about something else entirely.")
    gen = _gen("1")
    gen.hits[:] = [Hit(chunk_paragraphs([other], 1500)[0], 1.0, 0.9)]
    (v,) = present.cited_sources(conn, s, gen)
    assert v.text_origin == "index" and v.text.startswith("A different")


def test_unknown_version_and_storage_errors_fall_back(env, monkeypatch) -> None:
    s, conn = env
    gen = _gen("1")
    gen.version_dates = {"SYN": date(2019, 1, 1)}  # no stored version on that date
    assert present.cited_sources(conn, s, gen)[0].text_origin == "index"

    def boom(*_a, **_k):
        raise StorageError("db unavailable")

    monkeypatch.setattr(repo, "list_versions_on", boom)
    gen.version_dates = {"SYN": VD}
    assert present.cited_sources(conn, s, gen)[0].text_origin == "index"


def test_refusal_keeps_the_plain_render(env) -> None:
    s, conn = env
    gen = _gen("1", refused=True)
    assert present.cited_sources(conn, s, gen) == []
    text = present.render_answer(gen, [])
    assert present.SUMMARY_HEADING not in text and DISCLAIMER in text


def test_different_content_on_a_stored_date_is_refused(env) -> None:
    """PR-03: a second content under an existing version date is refused, so the version and
    its snapshot are never ambiguous or overwritten (the source view then stays traceable)."""
    from reglens.errors import VersionConflictError
    from reglens.versions import snapshot_path

    s, conn = env
    snap = snapshot_path(s, "SYN", VD).read_bytes()
    changed = [_para("1", "Changed synthetic text."), PARAS[1]]
    with pytest.raises(VersionConflictError, match="confirm last_amended"):
        register_version(conn, s, DOC, changed, version_date=VD, content_sha256="d" * 64)
    assert len(repo.list_versions_on(conn, "SYN", VD)) == 1
    assert snapshot_path(s, "SYN", VD).read_bytes() == snap  # not overwritten
    (v,) = present.cited_sources(conn, s, _gen("1"))
    assert v.text_origin == "database" and v.text == LONG


def test_corrupt_stored_value_falls_back(env, monkeypatch) -> None:
    s, conn = env

    def corrupt(*_a, **_k):
        raise ValueError("Invalid isoformat string: 'not-a-date'")  # as date.fromisoformat does

    monkeypatch.setattr(repo, "paragraph_amendments", corrupt)
    (v,) = present.cited_sources(conn, s, _gen("1"))
    assert v.text_origin == "index"


def test_split_paragraph_with_some_parts_retrieved_uses_stored_text(env) -> None:
    s, conn = env
    gen = _gen("1", max_chars=200)
    assert len(gen.hits) >= 2
    del gen.hits[1]  # parts 0 and 2 retrieved, part 1 not: still the same stored paragraph
    (v,) = present.cited_sources(conn, s, gen)
    assert v.text_origin == "database" and v.text == LONG


def test_duplicate_citations_give_one_source(env) -> None:
    s, conn = env
    gen = _gen("1")
    gen.answer = gen.answer.model_copy(update={"citations": gen.answer.citations * 2})
    assert len(present.cited_sources(conn, s, gen)) == 1


def test_cut_never_splits_a_word() -> None:
    text, cut = present._cut("alpha beta gamma delta", 13)
    assert cut and text == "alpha beta"


def test_safe_url_and_control_characters(env) -> None:
    s, conn = env
    assert present.safe_url("https://rbi.org.in/a b") == "https://rbi.org.in/a%20b"
    assert present.safe_url("https://evil.example/x") is None
    assert present.safe_url("javascript:alert(1)") is None
    gen = _gen("2")
    (v,) = present.cited_sources(conn, s, gen)
    bad = present.SourceView(**{**v.__dict__, "url": "https://evil.example/x", "text": "a[31mb"})
    out = present.render_answer(gen, [bad])
    assert "evil.example" not in out and "" not in out
    assert "not an RBI https URL" in out
