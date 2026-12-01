"""The domain lookup answers from an index and gives the same answer as scanning every cached tenant."""
import random
import time

from blocks_genesis._tenant.tenant import Application, Tenant
from blocks_genesis._tenant.tenant_service import TenantService, _normalize_domain

HOSTS = [f"h{i}.example.com" for i in range(6)]


def _service():
    service = TenantService.__new__(TenantService)
    service._tenant_cache = {}
    service._tenant_loaded_at = {}
    service._unknown_tenants = {}
    service._unknown_domains = {}
    service._clock = time.monotonic
    return service


def _tenant(tenant_id, apps):
    return Tenant(_id=tenant_id, TenantId=tenant_id, Applications=[
        Application(Domain=domain, IsDomainVerified=verified) for domain, verified in apps
    ])


def _scan(service, normalized):
    matches = []
    for tenant in service._tenant_cache.values():
        apps = [
            app for app in (tenant.applications or [])
            if app.domain and _normalize_domain(app.domain) == normalized
        ]
        if apps:
            matches.append((tenant, any(app.is_domain_verified for app in apps)))
    if matches:
        return next((t for t, verified in matches if verified), matches[0][0])
    return None


def _random_apps(rng):
    apps = []
    for _ in range(rng.randint(0, 3)):
        scheme = rng.choice(["", "http://", "https://", "HTTPS://"])
        host = rng.choice(HOSTS)
        apps.append((rng.choice([scheme + host, " " + scheme + host.upper(), "", None]), rng.random() < 0.5))
    return apps


def test_index_gives_the_same_answer_as_the_full_scan_through_random_changes():
    rng = random.Random(7)
    service = _service()
    for _ in range(3000):
        tenant_id = f"t{rng.randint(0, 12)}"
        action = rng.random()
        if action < 0.55:
            service._cache_tenant(_tenant(tenant_id, _random_apps(rng)))
        elif action < 0.75:
            service._drop_tenant(tenant_id)
        for host in HOSTS + ["nothere.example.com"]:
            expected = _scan(service, host)
            actual = service._match_domain_in_cache(host)
            assert (actual.tenant_id if actual else None) == (expected.tenant_id if expected else None)


def test_a_refresh_with_the_same_domains_keeps_the_index_and_serves_the_new_record():
    service = _service()
    service._cache_tenant(_tenant("t1", [("https://a.example.com", True)]))
    assert service._match_domain_in_cache("a.example.com").tenant_id == "t1"
    index = service._domain_index

    refreshed = _tenant("t1", [("https://a.example.com", True)])
    service._cache_tenant(refreshed)

    assert service._domain_index is index
    assert service._match_domain_in_cache("a.example.com") is refreshed


def test_a_changed_domain_is_found_at_once_and_the_old_one_is_gone():
    service = _service()
    service._cache_tenant(_tenant("t1", [("https://old.example.com", True)]))
    assert service._match_domain_in_cache("old.example.com") is not None

    service._cache_tenant(_tenant("t1", [("https://new.example.com", True)]))

    assert service._match_domain_in_cache("old.example.com") is None
    assert service._match_domain_in_cache("new.example.com").tenant_id == "t1"


def test_a_dropped_tenant_no_longer_answers():
    service = _service()
    service._cache_tenant(_tenant("t1", [("https://a.example.com", True)]))
    assert service._match_domain_in_cache("a.example.com") is not None

    service._drop_tenant("t1")

    assert service._match_domain_in_cache("a.example.com") is None


def test_a_verified_owner_wins_over_an_earlier_claim():
    service = _service()
    service._cache_tenant(_tenant("claims", [("https://a.example.com", False)]))
    service._cache_tenant(_tenant("owns", [("https://a.example.com", True)]))

    assert service._match_domain_in_cache("a.example.com").tenant_id == "owns"


def test_the_lookup_does_not_grow_with_the_number_of_cached_tenants():
    service = _service()
    for index in range(5000):
        service._cache_tenant(_tenant(f"t{index}", [(f"https://app{index}.example.com", True)]))
    service._match_domain_in_cache("app0.example.com")

    started = time.perf_counter()
    for _ in range(200):
        service._match_domain_in_cache("app4999.example.com")
        service._match_domain_in_cache("nothere.example.org")
    per_lookup = (time.perf_counter() - started) / 400

    assert per_lookup < 0.0005
