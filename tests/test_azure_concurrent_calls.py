"""max_concurrent_calls sets how many messages a receiver handles at once; the default of 1 keeps them one at a time."""
import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from blocks_genesis._message.azure.azure_message_worker import AzureMessageWorker
from blocks_genesis._message.message_configuration import AzureServiceBusConfiguration, MessageConfiguration


def _worker(max_concurrent_calls=None):
    config = AzureServiceBusConfiguration(queues=[], topics=[])
    if max_concurrent_calls is not None:
        config.max_concurrent_calls = max_concurrent_calls
    worker = AzureMessageWorker.__new__(AzureMessageWorker)
    worker._logger = logging.getLogger("test")
    worker._message_config = MessageConfiguration(
        connection="sb://h", service_name="svc", azure_service_bus_configuration=config
    )
    worker._receivers = []
    worker._active_message_renewals = {}
    return worker


class _Receiver:
    def __init__(self, messages, fail_after=None):
        self.pulled = 0
        self._messages = list(messages)
        self._fail_after = fail_after

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self._pull()

    async def _pull(self):
        for message in self._messages:
            if self._fail_after is not None and self.pulled >= self._fail_after:
                raise ConnectionError("receiver lost")
            self.pulled += 1
            yield message
            await asyncio.sleep(0)


def _tracked_handler(worker, hold):
    state = {"running": 0, "peak": 0, "done": []}

    async def message_handler(receiver, message, *, max_delivery_count=None, entity_name=None):
        state["running"] += 1
        state["peak"] = max(state["peak"], state["running"])
        await hold(message)
        state["running"] -= 1
        state["done"].append(message)

    worker.message_handler = message_handler
    return state


def test_the_default_is_one_message_at_a_time():
    assert AzureServiceBusConfiguration().max_concurrent_calls == 1


@pytest.mark.parametrize("value", [0, -1])
def test_a_limit_below_one_is_refused(value):
    with pytest.raises(ValidationError):
        AzureServiceBusConfiguration(max_concurrent_calls=value)


@pytest.mark.asyncio
async def test_with_the_default_the_next_message_waits_for_the_one_in_hand():
    worker = _worker()

    async def hold(message):
        await asyncio.sleep(0.01)

    state = _tracked_handler(worker, hold)

    await worker.process_receiver(_Receiver(range(6)))

    assert state["peak"] == 1
    assert state["done"] == list(range(6))


@pytest.mark.asyncio
async def test_a_higher_limit_handles_that_many_at_once_and_no_more():
    worker = _worker(max_concurrent_calls=3)

    async def hold(message):
        await asyncio.sleep(0.02)

    state = _tracked_handler(worker, hold)

    await worker.process_receiver(_Receiver(range(10)))

    assert state["peak"] == 3
    assert sorted(state["done"]) == list(range(10))


@pytest.mark.asyncio
async def test_a_message_is_not_pulled_until_a_slot_is_free():
    worker = _worker(max_concurrent_calls=2)
    release = asyncio.Event()

    async def hold(message):
        await release.wait()

    state = _tracked_handler(worker, hold)
    receiver = _Receiver(range(10))
    task = asyncio.create_task(worker.process_receiver(receiver))
    await asyncio.sleep(0.05)

    assert receiver.pulled == 2
    assert state["running"] == 2

    release.set()
    await task
    assert sorted(state["done"]) == list(range(10))


@pytest.mark.asyncio
async def test_one_failing_message_does_not_stop_the_others():
    worker = _worker(max_concurrent_calls=3)
    handled = []

    async def message_handler(receiver, message, *, max_delivery_count=None, entity_name=None):
        if message == 1:
            raise RuntimeError("boom")
        handled.append(message)

    worker.message_handler = message_handler

    await worker.process_receiver(_Receiver(range(5)))

    assert sorted(handled) == [0, 2, 3, 4]


@pytest.mark.asyncio
async def test_the_queue_name_and_delivery_limit_reach_every_concurrent_handler():
    worker = _worker(max_concurrent_calls=3)
    worker.message_handler = AsyncMock()

    await worker.process_receiver(_Receiver(range(4)), max_delivery_count=7, entity_name="q1")

    assert worker.message_handler.await_count == 4
    assert all(
        call.kwargs == {"max_delivery_count": 7, "entity_name": "q1"}
        for call in worker.message_handler.await_args_list
    )


@pytest.mark.asyncio
async def test_handlers_in_flight_finish_when_the_receiver_fails():
    worker = _worker(max_concurrent_calls=3)

    async def hold(message):
        await asyncio.sleep(0.05)

    state = _tracked_handler(worker, hold)

    receiver = _Receiver(range(10), fail_after=2)

    with pytest.raises(ConnectionError):
        await worker.process_receiver(receiver)

    assert sorted(state["done"]) == [0, 1]


@pytest.mark.asyncio
async def test_cancelling_the_receiver_cancels_the_handlers_in_flight():
    worker = _worker(max_concurrent_calls=3)
    cancelled = []

    async def message_handler(receiver, message, *, max_delivery_count=None, entity_name=None):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(message)
            raise

    worker.message_handler = message_handler
    task = asyncio.create_task(worker.process_receiver(_Receiver(range(10))))
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(cancelled) == [0, 1, 2]


@pytest.mark.asyncio
async def test_each_handler_keeps_its_own_queue_name():
    from blocks_genesis import MessageContext

    worker = _worker(max_concurrent_calls=3)
    seen = []

    async def message_handler(receiver, message, *, max_delivery_count=None, entity_name=None):
        with MessageContext.queue_scope(f"q{message}"):
            await asyncio.sleep(0.01)
            seen.append((message, MessageContext.queue()))

    worker.message_handler = message_handler

    await worker.process_receiver(_Receiver(range(6)))

    assert sorted(seen) == [(i, f"q{i}") for i in range(6)]
    assert MessageContext.queue() is None
