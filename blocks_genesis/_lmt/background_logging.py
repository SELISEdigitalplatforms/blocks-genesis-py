"""Writes log records on a background thread, so logging never holds the thread that logged.

Formatting a traceback, redacting text and writing to a console or a pipe all took time on the event loop.
The calling thread now keeps only what needs its context (the filters, and the message text, which is fixed
at the call), and the target handler runs on its own thread. A full queue drops the newest record and counts it.
"""
import copy
import logging
import queue
import sys
import threading
import time
from logging.handlers import QueueHandler, QueueListener

LOG_HANDOFF_QUEUE_SIZE = 10_000
STOP_TIMEOUT_SECONDS = 5.0
DROP_REPORT_INTERVAL_SECONDS = 5.0


class BackgroundListener(QueueListener):
    """Keeps running when one record fails, and does not wait forever for a blocked target at stop."""

    def __init__(self, record_queue, handler):
        super().__init__(record_queue, handler, respect_handler_level=True)

    def handle(self, record):
        try:
            super().handle(record)
        except Exception:
            # Status goes to stderr, never through logging: this is the logging path, so a logger would recurse.
            sys.stderr.write("[BackgroundLogging] a log record could not be written\n")

    def stop(self):
        thread = self._thread
        if thread is None:
            return
        try:
            self.queue.put(self._sentinel, timeout=STOP_TIMEOUT_SECONDS)
        except queue.Full:
            pass
        thread.join(timeout=STOP_TIMEOUT_SECONDS)
        self._thread = None


class BackgroundHandler(QueueHandler):
    """Hands each record to `target` on a background thread. After `stop`, records are written inline."""

    def __init__(self, target: logging.Handler, queue_size: int = LOG_HANDOFF_QUEUE_SIZE):
        super().__init__(queue.Queue(maxsize=queue_size))
        self.target = target
        self._listener = BackgroundListener(self.queue, target)
        self._inline = False
        self._dropped = 0
        self._last_drop_report = float("-inf")
        self._drop_lock = threading.Lock()

    def start(self):
        self._listener.start()

    def stop(self):
        self._listener.stop()
        self._inline = True
        self._report_dropped(force=True)

    def emit(self, record):
        if self._inline:
            self.target.handle(record)
            return
        super().emit(record)

    def prepare(self, record):
        prepared = copy.copy(record)
        prepared.msg = record.getMessage()
        prepared.args = None
        return prepared

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            with self._drop_lock:
                self._dropped += 1
            self._report_dropped()

    def _report_dropped(self, force=False):
        now = time.monotonic()
        with self._drop_lock:
            if not force and now - self._last_drop_report < DROP_REPORT_INTERVAL_SECONDS:
                return
            self._last_drop_report = now
            dropped, self._dropped = self._dropped, 0
        if dropped:
            sys.stderr.write(f"[BackgroundLogging] dropped {dropped} log records: queue full\n")
