"""The tenant cache decrypts the stored Mongo string once and holds only the plain copy;
a value that cannot be decrypted is never served and never logged (genesis-net
TenantsConnectionEncryptionTests). All keys here are test keys.
"""
import asyncio
import base64
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from blocks_genesis._core.blocks_secret import BlocksSecret
from blocks_genesis._tenant.tenant import Tenant
from blocks_genesis._tenant.tenant_db_connection_protector import TenantDbConnectionProtector
from blocks_genesis._tenant.tenant_service import TenantCacheUpdateMessage, TenantService, _unknown_key

TENANT_LOGGER = "blocks_genesis._tenant.tenant_service"
TENANT_MONGO = "mongodb://fake-user:fake-pass@db.example.test:27017/?authSource=admin"
OTHER_MONGO = "mongodb://other.example.test:27017"
DOMAIN = "app.example.test"


def new_key_ring(*versions: str) -> str:
    return ";".join(f"{v}:{base64.b64encode(os.urandom(32)).decode()}" for v in versions)


def _svc(protector, find_one=None):
    s = TenantService.__new__(TenantService)
    s.cache = MagicMock()
    s.database = MagicMock()
    s.database.__getitem__.return_value.find_one = find_one or AsyncMock(return_value=None)
    s._connection_protector = protector
    s._tenant_cache = {}
    s._root_tenant_id = None
    s._tenant_load_in_progress = {}
    s._update_channel = "tenant::updates"
    s._collection_name = "Tenants"
    s._initialized = False
    s._is_subscribed = False
    s._disposed = False
    s._initialize_lock = asyncio.Lock()
    s._tenant_load_lock = asyncio.Lock()
    s._tenant_loaded_at = {}
    s._unknown_tenants = {}
    s._unknown_domains = {}
    return s


def _doc(tid, connection):
    return {
        "_id": tid,
        "TenantId": tid,
        "DBName": "db",
        "DbConnectionString": connection,
        "Applications": [{"Domain": f"https://{DOMAIN}", "IsDomainVerified": True}],
    }


def _upsert(tid):
    # The message only names the tenant; the service re-reads it from the root database.
    return TenantCacheUpdateMessage(
        action="upsert", tenant=Tenant(**_doc(tid, "ignored"))
    ).model_dump_json(by_alias=True)


def _assert_logged_tenant_id_but_no_value(caplog, tenant_id, stored_value):
    errors = [r for r in caplog.records if r.name == TENANT_LOGGER and r.levelno == logging.ERROR]
    assert errors
    assert all(tenant_id in r.getMessage() for r in errors)
    everything = "\n".join(r.getMessage() for r in caplog.records)
    assert stored_value not in everything
    assert TENANT_MONGO not in everything
    assert OTHER_MONGO not in everything


async def test_database_read_of_encrypted_value_caches_and_serves_plain_string():
    protector = TenantDbConnectionProtector(new_key_ring("k1"))
    stored = _doc("tenant-enc", protector.encrypt("tenant-enc", TENANT_MONGO))
    s = _svc(protector, AsyncMock(return_value=stored))

    assert await s.get_db_connection("tenant-enc") == ("db", TENANT_MONGO)
    assert s._tenant_cache["tenant-enc"].db_connection_string == TENANT_MONGO
    assert s.get_tenant_database_connection_strings()["tenant-enc"] == ("db", TENANT_MONGO)


async def test_database_read_with_wrong_key_serves_nothing_and_logs_tenant_id_only(caplog):
    encrypted = TenantDbConnectionProtector(new_key_ring("k1")).encrypt("tenant-wrong", TENANT_MONGO)
    s = _svc(TenantDbConnectionProtector(new_key_ring("k1")), AsyncMock(return_value=_doc("tenant-wrong", encrypted)))
    caplog.set_level(logging.INFO, logger=TENANT_LOGGER)

    assert await s.get_tenant("tenant-wrong") is None
    assert await s.get_db_connection("tenant-wrong") == (None, None)

    assert s._tenant_cache == {}
    # It exists, so it is not remembered as unknown: a fixed key ring is picked up on the next read.
    assert _unknown_key("tenant-wrong") not in s._unknown_tenants
    _assert_logged_tenant_id_but_no_value(caplog, "tenant-wrong", encrypted)


async def test_encrypted_value_without_a_key_ring_is_never_served(caplog):
    encrypted = TenantDbConnectionProtector(new_key_ring("k1")).encrypt("tenant-nokey", TENANT_MONGO)
    s = _svc(TenantDbConnectionProtector(None), AsyncMock(return_value=_doc("tenant-nokey", encrypted)))
    caplog.set_level(logging.INFO, logger=TENANT_LOGGER)

    assert await s.get_db_connection("tenant-nokey") == (None, None)
    assert s._tenant_cache == {}
    _assert_logged_tenant_id_but_no_value(caplog, "tenant-nokey", encrypted)


async def test_service_built_without_init_has_no_key_and_still_rejects_encrypted_values():
    encrypted = TenantDbConnectionProtector(new_key_ring("k1")).encrypt("t1", TENANT_MONGO)
    s = _svc(None, AsyncMock(return_value=_doc("t1", encrypted)))
    del s._connection_protector  # falls back to the class default: no key

    assert await s.get_tenant("t1") is None


