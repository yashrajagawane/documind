import logging


def configure_logging() -> None:
    # Force a single application format even when a server framework preconfigures logging.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        force=True,
    )
