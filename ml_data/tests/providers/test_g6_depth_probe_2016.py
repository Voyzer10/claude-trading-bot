"""Offline tests for ml_data.pipeline.g6_depth_probe_2016 (injected transports, fake credentials, no network)."""
from __future__ import annotations

import io
import json
import os
import sys
import urllib.parse
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Tuple

import pytest

from ml_data.pipeline import g6_depth_probe_2016 as probe
from ml_data.providers.alpaca_rate_limit import alpaca_basic_budget
from ml_data.providers.pilot_roster import pilot_resolver
from ml_data.providers.rate_limit import RateLimiterRegistry
from ml_data.us.client import AlpacaHTTPResponse
from ml_data.us.exceptions import AlpacaBlockedEndpointError, AlpacaSharedBudgetRequiredError

ENV = {"ALPACA_KEY_ID": "PKTEST99887766554433", "ALPACA_SECRET_KEY": "fake_secret_must_not_leak"}
STARTS = [f"2016-01-04T14:{m}:00Z" for m in (30, 35, 40, 45, 50)]
VALUES = ("199.1234", "201.5678", "198.4321", "200.8765", "7654321", "200.1111")
WRITE_EVENTS = {"os.mkdir", "os.rename", "os.remove", "os.rmdir", "os.truncate", "os.link", "os.symlink",
                "shutil.copyfile", "shutil.move", "tempfile.mkstemp", "tempfile.mkdtemp", "sqlite3.connect"}


def bar(ts: str, **over: Any) -> Dict[str, Any]:
    return {"t": ts, "o": 199.1234, "h": 201.5678, "l": 198.4321, "c": 200.8765, "v": 7654321, "n": 321,
            "vw": 200.1111, **over}


def ok(bars: Any, token: Any = None, symbol: str = "AAPL") -> AlpacaHTTPResponse:
    return AlpacaHTTPResponse(200, {"bars": {symbol: bars}, "next_page_token": token},
                              {"X-RateLimit-Limit": "200", "X-RateLimit-Remaining": "199", "X-Request-ID": "req-d1"})


def execute(resp: Any, env: Dict[str, str] = ENV) -> Tuple[int, Dict[str, Any], List[Tuple], str]:
    calls: List[Tuple] = []

    def transport(method, url, headers, params, timeout):
        calls.append((method, url, dict(params or {})))
        if isinstance(resp, Exception):
            raise resp
        return resp

    out = io.StringIO()
    code = probe.run_cli(["--execute"], stdout=out, env=env, transport_override=transport)
    return code, json.loads(out.getvalue()), calls, out.getvalue()


_audit: Dict[str, Any] = {"on": False, "writes": [], "installed": False}


def _hook(event: str, args: Tuple) -> None:
    if not _audit["on"]:
        return
    if event == "open":
        mode, flags = args[1], args[2] if isinstance(args[2], int) else 0
        if any(c in str(mode or "") for c in "wax+") or flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
            _audit["writes"].append((event, str(args[0])))
    elif event in WRITE_EVENTS:
        _audit["writes"].append((event, str(args[:1])))


@pytest.fixture
def writes(monkeypatch):
    """Every filesystem write attempted by the interpreter, via audit events (not only builtins.open)."""
    if not _audit["installed"]:
        sys.addaudithook(_hook)
        _audit["installed"] = True
    monkeypatch.setattr(sys, "dont_write_bytecode", True)       # the documented command uses python -B
    _audit.update(on=True, writes=[])
    yield _audit["writes"]
    _audit["on"] = False


def test_write_audit_detects_a_write(writes, tmp_path) -> None:
    writes.clear()      # drop pytest's own tmp_path setup
    (tmp_path / "x").write_text("x")
    os.mkdir(tmp_path / "d")
    assert [e for e, _ in writes] == ["open", "os.mkdir"]


def test_exact_2016_request_and_single_call(writes) -> None:
    # a next_page_token is offered on purpose: the probe must still stop after one request
    code, doc, calls, text = execute(ok([bar(t) for t in STARTS], token="page2"))
    assert calls == [("GET", "https://data.alpaca.markets/v2/stocks/bars", {
        "symbols": "AAPL", "timeframe": "5Min", "start": "2016-01-04T14:30:00Z", "end": "2016-01-04T14:55:00Z",
        "feed": "sip", "adjustment": "raw", "limit": 5, "sort": "asc", "asof": "2016-01-04"})]
    assert writes == []
    assert code == 0 and doc["outcome"] == "DEPTH_2016_CONFIRMED" and doc["depth_2016_confirmed"] is True
    assert (doc["returned_bar_count"], doc["http_requests_made"], doc["http_status"]) == (5, 1, 200)
    assert doc["rate_limit"] == {"x-ratelimit-limit": "200", "x-ratelimit-remaining": "199", "x-request-id": "req-d1"}
    assert datetime.fromisoformat(doc["executed_utc"]).tzinfo is not None
    for forbidden in (*ENV.values(), *VALUES, "page2"):
        assert forbidden not in text


