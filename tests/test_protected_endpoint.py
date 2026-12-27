"""protected_endpoint(), one sign-in per request, and PermissionCheckMode, over real HTTP routes.

Tenant A is the home tenant that signs every token and names the request (x-blocks-key).
An impersonated caller's token names tenant C, which has no application domain here. Only
signature verification and the database are faked.
"""
import json
import logging

import jwt
import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from unittest.mock import MagicMock, patch

import blocks_genesis
from blocks_genesis import AuthClaimsContext, authorize, has_permission, protected_endpoint
from blocks_genesis._auth import auth, permission_check_mode as mode_module
from blocks_genesis._auth.blocks_context import BlocksContextManager
from blocks_genesis._tenant.tenant import Tenant

MANAGE = "blocks-agents::agents::manage"
READ_KB = "blocks-agents::knowledge-base::read"
CAPPED = "blocks-agents::agents::capped"
DOMAIN = "app.example.com"

TENANTS = {
    "A": Tenant(_id="A", TenantId="A", Applications=[{"Domain": f"https://{DOMAIN}"}]),
    "C": Tenant(_id="C", TenantId="C"),
}


class _TenantService:
    async def get_tenant(self, tenant_id):
        return TENANTS.get(tenant_id)


class _Collection:
    def __init__(self, name, tenant_id, reads):
        self.name, self.tenant_id, self.reads = name, tenant_id, reads

    async def find_one(self, query):
        return {"Limit": 1, "Usage": 1} if query["Resource"] == CAPPED else None

    async def count_documents(self, query):
        """Every resource used here has a record granted to the role 'editor'."""
        self.reads.append(self.tenant_id)
        resource = query["$or"][0]["$and"][0]["Resource"]
        for clause in query["$or"]:
            held = clause["$and"][1]
            if resource in held.get("Resource", {}).get("$in", []) or "editor" in held.get("Roles", {}).get("$in", []):
                return 1
        return 0


class _Database:
    def __init__(self):
        self.permission_reads = []

    async def get_async_collection(self, name, tenant_id=None):
        return _Collection(name, tenant_id, self.permission_reads)


def _token(permissions=(), roles=(), impersonated=False):
    claims = {
        "user_id": "u1", "org_id": "org1", "tenant_id": "A", "token_version": "7",
        "permissions": list(permissions), "roles": list(roles),
    }
    if impersonated:
        claims.update(tenant_id="C", original_tenant_id="A", impersonated=True)
    return jwt.encode(claims, "test-signing-key-of-at-least-32-bytes", algorithm="HS256")


@pytest.fixture
def world(monkeypatch):
    monkeypatch.delenv(mode_module.PERMISSION_CHECK_MODE_ENV, raising=False)
    mode_module._parse.cache_clear()
    database = _Database()
    verified = []

    async def verify(token, tenant, cache_client, request):
        verified.append(token)
        return jwt.decode(token, options={"verify_signature": False})

    async def request_tenant():
        """What TenantValidationMiddleware leaves for the route: tenant A, nobody signed in."""
        BlocksContextManager.set_context(
            BlocksContextManager.create(tenant_id="A", original_tenant_id="A", is_authenticated=False)
        )

    async def who():
        ctx = BlocksContextManager.get_context()
        return {
            "tenant": ctx.tenant_id, "original": ctx.original_tenant_id,
            "impersonated": ctx.impersonated, "version": AuthClaimsContext.version_material()[0],
        }

    async def lose_context():
        BlocksContextManager.clear_context()
        AuthClaimsContext.clear()

    router = APIRouter()
    router.post("/signed-in")(who)
    router.post("/one", dependencies=[protected_endpoint(MANAGE)])(who)
    router.post("/both", dependencies=[protected_endpoint(MANAGE), protected_endpoint(READ_KB)])(who)
    router.post("/capped", dependencies=[protected_endpoint(CAPPED)])(who)
    router.post("/lost", dependencies=[Depends(lose_context), protected_endpoint(MANAGE)])(who)

    app = FastAPI(dependencies=[Depends(request_tenant)])
    app.include_router(router, prefix="/nested", dependencies=[authorize(bypass_authorization=True)])
    app.post("/alone", dependencies=[protected_endpoint(MANAGE)])(who)

    with patch.object(auth, "get_tenant_service", return_value=_TenantService()), \
         patch.object(auth, "CacheProvider") as cache, \
         patch.object(auth, "DbContext") as db_context, \
         patch.object(auth, "validate_jwt_token", side_effect=verify), \
         patch.object(auth, "Activity"):
        cache.get_client.return_value = MagicMock()
        db_context.get_provider.return_value = database
        client = TestClient(app)

        def post(path, token=None, cookie=False):
            headers = {"Origin": f"https://{DOMAIN}"}
            if token:
                headers.update({"Cookie": f"{DOMAIN}={token}"} if cookie else {"Authorization": f"Bearer {token}"})
            return client.post(path, headers=headers)

        yield MagicMock(post=post, verified=verified, database=database)

    BlocksContextManager.clear_context()
    AuthClaimsContext.clear()
    mode_module._parse.cache_clear()


