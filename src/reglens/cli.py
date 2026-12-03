"""Command-line entry point: fetch | parse | index | ask | diff (added phase by phase)."""

import argparse
import logging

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
    return parser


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


def main(argv: list[str] | None = None) -> int:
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
    except RegLensError as exc:
        logger.error("%s", exc)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
