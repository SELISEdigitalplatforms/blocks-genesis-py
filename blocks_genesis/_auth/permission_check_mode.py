"""What a missing permission does to a request, read from the PermissionCheckMode variable.

Named like genesis-net's RootTenantGuardMode and MemberAccessMode. Anything but an exact
`Audit` enforces, so a missing or misspelt value never leaves an endpoint open.
"""
import logging
import os
from enum import Enum
from functools import lru_cache

_logger = logging.getLogger(__name__)

PERMISSION_CHECK_MODE_ENV = "PermissionCheckMode"


class PermissionCheckMode(Enum):
    ENFORCE = "enforce"
    AUDIT = "audit"


@lru_cache(maxsize=8)
def _parse(value: str) -> PermissionCheckMode:
    """Cached, so each distinct value is logged once per process."""
    normalized = value.strip().lower()
    if normalized == PermissionCheckMode.AUDIT.value:
        _logger.warning(
            "%s is Audit: callers without the required permission are logged, not refused.",
            PERMISSION_CHECK_MODE_ENV,
        )
        return PermissionCheckMode.AUDIT
    if normalized not in ("", PermissionCheckMode.ENFORCE.value):
        # The variable's name only, never its value.
        _logger.warning("%s is not Enforce or Audit; using Enforce.", PERMISSION_CHECK_MODE_ENV)
    return PermissionCheckMode.ENFORCE


def permission_check_mode() -> PermissionCheckMode:
    return _parse(os.getenv(PERMISSION_CHECK_MODE_ENV, ""))
