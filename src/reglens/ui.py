"""Streamlit UI: ask (AI summary + verbatim cited source text with dates) and change report.
Same functions as the CLI.

Run: streamlit run src/reglens/ui.py
"""

import logging
import re
from datetime import date, timedelta

from reglens.align import Para, align, changes_only
from reglens.config import Settings, get_settings
from reglens.errors import RegLensError
from reglens.generate import DISCLAIMER
from reglens.present import (
    CUT_MARK,
    NOT_STATED,
    SOURCES_HEADING,
    SUMMARY_HEADING,
    SourceView,
    footnote_line,
    safe_url,
)

logger = logging.getLogger(__name__)

_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~$&])")
MAX_QUESTIONS_PER_SESSION = 30


def md_escape(text: str) -> str:
    """Escape markdown so model text can never render links, images or HTML."""
    return _MD_SPECIAL.sub(r"\\\1", text)


_LEAD_ID = re.compile(r"^\s*(\(?[0-9ivxlcA-Za-z]{1,6}\)|\d{1,3}(?:\.\d{1,3})*\.?)\s+")


def pasted_paragraphs(text: str) -> list[Para]:
    """Split pasted circular text into paragraphs (blank-line separated; leading number = id)."""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    paras: list[Para] = []
    seen: set[str] = set()
    for n, block in enumerate(blocks):
        match = _LEAD_ID.match(block)
        pid = match.group(1).strip("().") if match else f"P{n + 1}"
        if pid in seen:
            pid = f"{pid}#{n + 1}"
        seen.add(pid)
        paras.append(Para(pid, " ".join(block.split()), n))
    return paras


def _resources(settings: Settings):
    import streamlit as st

    @st.cache_resource(show_spinner="Loading index...")
    def load():  # cached once per server process
        from reglens.generate import chat_model
        from reglens.service import load_index

        index = load_index(settings)
        llm = chat_model(settings, settings.chat_model, settings.max_output_tokens)
        verifier = chat_model(settings, settings.verify_model, settings.verify_max_output_tokens)
        return index, llm, verifier

    return load()


def _source_expander(v: SourceView) -> None:
    """One cited paragraph: verbatim text, title, type, version and stated dates (all escaped)."""
    import streamlit as st

    label = f"[{v.doc_id} §{v.para_id}] {v.title or ''}".strip()
    with st.expander(md_escape(label), expanded=False):
        meta = f"{v.kind} | " if v.kind else ""
        st.caption(
            md_escape(
                f"{meta}version {v.version_date or 'unknown'} | published "
                f"{v.publication_date or NOT_STATED} | effective {v.effective_text}"
            )
        )
        for a in v.amendments:
            st.caption(md_escape(footnote_line(a)))
        text = v.text + (f" {CUT_MARK}" if v.truncated else "")
        quoted = ("> " + md_escape(line) for line in text.splitlines() or [""])
        st.markdown("  \n".join(quoted))  # every line quoted, so no line escapes the quote
        if v.text_origin == "index":
            st.caption(
                "Retrieved index text (the stored paragraph was not available); may be partial."
            )
        url = safe_url(v.url)
        if url:
            st.markdown(f"[{md_escape(url)}](<{url}>)")
        else:
            st.caption("Source URL not shown: not an RBI https URL.")


def ask_tab(settings: Settings) -> None:
    import streamlit as st

    from reglens.db import repository as repo
    from reglens.service import ask

    with st.form("ask"):
        question = st.text_area("Question about the indexed RBI directions", max_chars=1000)
        past = st.checkbox("Ask as of a past date (search the versions in force then)")
        as_of_value = st.date_input("As of", value=date.today(), max_value=date.today())
        submitted = st.form_submit_button("Ask")
    if not submitted or not question.strip():
        return
    if past and not isinstance(as_of_value, date):
        st.error("Choose one as-of date.")
        return
    asked = st.session_state.get("questions_asked", 0)
    if asked >= MAX_QUESTIONS_PER_SESSION:
        st.error("Question limit for this session reached. Reload later.")
        return
    st.session_state["questions_asked"] = asked + 1
    try:
        index, llm, verifier = _resources(settings)
        conn = repo.connect(settings.db_path)
        try:
            repo.migrate(conn)
            with st.spinner("Retrieving, answering and verifying..."):
                as_of = as_of_value if past and isinstance(as_of_value, date) else None
                result = ask(settings, question, index, llm, verifier, conn, as_of=as_of)
        finally:
            conn.close()
    except ValueError as exc:  # question validation: safe to show
        st.error(f"Could not answer: {exc}")
        return
    except RegLensError as exc:
        logger.error("ui ask failed: %s", type(exc).__name__)
        st.error("Could not answer right now (see server log).")
        return
    answer = result.answer
    if result.scope:
        st.info(md_escape(result.scope))
    if not answer.refused:
        st.caption(SUMMARY_HEADING)
    (st.warning if answer.refused else st.success)(md_escape(answer.text))
    if answer.citations and result.sources:
        st.markdown(f"**{SOURCES_HEADING}**")
        for v in result.sources:
            _source_expander(v)
    elif answer.citations:
        st.markdown("**Sources**")
        for c in answer.citations:
            version = result.generation.version_dates.get(c.doc_id)
            st.markdown(f"- `[{c.doc_id} §{c.para_id}]` [{c.url}]({c.url}) (version {version})")
    else:
        versions = ", ".join(f"{d} {v}" for d, v in result.generation.version_dates.items())
        if versions:
            st.caption(f"Indexed versions: {versions}")
    ver = result.verification
    if ver and ver.claims:
        with st.expander(f"Claim verification (faithfulness {ver.faithfulness})"):
            for claim in ver.claims:
                label = {True: "supported", False: "removed", None: "unverified"}[claim.supported]
                st.markdown(f"- **{label}**: {md_escape(claim.text)}")
    st.caption(
        f"confidence {answer.confidence} | latency {answer.latency_ms} ms | tokens "
        f"{answer.tokens_in}/{answer.tokens_out} | cost Rs {answer.cost_inr} | "
        f"query {result.query_id}"
    )


