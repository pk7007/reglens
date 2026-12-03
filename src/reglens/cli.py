"""Command-line entry point: fetch | parse | index | ask | diff (subcommands added from Phase 1)."""

import argparse
import logging

from reglens import __version__
from reglens.config import get_settings

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="reglens", description="RegLens CLI")
    parser.add_argument("--version", action="version", version=f"reglens {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    build_parser().parse_args(argv)
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(levelname)s %(name)s %(message)s")
    logger.info("reglens v%s", __version__)
    settings.log_summary()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
