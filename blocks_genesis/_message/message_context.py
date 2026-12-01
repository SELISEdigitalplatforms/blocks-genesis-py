from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional

_queue: ContextVar[Optional[str]] = ContextVar("blocks_message_queue", default=None)


class MessageContext:
    """Information about the message a consumer is handling right now."""

    @staticmethod
    def queue() -> Optional[str]:
        """The queue (or topic) the current message came from; None outside a consumer."""
        return _queue.get()

    @staticmethod
    @contextmanager
    def queue_scope(queue_name: Optional[str]) -> Iterator[None]:
        token = _queue.set(queue_name)
        try:
            yield
        finally:
            _queue.reset(token)
