"""Deterministic offline tests for ml_data.pipeline.a1_entitlement_probe (no real network, archives, writes, or secrets)."""
from __future__ import annotations

import builtins
import io
import json
import os
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.pipeline import a1_entitlement_probe
from ml_data.pipeline.a1_entitlement_probe import ProbeOutcome
from ml_data.providers.alpaca_rate_limit import alpaca_basic_budget
from ml_data.providers.rate_limit import RateLimiterRegistry
from ml_data.us.client import AlpacaDataClient, AlpacaHTTPResponse
from ml_data.us.exceptions import AlpacaBlockedEndpointError

PAPER_ENV = {
    "ALPACA_KEY_ID": "PKTEST99887766554433",
    "ALPACA_SECRET_KEY": "super_secret_probe_token_do_not_leak",
}


def _sample_5m_bars() -> List[Dict[str, Any]]:
    # Unique sentinel prices & volumes to prove OHLCV values never appear in logs
    stamps = [
        "2025-06-02T13:30:00Z",
        "2025-06-02T13:35:00Z",
        "2025-06-02T13:40:00Z",
        "2025-06-02T13:45:00Z",
        "2025-06-02T13:50:00Z",
    ]
    return [
        {
            "t": ts,
            "o": 199.1234,
            "h": 201.5678,
            "l": 198.4321,
            "c": 200.8765,
            "v": 7654321,
            "n": 321,
            "vw": 200.1111,
        }
        for ts in stamps
    ]


def test_a1_spec_matches_approved_runbook_and_env_only_creds(monkeypatch) -> None:
    req = a1_entitlement_probe.build_a1_probe_request()
    assert req.symbols == ("AAPL",)
    assert req.feed == "sip"
    assert req.timeframe == "5m"
    assert req.adjustment == "raw"
    assert req.start_utc.isoformat() == "2025-06-02T13:30:00+00:00"
    assert req.end_utc.isoformat() == "2025-06-02T13:55:00+00:00"
    assert req.asof.isoformat() == "2025-06-02"
    assert req.require_asof is True

    # Must NOT fall back to ALPACA_API_KEY / ALPACA_API_SECRET or V6 credential files
    alt_only_env = {
        "ALPACA_API_KEY": "PKALT000000000000001",
        "ALPACA_API_SECRET": "alt_secret_ignored",
    }
    chk = a1_entitlement_probe.inspect_a1_env_credentials(alt_only_env)
    assert chk.status == "ABSENT"

    # Must enforce PK... paper-trading prefix
    live_env = {
        "ALPACA_KEY_ID": "AKLIVE00000000000001",
        "ALPACA_SECRET_KEY": "live_secret_must_fail",
    }
    chk_live = a1_entitlement_probe.inspect_a1_env_credentials(live_env)
    assert chk_live.status == "NON_PAPER_REFUSED" and not chk_live.paper_prefix_valid


def test_preflight_checks_readiness_with_zero_network_and_no_secret_leak() -> None:
    out_ok = io.StringIO()
    err_ok = io.StringIO()
    code_ok = a1_entitlement_probe.run_a1_probe_cli(["--preflight"], stdout=out_ok, stderr=err_ok, env=PAPER_ENV)
    assert code_ok == 0 and err_ok.getvalue() == ""
    txt_ok = out_ok.getvalue()
    doc_ok = json.loads(txt_ok)
    assert doc_ok["outcome"] == ProbeOutcome.READY_FOR_EXECUTION.value
    assert doc_ok["ready_for_execute"] is True
    assert doc_ok["http_requests_made"] == 0
    assert doc_ok["symbol"] == "AAPL" and doc_ok["feed"] == "sip" and doc_ok["timeframe"] == "5Min"
    assert PAPER_ENV["ALPACA_KEY_ID"] not in txt_ok
    assert PAPER_ENV["ALPACA_SECRET_KEY"] not in txt_ok

    # Missing or live credentials fail closed in preflight without network or secret exposure
    for bad_env, expected_status in (
        ({}, "ABSENT"),
        ({"ALPACA_KEY_ID": "AKLIVE00000000000001", "ALPACA_SECRET_KEY": "live_secret_value"}, "NON_PAPER_REFUSED"),
    ):
        out_bad = io.StringIO()
        c_bad = a1_entitlement_probe.run_a1_probe_cli(["--preflight"], stdout=out_bad, stderr=io.StringIO(), env=bad_env)
        assert c_bad == 2
        doc_bad = json.loads(out_bad.getvalue())
        assert doc_bad["outcome"] == ProbeOutcome.PREFLIGHT_BLOCKED.value
        assert doc_bad["credentials"]["status"] == expected_status
        assert doc_bad["http_requests_made"] == 0
        for v in bad_env.values():
            assert v not in out_bad.getvalue()


