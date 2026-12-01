import asyncio
import logging
from typing import Any, Dict, List, Optional

from blocks_genesis._auth.blocks_context import BlocksContext

_logger = logging.getLogger(__name__)

REVOKED_SESSION_PREFIX = "revoked_session:"
USER_ACCESS_PREFIX = "access_changed:"
ORGANIZATION_DISABLED_PREFIX = "org_disabled:"
ORGANIZATION_SWITCHED_PREFIX = "org_switched:"

SESSION_REVOKED = "session_revoked"
ACCESS_CHANGED = "access_changed"

_DEFAULT_ORGANIZATION_ID = "default"


def revoked_session_key(session_id: str) -> str:
    return f"{REVOKED_SESSION_PREFIX}{session_id}"


def user_access_key(tenant_id: str, user_id: str) -> str:
    return f"{USER_ACCESS_PREFIX}{tenant_id}:{user_id}"


def organization_disabled_key(tenant_id: str, organization_id: str) -> str:
    return f"{ORGANIZATION_DISABLED_PREFIX}{tenant_id}:{organization_id}"


def organization_switched_key(session_id: str) -> str:
    return f"{ORGANIZATION_SWITCHED_PREFIX}{session_id}"


def _text(value: Any) -> Optional[str]:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return value if isinstance(value, str) else None


def _present(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _issued_at(claims: Dict[str, Any]) -> Optional[int]:
    try:
        return int(claims.get(BlocksContext.ISSUED_AT_TIME_CLAIM))
    except (TypeError, ValueError):
        return None


def _stamp_keys(claims: Dict[str, Any], issued_at: Optional[int]) -> List[str]:
    if issued_at is None:
        return []
    session_id = claims.get(BlocksContext.SESSION_ID_CLAIM)
    tenant_id = claims.get(BlocksContext.TENANT_ID_CLAIM)
    user_id = claims.get(BlocksContext.USER_ID_CLAIM)
    organization_id = claims.get(BlocksContext.ORGANIZATION_ID_CLAIM)

    keys: List[str] = []
    if _present(tenant_id) and _present(user_id):
        keys.append(user_access_key(tenant_id, user_id))
    if _present(tenant_id) and _present(organization_id) and organization_id != _DEFAULT_ORGANIZATION_ID:
        keys.append(organization_disabled_key(tenant_id, organization_id))
    if _present(session_id):
        keys.append(organization_switched_key(session_id))
    return keys


def _stamped_after(values: List[Any], issued_at: Optional[int]) -> bool:
    for value in values:
        text = _text(value)
        if text is None:
            continue
        try:
            if int(text.strip()) > issued_at:
                return True
        except ValueError:
            continue
    return False


async def refused_reason(cache_client: Any, claims: Dict[str, Any]) -> Optional[str]:
    """Why a validated access token must be refused, or None.

    IAM writes these keys when a user signs a device out, loses a role, permission or organization,
    when an organization is disabled, and when a session switches organization (genesis-net reads the
    same keys). A token issued before such a stamp is refused so the change applies on the next request;
    the client refreshes and gets what the user holds now.

    Fails open, as genesis-net does: without a cache client, without the claims, or when the cache
    cannot be read, the token is accepted and the failure is logged.
    """
    if cache_client is None:
        return None

    session_id = claims.get(BlocksContext.SESSION_ID_CLAIM)
    issued_at = _issued_at(claims)

    revoked_key = revoked_session_key(session_id) if _present(session_id) else None
    keys = ([revoked_key] if revoked_key else []) + _stamp_keys(claims, issued_at)
    if not keys:
        return None

    try:
        values = await asyncio.gather(*(cache_client.get_string_value_async(key) for key in keys))
    except Exception as ex:
        _logger.warning("Access stamp lookup failed (%s); token accepted", type(ex).__name__)
        return None

    if revoked_key and values[0] is not None:
        return SESSION_REVOKED

    first_stamp = 1 if revoked_key else 0
    if _stamped_after(values[first_stamp:], issued_at):
        return ACCESS_CHANGED
    return None
