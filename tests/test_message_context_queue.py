"""A consumer can read the queue its message came from; outside a consumer there is none."""
import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from blocks_genesis import MessageContext
from blocks_genesis._message.azure.azure_message_worker import AzureMessageWorker
from blocks_genesis._message.message_configuration import (
    AzureServiceBusConfiguration,
    ConsumerSubscription,
    MessageConfiguration,
)
from blocks_genesis._message.rabbit_mq.rabbit_message_worker import RabbitMessageWorker

AMW = "blocks_genesis._message.azure.azure_message_worker."
RMW = "blocks_genesis._message.rabbit_mq.rabbit_message_worker."


def test_there_is_no_queue_outside_a_consumer():
    assert MessageContext.queue() is None


def _fail_inside_a_scope():
    with MessageContext.queue_scope("inner"):
        assert MessageContext.queue() == "inner"
        raise RuntimeError


def test_the_scope_sets_the_queue_and_restores_it_afterwards_even_after_an_error():
    with MessageContext.queue_scope("outer"):
        with pytest.raises(RuntimeError):
            _fail_inside_a_scope()
        assert MessageContext.queue() == "outer"
    assert MessageContext.queue() is None


@pytest.mark.asyncio
async def test_parallel_messages_each_see_their_own_queue():
    seen = {}

    async def consume(name, delay):
        with MessageContext.queue_scope(name):
            await asyncio.sleep(delay)
            seen[name] = MessageContext.queue()

    await asyncio.gather(consume("a", 0.02), consume("b", 0.0))

    assert seen == {"a": "a", "b": "b"}


@pytest.mark.asyncio
async def test_rabbit_worker_gives_the_consumer_the_subscription_queue():
    worker = RabbitMessageWorker.__new__(RabbitMessageWorker)
    worker._message_config = MessageConfiguration(connection="amqp://h", service_name="svc")
    worker._tracer = MagicMock()
    seen = []

    async def process_message(event_type, body):
        seen.append(MessageContext.queue())

    worker._consumer = MagicMock()
    worker._consumer.process_message = process_message
    message = MagicMock()
    message.headers = {"TenantId": b"t1", "SecurityContext": b'{"tenant_id": "t"}'}
    message.body = json.dumps({"body": "{}", "type": "EVT"}).encode()
    message.ack = AsyncMock()

    with patch(RMW + "BlocksContextManager"), patch(RMW + "TraceContextTextMapPropagator"):
        await worker._process_message(message, ConsumerSubscription.bind_to_queue("orders"))

    assert seen == ["orders"]
    assert MessageContext.queue() is None


@pytest.mark.asyncio
async def test_azure_worker_gives_the_consumer_the_queue_or_topic_name():
    worker = AzureMessageWorker.__new__(AzureMessageWorker)
    worker._logger = logging.getLogger("test")
    worker._message_config = MessageConfiguration(connection="sb://h", service_name="svc")
    worker._message_config.azure_service_bus_configuration = AzureServiceBusConfiguration(queues=[], topics=[])
    worker._receivers = []
    worker._active_message_renewals = {}
    worker._tracer = MagicMock()
    worker.start_auto_renewal_task = AsyncMock()
    seen = []

    async def process_message(event_type, body):
        seen.append(MessageContext.queue())

    worker._consumer = MagicMock()
    worker._consumer.process_message = process_message
    message = MagicMock()
    message.message_id = "m1"
    message.application_properties = {b"TenantId": b"t1", b"SecurityContext": b'{"tenant_id":"t"}'}
    message.body = iter([b'{"body": "{}", "type": "EVT"}'])
    receiver = MagicMock()
    receiver.complete_message = AsyncMock()

    with patch(AMW + "BlocksContextManager"), patch(AMW + "TraceContextTextMapPropagator"):
        await worker.message_handler(receiver, message, entity_name="invoices")

    assert seen == ["invoices"]
    assert MessageContext.queue() is None