def test_execute_single_request_confirmed_no_writes_no_ohlcv_no_trading(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "fake_home"))

    # Spy on any write-mode open() call to prove zero disk writes anywhere
    write_opens: List[str] = []
    real_open = builtins.open

    def _spy_open(file, mode="r", *args, **kwargs):
        if any(m in str(mode) for m in ("w", "a", "x", "+")):
            write_opens.append(str(file))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _spy_open)

    calls: List[Dict[str, Any]] = []

    def _transport(method: str, url: str, headers: Dict[str, str], params: Dict[str, Any] | None, timeout: float):
        calls.append({"method": method, "url": url, "headers": dict(headers), "params": dict(params or {})})
        parsed = urllib.parse.urlsplit(url)
        assert method == "GET"
        assert parsed.scheme == "https"
        assert parsed.netloc == "data.alpaca.markets"
        assert parsed.path == "/v2/stocks/bars"
        assert "orders" not in parsed.path and "account" not in parsed.path
        assert headers.get("APCA-API-KEY-ID") == PAPER_ENV["ALPACA_KEY_ID"]
        assert headers.get("APCA-API-SECRET-KEY") == PAPER_ENV["ALPACA_SECRET_KEY"]
        p = dict(params or {})
        assert p["symbols"] == "AAPL"
        assert p["feed"] == "sip"
        assert p["timeframe"] == "5Min"
        assert p["adjustment"] == "raw"
        assert p["asof"] == "2025-06-02"
        assert p["limit"] == 5
        return AlpacaHTTPResponse(
            status_code=200,
            # Even with next_page_token set, A1 MUST stop after 1 HTTP request
            body={"bars": {"AAPL": _sample_5m_bars()}, "next_page_token": "should_never_fetch_page_2"},
            headers={
                "X-RateLimit-Limit": "200",
                "X-RateLimit-Remaining": "199",
                "X-RateLimit-Reset": "1748871060",
                "X-Request-ID": "req-a1-confirm-1",
            },
        )

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    code = a1_entitlement_probe.run_a1_probe_cli(
        ["--execute"],
        stdout=out_buf,
        stderr=err_buf,
        env=PAPER_ENV,
        transport_override=_transport,
    )
    assert code == 0 and err_buf.getvalue() == ""
    assert len(calls) == 1
    assert write_opens == []
    assert list(tmp_path.rglob("*")) == []

    txt = out_buf.getvalue()
    doc = json.loads(txt)
    assert doc["outcome"] == ProbeOutcome.SIP_ENTITLEMENT_CONFIRMED.value
    assert doc["sip_entitlement_confirmed"] is True
    assert doc["http_status"] == 200
    assert doc["requested_feed"] == "sip"
    assert doc["symbol"] == "AAPL"
    assert doc["timeframe"] == "5Min"
    assert doc["returned_bar_count"] == 5
    assert doc["http_requests_made"] == 1
    assert doc["memory_only"] is True
    assert doc["rate_limit"]["x-ratelimit-limit"] == "200"
    assert doc["rate_limit"]["x-ratelimit-remaining"] == "199"
    assert doc["rate_limit"]["x-request-id"] == "req-a1-confirm-1"

    # Never log credentials or any OHLCV price/volume sentinel
    for forbidden in (
        PAPER_ENV["ALPACA_KEY_ID"],
        PAPER_ENV["ALPACA_SECRET_KEY"],
        "199.1234",
        "201.5678",
        "198.4321",
        "200.8765",
        "7654321",
        "200.1111",
    ):
        assert forbidden not in txt


