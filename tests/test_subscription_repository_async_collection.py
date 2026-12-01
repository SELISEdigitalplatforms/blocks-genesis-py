"""The subscription repository reads through the provider's async collection when it has one,
and returns the same rows, in the same order, as the synchronous collection does."""
import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from pymongo import AsyncMongoClient, MongoClient

from blocks_genesis._subscription import repository
from blocks_genesis._subscription.enums import SubscriptionStatus

REPO = "blocks_genesis._subscription.repository."
URI = os.environ.get("GENESIS_TEST_MONGO_URI")
real_mongo = pytest.mark.skipif(not URI, reason="GENESIS_TEST_MONGO_URI is not set")


class _AsyncCursor:
    def __init__(self, rows):
        self.rows = list(rows)
        self.sorted_by = None

    def sort(self, field, direction=1):
        self.sorted_by = (field, direction)
        return self

    async def to_list(self, length):
        assert length is None
        return self.rows


class _AsyncCollection:
    def __init__(self, rows):
        self.rows = rows
        self.cursors = []

    def find(self, query, sort=None):
        cursor = _AsyncCursor(self.rows)
        cursor.sorted_by = sort
        self.cursors.append(cursor)
        return cursor


class _AsyncProvider:
    def __init__(self, rows):
        self.collection = _AsyncCollection(rows)
        self.names = []

    async def get_async_collection(self, name, tenant_id=None):
        self.names.append((name, tenant_id))
        return self.collection

    async def get_collection(self, name, tenant_id=None):
        raise AssertionError("the synchronous collection must not be used")


_READS = [
    pytest.param(lambda: repository.get_current_usage_docs("t1", "default"), "SubscriptionUsageCurrent", id="current_usage"),
    pytest.param(
        lambda: repository.get_scoped_usage_docs("t1", "default", ["u1"]), "SubscriptionUsageCurrent", id="scoped_usage"
    ),
    pytest.param(
        lambda: repository.get_current_entitlement_docs("t1", "default"), "SubscriptionEntitlementsCurrent", id="entitlements"
    ),
]


@pytest.mark.parametrize("read,collection_name", _READS)
async def test_a_provider_with_an_async_collection_is_read_through_it(read, collection_name):
    rows = [{"_id": 1}, {"_id": 2}]
    provider = _AsyncProvider(rows)

    with patch(REPO + "DbContext") as db_context:
        db_context.get_provider.return_value = provider
        docs = await read()

    assert docs == rows
    assert provider.names == [(collection_name, "t1")]


async def test_entitlements_are_asked_for_newest_version_first():
    provider = _AsyncProvider([])

    with patch(REPO + "DbContext") as db_context:
        db_context.get_provider.return_value = provider
        await repository.get_current_entitlement_docs("t1", "default")

    assert provider.collection.cursors[0].sorted_by == ("SubscriptionVersion", -1)


async def test_usage_is_asked_for_the_newest_period_first():
    provider = _AsyncProvider([])

    with patch(REPO + "DbContext") as db_context:
        db_context.get_provider.return_value = provider
        await repository.get_current_usage_docs("t1", "default")

    assert provider.collection.cursors[0].sorted_by == [("PeriodStartUtc", -1), ("_id", -1)]


async def test_a_database_error_reaches_the_caller_unchanged():
    class Failing(_AsyncProvider):
        async def get_async_collection(self, name, tenant_id=None):
            raise RuntimeError("database down")

    with patch(REPO + "DbContext") as db_context:
        db_context.get_provider.return_value = Failing([])
        with pytest.raises(RuntimeError, match="database down"):
            await repository.get_current_usage_docs("t1", "default")


def _row(**fields):
    now = datetime.now(timezone.utc)
    return {
        "TenantId": "t1",
        "OrganizationId": "default",
        "UserId": "",
        "SubscriptionStatus": int(SubscriptionStatus.ACTIVE),
        "PeriodStartUtc": now - timedelta(days=10),
        "PeriodEndUtc": now + timedelta(days=10),
        **fields,
    }


@real_mongo
async def test_the_async_and_the_synchronous_collection_give_the_same_rows_in_the_same_order():
    database_name = f"genesis_repo_{uuid.uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)
    usage = [
        _row(Meter="a", UserId=""),
        _row(Meter="b", UserId=None, PeriodStartUtc=now - timedelta(days=3)),
        _row(Meter="c", UserId="u1", PeriodStartUtc=now - timedelta(days=5)),
        _row(Meter="d", UserId="u2"),
        _row(Meter="expired", PeriodEndUtc=now - timedelta(days=1)),
        _row(Meter="other-org", OrganizationId="other"),
    ]
    entitlements = [
        {"TenantId": "t1", "OrganizationId": "default", "SubscriptionStatus": int(SubscriptionStatus.ACTIVE), "SubscriptionVersion": version}
        for version in (1, 3, 2)
    ]

    class SyncProvider:
        def __init__(self, database):
            self.database = database

        async def get_collection(self, name, tenant_id=None):
            return self.database[name]

    class AsyncProvider:
        def __init__(self, database):
            self.database = database

        async def get_async_collection(self, name, tenant_id=None):
            return self.database[name]

        async def get_collection(self, name, tenant_id=None):
            raise AssertionError("the synchronous collection must not be used")

    sync_client, async_client = MongoClient(URI), AsyncMongoClient(URI)
    try:
        seed = sync_client[database_name]
        seed["SubscriptionUsageCurrent"].insert_many(usage)
        seed["SubscriptionEntitlementsCurrent"].insert_many(entitlements)
        reads = [
            lambda: repository.get_current_usage_docs("t1", "default"),
            lambda: repository.get_current_usage_docs("t1", "default", "u1"),
            lambda: repository.get_scoped_usage_docs("t1", "default", ["u1", "u2"]),
            lambda: repository.get_current_entitlement_docs("t1", "default"),
        ]
        results = {}
        for label, provider in (
            ("sync", SyncProvider(sync_client[database_name])),
            ("async", AsyncProvider(async_client[database_name])),
        ):
            with patch(REPO + "DbContext") as db_context:
                db_context.get_provider.return_value = provider
                results[label] = [await read() for read in reads]
    finally:
        sync_client.drop_database(database_name)
        await async_client.close()
        sync_client.close()

    assert results["async"] == results["sync"]
    assert [[doc["Meter"] for doc in docs] for docs in results["async"][:3]] == [
        ["b", "a"],
        ["c"],
        ["b", "c", "d", "a"],
    ]
    assert [doc["SubscriptionVersion"] for doc in results["async"][3]] == [3, 2, 1]
