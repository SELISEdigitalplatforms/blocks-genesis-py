"""Keeps the root tenant's own data to people working in the root project.

Every console user signs in to the root tenant, and that sign-in holds every root permission,
so a permission check alone lets a plain console sign-in reach the root tenant's own data.
Ports genesis-net's RootTenantGuardMiddleware. authenticate() refuses a plain token sent with
another tenant's key before this runs, so net's CrossTenantRootToken has no equivalent here.
"""
import logging
import os
from enum import Enum
from functools import lru_cache
from typing import Any, Callable, Optional, TypeVar

from fastapi import HTTPException

from blocks_genesis._auth.blocks_context import BlocksContext
from blocks_genesis._auth.security_log import security_log
from blocks_genesis._tenant.tenant import Tenant
from blocks_genesis._tenant.tenant_service import TenantService

_logger = logging.getLogger(__name__)

ROOT_TENANT_GUARD_MODE_ENV = "RootTenantGuardMode"
REFUSAL_MESSAGE = "Forbidden: Root_Tenant_Token_Not_Allowed"

_ROOT_CONSOLE_API_MARK = "__blocks_root_console_api__"

_Endpoint = TypeVar("_Endpoint", bound=Callable[..., Any])


class RootTenantGuardMode(Enum):
    AUDIT = "audit"
    ENFORCE = "enforce"
    OFF = "off"


@lru_cache(maxsize=8)
def _parse(value: str) -> RootTenantGuardMode:
    """Cached, so each distinct value is logged once per process."""
    normalized = value.strip().lower()
    try:
        mode = RootTenantGuardMode(normalized) if normalized else RootTenantGuardMode.AUDIT
    except ValueError:
        # The variable's name only, never its value.
        _logger.warning("%s is not Off, Audit or Enforce; using Audit.", ROOT_TENANT_GUARD_MODE_ENV)
        mode = RootTenantGuardMode.AUDIT
    _logger.info("Root tenant guard mode: %s", mode.name)
    return mode


def root_tenant_guard_mode() -> RootTenantGuardMode:
    return _parse(os.getenv(ROOT_TENANT_GUARD_MODE_ENV, ""))


def root_console_api(endpoint: _Endpoint) -> _Endpoint:
    """
    Mark an endpoint the console calls with its own root sign-in, like genesis-net's [RootConsoleApi].

        @router.get("/my-projects")
        @root_console_api
        async def my_projects(): ...

    The endpoint must check itself what the caller may do: every console user holds every
    root permission.
    """
    setattr(endpoint, _ROOT_CONSOLE_API_MARK, True)
    return endpoint


async def guard_root_tenant(
    request: Any, context: BlocksContext, request_tenant: Tenant, tenant_service: TenantService
) -> None:
    """Refuse (Enforce) or log (Audit) a sign-in that may not act on the root tenant."""
    mode = root_tenant_guard_mode()
    if mode is RootTenantGuardMode.OFF:
        return
    scope = getattr(request, "scope", None)
    scope = scope if isinstance(scope, dict) else {}
    if getattr(scope.get("endpoint"), _ROOT_CONSOLE_API_MARK, False) is True:
        return
    reason = await _violation(context, request_tenant, tenant_service)
    if reason is None:
        return

    refused = mode is RootTenantGuardMode.ENFORCE
    security_log(
        "root_tenant_guard_refused" if refused else "root_tenant_guard_audited",
        "The sign-in may not act on the root tenant."
        + ("" if refused else " Allowed because RootTenantGuardMode is Audit."),
        detail={
            "reason": reason,
            "method": getattr(request, "method", None),
            # The template, not the requested path, which can carry ids.
            "route": getattr(scope.get("route"), "path", None),
            "tenantId": context.tenant_id,
            "userId": context.user_id,
            "clientId": context.client_id,
            "impersonated": context.impersonated,
        },
        is_warning=True,
    )
    if refused:
        raise HTTPException(status_code=403, detail=REFUSAL_MESSAGE)


def _is_root(tenant: Tenant) -> bool:
    return getattr(tenant, "is_root_tenant", False) is True


async def _violation(
    context: BlocksContext, request_tenant: Tenant, tenant_service: TenantService
) -> Optional[str]:
    """Why the request would be refused, or None. The tenant is the token's: the one the request acts on."""
    if not context.tenant_id or context.tenant_id in (request_tenant.tenant_id, getattr(request_tenant, "id", None)):
        token_tenant = request_tenant
    else:
        token_tenant = await tenant_service.get_tenant(context.tenant_id)
    # get_tenant answers None for an unreadable tenant too, so root cannot be ruled out.
    if token_tenant is None:
        return "TenantNotFound"
    if not _is_root(token_tenant):
        return None
    if not context.impersonated:
        return "PlainRootToken"
    return None if _is_root(request_tenant) else "RequestTenantNotRoot"