def test_request_matches_existing_contracts() -> None:
    r = probe.build_depth_request()
    assert (r.symbols, r.timeframe, r.feed, r.adjustment, r.asof, r.require_asof) == (
        ("AAPL",), "5m", "sip", "raw", date(2016, 1, 4), True)
    probe.check_contracts(datetime(2026, 12, 12, tzinfo=timezone.utc))
    assert pilot_resolver().resolve("AAPL", r.start_utc, r.end_utc) is not None
    assert (probe.MAX_BARS, probe.MAX_REQUESTS, probe.MAX_RETRIES) == (5, 1, 0)


def test_contract_drift_blocks_before_any_request(monkeypatch) -> None:
    monkeypatch.setattr(probe, "ASOF_DATE", date(2016, 3, 31))     # outside the window: PilotWindow refuses
    code, doc, calls, _ = execute(ok([]))
    assert calls == [] and code == 2 and doc["outcome"] == "PREFLIGHT_BLOCKED"
    assert probe.run_preflight(env=ENV)[1]["contracts_valid"] is False


def test_preflight_sends_and_writes_nothing(writes, monkeypatch) -> None:
    def no_network(*a, **k):
        raise AssertionError("preflight must not use a transport")
    monkeypatch.setattr(probe.AlpacaDataClient, "_default_transport", no_network)
    for env, code, outcome, status in (
        (ENV, 0, "READY_FOR_EXECUTION", "PRESENT_PAPER_OK"),
        ({}, 2, "PREFLIGHT_BLOCKED", "ABSENT"),
        ({"ALPACA_KEY_ID": "AKLIVE00000000000001", "ALPACA_SECRET_KEY": "live_value"}, 2, "PREFLIGHT_BLOCKED",
         "NON_PAPER_REFUSED"),
    ):
        out = io.StringIO()
        assert probe.run_cli(["--preflight"], stdout=out, env=env, transport_override=no_network) == code
        doc = json.loads(out.getvalue())
        assert (doc["outcome"], doc["credentials"]["status"], doc["http_requests_made"]) == (outcome, status, 0)
        assert not any(v in out.getvalue() for v in env.values())
    assert writes == []


@pytest.mark.parametrize("resp,outcome,code", [
    (ok([]), "EMPTY_INCONCLUSIVE", 5),
    (ok([bar("2016-01-04T14:55:00Z")]), "EMPTY_INCONCLUSIVE", 5),           # the exclusive end is not in the window
    (ok([bar(t) for t in STARTS[:4]]), "PARTIAL_INCONCLUSIVE", 6),
    (ok([bar(t) for t in STARTS] + [bar("2016-01-04T14:55:00Z")]), "UNEXPECTED_RESPONSE", 7),
    (ok([bar(t) for t in STARTS[:4]] + [bar("2016-01-04T14:52:00Z")]), "UNEXPECTED_RESPONSE", 7),
    (ok([bar("2025-06-02T13:30:00Z")]), "UNEXPECTED_RESPONSE", 7),
    (ok([bar(t) for t in STARTS], symbol="MSFT"), "UNEXPECTED_RESPONSE", 7),
    (ok([bar(STARTS[0], o="199.1234x")]), "UNEXPECTED_RESPONSE", 7),         # parser error text quotes the value
    (AlpacaHTTPResponse(401, {"message": "unauthorized"}, {}), "AUTHENTICATION_FAILURE", 2),
    (AlpacaHTTPResponse(402, {"message": "payment required"}, {}), "DEPTH_2016_DENIED", 3),
    (AlpacaHTTPResponse(403, {"message": "subscription does not permit this range"}, {}), "DEPTH_2016_DENIED", 3),
    (AlpacaHTTPResponse(403, {"message": "invalid key"}, {}), "AUTHENTICATION_FAILURE", 2),
    (AlpacaHTTPResponse(422, {"message": "invalid asof"}, {}), "NETWORK_OR_PROVIDER_ERROR", 1),
    (AlpacaHTTPResponse(429, {"message": "slow down"}, {"Retry-After": "12"}), "RATE_LIMIT_RESPONSE", 4),
    (AlpacaHTTPResponse(503, {"message": "unavailable"}, {}), "NETWORK_OR_PROVIDER_ERROR", 1),
    (ConnectionError("connection timed out"), "NETWORK_OR_PROVIDER_ERROR", 1),
])
def test_non_confirmed_outcomes_use_one_request(writes, resp, outcome, code) -> None:
    got, doc, calls, text = execute(resp)
    assert (doc["outcome"], got, len(calls), doc["http_requests_made"]) == (outcome, code, 1, 1)
    assert doc["depth_2016_confirmed"] is False
    assert writes == []
    for forbidden in (*ENV.values(), *VALUES):
        assert forbidden not in text


