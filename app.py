"""Project entry point."""

import logging

from reglens import __version__, config


def main() -> None:
    logging.basicConfig(level=config.LOG_LEVEL, format="%(levelname)s %(message)s")
    log = logging.getLogger(__name__)
    log.info("saksoft-internship v%s", __version__)
    log.info("Project root: %s", config.PROJECT_ROOT)


if __name__ == "__main__":
    main()
