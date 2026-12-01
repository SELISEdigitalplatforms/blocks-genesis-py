import atexit
import logging

from blocks_genesis._lmt.background_logging import BackgroundHandler
from blocks_genesis._lmt.mongo_log_exporter import MongoHandler, TraceContextFilter

_background_handlers = []


class SingleLineFormatter(logging.Formatter):
    """Escapes CR and LF in the rendered line, so logged text cannot start a fake log line."""

    def formatMessage(self, record):
        return super().formatMessage(record).replace("\r", "\\r").replace("\n", "\\n")


def configure_logger():
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)

    formatter = SingleLineFormatter(
        "[%(asctime)s] [%(levelname)s] [%(TenantId)s] [%(TraceId)s] %(message)s"
    )

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    mongo_handler = MongoHandler()

    # Runs on the calling thread: the tenant and trace come from that thread's context.
    context_filter = TraceContextFilter()

    logger.handlers.clear()
    stop_background_logging()
    for target in (console_handler, mongo_handler):
        handler = BackgroundHandler(target)
        handler.addFilter(context_filter)
        handler.start()
        _background_handlers.append(handler)
        logger.addHandler(handler)


def stop_background_logging():
    """Writes every queued record, then writes later records inline. Call before stopping the Mongo log exporter."""
    while _background_handlers:
        _background_handlers.pop().stop()


atexit.register(stop_background_logging)
