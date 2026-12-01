"""A token issued before its session was signed out, or before the user's access changed, is refused."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from blocks_genesis._auth import auth
from blocks_genesis._auth.access_stamps import (
    ACCESS_CHANGED,
    SESSION_REVOKED,
    organization_disabled_key,
    organization_switched_key,
    refused_reason,
    revoked_session_key,
    user_access_key,
)

AU = "blocks_genesis._auth.auth."
ISSUED = 1_000


class _Cache:
    def __init__(self, values=None, error=None):
        self.values = values or {}
        self.error = error
        self.reads = []

    async def get_string_value_async(self, key):
        self.reads.append(key)
        if self.error:
            raise self.error
        return self.values.get(key)


def _claims(**overrides):
    claims = {"iat": ISSUED, "tenant_id": "t1", "user_id": "u1", "org_id": "o1", "sid": "s1"}
    claims.update(overrides)
    return claims


@pytest.mark.asyncio
async def test_a_token_with_nothing_stamped_is_accepted():
    cache = _Cache()

    assert await refused_reason(cache, _claims()) is None
    assert sorted(cache.reads) == sorted([
        revoked_session_key("s1"), user_access_key("t1", "u1"),
        organization_disabled_key("t1", "o1"), organization_switched_key("s1"),
    ])


@pytest.mark.asyncio
async def test_a_signed_out_session_is_refused():
    cache = _Cache({revoked_session_key("s1"): "1"})

    assert await refused_reason(cache, _claims()) == SESSION_REVOKED


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [
    user_access_key("t1", "u1"), organization_disabled_key("t1", "o1"), organization_switched_key("s1"),
])
async def test_a_stamp_later_than_the_token_is_refused(key):
    assert await refused_reason(_Cache({key: str(ISSUED + 1)}), _claims()) == ACCESS_CHANGED


@pytest.mark.asyncio
@pytest.mark.parametrize("stamped_at", [ISSUED, ISSUED - 1, "not-a-number", ""])
async def test_a_stamp_at_or_before_the_token_or_unreadable_is_ignored(stamped_at):
    cache = _Cache({user_access_key("t1", "u1"): str(stamped_at)})

    assert await refused_reason(cache, _claims()) is None


@pytest.mark.asyncio
async def test_a_stamp_stored_as_bytes_is_read():
    cache = _Cache({user_access_key("t1", "u1"): str(ISSUED + 5).encode()})

    assert await refused_reason(cache, _claims()) == ACCESS_CHANGED


@pytest.mark.asyncio
async def test_another_users_stamp_does_not_apply():
    cache = _Cache({user_access_key("t1", "someone-else"): str(ISSUED + 5)})

    assert await refused_reason(cache, _claims()) is None


@pytest.mark.asyncio
async def test_the_default_organization_is_never_looked_up():
    cache = _Cache()

    await refused_reason(cache, _claims(org_id="default"))

    assert organization_disabled_key("t1", "default") not in cache.reads


@pytest.mark.asyncio
async def test_a_token_without_a_session_id_skips_the_session_keys():
    cache = _Cache({user_access_key("t1", "u1"): str(ISSUED + 1)})

    assert await refused_reason(cache, _claims(sid=None)) == ACCESS_CHANGED
    assert all(not key.startswith(("revoked_session:", "org_switched:")) for key in cache.reads)


@pytest.mark.asyncio
async def test_a_token_without_an_issue_time_is_only_checked_for_a_signed_out_session():
    cache = _Cache({user_access_key("t1", "u1"): "9999999999"})
    claims = _claims()
    del claims["iat"]

    assert await refused_reason(cache, claims) is None
    assert cache.reads == [revoked_session_key("s1")]
    assert await refused_reason(_Cache({revoked_session_key("s1"): "1"}), claims) == SESSION_REVOKED


@pytest.mark.asyncio
async def test_nothing_to_look_up_means_no_cache_call():
    cache = _Cache()

    assert await refused_reason(cache, {"sub": "x"}) is None
    assert cache.reads == []


@pytest.mark.asyncio
async def test_without_a_cache_client_the_token_is_accepted():
    assert await refused_reason(None, _claims()) is None


@pytest.mark.asyncio
async def test_a_cache_outage_accepts_the_token():
    assert await refused_reason(_Cache(error=ConnectionError("redis down")), _claims()) is None


def _authenticate_patches(payload, cache_client):
    from blocks_genesis._tenant.tenant import Tenant

    tenant = Tenant(_id="id-t1", TenantId="t1")
    tenant_service = MagicMock()
    tenant_service.get_tenant = AsyncMock(return_value=tenant)
    context = MagicMock()
    context.tenant_id = "t1"
    return tenant, tenant_service, context


@pytest.mark.asyncio
@patch(AU + "Activity")
@patch(AU + "BlocksContextManager")
@patch(AU + "_resolve_signing_tenant", new_callable=AsyncMock)
@patch(AU + "validate_jwt_token", new_callable=AsyncMock)
@patch(AU + "extract_token_from_request", new_callable=AsyncMock)
async def test_authenticate_answers_401_for_a_signed_out_session(extract, validate, resolve, manager, activity):
    payload = _claims()
    tenant, tenant_service, context = _authenticate_patches(payload, None)
    extract.return_value = ("tok", False, "app.com")
    manager.get_context.return_value = context
    resolve.return_value = tenant
    validate.return_value = payload
    cache = _Cache({revoked_session_key("s1"): "1"})

    request = MagicMock()

    with pytest.raises(HTTPException) as refused:
        await auth.authenticate(request, tenant_service, cache_client=cache)

    assert refused.value.status_code == 401
    assert refused.value.detail == SESSION_REVOKED
    manager.set_context.assert_not_called()


@pytest.mark.asyncio
@patch(AU + "Activity")
@patch(AU + "BlocksContextManager")
@patch(AU + "_resolve_signing_tenant", new_callable=AsyncMock)
@patch(AU + "validate_jwt_token", new_callable=AsyncMock)
@patch(AU + "extract_token_from_request", new_callable=AsyncMock)
async def test_authenticate_answers_401_when_access_changed_after_the_token(extract, validate, resolve, manager, activity):
    payload = _claims()
    tenant, tenant_service, context = _authenticate_patches(payload, None)
    extract.return_value = ("tok", False, "app.com")
    manager.get_context.return_value = context
    resolve.return_value = tenant
    validate.return_value = payload
    cache = _Cache({user_access_key("t1", "u1"): str(ISSUED + 10)})

    request = MagicMock()

    with pytest.raises(HTTPException) as refused:
        await auth.authenticate(request, tenant_service, cache_client=cache)

    assert refused.value.status_code == 401
    assert refused.value.detail == ACCESS_CHANGED


@pytest.mark.asyncio
@patch(AU + "Activity")
@patch(AU + "BlocksContextManager")
@patch(AU + "_resolve_signing_tenant", new_callable=AsyncMock)
@patch(AU + "validate_jwt_token", new_callable=AsyncMock)
@patch(AU + "extract_token_from_request", new_callable=AsyncMock)
async def test_authenticate_still_accepts_a_token_with_no_stamps(extract, validate, resolve, manager, activity):
    payload = _claims()
    tenant, tenant_service, context = _authenticate_patches(payload, None)
    extract.return_value = ("tok", False, "app.com")
    manager.get_context.return_value = context
    resolve.return_value = tenant
    validate.return_value = payload
    manager.create_from_jwt_claims.return_value = MagicMock(user_id="u1", tenant_id="t1")

    assert await auth.authenticate(MagicMock(), tenant_service, cache_client=_Cache()) == payload
