"""Logging writes on a background thread: the thread that logs only queues the record.

Formatting a traceback and writing to a console or a pipe used to run on the event loop. These tests check
which thread does the work, that nothing is lost or changed on the way, and that shutdown cannot hang.
"""
import io
import logging
import sys
import threading
import time
from datetime import datetime, timezone
from queue import Queue
from unittest.mock import MagicMock

import pytest

from blocks_genesis._auth.blocks_context import BlocksContext, BlocksContextManager
from blocks_genesis._lmt import background_logging, log_config
from blocks_genesis._lmt.background_logging import BackgroundHandler
from blocks_genesis._lmt.log_config import SingleLineFormatter
from blocks_genesis._lmt.mongo_log_exporter import MongoBatchLogger, MongoHandler, TraceContextFilter


class Recorder(logging.Handler):
    def __init__(self, delay=0.0):
        super().__init__()
        self.delay = delay
        self.seen = []

    def emit(self, record):
        if self.delay:
            time.sleep(self.delay)
        self.seen.append((threading.get_ident(), record))


def _logger(name, handler):
    logger = logging.getLogger(name)
    logger.handlers.clear()
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    return logger


@pytest.fixture
def background():
    started = []

    def make(target, queue_size=background_logging.LOG_HANDOFF_QUEUE_SIZE):
        handler = BackgroundHandler(target, queue_size)
        handler.start()
        started.append(handler)
        return handler

    yield make
    for handler in started:
        handler.stop()


def test_the_target_runs_on_another_thread(background):
    recorder = Recorder()
    handler = background(recorder)
    _logger("bg.thread", handler).info("hello")

    handler.stop()

    assert len(recorder.seen) == 1
    assert recorder.seen[0][0] != threading.get_ident()


def test_logging_does_not_wait_for_a_slow_target(background):
    recorder = Recorder(delay=0.2)
    handler = background(recorder)
    logger = _logger("bg.slow", handler)

    started = time.perf_counter()
    for index in range(5):
        logger.info("line %s", index)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.1
    handler.stop()
    assert [record.getMessage() for _, record in recorder.seen] == [f"line {index}" for index in range(5)]


def test_the_message_is_fixed_when_it_is_logged(background):
    recorder = Recorder(delay=0.1)
    handler = background(recorder)
    logger = _logger("bg.snapshot", handler)
    items = ["a"]

    logger.info("items %s", items)
    items.append("b")
    handler.stop()

    assert recorder.seen[0][1].getMessage() == "items ['a']"


def test_the_record_the_caller_holds_is_not_changed(background):
    handler = background(Recorder())
    record = logging.LogRecord("bg.copy", logging.INFO, __file__, 1, "n=%s", (5,), None)

    handler.handle(record)

    assert record.msg == "n=%s"
    assert record.args == (5,)


def test_the_traceback_is_formatted_on_the_background_thread(background):
    formatted_on = []

    class Formatter(logging.Formatter):
        def formatException(self, exc_info):
            formatted_on.append(threading.get_ident())
            return super().formatException(exc_info)

    sink = io.StringIO()
    console = logging.StreamHandler(sink)
    console.setFormatter(Formatter("%(message)s"))
    handler = background(console)
    logger = _logger("bg.traceback", handler)

    try:
        raise ValueError("boom")
    except ValueError:
        logger.exception("failed")
    handler.stop()

    assert formatted_on and formatted_on[0] != threading.get_ident()
    assert "ValueError: boom" in sink.getvalue()


def test_the_exception_text_for_mongo_is_built_on_the_background_thread(background):
    built_on = []
    batch = MongoBatchLogger.__new__(MongoBatchLogger)
    batch.queue = Queue()
    batch._dropped = 0
    batch._dropped_lock = threading.Lock()
    batch._service_name = "svc"
    original = MongoBatchLogger.enqueue

    def enqueue(record):
        built_on.append(threading.get_ident())
        original(batch, record)

    batch.enqueue = enqueue
    previous = MongoHandler._mongo_logger
    MongoHandler._mongo_logger = batch
    try:
        handler = background(MongoHandler())
        handler.addFilter(TraceContextFilter())
        logger = _logger("bg.mongo", handler)
        try:
            raise RuntimeError("worker crashed")
        except RuntimeError:
            logger.exception("failed")
        handler.stop()
    finally:
        MongoHandler._mongo_logger = previous

    document = batch.queue.get_nowait()
    assert built_on[0] != threading.get_ident()
    assert document["Exception"].endswith("RuntimeError: worker crashed")
    assert document["Message"] == "failed"


def test_the_tenant_of_the_calling_context_reaches_the_target(background):
    recorder = Recorder()
    handler = background(recorder)
    handler.addFilter(TraceContextFilter())
    logger = _logger("bg.context", handler)
    context = BlocksContext(
        tenant_id="tenant-7", roles=[], user_id="u", is_authenticated=True, request_uri="/x", organization_id="o",
        expire_on=None, email="", permissions=[], user_name="", phone_number="", display_name="", oauth_token="",
        original_tenant_id="tenant-7", application_domain="", impersonated=False,
    )
    BlocksContextManager.set_context(context)
    try:
        logger.info("in a request")
        handler.stop()
    finally:
        BlocksContextManager.clear_context()

    assert recorder.seen[0][1].TenantId == "tenant-7"


