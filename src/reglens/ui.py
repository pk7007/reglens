"""Streamlit UI: ask (citations + version dates) and change report. Same functions as the CLI.

Run: streamlit run src/reglens/ui.py
"""

import logging
import re
from datetime import date, timedelta

from reglens.align import Para, align, changes_only
from reglens.config import Settings, get_settings
from reglens.errors import RegLensError
from reglens.generate import DISCLAIMER

logger = logging.getLogger(__name__)

_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~$])")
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


def ask_tab(settings: Settings) -> None:
    import streamlit as st

    from reglens.db import repository as repo
    from reglens.service import ask

    with st.form("ask"):
        question = st.text_area("Question about the indexed RBI directions", max_chars=1000)
        submitted = st.form_submit_button("Ask")
    if not submitted or not question.strip():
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
                result = ask(settings, question, index, llm, verifier, conn)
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
    (st.warning if answer.refused else st.success)(md_escape(answer.text))
    if answer.citations:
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


def main() -> None:
    import streamlit as st

    settings = get_settings()
    st.set_page_config(page_title="RegLens", layout="wide")
    st.title("RegLens: RBI regulatory Q&A and change report")
    st.caption(f"{DISCLAIMER}. Not compliance advice. Public RBI documents only.")
    ask, changes = st.tabs(["Ask", "Change report"])
    with ask:
        ask_tab(settings)
    with changes:
        changes_tab(settings)


if __name__ == "__main__":
    main()
