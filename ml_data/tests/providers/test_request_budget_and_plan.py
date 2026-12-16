"""Phase 2.4 Workstream C: persistent hard request budget, deterministic pilot plan, and their wiring into the
Alpaca client (every attempt, page and retry counted; network path refuses without gate + budget). Offline only."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pytest

from ml_data.calendars.verified_schedules import build_verified_us_equity_calendar
from ml_data.providers.account_rate_limit import AccountLimitConfig, AlpacaAccountRateGate
from ml_data.providers.alpaca_rate_limit import SharedAlpacaRateLimiter, alpaca_basic_budget
from ml_data.providers.contracts import BarsRequest, HoldoutAccessError, PaginationIncompleteError, ProviderPolicyError, \
    RateLimitedError, RequestValidationError
from ml_data.providers.rate_limit import RateLimiterRegistry
from ml_data.providers.request_budget import (
    MAX_HTTP_REQUESTS,
    PersistentRequestBudget,
    RequestBudgetError,
    RequestBudgetExhaustedError,
    RequestBudgetIntegrityError,
)
from ml_data.providers.request_plan import (
    OBSERVED_MIN_BARS_PER_PAGE,
    PilotWindow,
    PlanError,
    PlanExceedsBudgetError,
    build_pilot_plan,
    phase2_4_pilot_windows,
)
from ml_data.tests.us.fixtures import TEST_CRED
from ml_data.us import AlpacaDataClient, AlpacaHistoricalStocks
from ml_data.us.client import AlpacaHTTPResponse
from ml_data.us.exceptions import AlpacaRateLimitError, AlpacaSharedBudgetRequiredError

UTC = timezone.utc
CAL = build_verified_us_equity_calendar(calendar_id="XNYS")


# ---------------------------------------------------------------- persistent budget
def test_budget_cap_is_hard_and_create_resume_cannot_reset(tmp_path):
    p = tmp_path / "b.json"
    for bad in (0, MAX_HTTP_REQUESTS + 1, True, 151.0):
        with pytest.raises(RequestBudgetError):
            PersistentRequestBudget(p, run_id="r1", max_requests=bad, mode="create")
    with pytest.raises(RequestBudgetIntegrityError):
        PersistentRequestBudget(p, run_id="r1", mode="resume")          # missing ledger: no restart at zero
    b = PersistentRequestBudget(p, run_id="r1", max_requests=3, mode="create")
    with pytest.raises(RequestBudgetError):
        PersistentRequestBudget(p, run_id="r1", max_requests=3, mode="create")
    assert [b.consume("http") for _ in range(2)] == [1, 2]
    again = PersistentRequestBudget(p, run_id="r1", max_requests=3, mode="resume")   # restart
    assert again.consume("http") == 3
    with pytest.raises(RequestBudgetExhaustedError):
        again.consume("http")
    with pytest.raises(RequestBudgetExhaustedError):
        b.consume("http")
    assert again.state()["consumed"] == 3 and again.remaining == 0


def test_budget_tampering_fails_closed(tmp_path):
    p = tmp_path / "b.json"
    b = PersistentRequestBudget(p, run_id="r1", max_requests=5, mode="create")
    b.consume("http"); b.consume("http")
    doc = json.loads(p.read_text(encoding="utf-8"))
    lowered = dict(doc, consumed=1, ledger=doc["ledger"][:1])
    p.write_text(json.dumps(lowered), encoding="utf-8")
    with pytest.raises(RequestBudgetIntegrityError):
        b.consume("http")
    edited = json.loads(json.dumps(doc))
    edited["ledger"][0]["kind"] = "free"
    p.write_text(json.dumps(edited), encoding="utf-8")
    with pytest.raises(RequestBudgetIntegrityError):
        b.consume("http")
    p.write_text(json.dumps(dict(doc, max_requests=150)), encoding="utf-8")
    with pytest.raises(RequestBudgetIntegrityError):
        PersistentRequestBudget(p, run_id="r1", max_requests=5, mode="resume")
    p.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(RequestBudgetIntegrityError):
        PersistentRequestBudget(p, run_id="other", max_requests=5, mode="resume")
    assert PersistentRequestBudget(p, run_id="r1", max_requests=5, mode="resume").consume("http") == 3


# ---------------------------------------------------------------- deterministic plan
def test_pilot_plan_matches_the_independent_calendar_counts_and_fits_the_budget():
    plan = build_pilot_plan(["AAPL", "ABBV", "FB", "BLK"], phase2_4_pilot_windows(), calendar=CAL, calendar_id="XNYS")
    w1 = [c for c in plan.chunks if c.window.window_id == "W1_2016Q1"]
    w2 = [c for c in plan.chunks if c.window.window_id == "W2_2017NOV"]
    assert {(c.sessions, c.expected_bars) for c in w1} == {(61, 4758)}
    assert {(c.sessions, c.expected_bars) for c in w2} == {(9, 666)}
    # pages are sized from the extended-hours bound (04:00-20:00 ET) at the observed minimum of 1,500 bars per page
    # (v1.1.0; v1.0.0 assumed 10,000 and AAPL/FB 2016 Q1 failed closed at 3 pages in the owner's pilot run):
    # W1 <= 11,712 bars -> 8 pages, cap 9; W2 <= 1,692 bars (2017-11-24 post-market ends 17:00) -> 2 pages, cap 3
    assert OBSERVED_MIN_BARS_PER_PAGE == 1500
    assert {(c.max_bars, c.expected_pages, c.page_cap) for c in w1} == {(11712, 8, 9)}
    assert {(c.max_bars, c.expected_pages, c.page_cap) for c in w2} == {(1692, 2, 3)}
    assert plan.expected_requests == 40 and plan.worst_case_requests == 144 <= MAX_HTTP_REQUESTS
    # six symbols no longer fit the 150-request hard budget at the honest page sizing: refused, not truncated
    with pytest.raises(PlanExceedsBudgetError):
        build_pilot_plan(["AAPL", "ABBV", "FB", "BLK", "AAA", "BBB"], phase2_4_pilot_windows(), calendar=CAL,
                         calendar_id="XNYS")
    for c in plan.chunks:
        r = c.bars_request(timeframe="5m", feed="sip", adjustment="raw")
        assert r.require_asof and r.asof == c.window.asof and r.symbols == (c.symbol,)
        assert plan.chunk_span(c) == c.window.end_utc - c.window.start_utc


def test_plan_is_deterministic_and_order_independent():
    a = build_pilot_plan(["FB", "AAPL"], phase2_4_pilot_windows(), calendar=CAL, calendar_id="XNYS")
    b = build_pilot_plan(["AAPL", "FB"], tuple(reversed(phase2_4_pilot_windows())), calendar=CAL, calendar_id="XNYS")
    assert a.sha256 == b.sha256 and [c.chunk_id for c in a.chunks] == [
        "W1_2016Q1:AAPL", "W1_2016Q1:FB", "W2_2017NOV:AAPL", "W2_2017NOV:FB"]


def test_plan_refuses_unsafe_inputs():
    w = phase2_4_pilot_windows()
    for syms in (["UNFILLED"], ["AAPL", "aapl"], ["A", "B", "C", "D", "E", "F", "G"], [], ["OPEN"]):
        with pytest.raises((PlanError, RequestValidationError)):
            build_pilot_plan(syms, w, calendar=CAL, calendar_id="XNYS")
    with pytest.raises(PlanExceedsBudgetError):
        build_pilot_plan(["AAPL", "FB"], w, calendar=CAL, calendar_id="XNYS", budget=10)
    with pytest.raises(PlanError):
        build_pilot_plan(["AAPL"], w, calendar=CAL, calendar_id="XNYS", budget=151)
    s, e = datetime(2016, 1, 4, 14, tzinfo=UTC), datetime(2016, 1, 9, tzinfo=UTC)
    with pytest.raises(PlanError):
        PilotWindow("X", s, e, date(2015, 12, 31))                     # asof before the window
    with pytest.raises(PlanError):
        PilotWindow("X", s, e, datetime(2016, 1, 5, tzinfo=UTC))       # datetime is not an explicit date
    with pytest.raises(PlanError):
        PilotWindow("X", datetime(2025, 12, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC), date(2025, 12, 31))
    with pytest.raises(PlanError):
        build_pilot_plan(["AAPL"], [PilotWindow("A", s, e, date(2016, 1, 8)),
                                    PilotWindow("B", datetime(2016, 1, 8, tzinfo=UTC), datetime(2016, 1, 12, tzinfo=UTC),
                                                date(2016, 1, 11))], calendar=CAL, calendar_id="XNYS")
    with pytest.raises(PlanError):    # weekend-only window: no sessions
        build_pilot_plan(["AAPL"], [PilotWindow("WE", datetime(2016, 1, 9, tzinfo=UTC),
                                                datetime(2016, 1, 10, 23, tzinfo=UTC), date(2016, 1, 9))],
                         calendar=CAL, calendar_id="XNYS")


# ---------------------------------------------------------------- client wiring
class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _limiter(tmp_path, *, budget_n=150, with_gate=True, with_budget=True, clock=None):
    c = clock or Clock()
    reg = RateLimiterRegistry(clock=c, sleeper=c.sleep)
    gate = AlpacaAccountRateGate(AccountLimitConfig(max_wait_s=600), tmp_path / "gate", wall_clock=lambda: 1.8e9 + c.t,
                                 sleeper=c.sleep) if with_gate else None
    bud = PersistentRequestBudget(tmp_path / "budget.json", run_id="t", max_requests=budget_n,
                                  mode="create") if with_budget else None
    return SharedAlpacaRateLimiter(reg.limiter(alpaca_basic_budget(jitter_max_s=0.0)), wall_clock=lambda: 1.8e9 + c.t,
                                   account_gate=gate, request_budget=bud), c


BAR = {"t": "2016-03-30T14:30:00Z", "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 1, "n": 1, "vw": 1.0}


def test_every_attempt_retry_and_page_consumes_the_budget(tmp_path):
    lim, c = _limiter(tmp_path)
    seq = [AlpacaHTTPResponse(429, {"message": "slow"}, {}), AlpacaHTTPResponse(503, {"message": "x"}, {}),
           AlpacaHTTPResponse(200, {"bars": {"AAPL": [BAR]}, "next_page_token": "p2"}, {}),
           AlpacaHTTPResponse(200, {"bars": {"AAPL": []}, "next_page_token": None}, {})]
    sent = []

    def transport(method, url, headers, params, timeout):
        sent.append(dict(params))
        return seq[len(sent) - 1]
    client = AlpacaDataClient(credential=TEST_CRED, transport=transport, sleeper=c.sleep, max_retries=2,
                              rate_limiter=lim)
    pag = client.get_paginated("data", "/v2/stocks/bars", params={"symbols": "AAPL"})
    assert pag.pagination_complete and len(sent) == 4
    assert lim.request_budget.consumed == 4                       # 2 retries + 2 pages, all counted
    assert lim.account_gate.snapshot()["total_429"] == 1


def test_budget_exhaustion_stops_before_the_request_is_sent(tmp_path):
    lim, c = _limiter(tmp_path, budget_n=2)
    sent = []

    def transport(method, url, headers, params, timeout):
        sent.append(1)
        return AlpacaHTTPResponse(200, {"bars": {}, "next_page_token": f"t{len(sent)}"}, {})
    client = AlpacaDataClient(credential=TEST_CRED, transport=transport, sleeper=c.sleep, max_retries=0,
                              rate_limiter=lim)
    with pytest.raises(RequestBudgetExhaustedError):
        client.get_paginated("data", "/v2/stocks/bars", params={"symbols": "AAPL"})
    assert len(sent) == 2


def test_repeated_429_trips_the_account_breaker_and_maps_to_rate_limited(tmp_path):
    lim, c = _limiter(tmp_path)

    def transport(method, url, headers, params, timeout):
        return AlpacaHTTPResponse(429, {"message": "slow"}, {})
    client = AlpacaDataClient(credential=TEST_CRED, transport=transport, sleeper=c.sleep, max_retries=2,
                              rate_limiter=lim)
    with pytest.raises(AlpacaRateLimitError):
        client.request("data", "/v2/stocks/bars", params={})
    with pytest.raises(RateLimitedError):                          # breaker: 3 consecutive 429s
        client.request("data", "/v2/stocks/bars", params={})
    assert lim.request_budget.consumed == 3                       # the gate-refused 4th attempt sent nothing, cost nothing


def test_network_path_refuses_without_gate_or_budget_before_credentials(tmp_path):
    class Boom:
        def headers(self):
            raise AssertionError("credential must not be read")
    for kw in (dict(with_gate=False), dict(with_budget=False)):
        lim, c = _limiter(tmp_path / str(len(kw)) / ("g" if "with_gate" in kw else "b"), **kw)
        client = AlpacaDataClient(credential=TEST_CRED, transport=None, sleeper=c.sleep, rate_limiter=lim)
        client._get_credential = lambda: Boom()
        with pytest.raises(AlpacaSharedBudgetRequiredError):
            client.request("data", "/v2/stocks/bars", params={})


def test_limiter_type_checks():
    reg = RateLimiterRegistry()
    with pytest.raises(ProviderPolicyError):
        SharedAlpacaRateLimiter(reg.limiter(alpaca_basic_budget()), wall_clock=lambda: 0.0, account_gate=object())
    with pytest.raises(ProviderPolicyError):
        SharedAlpacaRateLimiter(reg.limiter(alpaca_basic_budget()), wall_clock=lambda: 0.0, request_budget=object())


# ---------------------------------------------------------------- adapter: asof required, page cap, holdout asof
def _adapter(tmp_path, transport, **kw):
    from ml_data.providers.alpaca_adapter import AlpacaBarsAdapter
    lim, c = _limiter(tmp_path)
    client = AlpacaDataClient(credential=TEST_CRED, transport=transport, sleeper=c.sleep, max_retries=0,
                              rate_limiter=lim)
    hist = AlpacaHistoricalStocks(client=client, calendar=CAL)
    return AlpacaBarsAdapter(hist, now_fn=lambda: datetime(2026, 12, 10, tzinfo=UTC), **kw), lim


def _req(**kw):
    base = dict(symbols=("AAPL",), timeframe="5m", start_utc=datetime(2016, 3, 30, 13, 30, tzinfo=UTC),
                end_utc=datetime(2016, 3, 31, 20, 0, tzinfo=UTC), feed="sip", adjustment="raw")
    base.update(kw)
    return BarsRequest(**base)


def test_adapter_requires_asof_on_the_network_path_by_default(tmp_path):
    from ml_data.providers.alpaca_adapter import AlpacaBarsAdapter
    lim, c = _limiter(tmp_path)
    net_client = AlpacaDataClient(credential=TEST_CRED, transport=None, sleeper=c.sleep, rate_limiter=lim)
    a = AlpacaBarsAdapter(AlpacaHistoricalStocks(client=net_client, calendar=CAL), max_pages_per_request=3)
    assert a.require_asof is True
    with pytest.raises(RequestValidationError):
        a.fetch_bars(_req())
    off, _ = _adapter(tmp_path / "o", lambda *a: AlpacaHTTPResponse(200, {"bars": {}}, {}))
    assert off.require_asof is False
    strict, _ = _adapter(tmp_path / "s", lambda *a: AlpacaHTTPResponse(200, {"bars": {}}, {}), require_asof=True)
    with pytest.raises(RequestValidationError):
        strict.fetch_bars(_req())
    assert strict.fetch_bars(_req(asof=date(2016, 3, 31))).asof == date(2016, 3, 31)


def test_asof_inside_the_sealed_partition_is_holdout_access_even_with_a_later_wall_clock(tmp_path):
    from ml_data.providers.alpaca_adapter import AlpacaBarsAdapter
    a, _ = _adapter(tmp_path, lambda *x: AlpacaHTTPResponse(200, {"bars": {}}, {}))
    a._now = lambda: datetime(2027, 6, 1, tzinfo=UTC)
    with pytest.raises(HoldoutAccessError):
        a.fetch_bars(_req(asof=date(2026, 1, 1)))
    assert isinstance(a, AlpacaBarsAdapter)


def test_page_cap_fails_closed_and_counts_each_page(tmp_path):
    n = []

    def endless(method, url, headers, params, timeout):
        n.append(1)
        return AlpacaHTTPResponse(200, {"bars": {"AAPL": []}, "next_page_token": f"t{len(n)}"}, {})
    a, lim = _adapter(tmp_path, endless, max_pages_per_request=2)
    with pytest.raises(PaginationIncompleteError):
        a.fetch_bars(_req(asof=date(2016, 3, 31)))
    assert len(n) == 2 and lim.request_budget.consumed == 2
    with pytest.raises(ProviderPolicyError):
        _adapter(tmp_path / "x", endless, max_pages_per_request=0)


def test_completed_checkpoint_is_reused_without_http_or_budget(tmp_path):
    """R1-08: a completed raw-page checkpoint is served without any HTTP attempt, so it costs no budget."""
    lim, c = _limiter(tmp_path)
    sent = []

    def transport(method, url, headers, params, timeout):
        sent.append(dict(params))
        return AlpacaHTTPResponse(200, {"bars": {"AAPL": [BAR]}, "next_page_token": None}, {})
    client = AlpacaDataClient(credential=TEST_CRED, transport=transport, sleeper=c.sleep, max_retries=0,
                              rate_limiter=lim)
    hist = AlpacaHistoricalStocks(client=client, calendar=CAL, checkpoint_dir=str(tmp_path / "ck"))
    kw = dict(timeframe="5Min", start=datetime(2016, 3, 30, 13, 30, tzinfo=UTC),
              end=datetime(2016, 3, 31, 20, 0, tzinfo=UTC), feed="sip", adjustment="raw", asof=date(2016, 3, 31))
    first = hist.fetch_bars(["AAPL"], **kw)
    assert len(sent) == 1 and lim.request_budget.consumed == 1 and first.pagination_complete
    again = hist.fetch_bars(["AAPL"], **kw)
    assert len(sent) == 1 and lim.request_budget.consumed == 1
    assert [b.ts_utc for b in again.bars_by_symbol["AAPL"]] == [b.ts_utc for b in first.bars_by_symbol["AAPL"]]
    other_asof = dict(kw, asof=date(2016, 3, 30))                 # asof is part of the checkpoint identity
    hist.fetch_bars(["AAPL"], **other_asof)
    assert len(sent) == 2 and sent[-1]["asof"] == "2016-03-30"
