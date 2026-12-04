"""Command-line entry point: fetch | parse | index | ask | diff (added phase by phase)."""

import argparse
import io
import logging
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, get_args

from reglens import __version__
from reglens.config import Settings, get_settings
from reglens.db.records import ChangeType
from reglens.errors import RegLensError, StorageError
from reglens.fetch import Format

if TYPE_CHECKING:
    from reglens.db.records import ParseReportRow
    from reglens.db.repository import Connection
    from reglens.parse import ParseReport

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
    db.add_argument(
        "action", choices=["migrate", "status", "show", "load", "backup", "verify", "restore"]
    )
    db.add_argument("--to", type=Path, help="backup file path (backup)")
    db.add_argument("--from", dest="src", type=Path, help="backup file (verify, restore)")
    db.add_argument(
        "--force", action="store_true", help="restore even if the worker or a run looks live"
    )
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
    for p in (ask, verify):
        p.add_argument(
            "--as-of",
            dest="as_of",
            type=date.fromisoformat,
            help="YYYY-MM-DD: search only the versions in force on that date",
        )
    df = sub.add_parser("diff", help="align two versions of a document (as of two dates)")
    df.add_argument("--doc", required=True)
    df.add_argument("--old", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    df.add_argument("--new", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    df.add_argument("--classify", action="store_true", help="rule-based change types + evidence")
    df.add_argument("--save", action="store_true", help="store suggestions (implies --classify)")
    ch = sub.add_parser("changes", help="list stored change suggestions or correct a label")
    ch.add_argument("action", choices=["list", "label", "history"])
    ch.add_argument("--doc")
    ch.add_argument("--id", type=int, dest="change_id")
    ch.add_argument("--type", dest="label", choices=list(get_args(ChangeType)))
    ch.add_argument("--reviewer")
    ch.add_argument("--note")
    mon = sub.add_parser("monitor", help="check the RBI sources for new or changed documents")
    mon.add_argument("action", choices=["run", "status", "loop"])
    mon.add_argument("--max-runs", type=int, help="loop: stop after this many runs")
    mon.add_argument("--only", nargs="+", metavar="DOC_ID", help="check only these documents")
    mon.add_argument("--limit", type=int, default=5, help="status: how many recent runs")
    hl = sub.add_parser("health", help="database, monitor, worker and index health")
    hl.add_argument("--json", action="store_true", help="machine-readable output")
    hl.add_argument("--require-worker", action="store_true", help="fail if the worker is down")
    ev = sub.add_parser("eval", help="evaluate on eval/qa.jsonl (dev by default)")
    ev.add_argument(
        "--stage",
        choices=["retrieval", "calibrate", "full", "adversarial", "changes"],
        default="retrieval",
    )
    ev.add_argument("--split", choices=["dev", "heldout", "all"], default="dev")
    ev.add_argument(
        "--approved-heldout",
        action="store_true",
        help="unlock the held-out split (only after the user approved the questions)",
    )
    ev.add_argument(
        "--approved-adversarial",
        action="store_true",
        help="run eval/adversarial.jsonl (only after the user approved the cases)",
    )
    return parser


def _cmd_db(args: argparse.Namespace, settings: Settings) -> int:
    from reglens.db import repository as repo

    if args.action in ("backup", "verify", "restore"):
        return _cmd_backup(args, settings)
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
        counts = (
            {t: _count(conn, t) if version >= TABLE_SINCE.get(t, 1) else "n/a" for t in repo.TABLES}
            if version
            else {}
        )
        logger.info("schema version %d; rows: %s", version, counts or "no schema (run migrate)")
        if version >= PROVENANCE_SCHEMA:
            _source_health(conn, settings)
        return 0
    finally:
        conn.close()


def _cmd_backup(args: argparse.Namespace, settings: Settings) -> int:
    """db backup --to | db verify --from | db restore --from [--force]."""
    from reglens import backup

    if args.action == "backup":
        if args.to is None:
            raise ValueError("--to is required for backup")
        check = backup.create_backup(settings, args.to)
    else:
        if args.src is None:
            raise ValueError(f"--from is required for {args.action}")
        if args.action == "restore":
            result = backup.restore_backup(settings, args.src, force=args.force)
            logger.info(
                "restored %s; next: `reglens db migrate` (if older), `reglens health`",
                result.restored_from.name,
            )
            return 0
        check = backup.verify_backup(args.src)
    if check.summary is not None:
        logger.info(
            "%s: schema %d, integrity %r, rows %s",
            check.path.name,
            check.summary.schema_version,
            check.summary.integrity[:80],
            check.summary.counts,
        )
    for problem in check.problems:
        logger.error("%s: %s", check.path.name, problem)
    if check.ok:
        logger.info(
            "%s verified (manifest %s)", check.path.name, backup.manifest_path(check.path).name
        )
    return 0 if check.ok else 1


PROVENANCE_SCHEMA = 3  # migration that added per-document provenance (fetch log, parse reports)
# tables added after the initial schema -> the migration that created them
TABLE_SINCE = {
    "paragraph_amendments": 3,
    "fetch_log": 3,
    "parse_reports": 3,
    "change_label_history": 4,
    "monitor_runs": 5,
    "monitor_checks": 5,
}


def _count(conn: "Connection", table: str) -> int:
    from reglens.db import repository as repo

    return repo.count_rows(conn, table)


def _store(settings: Settings, what: str, write: Callable[["Connection"], object]) -> None:
    """Record fetch/parse provenance; a storage failure is logged, never fatal to the command."""
    from reglens.db import repository as repo

    conn = repo.connect(settings.db_path)
    try:
        repo.migrate(conn)
        write(conn)
    except StorageError as exc:
        logger.warning("could not record %s: %s", what, exc)
    finally:
        conn.close()


def _report_row(r: "ParseReport", content_sha256: str | None) -> "ParseReportRow":
    from datetime import UTC, datetime

    from reglens.db.records import ParseReportRow

    return ParseReportRow(
        doc_id=r.doc_id,
        content_sha256=content_sha256,
        parsed_at=datetime.now(UTC),
        paragraphs=r.paragraphs,
        empty=r.empty,
        unparsed=r.unparsed,
        duplicate_ids=len(r.duplicate_ids),
        unresolved_refs=len(r.unresolved_footnote_refs),
        report=r.model_dump(mode="json"),
    )


def _source_health(conn: "Connection", settings: Settings) -> None:
    """Per document: last fetch outcome, raw file presence, last parse report, loaded versions."""
    from reglens.db import repository as repo
    from reglens.sources import load_sources

    doc_ids = (
        {d.doc_id for d in load_sources(settings.sources_file)}
        if settings.sources_file.is_file()
        else set()
    )
    for doc_id in sorted(doc_ids | set(repo.fetched_doc_ids(conn))):
        f = repo.latest_fetch(conn, doc_id)
        fetch = (
            f"{f.status} {f.fetched_at:%Y-%m-%d %H:%M}" + (f" ({f.error})" if f.error else "")
            if f
            else "never"
        )
        raw = any((settings.raw_data_dir / f"{doc_id}.{ext}").is_file() for ext in get_args(Format))
        p = repo.latest_parse_report(conn, doc_id)
        parse = (
            f"paragraphs={p.paragraphs} unparsed={p.unparsed} empty={p.empty} "
            f"duplicates={p.duplicate_ids} unresolved_refs={p.unresolved_refs}"
            if p
            else "none"
        )
        loaded = [
            f"{v.version_date}{'*' if v.is_current else ''}"
            for v in repo.list_versions(conn, doc_id)
        ]
        level = (
            logging.WARNING
            if (f and f.status == "failed") or not raw or (p and p.unparsed)
            else logging.INFO
        )
        logger.log(
            level,
            "%s: last fetch %s; raw file %s; parse %s; versions %s",
            doc_id,
            fetch,
            "present" if raw else "MISSING",
            parse,
            ", ".join(loaded) or "none",
        )


def _load_versions(conn, settings: Settings) -> int:
    from reglens.chunk import read_paragraphs
    from reglens.db import repository as repo
    from reglens.errors import VersionConflictError
    from reglens.sources import load_sources
    from reglens.versions import register_version

    repo.migrate(conn)
    conflicts = 0
    for doc in load_sources(settings.sources_file):
        path = settings.processed_data_dir / f"{doc.doc_id}.jsonl"
        if not path.is_file() or not doc.sha256:
            logger.warning("%s: not fetched/parsed yet; skipped", doc.doc_id)
            continue
        paras = list(read_paragraphs(path))
        try:
            vid = register_version(
                conn, settings, doc, paras, version_date=doc.last_amended, content_sha256=doc.sha256
            )
        except VersionConflictError as exc:  # needs a human: nothing was overwritten
            logger.error("NEEDS REVIEW: %s", exc)
            conflicts += 1
            continue
        logger.info(
            "%s: version %s (id=%d), %d paragraphs", doc.doc_id, doc.last_amended, vid, len(paras)
        )
    return 2 if conflicts else 0


def _cmd_classified_diff(args: argparse.Namespace, settings: Settings) -> int:
    from reglens.db import repository as repo
    from reglens.versions import change_report, save_changes

    conn = repo.connect(settings.db_path)
    try:
        repo.migrate(conn)
        v_old, v_new, suggestions = change_report(conn, settings, args.doc, args.old, args.new)
        saved = save_changes(conn, args.doc, v_old, v_new, suggestions) if args.save else 0
    finally:
        conn.close()
    print(  # noqa: T201
        f"{args.doc}: {v_old.version_date} -> {v_new.version_date}: {len(suggestions)} changes "
        "(rule-based suggestions; confidence = rule strength, not a probability; verify against "
        "both versions)"
    )
    for sg in suggestions:
        old_ids, new_ids = ",".join(sg.old_ids) or "-", ",".join(sg.new_ids) or "-"
        eff = f" effective {sg.effective_date}" if sg.effective_date else ""
        print(  # noqa: T201
            f"  {sg.change_type:<22} {old_ids} -> {new_ids} conf={sg.confidence}"
            f"{'' if sg.substantive else ' (non-substantive)'}{eff}: {'; '.join(sg.evidence)}"
        )
    if args.save:
        logger.info("stored %d change suggestions", saved)
    return 0


def _cmd_changes(args: argparse.Namespace, settings: Settings) -> int:
    from reglens.db import repository as repo

    if not settings.db_path.is_file():
        raise ValueError("no database (run: reglens db migrate)")
    conn = repo.connect(settings.db_path)
    try:
        repo.migrate(conn)
        if args.action == "list":
            if not args.doc:
                raise ValueError("--doc is required for list")
            for c in repo.list_change_records(conn, args.doc):
                label = f" human={c.human_label}" if c.human_label else ""
                print(  # noqa: T201
                    f"#{c.change_id} {c.change_type}{label} {c.old_para_id or '-'} -> "
                    f"{c.new_para_id or '-'} conf={c.confidence} method={c.method}"
                )
            return 0
        if args.change_id is None:
            raise ValueError("--id is required")
        if args.action == "label":
            if not args.label or not args.reviewer:
                raise ValueError("--type and --reviewer are required for label")
            e = repo.correct_change(conn, args.change_id, args.label, args.reviewer, args.note)
            logger.info(
                "change %d labelled %s (was %s) by %s",
                e.change_id,
                e.new_label,
                e.previous_label,
                e.reviewer,
            )
            return 0
        for h in repo.list_label_history(conn, args.change_id):
            print(  # noqa: T201
                f"{h.labelled_at:%Y-%m-%d %H:%M} {h.previous_label} -> {h.new_label} "
                f"by {h.reviewer}" + (f": {h.note}" if h.note else "")
            )
        return 0
    finally:
        conn.close()


def _cmd_diff(args: argparse.Namespace, settings: Settings) -> int:
    if args.classify or args.save:
        return _cmd_classified_diff(args, settings)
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
    from reglens.db import repository as repo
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
        _store(
            settings,
            "parse report",
            lambda conn, r=r, doc=doc: repo.insert_parse_report(conn, _report_row(r, doc.sha256)),
        )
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
    from reglens.db import repository as repo
    from reglens.fetch import fetch_all

    summary = fetch_all(settings, only=args.docs)
    _store(
        settings,
        "fetch log",
        lambda conn: [repo.insert_fetch_log(conn, a) for a in summary.attempts],
    )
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
        result = ask(settings, args.question, index, llm, verifier, conn, as_of=args.as_of)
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

    if args.stage == "changes":  # deterministic: needs no index and no model
        print(eval_run.dump(eval_run.changes_eval(settings)))  # noqa: T201
        return 0
    if args.stage == "adversarial" and not args.approved_adversarial:
        raise ValueError("adversarial cases need user approval: pass --approved-adversarial")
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

        if args.stage == "adversarial":
            print(eval_run.dump(eval_run.adversarial_eval(settings, ask_fn)))  # noqa: T201
            return 0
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


def _cmd_health(args: argparse.Namespace, settings: Settings) -> int:
    """Exit 0 ok, 1 warn, 2 fail (usable as a container health check)."""
    import json

    from reglens.health import render, safe_check_health

    report = safe_check_health(settings, require_worker=args.require_worker)
    text = json.dumps(report.as_dict()) if args.json else render(report)
    print(text)  # noqa: T201 - the report is the command's output
    return report.exit_code


def _cmd_monitor(args: argparse.Namespace, settings: Settings) -> int:
    """run: one monitor pass (detect + archive + record; never overwrites stored data).
    status: recent runs and their checks."""
    from reglens.db import repository as repo
    from reglens.monitor import run_monitor
    from reglens.notify import default_notifiers

    if args.action == "loop":
        import threading

        from reglens.worker import install_signal_handlers, run_loop

        stop = threading.Event()
        install_signal_handlers(stop)
        run_loop(settings, stop=stop, max_runs=args.max_runs)
        return 0
    conn = repo.connect(settings.db_path)
    try:
        repo.migrate(conn)
        if args.action == "run":
            run, _ = run_monitor(
                settings, conn, only=args.only, notifiers=default_notifiers(settings)
            )
            return 0 if run.status == "SUCCEEDED" else 1
        for run in repo.list_monitor_runs(conn, max(1, min(args.limit, 50))):
            print(  # noqa: T201 - status is the command's output
                f"run {run.run_id} {run.status} {run.trigger_kind} started"
                f" {run.started_at:%Y-%m-%d %H:%M} UTC: {run.sources_total} sources,"
                f" {run.changed} new/changed,"
                f" {run.failed} failed" + (f" ({run.error})" if run.error else "")
            )
            for c in repo.list_monitor_checks(conn, run.run_id or 0):
                print(  # noqa: T201
                    f"  {c.doc_id} {c.outcome} http={c.http_status} attempts={c.attempts}"
                    + (f" sha256={c.sha256[:12]}" if c.sha256 else "")
                    + (f" error={c.error}" if c.error else "")
                    + f" {c.url}"
                )
        return 0
    finally:
        conn.close()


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
        if args.command == "changes":
            return _cmd_changes(args, settings)
        if args.command == "monitor":
            return _cmd_monitor(args, settings)
        if args.command == "health":
            return _cmd_health(args, settings)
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
