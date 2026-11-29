import asyncio
import logging
import sys
import threading
import time
import traceback
from typing import Optional, Tuple

_logger = logging.getLogger(__name__)

STALL_THRESHOLD_SECONDS = 0.1
CHECK_INTERVAL_SECONDS = 0.05
STACK_DEPTH = 30
MAX_REPORTS_PER_WINDOW = 20
REPORT_WINDOW_SECONDS = 60.0


class LoopWatchdog:
    """Logs the stack of the event loop thread when the loop is blocked, once per stall.

    A task on the loop sleeps for one interval and records when it should wake up. A separate thread
    reads that deadline: when the deadline is long past, the loop thread is running something that
    does not yield, and its current stack names that code. When the task wakes up, how late it is
    is the real length of the stall. At most MAX_REPORTS_PER_WINDOW stalls are logged per window,
    so a loop that is blocked all the time cannot flood the logs.
    """

    def __init__(self, threshold: float = STALL_THRESHOLD_SECONDS, interval: float = CHECK_INTERVAL_SECONDS):
        self._threshold = threshold
        self._interval = interval
        self._due = time.monotonic() + interval
        self._finished: Optional[Tuple[float, float]] = None
        self._loop_thread_id: Optional[int] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._task: Optional[asyncio.Task] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._window_start = 0.0
        self._window_reports = 0
        self._suppressed = 0

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop_event.clear()
        self.loop = asyncio.get_running_loop()
        self._loop_thread_id = threading.get_ident()
        self._due = time.monotonic() + self._interval
        self._finished = None
        self._task = self.loop.create_task(self._heartbeat())
        self._thread = threading.Thread(target=self._watch, name="loop-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._thread is not None:
            self._thread.join(timeout=self._interval * 4)
            self._thread = None

    async def _heartbeat(self) -> None:
        while True:
            due = time.monotonic() + self._interval
            self._due = due
            await asyncio.sleep(self._interval)
            late = time.monotonic() - due
            if late >= self._threshold:
                self._finished = (due, late)

    def _watch(self) -> None:
        stack_logged_for = None
        finished_seen = None
        while not self._stop_event.wait(self._interval):
            due = self._due
            if time.monotonic() - due >= self._threshold and due != stack_logged_for and self._allow():
                stack_logged_for = due
                self._report_stack()
            finished = self._finished
            if finished is not None and finished is not finished_seen:
                finished_seen = finished
                if finished[0] == stack_logged_for or self._allow():
                    _logger.warning("Event loop was blocked for %d ms", int(finished[1] * 1000))

    def _allow(self) -> bool:
        now = time.monotonic()
        if now - self._window_start >= REPORT_WINDOW_SECONDS:
            if self._suppressed:
                _logger.warning("Event loop stall reports skipped in the last window: %d", self._suppressed)
            self._window_start = now
            self._window_reports = 0
            self._suppressed = 0
        if self._window_reports >= MAX_REPORTS_PER_WINDOW:
            self._suppressed += 1
            return False
        self._window_reports += 1
        return True

    def _report_stack(self) -> None:
        frame = sys._current_frames().get(self._loop_thread_id)
        stack = "".join(traceback.format_stack(frame, limit=STACK_DEPTH)) if frame is not None else ""
        _logger.warning("Event loop blocked, now running:\n%s", stack)


_watchdog: Optional[LoopWatchdog] = None


def start_loop_watchdog() -> None:
    """Watches the running loop. A watchdog left over from another loop is replaced, not reused."""
    global _watchdog
    loop = asyncio.get_running_loop()
    if _watchdog is not None and _watchdog.loop is loop:
        return
    if _watchdog is not None:
        _watchdog.stop()
    _watchdog = LoopWatchdog()
    _watchdog.start()


def stop_loop_watchdog() -> None:
    global _watchdog
    if _watchdog is not None:
        _watchdog.stop()
        _watchdog = None
