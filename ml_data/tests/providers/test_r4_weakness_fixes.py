"""Phase 2.4: regression tests for the weaknesses confirmed by the R4 engineering review (offline only)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from ml_data.ingestion.identity import StaticIdentityResolver, SymbolIdentity
from ml_data.providers.account_rate_limit import (
    AccountLimitConfig,
    AccountRateLimitClockError,
    AccountRateLimitConfigError,
    AccountRateLimitStateError,
    AlpacaAccountRateGate,
)
from ml_data.providers.contracts import ProviderPolicyError, RequestValidationError
from ml_data.providers.request_plan import PilotWindow, PlanError
from ml_data.tests.ingestion import test_asof_identity_binding as tb
from ml_data.tests.providers.test_account_rate_limit import Clock, gate
from ml_data.tests.providers.test_request_budget_and_plan import CAL, _limiter
from ml_data.tests.us.fixtures import TEST_CRED
from ml_data.us import AlpacaDataClient, AlpacaHistoricalStocks

UTC = timezone.utc


# ------------------------------------------------------------------ gate: bounded server blocks, operator recovery
def test_millisecond_reset_is_treated_as_malformed_and_blocks_one_window_only(tmp_path):
    g, c = gate(tmp_path)
    g.observe_response(200, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(c.t * 1000))})
    st = g.snapshot()
    assert st["blocked_until"] <= c.t + 60.0 + 1e-6
    assert st["malformed_headers"] >= 1
    c.t += 61
    g.acquire("after-one-window")


def test_far_future_retry_after_is_bounded(tmp_path):
    g, c = gate(tmp_path)
    g.observe_response(429, {"Retry-After": "86400"})
    assert g.snapshot()["blocked_until"] <= c.t + 3600.0


def test_operator_reset_recovers_from_clock_regression_and_requires_a_reference(tmp_path):
    g, c = gate(tmp_path)
    g.acquire("a")
    c.t -= 3600                     # wall clock jumps back an hour
    with pytest.raises(AccountRateLimitClockError):
        g.acquire("b")
    with pytest.raises(AccountRateLimitConfigError):
        g.operator_reset(" ")
    g.operator_reset("OPS-TEST-1")
    st = json.loads(g.state_path.read_text(encoding="utf-8"))
    assert st["grants"] == [] and st["last_grant"] is None and st["consecutive_429"] == 0
    assert any(e.get("operator_reset_by") == "OPS-TEST-1" for e in st["events"])
    c.t += 61                       # one full window block after the reset
    g.acquire("c")


def test_operator_reset_clears_a_wrong_server_block(tmp_path):
    g, c = gate(tmp_path)
    g.observe_response(429, {"Retry-After": "600"})
    g.operator_reset("OPS-TEST-2")
    assert g.snapshot()["blocked_until"] <= c.t + 60.0


@pytest.mark.parametrize("field,value", [("consecutive_429", "abc"), ("last_grant", "x"), ("total_429", -1),
                                         ("events", {}), ("total_granted", True)])
def test_malformed_counters_fail_closed_with_a_state_error(tmp_path, field, value):
    g, c = gate(tmp_path)
    g.acquire("seed")
    st = json.loads(g.state_path.read_text(encoding="utf-8"))
    st[field] = value
    g.state_path.write_text(json.dumps(st), encoding="utf-8")
    with pytest.raises(AccountRateLimitStateError):
        g.acquire("next")


# ------------------------------------------------------------------ plan: asof as a New York date, half-open end
def test_pilot_window_refuses_asof_equal_to_the_exclusive_end_date():
    with pytest.raises(PlanError):
        PilotWindow("W2", datetime(2017, 11, 20, 5, tzinfo=UTC), datetime(2017, 12, 2, 5, tzinfo=UTC),
                    date(2017, 12, 2))
    PilotWindow("W2", datetime(2017, 11, 20, 5, tzinfo=UTC), datetime(2017, 12, 2, 5, tzinfo=UTC), date(2017, 12, 1))


# ------------------------------------------------------------------ ingestion: binding over the NY day
def _ident(start, end):
    return StaticIdentityResolver([SymbolIdentity("AAPL", "US:SEC#x", "map-v1", "VERIFIED_PERMANENT_ID",
                                                  start, end, "synthetic fixture")])


def _bind(tmp_path, ids, start, end, asof):
    from ml_data.providers.contracts import BarsRequest
    req = BarsRequest(symbols=("AAPL",), timeframe="5m", start_utc=start, end_utc=end, feed="synthetic", asof=asof)
    return tb._run(tmp_path, identities=ids)._bind_asof_to_identity(req)


def test_binding_refuses_identity_that_ends_before_the_ny_asof_day_ends(tmp_path):
    # identity ends 01:00 EDT on 2024-03-12: UTC midnight of 03-12 is inside it, the whole NY day 03-12 is not
    ids = _ident(datetime(2016, 1, 1, tzinfo=UTC), datetime(2024, 3, 12, 5, tzinfo=UTC))
    with pytest.raises(RequestValidationError, match="R1-03"):
        _bind(tmp_path, ids, datetime(2024, 3, 11, tzinfo=UTC), datetime(2024, 3, 12, 5, tzinfo=UTC), date(2024, 3, 12))


def test_binding_accepts_identity_that_starts_at_ny_midnight_of_asof(tmp_path):
    ids = _ident(datetime(2024, 3, 12, 4, tzinfo=UTC), None)                 # 00:00 EDT on 2024-03-12
    out = _bind(tmp_path, ids, datetime(2024, 3, 12, 4, tzinfo=UTC), datetime(2024, 3, 13, 4, tzinfo=UTC),
                date(2024, 3, 12))
    assert out["symbols"] == {"AAPL": "US:SEC#x"}


# ------------------------------------------------------------------ adapter: network path cannot weaken controls
def _net_hist(tmp_path):
    lim, c = _limiter(tmp_path)
    client = AlpacaDataClient(credential=TEST_CRED, transport=None, sleeper=c.sleep, rate_limiter=lim)
    return AlpacaHistoricalStocks(client=client, calendar=CAL)


def test_network_adapter_refuses_require_asof_false(tmp_path):
    from ml_data.providers.alpaca_adapter import AlpacaBarsAdapter
    with pytest.raises(ProviderPolicyError):
        AlpacaBarsAdapter(_net_hist(tmp_path), require_asof=False, max_pages_per_request=3)


def test_network_adapter_requires_an_explicit_page_cap(tmp_path):
    from ml_data.providers.alpaca_adapter import AlpacaBarsAdapter
    with pytest.raises(ProviderPolicyError):
        AlpacaBarsAdapter(_net_hist(tmp_path))
    assert AlpacaBarsAdapter(_net_hist(tmp_path / "b"), max_pages_per_request=3).require_asof is True


# ------------------------------------------------------------------ simulator: OD-1 checks every spec version
def test_od1_refuses_when_a_later_spec_version_is_unverified():
    from ml_data.simulator.exceptions import UnverifiedTickSimulationError
    from ml_data.tests.simulator.test_tick_policy_od1 import _setup
    sim, bars, intent = _setup("REAL")
    orig = sim.spec_resolver.resolve
    cut = bars[len(bars) // 2].timestamp_start_utc

    def resolver(iid, ts):
        s = orig(iid, ts)
        if ts < cut:
            return replace(s, tick_size_source="PRIMARY_SOURCE_VERIFIED:TEST-REF")
        return replace(s, spec_version_id=(s.spec_version_id or 0) + 1, tick_size_source=None)
    sim.spec_resolver.resolve = resolver
    with pytest.raises(UnverifiedTickSimulationError, match="OD-1"):
        sim.run(bars, [intent])


def test_binding_day_end_is_the_next_ny_midnight_not_utc_midnight(tmp_path):
    # R5D-08: identity ends 02:00Z on 03-13 = 22:00 EDT on 03-12, inside the NY asof day; a UTC-midnight day end
    # (03-13T00:00Z) would wrongly accept it
    ids = _ident(datetime(2016, 1, 1, tzinfo=UTC), datetime(2024, 3, 13, 2, tzinfo=UTC))
    with pytest.raises(RequestValidationError, match="R1-03"):
        _bind(tmp_path, ids, datetime(2024, 3, 12, 4, tzinfo=UTC), datetime(2024, 3, 13, 2, tzinfo=UTC),
              date(2024, 3, 12))
