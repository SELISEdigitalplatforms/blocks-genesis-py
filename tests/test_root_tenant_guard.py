"""The root tenant guard over real HTTP routes. Only signature verification and the tenant store are faked.

ROOT is the root tenant, SHOP a project. A console user's own token names ROOT; working in a
project, the token names that project and ROOT as the tenant that signed it.
"""
import asyncio
import json
import logging
from unittest.mock import MagicMock, patch

import jwt
import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

import blocks_genesis
from blocks_genesis import AuthClaimsContext, authorize, root_console_api
from blocks_genesis._auth import auth, root_tenant_guard as guard
from blocks_genesis._auth.blocks_context import BlocksContextManager
from blocks_genesis._tenant.tenant import Tenant

TENANTS = {
    "ROOT": Tenant(_id="root-record", TenantId="ROOT", IsRootTenant=True),
    "SHOP": Tenant(_id="shop-record", TenantId="SHOP"),
}
SECRET = "test-signing-key-of-at-least-32-bytes"


def _token(tenant, signed_by=None, **claims):
    body = {"user_id": "rahim", "org_id": "default", "tenant_id": tenant, **claims}
    if signed_by:
        body.update(original_tenant_id=signed_by, impersonated=True)
    return jwt.encode(body, SECRET, algorithm="HS256")


PLAIN_ROOT = _token("ROOT")
ROOT_MACHINE = _token("ROOT", user_id="", client_id="svc")
ROOT_PROJECT = _token("ROOT", signed_by="ROOT")
ROOT_FROM_SHOP = _token("ROOT", signed_by="SHOP")
SHOP_FROM_ROOT = _token("SHOP", signed_by="ROOT")
SHOP_USER = _token("SHOP")


@pytest.fixture
def world(monkeypatch, caplog):
    monkeypatch.delenv(guard.ROOT_TENANT_GUARD_MODE_ENV, raising=False)
    guard._parse.cache_clear()
    caplog.set_level(logging.INFO)
    tenants = dict(TENANTS)
    key = {}

    class TenantService:
        async def get_tenant(self, tenant_id):
            return tenants.get(tenant_id)

    async def verify(token, tenant, cache_client, request):
        return jwt.decode(token, options={"verify_signature": False})

    async def request_tenant():
        """What TenantValidationMiddleware leaves for the route: the key's tenant, nobody signed in."""
        BlocksContextManager.set_context(
            BlocksContextManager.create(
                tenant_id=key["value"], original_tenant_id=key["value"], is_authenticated=False
            )
        )

    calls = []

    async def data(item_id: str):
        calls.append(item_id)
        return {"tenant": BlocksContextManager.get_context().tenant_id}

    @root_console_api
    async def console(item_id: str):
        return {"ok": True}

    async def public():
        return {"ok": True}

    router = APIRouter()
    router.get("/data/{item_id}")(data)
    router.get("/console/{item_id}")(console)
    app = FastAPI(dependencies=[Depends(request_tenant)])
    app.include_router(router, dependencies=[authorize(bypass_authorization=True)])
    app.get("/public")(public)

    with patch.object(auth, "get_tenant_service", return_value=TenantService()), \
         patch.object(auth, "CacheProvider") as cache, \
         patch.object(auth, "DbContext"), \
         patch.object(auth, "validate_jwt_token", side_effect=verify), \
         patch.object(auth, "Activity"):
        cache.get_client.return_value = MagicMock()
        client = TestClient(app)

        def get(token, blocks_key="ROOT", path="/data/secret-id"):
            key["value"] = blocks_key
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            return client.get(path, headers=headers)

        def warnings():
            lines = [r.getMessage() for r in caplog.records if "root_tenant_guard_" in r.getMessage()]
            return [json.loads(line.split("[Security] ", 1)[1]) for line in lines]

        yield MagicMock(
            get=get, warnings=warnings, tenants=tenants, calls=calls,
            mode=lambda value: monkeypatch.setenv(guard.ROOT_TENANT_GUARD_MODE_ENV, value),
        )

    BlocksContextManager.clear_context()
    AuthClaimsContext.clear()
    guard._parse.cache_clear()


REFUSED = [
    pytest.param(PLAIN_ROOT, "ROOT", "PlainRootToken", id="a console user's own sign-in"),
    pytest.param(ROOT_MACHINE, "ROOT", "PlainRootToken", id="a machine token"),
    pytest.param(ROOT_FROM_SHOP, "SHOP", "RequestTenantNotRoot", id="into root from another tenant"),
]


