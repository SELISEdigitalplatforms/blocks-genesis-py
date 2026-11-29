"""The watchdog names the code that blocks the event loop."""
import asyncio
import logging
import time

import pytest

from blocks_genesis._core import loop_watchdog as watchdog_module
from blocks_genesis._core.loop_watchdog import LoopWatchdog

LOGGER = "blocks_genesis._core.loop_watchdog"


def _blocked_records(caplog):
    return [r for r in caplog.records if r.name == LOGGER and "Event loop blocked" in r.getMessage()]


def _duration_records(caplog):
    return [r for r in caplog.records if r.name == LOGGER and "Event loop was blocked for" in r.getMessage()]


def _block_the_loop_for(seconds):
    time.sleep(seconds)


@pytest.fixture
async def watchdog():
    dog = LoopWatchdog(threshold=0.1, interval=0.02)
    dog.start()
    yield dog
    dog.stop()


async def test_a_blocking_call_is_reported_with_its_stack(watchdog, caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    await asyncio.sleep(0.1)

    _block_the_loop_for(0.4)
    await asyncio.sleep(0.1)

    records = _blocked_records(caplog)
    assert len(records) == 1
    assert "_block_the_loop_for" in records[0].getMessage()


async def test_one_stall_is_reported_once(watchdog, caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    await asyncio.sleep(0.1)

    _block_the_loop_for(0.6)
    await asyncio.sleep(0.1)

    assert len(_blocked_records(caplog)) == 1


async def test_the_real_length_of_the_stall_is_logged_when_it_ends(watchdog, caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    await asyncio.sleep(0.1)

    _block_the_loop_for(0.5)
    await asyncio.sleep(0.1)

    durations = _duration_records(caplog)
    assert len(durations) == 1
    milliseconds = int(durations[0].getMessage().split("blocked for ")[1].split(" ")[0])
    assert 450 <= milliseconds <= 650


async def test_a_loop_blocked_all_the_time_cannot_flood_the_logs(watchdog, caplog, monkeypatch):
    monkeypatch.setattr(watchdog_module, "MAX_REPORTS_PER_WINDOW", 2)
    caplog.set_level(logging.WARNING, logger=LOGGER)
    await asyncio.sleep(0.1)

    for _ in range(5):
        _block_the_loop_for(0.25)
        await asyncio.sleep(0.1)

    assert len(_blocked_records(caplog)) == 2
    assert len(_duration_records(caplog)) == 2


async def test_a_stopped_watchdog_can_start_again(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    dog = LoopWatchdog(threshold=0.1, interval=0.02)
    dog.start()
    dog.stop()
    dog.start()
    try:
        await asyncio.sleep(0.1)
        _block_the_loop_for(0.4)
        await asyncio.sleep(0.1)
    finally:
        dog.stop()

    assert len(_blocked_records(caplog)) == 1


async def test_a_free_loop_reports_nothing(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    dog = LoopWatchdog(threshold=0.5, interval=0.02)
    dog.start()
    try:
        await asyncio.sleep(0.3)
    finally:
        dog.stop()

    assert _blocked_records(caplog) == []


async def test_starting_again_on_the_same_loop_keeps_one_watchdog():
    watchdog_module.start_loop_watchdog()
    first = watchdog_module._watchdog
    try:
        watchdog_module.start_loop_watchdog()

        assert watchdog_module._watchdog is first
    finally:
        watchdog_module.stop_loop_watchdog()


async def test_a_watchdog_left_from_another_loop_is_replaced():
    watchdog_module.start_loop_watchdog()
    stale = watchdog_module._watchdog
    stale.loop = object()
    try:
        watchdog_module.start_loop_watchdog()

        assert watchdog_module._watchdog is not stale
        assert watchdog_module._watchdog.loop is asyncio.get_running_loop()
        assert stale._thread is None
    finally:
        watchdog_module.stop_loop_watchdog()


async def test_a_second_start_does_not_add_a_thread(watchdog):
    first = watchdog._thread

    watchdog.start()

    assert watchdog._thread is first


async def test_stop_ends_the_thread_and_can_repeat():
    dog = LoopWatchdog(threshold=0.1, interval=0.02)
    dog.start()
    thread = dog._thread

    dog.stop()
    dog.stop()

    assert not thread.is_alive()
