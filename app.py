"""Project entry point."""

import logging

from reglens import __version__, config


def main() -> None:
    settings = config.get_settings()
    logging.basicConfig(level=settings.log_level, format="%(levelname)s %(message)s")
    log = logging.getLogger(__name__)
    log.info("saksoft-internship v%s", __version__)
    log.info("Project root: %s", config.PROJECT_ROOT)
    settings.log_summary()


if __name__ == "__main__":
    main()
