"""TenantCacheLifetimeSeconds sets how long a cached tenant is served; the default is one minute."""
import logging

import pytest

from blocks_genesis._tenant import tenant_service
from blocks_genesis._tenant.tenant_service import TENANT_CACHE_LIFETIME_ENV, TenantService, _revalidation_interval


def test_the_default_is_one_minute(monkeypatch):
    monkeypatch.delenv(TENANT_CACHE_LIFETIME_ENV, raising=False)

    assert _revalidation_interval() == 60


@pytest.mark.parametrize("value, expected", [("300", 300), (" 45 ", 45), ("1", 1)])
def test_a_positive_whole_number_of_seconds_is_used(monkeypatch, value, expected):
    monkeypatch.setenv(TENANT_CACHE_LIFETIME_ENV, value)

    assert _revalidation_interval() == expected


@pytest.mark.parametrize("value", ["", "  ", "0", "-5", "abc", "1.5", "5m"])
def test_anything_else_uses_the_default(monkeypatch, value):
    monkeypatch.setenv(TENANT_CACHE_LIFETIME_ENV, value)

    assert _revalidation_interval() == 60


def test_a_bad_value_is_reported_by_variable_name(monkeypatch, caplog):
    monkeypatch.setenv(TENANT_CACHE_LIFETIME_ENV, "abc")

    with caplog.at_level(logging.WARNING, logger=tenant_service._logger.name):
        _revalidation_interval()

    assert TENANT_CACHE_LIFETIME_ENV in caplog.text


def test_a_cached_tenant_goes_stale_after_the_configured_lifetime():
    service = TenantService.__new__(TenantService)
    now = [1000.0]
    service._clock = lambda: now[0]
    service._tenant_loaded_at = {"t1": 1000.0}
    service._revalidation_interval = 300

    now[0] = 1299.0
    assert service._is_stale("t1") is False
    now[0] = 1300.0
    assert service._is_stale("t1") is True


def test_a_service_built_without_init_keeps_the_one_minute_default():
    service = TenantService.__new__(TenantService)
    service._clock = lambda: 1060.0
    service._tenant_loaded_at = {"t1": 1000.0}

    assert service._is_stale("t1") is True
