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
    a.update_from_headers({"Retry-After": "3600"})          # over the cap: never raises on a response (R1-09) ...
    assert a.over_cap_waits == [3600.0]
    assert b.acquire() == 120.0                             # ... and the scope waits exactly the cap, not an hour
    assert shared.granted == 4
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


# ---------------------------------------------------------------- legacy entry points (R1-01)
ML_DATA = Path(__file__).resolve().parents[2]
_NET_PRIMITIVES = re.compile(r"urlopen|build_opener|OpenerDirector|requests\.(Session|get|post|put|delete|head|request)\b|"
                             r"http\.client|aiohttp|httpx|websockets?\b|urllib3|pycurl|ftplib|smtplib|"
                             r"create_connection|wrap_socket|socket\.socket\(")

# Every module of ml_data (tests excluded) that can open a network connection, and how section 6 treats it. A new
# network entry point fails this test until it is classified here and in PROVIDER_RATE_LIMITING.md.
NETWORK_ENTRY_POINTS = {
    "us/client.py": "ALPACA_SHARED_BUDGET_ENFORCED",           # refuses a real request without SharedAlpacaRateLimiter
    "prospective_shadow/sip_comparator.py": "ALPACA_SHARED_BUDGET_ENFORCED",   # network opener needs the shared budget
    "pipeline/b2_2_reclassify.py": "NETWORK_BLOCKER_ONLY",      # patches socket to *forbid* connections
    "pipeline/security_identity_evidence.py": "LEGACY_NOT_COVERED",   # SEC/exchange dirs; own per-archive pacing
    "crypto/config.py": "LEGACY_NOT_COVERED",
    "futures/client.py": "LEGACY_NOT_COVERED",
    "india/config.py": "LEGACY_NOT_COVERED",
    "pipeline/kite_india.py": "LEGACY_NOT_COVERED",             # owner-run Kite history CLI; own 0.4 s pacing
    "pipeline/nse_fo_bhavcopy.py": "LEGACY_NOT_COVERED",        # owner-run NSE archive CLI; own 1 s pacing
    "prospective_shadow/client.py": "LEGACY_NOT_COVERED",       # Alpaca websocket stream, not the REST budget
    "experiments/mlflow_tracking.py": "MLFLOW_TRACKING_URI",
    "phase2/final_audit.py": "MLFLOW_TRACKING_URI",
    "phase2/full_universe_independent_check.py": "MLFLOW_TRACKING_URI",
    "phase2/independent_check.py": "MLFLOW_TRACKING_URI",
    "phase3/independent_check.py": "MLFLOW_TRACKING_URI",
    "phase3_diagnostics/independent_check.py": "MLFLOW_TRACKING_URI",
    "phase3_diagnostics/run.py": "MLFLOW_TRACKING_URI",
    "phase3_research/independent_check.py": "MLFLOW_TRACKING_URI",
    "phase4_strategy_research/data.py": "MLFLOW_TRACKING_URI",
    "phase4_strategy_research/independent_check.py": "MLFLOW_TRACKING_URI",
}


def test_every_network_entry_point_in_ml_data_is_classified():
    found = set()
    for p in ML_DATA.rglob("*.py"):
        rel = p.relative_to(ML_DATA).as_posix()
        if rel.startswith("tests/") or "/tests/" in rel or rel.startswith("testing/"):
            continue
        if _NET_PRIMITIVES.search(p.read_text(encoding="utf-8", errors="replace")):
            found.add(rel)
    assert found == set(NETWORK_ENTRY_POINTS), (sorted(found - set(NETWORK_ENTRY_POINTS)),
                                                sorted(set(NETWORK_ENTRY_POINTS) - found))


def test_sip_comparator_network_transport_needs_the_shared_budget():
    from ml_data.prospective_shadow.sip_comparator import DelayedSipTransportError, build_strict_https_sip_transport
    from ml_data.providers.alpaca_rate_limit import SharedAlpacaRateLimiter, alpaca_basic_budget
    from ml_data.us.config import AlpacaRateLimiter

    with pytest.raises(DelayedSipTransportError):
        build_strict_https_sip_transport()                                   # real opener, no budget: refused
    with pytest.raises(DelayedSipTransportError):
        build_strict_https_sip_transport(rate_limiter=AlpacaRateLimiter())  # a private limiter is not enough

    class _Opener:
        def open(self, req, timeout):
            raise OSError("offline test opener")
    reg, _ = _fx.registry()
    lim = SharedAlpacaRateLimiter(reg.limiter(alpaca_basic_budget(jitter_max_s=0.0)), wall_clock=lambda: 0.0)
    t = build_strict_https_sip_transport(opener=_Opener(), rate_limiter=lim)
    with pytest.raises(DelayedSipTransportError):
        t("GET", "https://data.alpaca.markets/v2/stocks/AAPL/bars?feed=sip", {})
    assert lim.shared.granted == 1                                           # the attempt drew from the budget
    # R3-05 (a): injecting an opener alone does not skip the budget; only the explicit offline test flag does
    with pytest.raises(DelayedSipTransportError):
        build_strict_https_sip_transport(opener=_Opener())
    build_strict_https_sip_transport(opener=_Opener(), unbudgeted_test_opener=True)
    # R3-05 (b): a 429 with Retry-After is fed to the shared budget, so every user of the scope slows down
    import urllib.error
    from email.message import Message

    class _Opener429:
        def open(self, req, timeout):
            h = Message()
            h["Retry-After"] = "7"
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", h, None)
    t429 = build_strict_https_sip_transport(opener=_Opener429(), rate_limiter=lim)
    with pytest.raises(DelayedSipTransportError):
        t429("GET", "https://data.alpaca.markets/v2/stocks/AAPL/bars?feed=sip", {})
    assert lim.shared.granted == 2 and [p["retry_after_s"] for p in lim.shared.penalties] == [7.0]

    class _Resp200:                                                          # success responses feed headers too
        status, headers = 200, {"Retry-After": "3"}

        def read(self):
            return b'{"bars":[]}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Opener200:
        def open(self, req, timeout):
            return _Resp200()
    build_strict_https_sip_transport(opener=_Opener200(), rate_limiter=lim)(
        "GET", "https://data.alpaca.markets/v2/stocks/AAPL/bars?feed=sip", {})
    assert lim.shared.granted == 3 and [p["retry_after_s"] for p in lim.shared.penalties] == [7.0, 3.0]


def test_no_universal_alpaca_default_reaches_the_network():
    """The legacy limiter's 200 rpm default exists only for injected offline transports: a client without the shared
    budget refuses a real request before reading credentials or opening a socket."""
    from ml_data.us.client import AlpacaDataClient
    from ml_data.us.exceptions import AlpacaSharedBudgetRequiredError

    for c in (AlpacaDataClient(), AlpacaDataClient(max_retries=1)):          # as built by pipeline/runner.py, preflight.py
        with pytest.raises(AlpacaSharedBudgetRequiredError):
            c.request("data", "/v2/stocks/bars", params={"symbols": "AAPL"})
        assert c._session is None
    # only the legacy client and the bridge construct the legacy limiter; nothing hard-codes 200 in the shared module
    users = {p.relative_to(ML_DATA).as_posix() for p in ML_DATA.rglob("*.py")
             if "/tests/" not in p.as_posix() and re.search(r"\bAlpacaRateLimiter\(", p.read_text(encoding="utf-8",
                                                                                                    errors="replace"))}
    assert users == {"us/client.py"}, users
    assert not re.search(r"\b200\b", (PROVIDERS / "rate_limit.py").read_text(encoding="utf-8"))
