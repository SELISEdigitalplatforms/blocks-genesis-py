import asyncio
import json
import logging
from typing import List, Optional

import aio_pika
from aio_pika.abc import AbstractIncomingMessage
from opentelemetry import trace
from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from blocks_genesis._auth.blocks_context import BlocksContextManager
from blocks_genesis._delegation.constants import DELEGATION_GRANT_HEADER
from blocks_genesis._delegation.context import DelegatedTokenContext
from blocks_genesis._delegation.grant_binding import check_grant_binding
from blocks_genesis._delegation.grant_store import get_delegation_grant_store
from blocks_genesis._delegation.token_provider import get_delegated_token_provider
from blocks_genesis._lmt.redaction import safe_baggage_items
from blocks_genesis._message.consumer import Consumer
from blocks_genesis._message.event_message import EventMessage
from blocks_genesis._message.message_context import MessageContext
from blocks_genesis._message.message_configuration import ConsumerSubscription, MessageConfiguration
from blocks_genesis._message.rabbit_mq.rabbit_mq_service import RabbitMqService
from blocks_genesis._message.security_context_header import (
    SECURITY_CONTEXT_INVALID,
    parse_security_context_header,
)
from blocks_genesis._message.tenant_check import check_message_tenant

logger = logging.getLogger(__name__)