def test_the_document_time_is_when_the_record_was_created(background):
    batch = MongoBatchLogger.__new__(MongoBatchLogger)
    batch.queue = Queue()
    batch._dropped = 0
    batch._dropped_lock = threading.Lock()
    batch._service_name = "svc"
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "m", None, None)
    record.TenantId, record.TraceId, record.SpanId = "t", "tr", "sp"
    record.created = 1_700_000_000.5

    batch.enqueue(record)

    assert batch.queue.get_nowait()["Timestamp"] == datetime.fromtimestamp(1_700_000_000.5, timezone.utc)


def test_a_full_queue_drops_the_newest_records_without_blocking(background, capsys):
    release = threading.Event()

    class Blocked(logging.Handler):
        def emit(self, record):
            release.wait(10)

    handler = background(Blocked(), queue_size=3)
    logger = _logger("bg.full", handler)

    started = time.perf_counter()
    for index in range(50):
        logger.info("line %s", index)
    elapsed = time.perf_counter() - started
    release.set()
    handler.stop()

    assert elapsed < 0.5
    assert "dropped" in capsys.readouterr().err


def test_a_record_that_fails_to_write_does_not_stop_the_next_ones(background, capsys):
    class Flaky(logging.Handler):
        def __init__(self):
            super().__init__()
            self.written = []

        def handle(self, record):
            if record.getMessage() == "bad":
                raise RuntimeError("target failed")
            self.written.append(record.getMessage())
            return True

    flaky = Flaky()
    handler = background(flaky)
    logger = _logger("bg.flaky", handler)

    logger.info("one")
    logger.info("bad")
    logger.info("two")
    handler.stop()

    assert flaky.written == ["one", "two"]
    assert "could not be written" in capsys.readouterr().err


def test_a_message_that_cannot_be_formatted_does_not_break_logging(background):
    recorder = Recorder()
    handler = background(recorder)
    logger = _logger("bg.badformat", handler)
    previous = logging.raiseExceptions
    logging.raiseExceptions = False
    try:
        logger.info("needs %s and %s", "one")
        logger.info("fine")
        handler.stop()
    finally:
        logging.raiseExceptions = previous

    assert [record.getMessage() for _, record in recorder.seen] == ["fine"]


def test_stop_writes_everything_that_was_queued(background):
    recorder = Recorder(delay=0.01)
    handler = background(recorder)
    logger = _logger("bg.flush", handler)

    for index in range(30):
        logger.info("line %s", index)
    handler.stop()

    assert len(recorder.seen) == 30


def test_after_stop_records_are_written_inline(background):
    recorder = Recorder()
    handler = background(recorder)
    logger = _logger("bg.inline", handler)

    handler.stop()
    logger.info("late line")

    assert recorder.seen[0][0] == threading.get_ident()
    assert recorder.seen[0][1].getMessage() == "late line"


def test_stop_twice_is_safe(background):
    handler = background(Recorder())

    handler.stop()
    handler.stop()


def test_stop_does_not_hang_on_a_blocked_target(background, monkeypatch):
    monkeypatch.setattr(background_logging, "STOP_TIMEOUT_SECONDS", 0.3)
    release = threading.Event()

    class Blocked(logging.Handler):
        def emit(self, record):
            release.wait(10)

    handler = background(Blocked(), queue_size=2)
    logger = _logger("bg.blocked", handler)
    for index in range(10):
        logger.info("line %s", index)

    started = time.perf_counter()
    handler.stop()
    elapsed = time.perf_counter() - started
    release.set()

    assert elapsed < 2.0


def test_configure_logger_installs_two_background_handlers_and_can_run_twice():
    root = logging.getLogger()
    saved, level = root.handlers[:], root.level
    threads_before = threading.active_count()
    previous = MongoHandler._mongo_logger
    MongoHandler._mongo_logger = MagicMock()
    try:
        log_config.configure_logger()
        log_config.configure_logger()

        assert len(root.handlers) == 2
        assert all(isinstance(handler, BackgroundHandler) for handler in root.handlers)
        assert isinstance(root.handlers[0].target, logging.StreamHandler)
        assert isinstance(root.handlers[0].target.formatter, SingleLineFormatter)
        assert isinstance(root.handlers[1].target, MongoHandler)
        assert threading.active_count() == threads_before + 2
    finally:
        log_config.stop_background_logging()
        root.handlers[:] = saved
        root.setLevel(level)
        MongoHandler._mongo_logger = previous


def test_a_logged_line_reaches_the_console_and_mongo_through_configure_logger(capfd):
    root = logging.getLogger()
    saved, level = root.handlers[:], root.level
    previous = MongoHandler._mongo_logger
    batch = MongoBatchLogger.__new__(MongoBatchLogger)
    batch.queue = Queue()
    batch._dropped = 0
    batch._dropped_lock = threading.Lock()
    batch._service_name = "svc"
    MongoHandler._mongo_logger = batch
    try:
        log_config.configure_logger()
        logging.getLogger("bg.end_to_end").info("token %s", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig")
        try:
            raise ValueError("line one\nline two")
        except ValueError:
            logging.getLogger("bg.end_to_end").exception("failed\nsecond line")
        log_config.stop_background_logging()
    finally:
        root.handlers[:] = saved
        root.setLevel(level)
        MongoHandler._mongo_logger = previous

    console = capfd.readouterr().err
    assert "bg.end_to_end" not in console
    assert "failed\\nsecond line" in console
    assert "ValueError: line one" in console
    documents = [batch.queue.get_nowait(), batch.queue.get_nowait()]
    assert documents[0]["Message"].startswith("token ")
    assert documents[1]["Message"] == "failed\nsecond line"
    assert documents[1]["Exception"].endswith("line one\nline two")
    assert documents[1]["LoggerName"] == "bg.end_to_end"