async def test_stale_reread_with_bad_value_keeps_the_cached_copy(caplog):
    protector = TenantDbConnectionProtector(new_key_ring("k1"))
    copied = protector.encrypt("tenant-b", OTHER_MONGO)
    s = _svc(protector, AsyncMock(return_value=_doc("tenant-a", copied)))
    s._tenant_cache["tenant-a"] = Tenant(**_doc("tenant-a", TENANT_MONGO))
    s._tenant_loaded_at["tenant-a"] = s._clock() - 10_000
    caplog.set_level(logging.INFO, logger=TENANT_LOGGER)

    # As genesis-net: this read serves nothing, the cached copy is not replaced.
    assert await s.get_tenant("tenant-a") is None
    assert s._tenant_cache["tenant-a"].db_connection_string == TENANT_MONGO
    _assert_logged_tenant_id_but_no_value(caplog, "tenant-a", copied)


async def test_update_event_with_encrypted_value_caches_plain_string():
    protector = TenantDbConnectionProtector(new_key_ring("k1"))
    s = _svc(protector, AsyncMock(return_value=_doc("tenant-upd", protector.encrypt("tenant-upd", TENANT_MONGO))))

    await s._handle_update(_upsert("tenant-upd"))

    assert s._tenant_cache["tenant-upd"].db_connection_string == TENANT_MONGO


async def test_update_event_with_value_of_another_tenant_keeps_cached_copy_and_logs_tenant_id_only(caplog):
    protector = TenantDbConnectionProtector(new_key_ring("k1"))
    copied = protector.encrypt("tenant-b", OTHER_MONGO)
    s = _svc(protector, AsyncMock(return_value=_doc("tenant-a", copied)))
    s._tenant_cache["tenant-a"] = Tenant(**_doc("tenant-a", TENANT_MONGO))
    caplog.set_level(logging.INFO, logger=TENANT_LOGGER)

    await s._handle_update(_upsert("tenant-a"))

    assert s._tenant_cache["tenant-a"].db_connection_string == TENANT_MONGO
    _assert_logged_tenant_id_but_no_value(caplog, "tenant-a", copied)


async def test_update_event_with_plain_value_keeps_working_before_migration():
    s = _svc(TenantDbConnectionProtector(None), AsyncMock(return_value=_doc("tenant-plain", TENANT_MONGO)))

    await s._handle_update(_upsert("tenant-plain"))

    assert s._tenant_cache["tenant-plain"].db_connection_string == TENANT_MONGO


async def test_domain_lookup_of_encrypted_value_caches_plain_string():
    protector = TenantDbConnectionProtector(new_key_ring("k1"))
    s = _svc(protector, AsyncMock(return_value=_doc("tenant-dom", protector.encrypt("tenant-dom", TENANT_MONGO))))

    tenant = await s.get_tenant_by_domain(DOMAIN)

    assert tenant.db_connection_string == TENANT_MONGO
    assert s._tenant_cache["tenant-dom"].db_connection_string == TENANT_MONGO


async def test_domain_lookup_with_bad_value_serves_nothing_and_does_not_remember_the_domain(caplog):
    encrypted = TenantDbConnectionProtector(new_key_ring("k1")).encrypt("tenant-dom", TENANT_MONGO)
    s = _svc(TenantDbConnectionProtector(new_key_ring("k1")), AsyncMock(return_value=_doc("tenant-dom", encrypted)))
    caplog.set_level(logging.INFO, logger=TENANT_LOGGER)

    assert await s.get_tenant_by_domain(DOMAIN) is None
    assert s._tenant_cache == {}
    assert s._unknown_domains == {}
    _assert_logged_tenant_id_but_no_value(caplog, "tenant-dom", encrypted)


@patch("blocks_genesis._tenant.tenant_service.get_blocks_secret")
@patch("blocks_genesis._tenant.tenant_service.CacheProvider")
@patch("blocks_genesis._tenant.tenant_service.AsyncIOMotorClient")
async def test_constructor_takes_key_ring_from_blocks_secret(_motor, cache_provider, get_secret):
    key_ring = new_key_ring("k1")
    get_secret.return_value = BlocksSecret(
        DatabaseConnectionString="mongodb://127.0.0.1:27017", RootDatabaseName="root", TenantDbEncryptionKeys=key_ring)
    cache_provider.get_client.return_value = MagicMock()
    s = TenantService()
    encrypted = TenantDbConnectionProtector(key_ring).encrypt("tenant-secret", TENANT_MONGO)
    s.database = MagicMock()
    s.database.__getitem__.return_value.find_one = AsyncMock(return_value=_doc("tenant-secret", encrypted))

    await s._handle_update(_upsert("tenant-secret"))

    assert s._tenant_cache["tenant-secret"].db_connection_string == TENANT_MONGO


@patch("blocks_genesis._tenant.tenant_service.get_blocks_secret")
@patch("blocks_genesis._tenant.tenant_service.CacheProvider")
@patch("blocks_genesis._tenant.tenant_service.AsyncIOMotorClient")
def test_constructor_fails_on_a_malformed_key_ring_without_the_key(_motor, cache_provider, get_secret):
    get_secret.return_value = BlocksSecret(
        DatabaseConnectionString="mongodb://127.0.0.1:27017", RootDatabaseName="root",
        TenantDbEncryptionKeys="k1:c2hvcnQ=")
    cache_provider.get_client.return_value = MagicMock()
    with pytest.raises(ValueError) as caught:
        TenantService()
    assert "k1" in str(caught.value)
    assert "c2hvcnQ=" not in str(caught.value)
