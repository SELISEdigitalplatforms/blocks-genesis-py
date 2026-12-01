import asyncio
import logging
import threading
import weakref
from typing import Dict, Optional, Tuple

from pymongo import AsyncMongoClient, MongoClient
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.monitoring import register

from blocks_genesis._auth.blocks_context import BlocksContextManager
from blocks_genesis._database.mongo_event_subscriber import MongoEventSubscriber
from blocks_genesis._tenant.tenant_service import get_tenant_service

_logger = logging.getLogger(__name__)


class TenantDatabaseMissingError(ValueError):
    """The tenant has no database name or connection string, so no database can be chosen for it."""

# Keyed by connection AND database name together. Two clusters may each hold a database
# of the same name, and a key made of the name alone hands one cluster's handle to the
# other -- a write that lands in the wrong cluster with no error and nothing in the log.
#
# Process-wide rather than context-local: a MongoClient is a connection pool, and one per
# async context multiplies pools without bound.
_databases: Dict[Tuple[str, str], Database] = {}
_clients: Dict[str, MongoClient] = {}
_lock = threading.Lock()

# An AsyncMongoClient only works on the event loop it was made on, and a thread can run a loop of its
# own, so there is one client per loop and connection. A loop that is gone takes its clients with it.
_async_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, AsyncMongoClient]]" = (
    weakref.WeakKeyDictionary()
)
# More loops than this holding clients means a loop is made for every call, which opens a connection pool each.
MAX_LOOPS_WITH_ASYNC_CLIENTS = 16


_command_listener_lock = threading.Lock()
_command_listener_registered = False


def _register_command_listener_once():
    """PyMongo keeps listeners process-wide, so a second one would trace every command twice."""
    global _command_listener_registered
    with _command_listener_lock:
        if not _command_listener_registered:
            register(MongoEventSubscriber())
            _command_listener_registered = True


class MongoDbContextProvider:
    def __init__(self):
        self._logger = _logger
        self._tenants = get_tenant_service()
        _register_command_listener_once()

    async def _resolve(self, tenant_id: Optional[str]) -> Optional[Tuple[str, str]]:
        """The database name and connection string of the tenant, or None without a tenant id."""
        tenant_id = tenant_id or getattr(BlocksContextManager.get_context(), 'tenant_id', None)
        if not tenant_id:
            self._logger.warning("Tenant ID is missing in context")
            return None

        # Resolved on every call, so a placement change takes effect without a restart.
        # Only the lookup repeats -- the handle itself is still cached.
        db_name, connection_string = await self._tenants.get_db_connection(tenant_id)
        if not connection_string or not db_name:
            raise TenantDatabaseMissingError(f"Missing connection info for tenant {tenant_id}")
        return db_name, connection_string

    async def get_database(self, tenant_id: Optional[str] = None) -> Optional[Database]:
        resolved = await self._resolve(tenant_id)
        if resolved is None:
            return None
        db_name, connection_string = resolved
        return self.get_database_by_connection(connection_string, db_name)

    def get_database_by_connection(self, connection_string: str, database_name: str) -> Database:
        if not connection_string:
            raise ValueError("Connection string cannot be empty or None.")
        if not database_name:
            raise ValueError("Database name cannot be empty or None.")

        key = (connection_string, database_name)
        database = _databases.get(key)
        if database is not None:
            return database

        with _lock:
            database = _databases.get(key)
            if database is None:
                database = self._get_client(connection_string)[database_name]
                _databases[key] = database

        return database

    async def get_collection(self, collection_name: str, tenant_id: Optional[str] = None) -> Collection:
        db = await self.get_database(tenant_id)
        if db is None:
            raise RuntimeError("No database found for tenant")
        return db[collection_name]

    async def get_async_collection(self, collection_name: str, tenant_id: Optional[str] = None) -> AsyncCollection:
        """The collection with calls that are awaited, so the event loop is free while the database
        answers. Use it from async code. `get_collection` hands out the synchronous collection."""
        resolved = await self._resolve(tenant_id)
        if resolved is None:
            raise RuntimeError("No database found for tenant")
        db_name, connection_string = resolved
        return self._get_async_client(connection_string)[db_name][collection_name]

    def _get_async_client(self, connection_string: str) -> AsyncMongoClient:
        """One client per event loop and connection. Must be called from the loop that will use it."""
        loop = asyncio.get_running_loop()
        with _lock:
            per_loop = _async_clients.setdefault(loop, {})
            client = per_loop.get(connection_string)
            if client is None:
                if len(_async_clients) > MAX_LOOPS_WITH_ASYNC_CLIENTS:
                    self._logger.warning(
                        "%d event loops hold async database clients: a loop made for every call opens a "
                        "connection pool each time", len(_async_clients),
                    )
                self._logger.info("Creating new AsyncMongoClient.")
                client = AsyncMongoClient(
                    connection_string,
                    retryReads=True,
                    retryWrites=True,
                    serverSelectionTimeoutMS=15000,
                    connectTimeoutMS=10000,
                )
                per_loop[connection_string] = client
        return client

    async def close_async_clients(self) -> None:
        """Close the async clients of the running loop. Call it when the app shuts down."""
        with _lock:
            clients = list(_async_clients.pop(asyncio.get_running_loop(), {}).values())
        for client in clients:
            await client.close()

    def _get_client(self, connection_string: str) -> MongoClient:
        """One client per connection. Callers hold `_lock`, so no two are ever created."""
        client = _clients.get(connection_string)
        if client is None:
            # Never log the connection string itself.
            self._logger.info("Creating new MongoClient.")
            client = MongoClient(
                connection_string,
                retryReads=True,
                retryWrites=True,
                serverSelectionTimeoutMS=15000,
                connectTimeoutMS=10000,
            )
            _clients[connection_string] = client
        return client
