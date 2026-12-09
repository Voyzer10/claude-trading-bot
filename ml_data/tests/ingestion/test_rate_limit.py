"""Shared provider-wide rate limiting (section 6). Deterministic virtual clock; nothing sleeps for real."""
import re
import threading
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from ml_data.providers.contracts import ProviderPolicyError, RateLimitedError, TransientProviderError
from ml_data.providers.rate_limit import (LimitSource, RateLimitBudget, RateLimiterClosedError, RateLimiterRegistry,
                                          RateLimitUnknownError, require_shared_limiter)
from ml_data.providers.resumable import InMemoryCheckpointBackend, ResumableBarsFetcher
from ml_data.tests.ingestion import _fx

PROVIDERS = Path(__file__).resolve().parents[2] / "providers"


def test_unknown_limit_is_never_unlimited():
    with pytest.raises(RateLimitUnknownError):
        RateLimitBudget(scope="x", requests_per_window=10, window_s=60, limit_source=LimitSource.UNKNOWN, source_ref="?")
    for bad in (dict(requests_per_window=0), dict(requests_per_window=True), dict(window_s=0), dict(jitter_max_s=60),
                dict(source_ref=" "), dict(scope="")):
        base = dict(scope="x", requests_per_window=10, window_s=60.0, limit_source=LimitSource.PUBLIC_DOCS, source_ref="doc")
        base.update(bad)
        with pytest.raises(ProviderPolicyError):
            RateLimitBudget(**base)
    reg, _ = _fx.registry()
    with pytest.raises(ProviderPolicyError):
        reg.get("never-registered")


def test_sliding_window_is_exact_and_deterministic():
    reg, clock = _fx.registry()
    lim = reg.limiter(_fx.budget(n=3, window=10.0))
    waits = [lim.acquire() for _ in range(7)]
    assert waits == [0, 0, 0, 10.0, 0, 0, 10.0]
    assert clock.t == 20.0 and lim.granted == 7


def test_one_budget_shared_by_every_adapter_instance_of_a_scope():
    reg, clock = _fx.registry()
    p1, p2 = _fx.provider(reg), _fx.provider(reg)
    assert p1.rate_limiter is p2.rate_limiter
    with pytest.raises(ProviderPolicyError):
        reg.limiter(_fx.budget(n=5))                       # same scope, different budget: refused
    other = reg.limiter(_fx.budget(scope="fake:other"))
    assert other is not p1.rate_limiter


def test_retries_and_pagination_consume_the_budget():
    reg, clock = _fx.registry()
    prov = _fx.provider(reg, page_size=20, faults=[TransientProviderError("x"), RateLimitedError("y", retry_after_s=5)])
    f = ResumableBarsFetcher(prov, InMemoryCheckpointBackend(), now_fn=lambda: _fx.NOW, sleeper=clock.sleep,
                             limiter_registry=reg)
    req = _fx.request(end=_fx.request().start_utc + timedelta(days=1))
    rep = f.run(req, chunk=timedelta(days=1), sink=lambda r: None)
    assert [r.status for r in rep] == ["COMPLETE"]
    pages = (78 + 19) // 20
    assert prov.rate_limiter.granted == 2 + pages          # two failed attempts + every page
    assert prov.rate_limiter.penalties == [{"retry_after_s": 5.0, "jitter_s": 0.0}]


def test_retry_after_blocks_the_whole_scope_and_is_capped():
    reg, clock = _fx.registry()
    lim = reg.limiter(_fx.budget(n=100, max_retry_after_s=30.0))
    lim.acquire()
    lim.penalize(12.0)
    assert lim.acquire() == 12.0                          # any caller of the scope waits
    with pytest.raises(RateLimitedError):
        lim.penalize(31.0)                               # beyond the cap: fail instead of an unbounded wait
    with pytest.raises(ProviderPolicyError):
        lim.penalize(-1)


def test_jitter_is_bounded_and_seeded():
    def run(seed):
        reg, _ = _fx.registry(seed=seed)
        lim = reg.limiter(_fx.budget(jitter_max_s=2.0))
        return [lim.penalize(1.0) for _ in range(20)]
    a, b, c = run(1), run(1), run(2)
    assert a == b and a != c
    assert all(1.0 <= x <= 3.0 for x in a)


