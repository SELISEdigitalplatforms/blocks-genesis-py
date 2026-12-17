"""Reads the subscription read models: SubscriptionUsageCurrent (a balance per meter) and
SubscriptionEntitlementsCurrent (what the plan behind those balances grants).

Each read is awaited on the provider's async collection. A provider without one hands
out synchronous PyMongo collections, and then the read, cursor walk included, runs on a
worker thread. On the event loop either would stall every request while the database
answers.
"""
import asyncio
import inspect
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from blocks_genesis._database.db_context import DbContext
from blocks_genesis._subscription.enums import SubscriptionStatus

logger = logging.getLogger(__name__)

_USAGE_CURRENT = "SubscriptionUsageCurrent"
_ENTITLEMENTS_CURRENT = "SubscriptionEntitlementsCurrent"
# Latest period first, a best-effort stand-in for "newest subscription first". During a
# plan change the old and new subscriptions are both live, and a reader taking the first
# row per meter should get the current plan's, not whichever Mongo returns first. This is
# right when the old subscription ends at the change: the new one opened the later period.
# It is not right when the old subscription renews during the overlap -- its new period
# starts later and sorts first. A true newest-subscription order needs a subscription start
# field on the usage read model (blocks-utilities); that is a follow-up. _id breaks a tie so
# the order never depends on storage.
_NEWEST_FIRST = [("PeriodStartUtc", -1), ("_id", -1)]

def _live_status(now: datetime) -> Dict[str, Any]:
    """Active rows, plus trialing rows whose cancellation has not taken effect.

    A trial grants its plan the same as a paid subscription does, so its entitlements and
    usage balances both count as live, the same as blocks-utilities counts them.

    CurrentPeriodEndUtc is the fee period, not the trial: a trial of 12 months keeps its
    opening one-month fee period until the trial ends, so that date passes in the first
    month. Bounding a trialing row by it would hide the plan from month two on. The trial's
    own end moves the status, which drops the row. Only a cancellation scheduled for the
    period end is cut off by that date.
    """
    return {"$or": [
        {"SubscriptionStatus": int(SubscriptionStatus.ACTIVE)},
        {
            "SubscriptionStatus": int(SubscriptionStatus.TRIALING),
            "$or": [
                {"CancelAtPeriodEnd": {"$ne": True}},
                {"CurrentPeriodEndUtc": {"$gt": now}},
            ],
        },
    ]}


async def _read_all(name: str, tenant_id: str, cursor_of) -> List[Dict[str, Any]]:
    """Every row of the cursor cursor_of builds, read off the event loop."""
    provider = DbContext.get_provider()
    async_getter = getattr(type(provider), "get_async_collection", None)
    if inspect.iscoroutinefunction(async_getter):
        collection = await provider.get_async_collection(name, tenant_id)
        return await cursor_of(collection).to_list(None)
    collection = await provider.get_collection(name, tenant_id)
    return await asyncio.to_thread(lambda: list(cursor_of(collection)))


async def get_current_usage_docs(
    tenant_id: str, organization_id: str, user_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """One row per meter for the current period. Active and trialing subscriptions.

    The collection holds the organization's own rows and one set per member side by side
    under the same OrganizationId, told apart only by UserId. Without a user_id this reads
    the organization's alone.

    An organization's row is matched on all three ways "nobody" has been written: the live
    data stores an empty string, older rows predate the field entirely, and null is the
    third shape the same idea can take. Matching only one of them returns nothing at all,
    which reads as "no live subscription" and refuses the whole organization.
    """
    now = datetime.now(timezone.utc)
    query = {
        "TenantId": tenant_id,
        "OrganizationId": organization_id,
        "UserId": user_id if user_id else {"$in": [None, ""]},
        **_live_status(now),
        "PeriodStartUtc": {"$lte": now},
        "PeriodEndUtc": {"$gt": now},
    }
    return await _read_all(
        _USAGE_CURRENT, tenant_id, lambda c: c.find(query, sort=_NEWEST_FIRST)
    )


async def get_scoped_usage_docs(
    tenant_id: str,
    organization_id: str,
    user_ids: Sequence[str] = (),
    include_organization: bool = True,
) -> List[Dict[str, Any]]:
    """The organization's rows and each named member's, in one query.

    Every side of a caller lives in this one collection under the same OrganizationId and
    differs only by UserId, so asking per side would be the same query run twice. One `$in`
    covers them all and the caller splits the answer by UserId.

    The organization is matched on all three ways "nobody" has been written: the live data
    stores an empty string, older rows predate the field entirely, and null is the third
    shape the same idea can take.
    """
    now = datetime.now(timezone.utc)
    owners: List[Any] = [None, ""] if include_organization else []
    owners.extend(u for u in user_ids if u)
    if not owners:
        return []
    query = {
        "TenantId": tenant_id,
        "OrganizationId": organization_id,
        "UserId": {"$in": owners},
        **_live_status(now),
        "PeriodStartUtc": {"$lte": now},
        "PeriodEndUtc": {"$gt": now},
    }
    return await _read_all(
        _USAGE_CURRENT, tenant_id, lambda c: c.find(query, sort=_NEWEST_FIRST)
    )


async def get_current_entitlement_docs(
    tenant_id: str, organization_id: str
) -> List[Dict[str, Any]]:
    """Every live subscription's plan terms for the organization, newest version first.

    Deliberately unscoped by user: one read serves the organization and any member, and
    the caller picks whose row it wants. An organization normally has a single live row,
    but a plan change publishes the new one before the old is retired.
    """
    query = {
        "TenantId": tenant_id,
        "OrganizationId": organization_id,
        **_live_status(datetime.now(timezone.utc)),
    }
    return await _read_all(
        _ENTITLEMENTS_CURRENT,
        tenant_id,
        lambda c: c.find(query).sort("SubscriptionVersion", -1),
    )
