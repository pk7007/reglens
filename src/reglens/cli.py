"""Command-line entry point: fetch | parse | index | ask | diff (added phase by phase)."""

import argparse
import io
import logging
import sys
from datetime import date
from pathlib import Path

from reglens import __version__
from reglens.config import Settings, get_settings
from reglens.errors import RegLensError

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="reglens", description="RegLens CLI")
    parser.add_argument("--version", action="version", version=f"reglens {__version__}")
    sub = parser.add_subparsers(dest="command")
    fetch = sub.add_parser("fetch", help="download RBI documents listed in data/sources.yaml")
    fetch.add_argument("--doc", action="append", dest="docs", help="doc_id (repeatable)")
    parse = sub.add_parser("parse", help="parse data/raw into data/processed/<doc_id>.jsonl")
    parse.add_argument("--doc", action="append", dest="docs", help="doc_id (repeatable)")
    db = sub.add_parser("db", help="SQLite audit store (data/reglens.db)")
    db.add_argument("action", choices=["migrate", "status", "show", "load", "backup"])
    db.add_argument("--to", type=Path, help="backup file path (backup)")
    db.add_argument("--last", type=int, default=5, help="rows to show (show)")
    sub.add_parser("index", help="chunk data/processed and build data/index (Chroma + BM25)")
    search = sub.add_parser("search", help="retrieve the top paragraphs for a query")
    search.add_argument("query")
    search.add_argument("--mode", choices=["rrf", "ensemble", "vector", "bm25"])
    ask = sub.add_parser("ask", help="answer a question with citations (logged to SQLite)")
    ask.add_argument("question")
    ask.add_argument("--no-verify", action="store_true", help="skip claim verification")
    verify = sub.add_parser("verify", help="ask, then show the claim-level verification")
    verify.add_argument("question")
    df = sub.add_parser("diff", help="align two versions of a document (as of two dates)")
    df.add_argument("--doc", required=True)
    df.add_argument("--old", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    df.add_argument("--new", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    ev = sub.add_parser("eval", help="evaluate on eval/qa.jsonl (dev by default)")
    ev.add_argument("--stage", choices=["retrieval", "calibrate", "full"], default="retrieval")
    ev.add_argument("--split", choices=["dev", "heldout", "all"], default="dev")
    ev.add_argument(
        "--approved-heldout",
        action="store_true",
        help="unlock the held-out split (only after the user approved the questions)",
    )
    return parser


def _cmd_db(args: argparse.Namespace, settings: Settings) -> int:
    from reglens.db import repository as repo

    if args.action in ("status", "show") and not settings.db_path.is_file():
        logger.info("no database at %s (run: reglens db migrate)", settings.db_path)
        return 0
    conn = repo.connect(settings.db_path)
    try:
        if args.action == "migrate":
            applied = repo.migrate(conn)
            logger.info(
                "migrations applied: %d; schema version %d", applied, repo.schema_version(conn)
            )
            return 0
        if args.action == "backup":
            if args.to is None:
                raise ValueError("--to is required for backup")
            repo.backup(conn, args.to)
            logger.info("backup written to %s", args.to)
            return 0
        if args.action == "load":
            return _load_versions(conn, settings)
        if args.action == "show":
            limit = max(1, min(args.last, 100))
            for q in repo.list_recent_queries(conn, limit):
                logger.info(
                    "query %s %s status=%s refused=%s latency_ms=%s tokens=%s/%s cost_inr=%s "
                    "model=%s",
                    q.query_id,
                    q.asked_at.isoformat(),
                    q.status,
                    q.refused,
                    q.latency_ms,
                    q.tokens_in,
                    q.tokens_out,
                    q.cost_inr,
                    q.model_name,
                )
            for r in repo.list_eval_runs(conn, limit):
                logger.info(
                    "eval_run %s %s set=%s split=%s model=%s metrics=%s",
                    r.run_id,
                    r.started_at.isoformat(),
                    r.eval_set,
                    r.split,
                    r.model_name,
                    r.metrics,
                )
            return 0
        version = repo.schema_version(conn)
        counts = {t: repo.count_rows(conn, t) for t in repo.TABLES} if version else {}
        logger.info("schema version %d; rows: %s", version, counts or "no schema (run migrate)")
        return 0
    finally:
        conn.close()


def _load_versions(conn, settings: Settings) -> int:
    from reglens.chunk import read_paragraphs
    from reglens.db import repository as repo
    from reglens.sources import load_sources
    from reglens.versions import register_version

    repo.migrate(conn)
    for doc in load_sources(settings.sources_file):
        path = settings.processed_data_dir / f"{doc.doc_id}.jsonl"
        if not path.is_file() or not doc.sha256:
            logger.warning("%s: not fetched/parsed yet; skipped", doc.doc_id)
            continue
        paras = list(read_paragraphs(path))
        vid = register_version(
            conn, settings, doc, paras, version_date=doc.last_amended, content_sha256=doc.sha256
        )
        logger.info(
            "%s: version %s (id=%d), %d paragraphs", doc.doc_id, doc.last_amended, vid, len(paras)
        )
    return 0


def _cmd_diff(args: argparse.Namespace, settings: Settings) -> int:
    from reglens.align import changes_only
    from reglens.db import repository as repo
    from reglens.versions import diff

    conn = repo.connect(settings.db_path)
    try:
        old_d, new_d, result = diff(conn, settings, args.doc, args.old, args.new)
    finally:
        conn.close()
    changes = changes_only(result)
    print(f"{args.doc}: {old_d} -> {new_d}: {len(changes)} aligned changes (unclassified)")  # noqa: T201
    for a in changes:
        old_ids, new_ids = ",".join(a.old_ids) or "-", ",".join(a.new_ids) or "-"
        print(f"  {a.kind:<10} {old_ids} -> {new_ids} sim={a.similarity}")  # noqa: T201
    return 0


def _cmd_parse(args: argparse.Namespace, settings: Settings) -> int:
    from reglens.parse import parse_document
    from reglens.sources import load_sources

    docs = load_sources(settings.sources_file)
    if args.docs:
        unknown = set(args.docs) - {d.doc_id for d in docs}
        if unknown:
            raise RegLensError(f"unknown doc_id(s): {sorted(unknown)}")
        docs = [d for d in docs if d.doc_id in set(args.docs)]
    failed = 0
    for doc in docs:
        try:
            r = parse_document(doc, settings.raw_data_dir, settings.processed_data_dir).report
        except RegLensError as exc:
            logger.error("%s", exc)
            failed += 1
            continue
        logger.info(
            "%s: paragraphs=%d numbered=%d unnumbered=%d merged=%d headings=%d footnotes=%d "
            "out_of_scope=%d front_matter=%d toc=%d empty=%d unparsed=%d duplicates=%s "
            "unresolved_refs=%d unreferenced_footnotes=%d",
            r.doc_id,
            r.paragraphs,
            r.numbered,
            r.unnumbered,
            r.merged,
            r.headings,
            r.footnotes,
            r.out_of_scope,
            r.front_matter,
            r.toc_skipped,
            r.empty,
            r.unparsed,
            r.duplicate_ids or "none",
            len(r.unresolved_footnote_refs),
            len(r.unreferenced_footnotes),
        )
    return 1 if failed else 0


def _cmd_fetch(args: argparse.Namespace, settings: Settings) -> int:
    from reglens.fetch import fetch_all

    summary = fetch_all(settings, only=args.docs)
    for r in summary.ok:
        logger.info("fetched %s: %s %d bytes", r.doc_id, r.format, r.size_bytes)
    if summary.failed:
        logger.error("failed: %s", ", ".join(summary.failed))
        return 1
    return 0


def _cmd_index(settings: Settings) -> int:
    from reglens.service import build_index

    stats = build_index(settings)
    for doc_id, n in stats.chunks_per_doc.items():
        logger.info("%s: %d paragraphs -> %d chunks", doc_id, stats.paragraphs_per_doc[doc_id], n)
    logger.info("chroma: %d added, %d stale removed", stats.added, stats.removed)
    return 0


def _cmd_search(args: argparse.Namespace, settings: Settings) -> int:
    from reglens.service import load_index

    result = load_index(settings).search(args.query[:1000], mode=args.mode)
    logger.info("mode=%s max_relevance=%.3f", result.mode, result.max_relevance)
    for rank, hit in enumerate(result.hits, 1):
        rel = "-" if hit.relevance is None else f"{hit.relevance:.3f}"
        logger.info(
            "%d. [%s §%s] score=%.4f rel=%s %s",
            rank,
            hit.chunk.doc_id,
            hit.chunk.para_id,
            hit.score,
            rel,
            hit.chunk.text[:90],
        )
    return 0


def _cmd_ask(args: argparse.Namespace, settings: Settings, *, show_claims: bool) -> int:
    from reglens.db import repository as repo
    from reglens.generate import chat_model
    from reglens.service import ask, load_index

    index = load_index(settings)
    llm = chat_model(settings, settings.chat_model, settings.max_output_tokens)
    verifier = (
        None
        if getattr(args, "no_verify", False)
        else chat_model(settings, settings.verify_model, settings.verify_max_output_tokens)
    )
    conn = repo.connect(settings.db_path)
    try:
        repo.migrate(conn)
        result = ask(settings, args.question, index, llm, verifier, conn)
    finally:
        conn.close()
    print(result.render())  # noqa: T201 - the answer is the command's output
    a = result.answer
    ver = result.verification
    logger.info(
        "query_id=%s refused=%s confidence=%s latency_ms=%s tokens=%s/%s cost_inr=%s "
        "faithfulness=%s",
        result.query_id,
        a.refused,
        a.confidence,
        a.latency_ms,
        a.tokens_in,
        a.tokens_out,
        a.cost_inr,
        ver.faithfulness if ver else None,
    )
    if show_claims and ver:
        for claim in ver.claims:
            status = {True: "SUPPORTED", False: "REMOVED", None: "UNVERIFIED"}[claim.supported]
            print(f"  {status}: {claim.text} ({claim.reason})")  # noqa: T201
    return 0


def _cmd_eval(args: argparse.Namespace, settings: Settings) -> int:
    from reglens import eval_run
    from reglens.service import load_index

    index = load_index(settings)
    if args.stage == "calibrate":
        cal = eval_run.calibrate(settings, index)
        logger.info("threshold=%s (set REFUSAL_THRESHOLD / config default)", cal["threshold"])
        return 0
    if args.stage == "retrieval":
        out = eval_run.retrieval_eval(
            settings, index, args.split, allow_heldout=args.approved_heldout
        )
        print(eval_run.comparison_table(out))  # noqa: T201
        if args.split == "dev":
            eval_run.retrieval_comparison_report(
                index,
                out,
                eval_run.EVAL_DIR / "retrieval_comparison.md",
                eval_run.comparison_notes(out, settings.retrieval_mode),
            )
        return 0
    from reglens.db import repository as repo
    from reglens.generate import chat_model
    from reglens.service import ask

    llm = chat_model(settings, settings.chat_model, settings.max_output_tokens)
    verifier = chat_model(settings, settings.verify_model, settings.verify_max_output_tokens)
    conn = repo.connect(settings.db_path)
    try:
        repo.migrate(conn)

        def ask_fn(question: str) -> "eval_run.AskOutcome":
            return eval_run.ask_outcome(ask(settings, question, index, llm, verifier, conn))

        metrics, results = eval_run.full_eval(
            settings, index, args.split, allow_heldout=args.approved_heldout, ask_fn=ask_fn
        )
    finally:
        conn.close()
    name = "qa_report.md" if args.split == "heldout" else f"qa_{args.split}_report.md"
    eval_run.write_report(
        eval_run.EVAL_DIR / name,
        f"RegLens QA evaluation ({args.split})",
        args.split,
        metrics,
        results,
        [
            f"retrieval={settings.retrieval_mode}, top_k={settings.top_k}, "
            f"threshold={settings.refusal_threshold}, chat={settings.chat_model}, "
            f"verify={settings.verify_model}, config_hash={settings.config_hash()}",
            "Latency excludes client-side pacing between questions (free-tier rate limit).",
        ],
    )
    print(eval_run.dump(metrics))  # noqa: T201
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252 (no ₹ or §)
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(levelname)s %(name)s %(message)s")
    logger.info("reglens v%s", __version__)
    settings.log_summary()
    if args.command is None:
        parser.print_help()
        return 0
    try:
        if args.command == "fetch":
            return _cmd_fetch(args, settings)
        if args.command == "parse":
            return _cmd_parse(args, settings)
        if args.command == "db":
            return _cmd_db(args, settings)
        if args.command == "index":
            return _cmd_index(settings)
        if args.command == "search":
            return _cmd_search(args, settings)
        if args.command == "diff":
            return _cmd_diff(args, settings)
        if args.command == "eval":
            return _cmd_eval(args, settings)
        if args.command in ("ask", "verify"):
            return _cmd_ask(args, settings, show_claims=args.command == "verify")
    except (RegLensError, ValueError) as exc:
        logger.error("%s", exc)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