def test_execute_all_non_confirmed_outcomes_and_single_request_enforcement() -> None:
    def _run_with_response(resp: AlpacaHTTPResponse | Exception, *, env: Dict[str, str] = PAPER_ENV):
        calls: List[str] = []

        def _t(method: str, url: str, headers: Dict[str, str], params: Dict[str, Any] | None, timeout: float):
            calls.append(url)
            if isinstance(resp, Exception):
                raise resp
            return resp

        out_buf = io.StringIO()
        code = a1_entitlement_probe.run_a1_probe_cli(
            ["--execute"],
            stdout=out_buf,
            stderr=io.StringIO(),
            env=env,
            transport_override=_t,
        )
        return code, json.loads(out_buf.getvalue()), calls

    # 1. HTTP 200 with zero bars MUST be EMPTY_INCONCLUSIVE (never confirmed!)
    code_empty, doc_empty, calls_empty = _run_with_response(
        AlpacaHTTPResponse(status_code=200, body={"bars": {"AAPL": []}, "next_page_token": None}, headers={"X-RateLimit-Remaining": "199"})
    )
    assert code_empty != 0 and len(calls_empty) == 1
    assert doc_empty["outcome"] == ProbeOutcome.EMPTY_INCONCLUSIVE.value
    assert doc_empty["sip_entitlement_confirmed"] is False
    assert doc_empty["returned_bar_count"] == 0 and doc_empty["http_status"] == 200

    # 2. HTTP 403 / 402 SIP entitlement denied -> SIP_ENTITLEMENT_DENIED (1 request only)
    for status, msg in (
        (403, "subscription does not permit querying SIP feed"),
        (403, "forbidden"),
        (402, "payment required for market data plan"),
    ):
        c_den, d_den, calls_den = _run_with_response(
            AlpacaHTTPResponse(status_code=status, body={"message": msg}, headers={"X-RateLimit-Remaining": "198"})
        )
        assert c_den != 0 and len(calls_den) == 1
        assert d_den["outcome"] == ProbeOutcome.SIP_ENTITLEMENT_DENIED.value
        assert d_den["sip_entitlement_confirmed"] is False
        assert d_den["http_status"] == status

    # 3. Authentication failure (HTTP 401 and pre-HTTP missing/AK keys)
    c_401, d_401, calls_401 = _run_with_response(
        AlpacaHTTPResponse(status_code=401, body={"message": "unauthorized"}, headers={})
    )
    assert c_401 != 0 and len(calls_401) == 1
    assert d_401["outcome"] == ProbeOutcome.AUTHENTICATION_FAILURE.value
    assert d_401["http_status"] == 401

    c_live, d_live, calls_live = _run_with_response(
        AlpacaHTTPResponse(status_code=200, body={}, headers={}),
        env={"ALPACA_KEY_ID": "AKLIVE00000000000001", "ALPACA_SECRET_KEY": "live_secret"},
    )
    assert c_live != 0 and calls_live == []
    assert d_live["outcome"] == ProbeOutcome.AUTHENTICATION_FAILURE.value

    # 4. HTTP 429 rate limit response -> RATE_LIMIT_RESPONSE, no retry (1 request max)
    c_429, d_429, calls_429 = _run_with_response(
        AlpacaHTTPResponse(
            status_code=429,
            body={"message": "too many requests"},
            headers={"Retry-After": "12", "X-RateLimit-Remaining": "0"},
        )
    )
    assert c_429 != 0 and len(calls_429) == 1
    assert d_429["outcome"] == ProbeOutcome.RATE_LIMIT_RESPONSE.value
    assert d_429["http_status"] == 429
    assert d_429["rate_limit"]["retry-after"] == "12"

    # 5. Network / server 5xx error -> NETWORK_OR_PROVIDER_ERROR, no retry (1 request max)
    c_500, d_500, calls_500 = _run_with_response(
        AlpacaHTTPResponse(status_code=503, body={"message": "service unavailable"}, headers={})
    )
    assert c_500 != 0 and len(calls_500) == 1
    assert d_500["outcome"] == ProbeOutcome.NETWORK_OR_PROVIDER_ERROR.value
    assert d_500["http_status"] == 503

    c_conn, d_conn, calls_conn = _run_with_response(ConnectionError("simulated offline socket error"))
    assert c_conn != 0 and len(calls_conn) == 1
    assert d_conn["outcome"] == ProbeOutcome.NETWORK_OR_PROVIDER_ERROR.value

    # 6. > 5 bars stop condition triggers NETWORK_OR_PROVIDER_ERROR (never confirmed)
    extra_bar = dict(_sample_5m_bars()[0], t="2025-06-02T13:32:00Z")
    c_gt5, d_gt5, calls_gt5 = _run_with_response(
        AlpacaHTTPResponse(status_code=200, body={"bars": {"AAPL": _sample_5m_bars() + [extra_bar]}, "next_page_token": None}, headers={})
    )
    assert c_gt5 != 0 and len(calls_gt5) == 1
    assert d_gt5["outcome"] == ProbeOutcome.NETWORK_OR_PROVIDER_ERROR.value
    assert d_gt5["sip_entitlement_confirmed"] is False


