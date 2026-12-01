"""Stopping the log exporter writes every queued record, not only the batch it already held."""
import threading
import time
from queue import Queue
from unittest.mock import MagicMock

import pytest

from blocks_genesis._lmt.mongo_log_exporter import MongoBatchLogger


def _exporter(batch_size=50, insert_seconds=0.0):
    exporter = MongoBatchLogger.__new__(MongoBatchLogger)
    exporter.batch_size = batch_size
    exporter.flush_interval_sec = 2.0
    exporter.collection = MagicMock()
    exporter.inserted = []

    def insert_many(batch):
        time.sleep(insert_seconds)
        exporter.inserted.append(list(batch))

    exporter.collection.insert_many = insert_many
    exporter.queue = Queue()
    exporter._dropped = 0
    exporter._dropped_lock = threading.Lock()
    exporter._last_drop_report = float("-inf")
    exporter._stop_event = threading.Event()
    exporter._service_name = "svc"
    exporter.worker_thread = threading.Thread(target=exporter._background_worker, daemon=True)
    return exporter


def _stored(exporter):
    return [doc["i"] for batch in exporter.inserted for doc in batch]


@pytest.mark.parametrize("count", [1, 49, 50, 51, 130, 200])
def test_stop_writes_every_queued_record(count):
    exporter = _exporter(insert_seconds=0.2)
    exporter.worker_thread.start()
    for index in range(count):
        exporter.queue.put({"i": index})
    time.sleep(0.05)

    exporter.stop()

    assert sorted(_stored(exporter)) == list(range(count))


def test_records_queued_while_the_worker_is_stopped_are_written_in_batches_of_the_set_size():
    exporter = _exporter(batch_size=50)
    for index in range(130):
        exporter.queue.put({"i": index})
    exporter._stop_event.set()

    exporter._background_worker()

    assert [len(batch) for batch in exporter.inserted] == [50, 50, 30]
    assert _stored(exporter) == list(range(130))


def test_stopping_with_nothing_queued_writes_nothing():
    exporter = _exporter()
    exporter.worker_thread.start()

    exporter.stop()

    assert exporter.inserted == []