# ---------------- protected_endpoint(): one required permission ----------------

@pytest.mark.parametrize("grant", [{"permissions": [MANAGE]}, {"roles": ["editor"]}])
def test_a_direct_permission_or_a_role_opens_the_endpoint(world, grant):
    assert world.post("/alone", _token(**grant)).status_code == 200


def test_another_permission_does_not_open_it(world):
    assert world.post("/alone", _token(permissions=[READ_KB], roles=["viewer"])).status_code == 403


def test_a_caller_who_is_not_signed_in_gets_401(world):
    assert world.post("/alone").status_code == 401


@pytest.mark.parametrize("name", ["", "  ", None])
def test_a_missing_name_fails_at_route_definition(name):
    with pytest.raises(ValueError):
        protected_endpoint(name)


def test_there_is_no_way_to_bypass_it():
    with pytest.raises(TypeError):
        protected_endpoint(MANAGE, True)
    with pytest.raises(TypeError):
        protected_endpoint(MANAGE, bypass_authorization=True)


def test_both_are_exported():
    assert {"protected_endpoint", "has_permission"} <= set(blocks_genesis.__all__)


# ---------------- has_permission(): the same answer outside a route ----------------

def _signed_in(**fields):
    BlocksContextManager.set_context(
        BlocksContextManager.create(
            **{"tenant_id": "A", "original_tenant_id": "A", "organization_id": "org1", "is_authenticated": True, **fields}
        )
    )


@pytest.mark.parametrize("caller, allowed", [
    ({"permissions": [MANAGE]}, True), ({"roles": ["editor"]}, True),
    ({"permissions": [READ_KB], "roles": ["viewer"]}, False), ({}, False),
])
async def test_has_permission_decides_as_the_endpoint_does(world, caller, allowed):
    _signed_in(**caller)
    assert await has_permission(MANAGE) is allowed


async def test_has_permission_looks_up_an_impersonated_caller_in_their_home_tenant(world):
    _signed_in(roles=["editor"], tenant_id="C", impersonated=True)
    assert await has_permission(MANAGE) is True
    assert world.database.permission_reads == ["A"]


@pytest.mark.parametrize("mode", ["Enforce", "Audit"])
async def test_has_permission_is_false_when_nobody_is_signed_in(world, monkeypatch, mode):
    monkeypatch.setenv("PermissionCheckMode", mode)
    BlocksContextManager.clear_context()
    assert await has_permission(MANAGE) is False
    _signed_in(is_authenticated=False, permissions=[MANAGE])
    assert await has_permission(MANAGE) is False


async def test_has_permission_follows_audit_mode_but_keeps_the_quota(world, monkeypatch, caplog):
    monkeypatch.setenv("PermissionCheckMode", "Audit")
    _signed_in(roles=["viewer"])
    with caplog.at_level(logging.WARNING):
        assert await has_permission(MANAGE) is True
    assert [detail["resource"] for detail in _audited(caplog)] == [MANAGE]
    _signed_in(permissions=[CAPPED])
    assert await has_permission(CAPPED) is False


@pytest.mark.parametrize("name", ["", "  ", None])
async def test_has_permission_needs_a_name(name):
    with pytest.raises(ValueError):
        await has_permission(name)


# ---------------- one sign-in per request ----------------

def test_a_route_permission_on_top_of_its_routers_sign_in_verifies_the_token_once(world):
    assert world.post("/nested/one", _token(permissions=[MANAGE])).status_code == 200
    assert len(world.verified) == 1


