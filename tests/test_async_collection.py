"""The access checks no longer await a synchronous collection, and the provider hands out an async one.

The quota and permission checks awaited a plain PyMongo collection, which raises, and the error was
swallowed: an allowed user was refused and a used-up quota let the call through. The provider now has
`get_async_collection`, one async client per event loop. A provider without it still works: the
synchronous call runs on a worker thread. The real MongoDB tests are skipped unless
GENESIS_TEST_MONGO_URI points at a throwaway server.
"""
import asyncio
import os
import threading
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from pymongo import MongoClient

from blocks_genesis._auth import auth
from blocks_genesis._auth.blocks_context import BlocksContext
from blocks_genesis._database import mongo_context
from blocks_genesis._database.mongo_context import MongoDbContextProvider

URI = os.environ.get("GENESIS_TEST_MONGO_URI")
real_mongo = pytest.mark.skipif(not URI, reason="GENESIS_TEST_MONGO_URI is not set")


def _context(tenant="t1"):
    return BlocksContext(
        tenant_id=tenant, roles=[], user_id="u", is_authenticated=True, request_uri="/x", organization_id="default",
        expire_on=None, email="", permissions=[], user_name="", phone_number="", display_name="", oauth_token="",
        original_tenant_id=tenant, application_domain="", impersonated=False,
    )


class _SyncProvider:
    """Hands out the synchronous collection, as the provider's `get_collection` does."""

    def __init__(self, collection):
        self.collection = collection

    async def get_collection(self, name, tenant_id=None):
        return self.collection


async def test_a_call_uses_the_async_collection_when_the_provider_has_one():
    collection = MagicMock()
    collection.find_one = AsyncMock(return_value={"Limit": 3})
    provider = MagicMock()
    provider.get_async_collection = AsyncMock(return_value=collection)

    found = await auth._db_call(provider, "ResourceLimits", "t1", "find_one", {"Resource": "r"})

    assert found == {"Limit": 3}
    provider.get_async_collection.assert_awaited_once_with("ResourceLimits", tenant_id="t1")
    collection.find_one.assert_awaited_once_with({"Resource": "r"})


async def test_without_an_async_getter_the_synchronous_call_runs_on_a_worker_thread():
    threads = []

    class Collection:
        def count_documents(self, query):
            threads.append(threading.get_ident())
            return 2

    provider = _SyncProvider(Collection())

    count = await auth._db_call(provider, "Permissions", "t1", "count_documents", {})

    assert count == 2
    assert threads
    assert threads[0] != threading.get_ident()


async def test_without_an_async_getter_a_collection_with_awaited_calls_still_works():
    collection = MagicMock()
    collection.count_documents = AsyncMock(return_value=1)

    assert await auth._db_call(_SyncProvider(collection), "Permissions", "t1", "count_documents", {}) == 1


async def test_an_allowed_user_is_allowed_when_the_provider_hands_out_a_synchronous_collection():
    class Collection:
        def count_documents(self, query):
            return 1

    assert await auth._check_permission("orders", ["admin"], [], "t1", _SyncProvider(Collection())) is True


async def test_a_used_up_quota_refuses_the_call_when_the_provider_hands_out_a_synchronous_collection():
    class Collection:
        def find_one(self, query):
            return {"Limit": 1, "Usage": 5}

    assert await auth._check_quota(_context(), "orders", _SyncProvider(Collection())) is False


def _provider(database, monkeypatch=None):
    provider = MongoDbContextProvider.__new__(MongoDbContextProvider)
    provider._logger = mongo_context._logger
    provider._tenants = MagicMock()
    provider._tenants.get_db_connection = AsyncMock(return_value=(database, URI))
    return provider


@pytest.fixture
def database():
    name = f"genesis_async_{uuid.uuid4().hex[:10]}"
    client = MongoClient(URI)
    yield name
    client.drop_database(name)
    client.close()
    mongo_context._async_clients.clear()


@real_mongo
async def test_the_provider_hands_out_a_working_async_collection(database):
    provider = _provider(database)
    collection = await provider.get_async_collection("Things", tenant_id="t1")

    await collection.insert_one({"_id": 1, "n": 5})

    assert (await collection.find_one({"_id": 1}))["n"] == 5
    await provider.close_async_clients()


@real_mongo
async def test_the_same_loop_reuses_one_client(database):
    provider = _provider(database)

    first = await provider.get_async_collection("A", tenant_id="t1")
    second = await provider.get_async_collection("B", tenant_id="t1")

    assert first.database.client is second.database.client
    await provider.close_async_clients()


@real_mongo
def test_loops_in_threads_each_get_their_own_client_and_none_fails(database):
    provider = _provider(database)
    clients, errors = [], []

    def one_loop():
        async def use():
            collection = await provider.get_async_collection("Things", tenant_id="t1")
            await collection.count_documents({})
            clients.append(id(collection.database.client))
            await provider.close_async_clients()

        try:
            asyncio.run(use())
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=one_loop) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(clients) == 4
    assert mongo_context._async_clients == {}


@real_mongo
async def test_closing_removes_the_clients_of_the_running_loop(database):
    provider = _provider(database)
    await provider.get_async_collection("Things", tenant_id="t1")
    assert len(mongo_context._async_clients) == 1

    await provider.close_async_clients()

    assert len(mongo_context._async_clients) == 0


@real_mongo
def test_many_loops_holding_clients_at_once_is_logged_as_a_warning(database, monkeypatch, caplog):
    provider = _provider(database)
    monkeypatch.setattr(mongo_context, "MAX_LOOPS_WITH_ASYNC_CLIENTS", 1)
    both_have_one = threading.Barrier(2, timeout=10)

    def one_loop():
        async def use():
            await provider.get_async_collection("Things", tenant_id="t1")
            await asyncio.to_thread(both_have_one.wait)
            await provider.close_async_clients()

        asyncio.run(use())

    with caplog.at_level("WARNING", logger=mongo_context._logger.name):
        threads = [threading.Thread(target=one_loop) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert any("event loops hold async database clients" in record.getMessage() for record in caplog.records)


@real_mongo
async def test_the_access_checks_work_end_to_end_against_a_real_database(database):
    provider = _provider(database)
    sync = MongoClient(URI)[database]
    sync["Permissions"].insert_one({"OrganizationId": "default", "Resource": "orders", "Roles": ["admin"]})
    sync["ResourceLimits"].insert_one({"Resource": "orders", "Limit": 1, "Usage": 5})
    sync["ResourceLimits"].insert_one({"Resource": "reports", "Limit": 9, "Usage": 1})

    assert await auth._check_permission("orders", ["admin"], [], "t1", provider) is True
    assert await auth._check_permission("orders", ["viewer"], [], "t1", provider) is False
    assert await auth._check_quota(_context(), "orders", provider) is False
    assert await auth._check_quota(_context(), "reports", provider) is True
    assert await auth._check_quota(_context(), "unlimited", provider) is True
    await provider.close_async_clients()


async def test_closing_at_shutdown_skips_a_provider_without_the_method_and_survives_a_failure(caplog):
    from blocks_genesis._database.db_context import DbContext, close_async_database_clients

    previous = DbContext._provider
    try:
        DbContext._provider = object()
        await close_async_database_clients()

        broken = MagicMock()
        broken.close_async_clients = AsyncMock(side_effect=RuntimeError("boom"))
        DbContext._provider = broken
        with caplog.at_level("WARNING"):
            await close_async_database_clients()
    finally:
        DbContext._provider = previous

    assert any("Closing the async database clients failed" in record.getMessage() for record in caplog.records)