class RabbitMessageWorker:
    """
    Async RabbitMQ consumer worker.
    Mirrors the .NET RabbitMessageWorker — uses push-based consuming
    with explicit ACK after processing (autoAck=false).
    """

    def __init__(self, message_config: MessageConfiguration):
        self._message_config = message_config
        self._consumer = Consumer()
        self._rabbit_mq_service: Optional[RabbitMqService] = None
        self._tracer = trace.get_tracer(__name__)
        self._stop_event = asyncio.Event()

    def initialize(self) -> None:
        """Creates the RabbitMqService (connection is established during run())."""
        if not self._message_config.connection:
            raise ValueError("RabbitMQ connection string is missing in MessageConfiguration.")
        self._rabbit_mq_service = RabbitMqService(self._message_config)
        logger.info("RabbitMQ service created and ready to connect.")

    async def run(self) -> None:
        """Connects, declares queues/exchanges, and starts consuming all subscriptions."""
        if self._rabbit_mq_service is None:
            raise RuntimeError("RabbitMessageWorker is not initialized. Call initialize() first.")

        await self._rabbit_mq_service.create_connection_async()
        await self._rabbit_mq_service.initialize_subscriptions_async()

        channel = self._rabbit_mq_service.channel
        rabbit_config = self._message_config.rabbit_mq_configuration

        if not rabbit_config or not rabbit_config.consumer_subscriptions:
            logger.warning("No consumer subscriptions configured for RabbitMQ.")
            return

        await self._start_consuming(channel, rabbit_config.consumer_subscriptions)

        logger.info("RabbitMQ worker is running and awaiting messages.")
        # Block until stop() is called
        await self._stop_event.wait()

    async def _start_consuming(
        self, channel: aio_pika.abc.AbstractChannel, subscriptions: List[ConsumerSubscription]
    ) -> None:
        """
        Registers a push-based consumer on each queue.
        Mirrors .NET StartConsumingAsync — uses BasicConsume with autoAck=false.
        """
        for subscription in subscriptions:
            queue = await channel.declare_queue(
                name=subscription.queue_name,
                durable=subscription.durable,
                auto_delete=False,
            )
            msg_count = queue.declaration_result.message_count
            logger.info(
                "Queue '%s' declared — %d message(s) pending.",
                subscription.queue_name,
                msg_count,
            )

            # Set prefetch per queue (mirrors .NET BasicQos)
            await channel.set_qos(prefetch_count=subscription.prefetch_count)

            # Register push-based consumer (no_ack=False → explicit ACK required)
            # IMPORTANT: must use a proper async function, NOT a lambda.
            # aio_pika checks asyncio.iscoroutinefunction() — lambdas returning
            # coroutines fail this check and the coroutine is never awaited.
            consumer_tag = await queue.consume(
                callback=self._make_callback(subscription),
                no_ack=False,
            )

            logger.info(
                "Started consuming queue: %s, consumer_tag=%s, parallel=%s, prefetch=%d",
                subscription.queue_name,
                consumer_tag,
                subscription.parallel_processing,
                subscription.prefetch_count,
            )

    def _make_callback(self, subscription: ConsumerSubscription):
        """
        Creates a proper async callback bound to the given subscription.
        This is necessary because aio_pika uses asyncio.iscoroutinefunction()
        to decide whether to await the callback — lambdas fail that check.
        """
        async def callback(message: AbstractIncomingMessage) -> None:
            try:
                if subscription.parallel_processing:
                    asyncio.create_task(self._process_message(message, subscription))
                else:
                    await self._process_message(message, subscription)
            except Exception:
                logger.exception("Unhandled error in message callback for queue '%s'", subscription.queue_name)
        return callback

    async def _process_message(
        self, message: AbstractIncomingMessage, subscription: ConsumerSubscription
    ) -> None:
        """Handles a single incoming message: context → tracing → dispatch → always ACK."""
        delegation_grant = None
        grant_verified = False
        try:
            tenant_id, security_context_raw, baggage_str, context, delegation_grant, security_context_valid = (
                self._restore_message_context(message)
            )

            with self._tracer.start_as_current_span(
                "process.messaging.rabbitmq",
                context=context,
                kind=SpanKind.CONSUMER,
            ) as span:
                span.set_attribute("messaging.system", "rabbitmq")
                span.set_attribute("messaging.destination.name", subscription.queue_name)
                span.set_attribute("message.id", message.message_id or "")
                span.set_attribute("baggage.TenantId", tenant_id)
                span.set_attribute("usage", True)

                try:
                    try:
                        baggages = json.loads(baggage_str)
                        if isinstance(baggages, dict):
                            for key, value in safe_baggage_items(baggages).items():
                                span.set_attribute(f"baggage.{key}", value)
                        else:
                            logger.warning("Baggage header is not a JSON object; ignored.")
                    except (json.JSONDecodeError, TypeError):
                        logger.warning("Invalid baggage JSON in message headers.")

                    body_bytes = message.body
                    body_str = body_bytes.decode("utf-8") if isinstance(body_bytes, (bytes, bytearray)) else str(body_bytes)
                    span.set_attribute("message.size", len(body_bytes))
                    logger.info(
                        "Received RabbitMQ message %s on queue '%s' (%d bytes).",
                        message.message_id,
                        subscription.queue_name,
                        len(body_bytes),
                    )

                    if not security_context_valid:
                        # Acked like any other message. Neither the header nor the parse error is
                        # logged: either can carry personal data.
                        logger.error("Message %s not handled: %s", message.message_id, SECURITY_CONTEXT_INVALID)
                        span.set_status(StatusCode.ERROR, SECURITY_CONTEXT_INVALID)
                        return

                    tenant_refusal = await check_message_tenant(BlocksContextManager.get_context(), message.message_id)
                    if tenant_refusal:
                        # Acked like any other message, without a release: the grant's TTL removes it.
                        span.set_status(StatusCode.ERROR, tenant_refusal)
                        return

                    refusal = await check_grant_binding(
                        BlocksContextManager.get_context(),
                        delegation_grant,
                        get_delegation_grant_store(),
                        message.message_id,
                    )
                    if refusal:
                        # Acked like any other message, without a release: the grant's TTL removes it.
                        span.set_status(StatusCode.ERROR, refusal)
                        return

                    grant_verified = True
                    event = EventMessage(**json.loads(body_str))
                    span.set_attribute("message.type", event.type)
                    with MessageContext.queue_scope(subscription.queue_name):
                        await self._consumer.process_message(event.type, event.body)
                    span.set_status(StatusCode.OK, "Message processed successfully")
                    logger.info("Message processed successfully.")
                except Exception as ex:
                    logger.exception("Error processing RabbitMQ message.")
                    span.set_status(StatusCode.ERROR, str(ex))
                    span.set_attribute("error", str(ex))
        except Exception:
            logger.exception("Could not read RabbitMQ message.")
        finally:
            try:
                # Always ACK — mirrors .NET: BasicAckAsync in finally block
                await message.ack()

                # Order is fixed: business op -> ACK -> DEL. The ACK is final, so once the grant
                # check has passed the grant is released whether the handler succeeded or failed.
                # A refused or unchecked message keeps its grant until the TTL.
                if grant_verified:
                    await self._release_delegation_grant(delegation_grant)
            finally:
                BlocksContextManager.clear_context()
                DelegatedTokenContext.clear()

    def _restore_message_context(self, message: AbstractIncomingMessage):
        """Decode tracing/security headers and restore the security + trace context.

        Returns (tenant_id, security_context_raw, baggage_str, trace_context, delegation_grant,
        security_context_valid). An invalid SecurityContext is not restored.
        """
        headers = message.headers or {}

        def _decode(val) -> str:
            if isinstance(val, bytes):
                return val.decode("utf-8")
            return str(val) if val is not None else ""

        trace_id = _decode(headers.get("TraceId", ""))
        span_id = _decode(headers.get("SpanId", ""))
        tenant_id = _decode(headers.get("TenantId", ""))
        security_context_raw = _decode(headers.get("SecurityContext", ""))
        baggage_str = _decode(headers.get("Baggage", "{}"))
        delegation_grant = _decode(headers.get(DELEGATION_GRANT_HEADER, "")) or None

        # Restore security context (mirrors .NET: BlocksContext.SetContext)
        security_context_valid, security_context = parse_security_context_header(security_context_raw)
        if security_context_valid:
            BlocksContextManager.set_context(security_context)

        # Restore trace context
        context = None
        if trace_id and span_id:
            try:
                context = TraceContextTextMapPropagator().extract(
                    {"traceparent": f"00-{trace_id}-{span_id}-01"}
                )
            except Exception:
                logger.warning("Could not extract trace context from headers.", exc_info=True)

        # Deliberately not a span attribute and not in baggage: the grant id is a credential.
        DelegatedTokenContext.set(delegation_grant)

        return tenant_id, security_context_raw, baggage_str, context, delegation_grant, security_context_valid

    async def _release_delegation_grant(self, delegation_grant: Optional[str]) -> None:
        """Remove the grant and its cached token after the settle.

        Best effort: a failure is logged and never raised, so it cannot cause a second settle. The
        absolute TTL still bounds the grant.
        """
        if not delegation_grant:
            return

        try:
            get_delegated_token_provider().invalidate(delegation_grant)
            await get_delegation_grant_store().delete_async(delegation_grant)
        except Exception as ex:
            # Not the grant id: it is a credential.
            logger.warning("Could not release the delegation grant (%s); its TTL removes it.", type(ex).__name__)

    async def stop(self) -> None:
        """Signals the worker to stop and closes the RabbitMQ connection."""
        self._stop_event.set()

        if self._rabbit_mq_service:
            await self._rabbit_mq_service.close()

        logger.info("RabbitMessageWorker stopped.")