def test_concurrent_acquire_never_exceeds_the_window():
    clock_lock = threading.Lock()
    reg = RateLimiterRegistry(clock=lambda: 0.0, sleeper=lambda s: None)
    lim = reg.limiter(_fx.budget(n=10, window=60.0))
    waits, lock = [], threading.Lock()

    def worker():
        for _ in range(25):
            w = lim.acquire()
            with lock:
                waits.append(w)
    ts = [threading.Thread(target=worker) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    slots = sorted(waits)                                 # clock is frozen at 0, so wait == reserved slot time
    assert len(slots) == 200 and lim.granted == 200
    assert all(slots[i + 10] - slots[i] >= 60.0 for i in range(len(slots) - 10))
    del clock_lock


def test_registry_lifecycle_close_refuses_further_grants():
    reg, _ = _fx.registry()
    lim = reg.limiter(_fx.budget())
    lim.acquire()
    reg.close()
    with pytest.raises(RateLimiterClosedError):
        lim.acquire()
    with pytest.raises(RateLimiterClosedError):
        reg.limiter(_fx.budget(scope="new"))
    assert reg.snapshot()["closed"] is True


def test_network_provider_needs_a_registry_owned_limiter():
    reg, clock = _fx.registry()
    prov = _fx.provider(reg)
    prov._d = replace(prov.descriptor, network_required=True)
    with pytest.raises(ProviderPolicyError):
        ResumableBarsFetcher(prov, InMemoryCheckpointBackend(), now_fn=lambda: _fx.NOW, sleeper=clock.sleep)
    other, _ = _fx.registry()
    with pytest.raises(ProviderPolicyError):
        ResumableBarsFetcher(prov, InMemoryCheckpointBackend(), now_fn=lambda: _fx.NOW, sleeper=clock.sleep,
                             limiter_registry=other)
    prov.rate_limiter = None
    with pytest.raises(ProviderPolicyError):
        require_shared_limiter(prov, reg, network_required=True)
    prov.rate_limiter = reg.get("fake:test")
    assert require_shared_limiter(prov, reg, network_required=True) is prov.rate_limiter


def test_alpaca_bridge_feeds_headers_into_the_shared_scope():
    from ml_data.providers.alpaca_rate_limit import SharedAlpacaRateLimiter, alpaca_basic_budget

    reg, clock = _fx.registry()
    shared = reg.limiter(alpaca_basic_budget(jitter_max_s=0.0))
    a = SharedAlpacaRateLimiter(shared, wall_clock=lambda: 1000.0 + clock.t)
    b = SharedAlpacaRateLimiter(shared, wall_clock=lambda: 1000.0 + clock.t)   # second client, same account scope
    a.acquire()
    a.update_from_headers({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1007"})
    assert b.acquire() == 7.0                              # the other client waits for the reset too
    a.update_from_headers({"Retry-After": "3"})
    assert b.acquire() == 3.0
    with pytest.raises(RateLimitedError):
        a.update_from_headers({"Retry-After": "3600"})
    assert shared.granted == 3
    with pytest.raises(ProviderPolicyError):
        SharedAlpacaRateLimiter(reg.limiter(_fx.budget(scope="fake:x")), wall_clock=lambda: 0.0)
    bud = alpaca_basic_budget()
    assert bud.limit_source is LimitSource.PUBLIC_DOCS and "not account-verified" in bud.source_ref


def test_no_alpaca_number_is_a_universal_default_and_no_adapter_uses_the_legacy_limiter():
    src = (PROVIDERS / "rate_limit.py").read_text(encoding="utf-8")
    assert not re.search(r"\b200\b", src)
    for p in PROVIDERS.glob("*.py"):
        if p.name in ("transport.py",):
            continue
        assert not re.search(r"\bRateLimiter\(", p.read_text(encoding="utf-8")), p.name


def test_backoff_jitter_is_bounded():
    reg, _ = _fx.registry(seed=3)
    lim = reg.limiter(_fx.budget(jitter_max_s=0.5))
    js = [lim.jitter() for _ in range(200)]
    assert all(0.0 <= j <= 0.5 for j in js) and len(set(js)) > 1
    assert reg.limiter(_fx.budget(scope="nojit")).jitter() == 0.0


def test_unpaginated_requests_and_failed_attempts_consume_the_budget():
    reg, clock = _fx.registry()
    prov = _fx.provider(reg, faults=[TransientProviderError("a"), TransientProviderError("b")])
    f = ResumableBarsFetcher(prov, InMemoryCheckpointBackend(), now_fn=lambda: _fx.NOW, sleeper=clock.sleep,
                             limiter_registry=reg)
    req = _fx.request(end=_fx.request().start_utc + timedelta(days=2))
    rep = f.run(req, chunk=timedelta(days=1), sink=lambda r: None)
    assert [r.status for r in rep] == ["COMPLETE", "COMPLETE"]
    assert prov.calls == 4 and prov.rate_limiter.granted == 4      # 2 failed + 2 successful single requests