def test_cli_requires_explicit_mode_flag() -> None:
    assert a1_entitlement_probe.run_a1_probe_cli([], stdout=io.StringIO(), stderr=io.StringIO()) != 0
    assert a1_entitlement_probe.run_a1_probe_cli(["--preflight", "--execute"], stdout=io.StringIO(), stderr=io.StringIO()) != 0


def test_live_client_shared_budget_gate_check_and_second_request_abort() -> None:
    reg = RateLimiterRegistry(clock=lambda: 0.0, sleeper=lambda _: None)
    try:
        gate = a1_entitlement_probe._MemoryOnlySingleRequestGate(wall_clock=lambda: 0.0)
        budget = a1_entitlement_probe._MemoryOnlySingleRequestBudget(wall_clock=lambda: 0.0, max_requests=1)
        lim = a1_entitlement_probe._OneRequestOnlyLimiter(
            reg.limiter(alpaca_basic_budget(account_scope="a1_probe")),
            wall_clock=lambda: 0.0,
            account_gate=gate,
            request_budget=budget,
        )
        # transport=None proves live AlpacaDataClient._require_shared_budget() accepts memory-only gate+budget
        live_client = AlpacaDataClient(rate_limiter=lim, transport=None, max_retries=0)
        live_client._require_shared_budget()
        # First acquire permitted; second request unconditionally aborted
        lim.acquire()
        with pytest.raises(AlpacaBlockedEndpointError, match="second request"):
            lim.acquire()
    finally:
        reg.close()


@pytest.mark.parametrize("bad_bar_body,forbidden_tokens", [
    (
        {"bars": {"AAPL": [dict(_sample_5m_bars()[0], o="199.1234x", c="200.8765z")]}, "next_page_token": None},
        ("199.1234", "200.8765", "199.1234x", "200.8765z"),
    ),
    (
        {"bars": {"AAPL": [dict(_sample_5m_bars()[0], h=180.5555, l=210.4444, o=199.1234, c=200.8765)]}, "next_page_token": None},
        ("180.5555", "210.4444", "199.1234", "200.8765"),
    ),
    (
        {"bars": {"AAPL": [dict(_sample_5m_bars()[0], v=-7654321)]}, "next_page_token": None},
        ("-7654321", "7654321", "199.1234"),
    ),
    (
        {"bars": {"AAPL": [{"t": "2025-06-02T13:30:00Z", "raw_secret_field": "999.8888"}]}, "next_page_token": None},
        ("999.8888", "raw_secret_field"),
    ),
    (
        ["RAW_BODY_199.1234_SHOULD_NOT_APPEAR"],
        ("RAW_BODY_199.1234", "199.1234"),
    ),
])
def test_malformed_http200_never_leaks_ohlcv_or_raw_payload(bad_bar_body: Any, forbidden_tokens: tuple[str, ...]) -> None:
    calls: List[str] = []

    def _transport(method: str, url: str, headers: Dict[str, str], params: Dict[str, Any] | None, timeout: float):
        calls.append(url)
        return AlpacaHTTPResponse(
            status_code=200,
            body=bad_bar_body,
            headers={
                "X-RateLimit-Limit": "200",
                "X-RateLimit-Remaining": "199",
                "Authorization": "Bearer secret_header_token_leak",
                "Set-Cookie": "session=secret_cookie_leak",
            },
        )

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    code = a1_entitlement_probe.run_a1_probe_cli(
        ["--execute"],
        stdout=out_buf,
        stderr=err_buf,
        env=PAPER_ENV,
        transport_override=_transport,
    )
    txt = out_buf.getvalue() + err_buf.getvalue()
    assert code == 1 and len(calls) == 1
    doc = json.loads(out_buf.getvalue())
    assert doc["outcome"] == ProbeOutcome.NETWORK_OR_PROVIDER_ERROR.value
    assert doc["sip_entitlement_confirmed"] is False
    assert doc["http_status"] == 200 and doc["http_requests_made"] == 1
    assert set(doc["rate_limit"]) <= {"x-ratelimit-limit", "x-ratelimit-remaining"}
    for tok in (*forbidden_tokens, *PAPER_ENV.values(), "secret_header_token_leak", "secret_cookie_leak"):
        assert tok not in txt


def test_sanitize_text_strips_secrets_and_ohlcv_fragments() -> None:
    sample = "AlpacaAdapterError: 'o': 199.1234 Invalid decimal for 'c': '200.8765x' APCA-API-KEY-ID=PKTEST1234567890"
    clean = a1_entitlement_probe._sanitize_text(sample)
    for tok in ("199.1234", "200.8765", "PKTEST1234567890"):
        assert tok not in clean
