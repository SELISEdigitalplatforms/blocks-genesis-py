"""A full trace queue reports how many spans were lost, not only that some were."""
import logging
import threading
from queue import Queue
from unittest.mock import MagicMock

from opentelemetry.sdk.trace.export import SpanExportResult

from blocks_genesis._lmt import mongo_trace_exporter
from blocks_genesis._lmt.mongo_trace_exporter import MongoDBTraceExporter


def _exporter(queue_size):
    exporter = MongoDBTraceExporter.__new__(MongoDBTraceExporter)
    exporter._queue = Queue(maxsize=queue_size)
    exporter._stop_event = threading.Event()
    exporter._worker_thread = MagicMock()
    exporter._worker_thread.is_alive.return_value = True
    exporter._extract_baggage_from_span = lambda span: {}
    exporter._build_document = lambda span, baggage, tenant: {"span": span}
    return exporter


def _warnings(caplog):
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


def test_the_warning_counts_every_span_lost_since_the_last_one(caplog):
    exporter = _exporter(queue_size=2)

    assert exporter.export(["a", "b"]) == SpanExportResult.SUCCESS
    with caplog.at_level(logging.WARNING, logger=mongo_trace_exporter._logger.name):
        assert exporter.export(["c"]) == SpanExportResult.FAILURE
        assert exporter.export(["d", "e", "f"]) == SpanExportResult.FAILURE
        exporter._last_queue_full_log -= mongo_trace_exporter._QUEUE_FULL_LOG_INTERVAL_SECONDS
        assert exporter.export(["g", "h"]) == SpanExportResult.FAILURE

    messages = _warnings(caplog)
    assert len(messages) == 2
    assert "1 spans dropped" in messages[0]
    assert "5 spans dropped" in messages[1]


def test_spans_that_fit_are_kept_when_the_rest_do_not(caplog):
    exporter = _exporter(queue_size=2)

    with caplog.at_level(logging.WARNING, logger=mongo_trace_exporter._logger.name):
        assert exporter.export(["a", "b", "c", "d"]) == SpanExportResult.FAILURE

    kept = [exporter._queue.get_nowait()[1]["span"] for _ in range(2)]
    assert kept == ["a", "b"]
    assert "2 spans dropped" in _warnings(caplog)[0]