@pytest.mark.parametrize("token,blocks_key,reason", REFUSED)
def test_enforce_refuses_before_the_endpoint_runs(world, token, blocks_key, reason):
    world.mode("Enforce")
    response = world.get(token, blocks_key)

    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden: Root_Tenant_Token_Not_Allowed"}
    assert world.calls == []
    assert [(w["eventName"], w["detail"]["reason"]) for w in world.warnings()] == [
        ("root_tenant_guard_refused", reason)
    ]


@pytest.mark.parametrize("mode", [None, "Audit", "  audit ", "", "Enforced", "1"])
@pytest.mark.parametrize("token,blocks_key,reason", REFUSED)
def test_audit_is_the_default_and_only_logs(world, mode, token, blocks_key, reason):
    if mode is not None:
        world.mode(mode)

    assert world.get(token, blocks_key).status_code == 200
    assert [(w["eventName"], w["detail"]["reason"]) for w in world.warnings()] == [
        ("root_tenant_guard_audited", reason)
    ]


def test_off_does_nothing(world):
    world.mode("Off")
    assert world.get(PLAIN_ROOT).status_code == 200
    assert world.warnings() == []


@pytest.mark.parametrize("token,blocks_key", [
    pytest.param(ROOT_PROJECT, "ROOT", id="working in the root project"),
    pytest.param(SHOP_FROM_ROOT, "ROOT", id="console user in a project, root key"),
    pytest.param(SHOP_FROM_ROOT, "SHOP", id="console user in a project, project key"),
    pytest.param(SHOP_USER, "SHOP", id="a project's own user"),
])
def test_enforce_lets_other_sign_ins_through(world, token, blocks_key):
    world.mode("Enforce")
    assert world.get(token, blocks_key).status_code == 200
    assert world.warnings() == []


@pytest.mark.parametrize("tenant", ["ROOT", "root-record", ""])
def test_the_root_tenant_is_recognised_however_the_token_names_it(world, tenant):
    world.mode("Enforce")
    assert world.get(_token(tenant)).status_code == 403


def test_a_tenant_that_cannot_be_read_is_refused(world):
    world.mode("Enforce")
    del world.tenants["SHOP"]
    assert world.get(SHOP_FROM_ROOT).status_code == 403
    assert world.warnings()[0]["detail"]["reason"] == "TenantNotFound"


def test_a_marked_endpoint_accepts_the_console_sign_in(world):
    world.mode("Enforce")
    assert world.get(PLAIN_ROOT, path="/console/1").status_code == 200
    assert world.get(None, path="/console/1").status_code == 401
    assert world.warnings() == []


def test_an_endpoint_without_sign_in_is_not_checked(world):
    world.mode("Enforce")
    assert world.get(PLAIN_ROOT, path="/public").status_code == 200


def test_the_warning_names_the_route_and_caller_but_not_the_path_or_token(world):
    world.get(PLAIN_ROOT)
    warning = world.warnings()[0]
    assert warning["detail"] == {
        "reason": "PlainRootToken", "method": "GET", "route": "/data/{item_id}",
        "tenantId": "ROOT", "userId": "rahim", "clientId": "", "impersonated": False,
    }
    assert "secret-id" not in json.dumps(warning)
    assert PLAIN_ROOT not in json.dumps(warning)


def test_a_refused_sign_in_is_not_left_in_the_context(world):
    """Code that catches the refusal must not find a signed-in caller."""
    world.mode("Enforce")
    seen = []

    async def run():
        BlocksContextManager.set_context(
            BlocksContextManager.create(tenant_id="ROOT", original_tenant_id="ROOT", is_authenticated=False)
        )
        request = MagicMock(headers={"Authorization": f"Bearer {PLAIN_ROOT}"}, cookies={}, scope={}, method="GET")
        tenant_service, cache_client = auth.get_tenant_service(), MagicMock()
        with pytest.raises(auth.HTTPException) as refused:
            await auth.authenticate(request, tenant_service, cache_client)
        seen.append((refused.value.status_code, BlocksContextManager.get_context().is_authenticated))

    asyncio.run(run())
    assert seen == [(403, False)]


def test_an_unknown_mode_warns_once_without_its_value(world, caplog):
    world.mode("s3cret-typo")
    world.get(PLAIN_ROOT)
    world.get(PLAIN_ROOT)
    lines = [r.getMessage() for r in caplog.records if "is not Off, Audit or Enforce" in r.getMessage()]
    assert len(lines) == 1
    assert "s3cret" not in lines[0]


def test_the_mark_is_exported():
    assert "root_console_api" in blocks_genesis.__all__