def changes_tab(settings: Settings) -> None:
    import streamlit as st

    from reglens.db import repository as repo
    from reglens.sources import load_sources
    from reglens.versions import diff, paragraphs_as_of

    docs = [d.doc_id for d in load_sources(settings.sources_file)]
    doc_id = st.selectbox("Document", docs)
    mode = st.radio("Compare", ["two stored versions", "pasted circular vs current"])
    if not settings.db_path.is_file():
        st.info("No database yet: run `reglens db migrate` and `reglens db load`.")
        return
    conn = repo.connect(settings.db_path)
    try:
        if mode == "two stored versions":
            old = st.date_input("Old version as of", value=date.today() - timedelta(days=730))
            new = st.date_input("New version as of", value=date.today())
            if st.button("Compare versions"):
                try:
                    old_d, new_d, result = diff(conn, settings, doc_id, old, new)
                except RegLensError as exc:
                    st.error(str(exc))
                    return
                _show_changes(st, f"{doc_id}: {old_d} -> {new_d}", changes_only(result))
        else:
            text = st.text_area("Paste the circular text (blank line between paragraphs)")
            if st.button("Compare with current version") and text.strip():
                try:
                    vd, current = paragraphs_as_of(conn, settings, doc_id, date.today())
                except RegLensError as exc:
                    st.error(str(exc))
                    return
                base = [
                    Para(p.para_id, p.text, p.seq) for p in {p.para_id: p for p in current}.values()
                ]
                result = changes_only(align(base, pasted_paragraphs(text)))
                _show_changes(st, f"{doc_id} {vd} vs pasted text", result)
    finally:
        conn.close()


def _show_changes(st, title: str, changes) -> None:
    st.markdown(f"**{title}**: {len(changes)} aligned changes")
    st.dataframe(
        [
            {
                "change": a.kind,
                "old": ", ".join(a.old_ids),
                "new": ", ".join(a.new_ids),
                "similarity": a.similarity,
            }
            for a in changes
        ]
    )
    st.caption(
        "Alignment is deterministic. Change types (tightened / relaxed) are pending labelled "
        "evaluation data; treat every row as a pointer to read both versions."
    )


def health_tab(settings: Settings) -> None:
    """Read-only system view: health checks, latest source checks, recent runs and events."""
    import streamlit as st

    from reglens.db import repository as repo
    from reglens.errors import StorageError
    from reglens.health import safe_check_health
    from reglens.notify import outbox_path, read_outbox

    report = safe_check_health(settings)
    show = {"ok": st.success, "warn": st.warning, "fail": st.error}[report.status]
    show(f"System health: {report.status.upper()}")
    # st.dataframe shows cell values as plain text (no markdown): server error text and URLs
    # are untrusted, so they must never be rendered as markdown or links
    st.dataframe(
        [{"check": c.name, "level": c.level, "detail": c.detail} for c in report.checks],
        hide_index=True,
    )
    if not settings.db_path.is_file() or report.status == "fail":
        return
    try:
        conn = repo.connect(settings.db_path)
    except StorageError:
        st.error("Database unavailable (see server log).")
        return
    try:
        if repo.schema_version(conn) < 5:
            st.info("Run `reglens db migrate` to enable monitoring.")
            return
        st.markdown("**Latest check per source**")
        st.dataframe(
            [
                {
                    "document": c.doc_id,
                    "outcome": c.outcome,
                    "checked (UTC)": f"{c.checked_at:%Y-%m-%d %H:%M}",
                    "http": c.http_status,
                    "sha256": (c.sha256 or "")[:12],
                    "error": c.error or "",
                    "official URL": c.url,
                }
                for c in repo.latest_checks(conn)
            ]
        )
        st.markdown("**Recent monitor runs**")
        st.dataframe(
            [
                {
                    "run": r.run_id,
                    "status": r.status,
                    "trigger": r.trigger_kind,
                    "started (UTC)": f"{r.started_at:%Y-%m-%d %H:%M}",
                    "sources": r.sources_total,
                    "new/changed": r.changed,
                    "failed": r.failed,
                }
                for r in repo.list_monitor_runs(conn, 10)
            ]
        )
    finally:
        conn.close()
    events = read_outbox(outbox_path(settings), limit=20)
    if events:
        st.markdown("**Recent events (outbox)**")
        st.dataframe(
            [
                {k: str(e.get(k, "")) for k in ("queued_at", "doc_id", "outcome", "url", "error")}
                for e in reversed(events)
            ]
        )


def main() -> None:
    import streamlit as st

    settings = get_settings()
    st.set_page_config(page_title="RegLens", layout="wide")
    st.title("RegLens: RBI regulatory Q&A and change report")
    st.caption(f"{DISCLAIMER}. Not compliance advice. Public RBI documents only.")
    ask, changes, health = st.tabs(["Ask", "Change report", "Monitor & health"])
    with ask:
        ask_tab(settings)
    with changes:
        changes_tab(settings)
    with health:
        health_tab(settings)


if __name__ == "__main__":
    main()
