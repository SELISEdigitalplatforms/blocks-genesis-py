"""A tenant without database routing is refused in the quota check, as genesis-net does."""
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from blocks_genesis._auth import auth
from blocks_genesis._database.mongo_context import MongoDbContextProvider, TenantDatabaseMissingError

SECRET_CONNECTION = "mongodb://user:supersecret@db.internal:27017"


def _provider(routing_by_tenant):
    provider = MongoDbContextProvider.__new__(MongoDbContextProvider)
    provider._logger = logging.getLogger("test.provider")
    provider._tenants = MagicMock()
    provider._tenants.get_db_connection = AsyncMock(side_effect=lambda tenant_id: routing_by_tenant[tenant_id])
    return provider


def _context(tenant_id="t1", impersonated=False, original_tenant_id=None):
    context = MagicMock()
    context.tenant_id = tenant_id
    context.original_tenant_id = original_tenant_id
    context.impersonated = impersonated
    context.roles = ["admin"]
    context.permissions = []
    context.organization_id = "default"
    return context


class _Collection:
    def __init__(self, find_one_result=None, count=1, error=None):
        self._find_one_result, self._count, self._error = find_one_result, count, error

    async def find_one(self, *_):
        if self._error:
            raise self._error
        return self._find_one_result

    async def count_documents(self, *_):
        return self._count


class _HealthyDb:
    def __init__(self, limits=None, error=None):
        self.limits, self.error = limits, error

    async def get_async_collection(self, name, tenant_id=None):
        if name == "ResourceLimits":
            return _Collection(find_one_result=self.limits, error=self.error)
        return _Collection(count=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("routing", [(None, None), ("", "mongodb://x"), ("db", ""), ("", "")])
async def test_a_tenant_without_database_routing_fails_the_quota_check(routing):
    provider = _provider({"t1": routing})

    assert await auth._check_quota(_context(), "res", provider) is False


@pytest.mark.asyncio
async def test_the_access_check_refuses_without_asking_for_permissions():
    provider = _provider({"t1": (None, None)})

    with patch.object(auth, "_check_permission", new_callable=AsyncMock) as permission:
        assert await auth.check_standard_access(_context(), "res", provider) is False

    permission.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_impersonated_caller_is_refused_when_the_acted_as_tenant_has_no_routing():
    provider = _provider({"t1": (None, None), "orig": ("db", SECRET_CONNECTION)})
    context = _context(impersonated=True, original_tenant_id="orig")

    with patch.object(auth, "_check_permission", new_callable=AsyncMock, return_value=True):
        assert await auth.check_standard_access(context, "res", provider) is False


@pytest.mark.asyncio
async def test_the_refusal_names_the_tenant_and_resource_only(caplog):
    provider = _provider({"t1": ("db", "")})

    with caplog.at_level(logging.DEBUG):
        await auth._check_quota(_context(), "res", provider)

    text = " ".join(record.getMessage() for record in caplog.records) + " ".join(
        str(record.exc_info) for record in caplog.records
    )
    assert "t1" in text
    assert "res" in text
    assert "supersecret" not in text
    assert "Missing connection info" not in text


@pytest.mark.asyncio
async def test_a_healthy_tenant_with_no_limit_is_allowed():
    assert await auth._check_quota(_context(), "res", _HealthyDb(limits=None)) is True


@pytest.mark.asyncio
async def test_a_healthy_tenant_over_its_limit_is_refused():
    assert await auth._check_quota(_context(), "res", _HealthyDb(limits={"Limit": 5, "Usage": 5})) is False


@pytest.mark.asyncio
async def test_other_read_failures_are_still_allowed():
    assert await auth._check_quota(_context(), "res", _HealthyDb(error=RuntimeError("mongo down"))) is True


def test_the_missing_routing_error_is_still_a_value_error():
    assert issubclass(TenantDatabaseMissingError, ValueError)