def test_bad_credentials_send_nothing() -> None:
    for env in ({}, {"ALPACA_KEY_ID": "AKLIVE00000000000001", "ALPACA_SECRET_KEY": "live_value"}):
        code, doc, calls, _ = execute(ok([]), env=env)
        assert calls == [] and code == 2 and doc["outcome"] == "AUTHENTICATION_FAILURE"
        assert doc["http_requests_made"] == 0 and doc["executed_utc"] is None


def _client(reg: RateLimiterRegistry, transport: Any) -> Any:
    gate = probe._DepthProbeGate(wall_clock=lambda: 0.0)
    budget = probe._MemoryOnlySingleRequestBudget(wall_clock=lambda: 0.0)
    lim = probe._OneRequestOnlyLimiter(reg.limiter(alpaca_basic_budget(account_scope="g6_depth_2016")),
                                       wall_clock=lambda: 0.0, account_gate=gate, request_budget=budget)
    return probe._PinnedBarsClient(credential=probe.resolve_a1_env_credential(ENV), rate_limiter=lim,
                                   transport=transport, max_retries=0)


def test_no_trading_endpoint_or_changed_parameter_can_be_sent() -> None:
    sent: List[str] = []

    def transport(method, url, headers, params, timeout):
        sent.append(urllib.parse.urlsplit(url).netloc)
        return ok([])

    reg = RateLimiterRegistry(clock=lambda: 0.0, sleeper=lambda _: None)
    try:
        c = _client(reg, transport)
        good = dict(probe.EXPECTED_PARAMS)
        for target, path, method, params in (
            ("trading", "/v2/assets", "GET", None),                 # allowed by the base client, refused here
            ("trading", "/v2/orders", "GET", None),
            ("trading", "/v2/orders", "POST", {}),
            ("trading", "/v2/account", "GET", None),
            ("trading", "/v2/stocks/bars", "GET", good),
            ("data", "/v2/stocks/trades", "GET", good),
            ("data", "/v2/stocks/bars", "POST", good),
            ("data", "/v2/stocks/bars", "GET", {**good, "start": "2026-01-05T14:30:00Z"}),
            ("data", "/v2/stocks/bars", "GET", {**good, "page_token": "x"}),
            ("data", "/v2/stocks/bars", "GET", {k: v for k, v in good.items() if k != "asof"}),
        ):
            with pytest.raises(AlpacaBlockedEndpointError):
                c.request(target, path, method=method, params=params)
        assert sent == []
        c.request("data", "/v2/stocks/bars", params=good)           # the one permitted request
        with pytest.raises(AlpacaBlockedEndpointError, match="second request"):
            c.request("data", "/v2/stocks/bars", params=good)
        assert sent == ["data.alpaca.markets"]
    finally:
        reg.close()


def test_live_client_still_passes_and_needs_the_shared_budget_guard() -> None:
    reg = RateLimiterRegistry(clock=lambda: 0.0, sleeper=lambda _: None)
    try:
        c = _client(reg, None)
        c._require_shared_budget()                                  # no socket: only the fail-closed guard
        c.rate_limiter.request_budget = None
        with pytest.raises(AlpacaSharedBudgetRequiredError):
            c.request("data", "/v2/stocks/bars", params=dict(probe.EXPECTED_PARAMS))
    finally:
        reg.close()


def test_cli_needs_exactly_one_mode_and_accepts_no_overrides() -> None:
    for argv in ([], ["--preflight", "--execute"], ["--execute", "--symbol", "MSFT"]):
        assert probe.run_cli(argv, stdout=io.StringIO(), env={}) == 2
