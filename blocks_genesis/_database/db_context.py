import inspect
import logging
from typing import Optional

from blocks_genesis._database.mongo_context import MongoDbContextProvider

_logger = logging.getLogger(__name__)


class DbContext:
    _provider: Optional[MongoDbContextProvider] = None

    @classmethod
    def set_provider(cls, provider: MongoDbContextProvider) -> None:
        cls._provider = provider

    @classmethod
    def get_provider(cls) -> MongoDbContextProvider:
        if cls._provider is None:
            raise RuntimeError("No MongoDbContextProvider registered.")
        return cls._provider

    @classmethod
    def clear(cls) -> None:
        cls._provider = None


async def close_async_database_clients() -> None:
    """Close the async database clients of the running loop at shutdown. A provider that wraps the
    genesis one and has no `close_async_clients` is skipped."""
    close = getattr(DbContext._provider, "close_async_clients", None)
    if not inspect.iscoroutinefunction(close):
        return
    try:
        await close()
    except Exception:
        _logger.warning("Closing the async database clients failed", exc_info=True)