def test_the_reused_sign_in_still_has_its_permission_checked(world):
    assert world.post("/nested/signed-in", _token()).status_code == 200
    assert world.post("/nested/one", _token()).status_code == 403


@pytest.mark.parametrize("held, status", [
    ([MANAGE, READ_KB], 200), ([MANAGE], 403), ([READ_KB], 403), ([], 403),
])
def test_two_permissions_on_one_route_are_both_required(world, held, status):
    assert world.post("/nested/both", _token(permissions=held)).status_code == status
    assert len(world.verified) == 1


def test_an_impersonated_cookie_session_keeps_its_sign_in_on_a_nested_route(world):
    """The second sign-in used to look for the cookie under the impersonated tenant: 401."""
    response = world.post("/nested/one", _token(permissions=[MANAGE], impersonated=True), cookie=True)
    assert response.status_code == 200
    assert response.json() == {"tenant": "C", "original": "A", "impersonated": True, "version": "7"}
    assert world.database.permission_reads == ["A"]


def test_the_sign_in_is_put_back_when_the_context_was_lost_in_between(world):
    response = world.post("/nested/lost", _token(permissions=[MANAGE]))
    assert response.status_code == 200
    assert response.json()["version"] == "7"


def test_a_sign_in_does_not_carry_over_to_the_next_request(world):
    assert world.post("/nested/one", _token(permissions=[MANAGE])).status_code == 200
    assert world.post("/nested/one").status_code == 401
    assert world.post("/nested/one", _token()).status_code == 403


# ---------------- PermissionCheckMode ----------------

def _audited(caplog):
    lines = [r.getMessage() for r in caplog.records if "permission_audited" in r.getMessage()]
    return [json.loads(line.split("[Security] ", 1)[1])["detail"] for line in lines]


def test_audit_logs_a_missing_permission_and_lets_the_request_through(world, monkeypatch, caplog):
    monkeypatch.setenv("PermissionCheckMode", "Audit")
    with caplog.at_level(logging.WARNING):
        assert world.post("/alone", _token(roles=["viewer"])).status_code == 200
    assert _audited(caplog) == [
        {
            "resource": MANAGE, "tenantId": "A", "permissionTenantId": "A",
            "organizationId": "org1", "userId": "u1", "roles": ["viewer"],
        }
    ]


def test_audit_names_the_home_tenant_as_the_place_of_an_impersonated_callers_record(world, monkeypatch, caplog):
    monkeypatch.setenv("PermissionCheckMode", "Audit")
    with caplog.at_level(logging.WARNING):
        assert world.post("/nested/one", _token(impersonated=True), cookie=True).status_code == 200
    (detail,) = _audited(caplog)
    assert (detail["tenantId"], detail["permissionTenantId"]) == ("C", "A")


def test_audit_does_not_log_a_caller_who_has_the_permission(world, monkeypatch, caplog):
    monkeypatch.setenv("PermissionCheckMode", "audit")
    with caplog.at_level(logging.WARNING):
        assert world.post("/alone", _token(permissions=[MANAGE])).status_code == 200
    assert _audited(caplog) == []


def test_audit_still_requires_sign_in_and_quota(world, monkeypatch):
    monkeypatch.setenv("PermissionCheckMode", "Audit")
    assert world.post("/alone").status_code == 401
    assert world.post("/nested/capped", _token(permissions=[CAPPED])).status_code == 403


@pytest.mark.parametrize("value", ["", "Enforce", "ENFORCE", "Off", "audti", "true"])
def test_anything_but_audit_enforces(world, monkeypatch, value):
    monkeypatch.setenv("PermissionCheckMode", value)
    assert world.post("/alone", _token()).status_code == 403


def test_an_unknown_mode_is_logged_once_without_its_value(world, monkeypatch, caplog):
    monkeypatch.setenv("PermissionCheckMode", "audti")
    with caplog.at_level(logging.WARNING, logger=mode_module.__name__):
        world.post("/alone", _token())
        world.post("/alone", _token())
    messages = [r.getMessage() for r in caplog.records if r.name == mode_module.__name__]
    assert messages == ["PermissionCheckMode is not Enforce or Audit; using Enforce."]
