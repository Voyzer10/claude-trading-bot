"""Standalone, memory-only G6 historical depth probe: does this account return SIP bars for 2016-01-04?

Separate from ``a1_entitlement_probe`` (2025 window, already executed), which stays unchanged; only its in-memory
single-request guards and environment credential checks are reused. Fixed scope, no command-line overrides:

- Endpoint   : ``GET /v2/stocks/bars`` on ``https://data.alpaca.markets``
- Symbol     : ``AAPL``; feed ``sip``; timeframe ``5Min``; adjustment ``raw``; asof ``2016-01-04``
- Window UTC : ``[2016-01-04T14:30:00Z, 2016-01-04T14:55:00Z)`` (first five regular 5-minute bars of 2016)
- Requests   : at most 1 (``max_retries=0``, ``max_pages=1``, in-memory gate, budget and limiter)
- Storage    : none. Run with ``python -B`` so that Python writes no bytecode cache either.

The report never contains credentials, bar values or parser error text (which can quote a bar value). A result says
something about this one symbol and window only; it does not grant G6, G12 or any download.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, TextIO, Tuple

from ..calendars.verified_schedules import build_verified_us_equity_calendar
from ..providers.account_rate_limit import AccountLimitConfig
from ..providers.alpaca_adapter import alpaca_basic_descriptor
from ..providers.alpaca_rate_limit import alpaca_basic_budget
from ..providers.contracts import BarsRequest
from ..providers.policy import authorize_bars_request
from ..providers.rate_limit import RateLimiterRegistry
from ..providers.request_plan import PilotWindow, phase2_4_pilot_windows
from ..us.client import AlpacaDataClient, AlpacaHTTPResponse, TransportCallable
from ..us.exceptions import AlpacaAuthError, AlpacaBlockedEndpointError, AlpacaRateLimitError, AlpacaSubscriptionError
from ..us.historical import AlpacaHistoricalStocks, StockBarsResult, expected_us_session_timestamps
from .a1_entitlement_probe import (
    _MemoryOnlySingleRequestBudget,
    _MemoryOnlySingleRequestGate,
    _OneRequestOnlyLimiter,
    _sanitize_text,
    inspect_a1_env_credentials,
    resolve_a1_env_credential,
)

UTC = timezone.utc

PROBE_VERSION = "g6-depth-probe-2016-1.0.0"
SYMBOL = "AAPL"
FEED = "sip"
CANONICAL_TIMEFRAME = "5m"
ALPACA_TIMEFRAME = "5Min"
ADJUSTMENT = "raw"
WINDOW_START_UTC = datetime(2016, 1, 4, 14, 30, tzinfo=UTC)
WINDOW_END_UTC = datetime(2016, 1, 4, 14, 55, tzinfo=UTC)
ASOF_DATE = date(2016, 1, 4)
MAX_BARS = 5
MAX_REQUESTS = 1
MAX_RETRIES = 0
CALENDAR_ID = "XNYS"
BARS_PATH = "/v2/stocks/bars"
EXPECTED_BAR_STARTS = tuple(WINDOW_START_UTC + timedelta(minutes=5 * i) for i in range(MAX_BARS))
EXPECTED_PARAMS: Dict[str, Any] = {
    "symbols": SYMBOL,
    "timeframe": ALPACA_TIMEFRAME,
    "start": "2016-01-04T14:30:00Z",
    "end": "2016-01-04T14:55:00Z",
    "feed": FEED,
    "adjustment": ADJUSTMENT,
    "limit": MAX_BARS,
    "sort": "asc",
    "asof": "2016-01-04",
}


class DepthOutcome(str, Enum):
    READY_FOR_EXECUTION = "READY_FOR_EXECUTION"
    PREFLIGHT_BLOCKED = "PREFLIGHT_BLOCKED"
    DEPTH_2016_CONFIRMED = "DEPTH_2016_CONFIRMED"
    DEPTH_2016_DENIED = "DEPTH_2016_DENIED"
    AUTHENTICATION_FAILURE = "AUTHENTICATION_FAILURE"
    RATE_LIMIT_RESPONSE = "RATE_LIMIT_RESPONSE"
    EMPTY_INCONCLUSIVE = "EMPTY_INCONCLUSIVE"
    PARTIAL_INCONCLUSIVE = "PARTIAL_INCONCLUSIVE"
    UNEXPECTED_RESPONSE = "UNEXPECTED_RESPONSE"
    NETWORK_OR_PROVIDER_ERROR = "NETWORK_OR_PROVIDER_ERROR"


EXIT_CODES: Dict[DepthOutcome, int] = {
    DepthOutcome.READY_FOR_EXECUTION: 0,
    DepthOutcome.DEPTH_2016_CONFIRMED: 0,
    DepthOutcome.NETWORK_OR_PROVIDER_ERROR: 1,
    DepthOutcome.PREFLIGHT_BLOCKED: 2,
    DepthOutcome.AUTHENTICATION_FAILURE: 2,
    DepthOutcome.DEPTH_2016_DENIED: 3,
    DepthOutcome.RATE_LIMIT_RESPONSE: 4,
    DepthOutcome.EMPTY_INCONCLUSIVE: 5,
    DepthOutcome.PARTIAL_INCONCLUSIVE: 6,
    DepthOutcome.UNEXPECTED_RESPONSE: 7,
}


class _DepthProbeGate(_MemoryOnlySingleRequestGate):
    """The A1 in-memory one-request gate under this probe's own label."""

    def __init__(self, *, wall_clock: Callable[[], float]) -> None:
        super().__init__(wall_clock=wall_clock)
        self.config = AccountLimitConfig(scope="alpaca:g6_depth_2016", owner_ceiling=MAX_REQUESTS,
                                         owner_ref="g6_depth_probe_2016 process label (not an owner authorization)")


class _PinnedBarsClient(AlpacaDataClient):
    """Refuses everything except the one fixed bars request, before credentials are attached or a socket is opened."""

    def request(self, target: str, path: str, *, method: str = "GET",
                params: Optional[Dict[str, Any]] = None) -> AlpacaHTTPResponse:
        if target != "data" or path != BARS_PATH or method != "GET":
            raise AlpacaBlockedEndpointError("depth probe: only GET /v2/stocks/bars on the data host is allowed")
        if dict(params or {}) != EXPECTED_PARAMS:
            raise AlpacaBlockedEndpointError("depth probe: request parameters differ from the fixed specification")
        return super().request(target, path, method=method, params=params)


def build_depth_request() -> BarsRequest:
    return BarsRequest(symbols=(SYMBOL,), timeframe=CANONICAL_TIMEFRAME, start_utc=WINDOW_START_UTC,
                       end_utc=WINDOW_END_UTC, feed=FEED, adjustment=ADJUSTMENT, asof=ASOF_DATE, require_asof=True)


def check_contracts(now_utc: datetime) -> None:
    """Raise unless the fixed request satisfies the existing pilot-window, calendar and provider policy contracts."""
    PilotWindow("G6_DEPTH_2016", WINDOW_START_UTC, WINDOW_END_UTC, ASOF_DATE)
    w1 = phase2_4_pilot_windows()[0]
    if not (w1.start_utc <= WINDOW_START_UTC and WINDOW_END_UTC <= w1.end_utc):
        raise ValueError("window is outside pilot window W1")
    cal = build_verified_us_equity_calendar(calendar_id=CALENDAR_ID)
    starts = expected_us_session_timestamps(cal, ALPACA_TIMEFRAME, WINDOW_START_UTC, WINDOW_END_UTC)
    if tuple(starts) != EXPECTED_BAR_STARTS:
        raise ValueError("verified calendar does not give the five expected regular-session bars")
    # Nothing is stored, so storage rights are neither needed nor claimed here.
    authorize_bars_request(alpaca_basic_descriptor(), build_depth_request(), now_utc=now_utc,
                           require_storage_rights=False)


def _spec_fields() -> Dict[str, Any]:
    return {
        "probe_version": PROBE_VERSION,
        "endpoint": "GET /v2/stocks/bars (data.alpaca.markets)",
        "symbol": SYMBOL,
        "requested_feed": FEED,
        "timeframe": ALPACA_TIMEFRAME,
        "adjustment": ADJUSTMENT,
        "window_utc": f"{WINDOW_START_UTC.isoformat()}..{WINDOW_END_UTC.isoformat()}",
        "asof": ASOF_DATE.isoformat(),
        "max_bars": MAX_BARS,
        "max_http_requests": MAX_REQUESTS,
        "max_retries": MAX_RETRIES,
        "memory_only": True,
    }


def run_preflight(*, env: Optional[Mapping[str, str]] = None,
                  now_fn: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Tuple[int, Dict[str, Any]]:
    """Offline checks only. Builds no client and sends nothing."""
    contract_error: Optional[str] = None
    try:
        check_contracts(now_fn())
    except Exception as exc:
        contract_error = f"{type(exc).__name__}: {_sanitize_text(str(exc))}"
    cred = inspect_a1_env_credentials(env)
    ready = contract_error is None and cred.status == "PRESENT_PAPER_OK"
    outcome = DepthOutcome.READY_FOR_EXECUTION if ready else DepthOutcome.PREFLIGHT_BLOCKED
    return EXIT_CODES[outcome], {
        "mode": "preflight",
        "outcome": outcome.value,
        "ready_for_execute": ready,
        **_spec_fields(),
        "contracts_valid": contract_error is None,
        "contract_error": contract_error,
        "credentials": {
            "ALPACA_KEY_ID_present": cred.key_id_present,
            "ALPACA_SECRET_KEY_present": cred.secret_key_present,
            "paper_prefix_valid": cred.paper_prefix_valid,
            "status": cred.status,
        },
        "http_requests_made": 0,
    }


def classify_bars(res: StockBarsResult) -> Tuple[DepthOutcome, int, str]:
    """Classify an HTTP 200 result from bar timestamps only (never from values)."""
    total = sum(len(v) for v in res.bars_by_symbol.values())
    bars = res.bars_by_symbol.get(SYMBOL, [])
    in_window = [b.ts_utc for b in bars if WINDOW_START_UTC <= b.ts_utc < WINDOW_END_UTC]
    n = len(in_window)
    if (total != len(bars) or total > MAX_BARS or res.out_of_range_dropped or res.duplicates_dropped
            or not set(in_window) <= set(EXPECTED_BAR_STARTS)):
        return (DepthOutcome.UNEXPECTED_RESPONSE, n,
                "HTTP 200 with other symbols, too many bars, or duplicate, out-of-range or off-grid timestamps")
    if n == 0:
        return DepthOutcome.EMPTY_INCONCLUSIVE, 0, "HTTP 200 with no bars in the window; 2016 depth NOT confirmed"
    if n < MAX_BARS:
        return (DepthOutcome.PARTIAL_INCONCLUSIVE, n,
                f"only {n} of {MAX_BARS} expected bars returned; needs owner review")
    return DepthOutcome.DEPTH_2016_CONFIRMED, n, "all 5 expected SIP bars returned for AAPL 2016-01-04"


def _classify_error(exc: Exception, status: Optional[int]) -> DepthOutcome:
    if status == 200:
        return DepthOutcome.UNEXPECTED_RESPONSE
    if status == 429 or isinstance(exc, AlpacaRateLimitError):
        return DepthOutcome.RATE_LIMIT_RESPONSE
    if isinstance(exc, AlpacaSubscriptionError):
        return DepthOutcome.DEPTH_2016_DENIED
    if isinstance(exc, AlpacaAuthError):
        low = str(exc).lower()
        auth_words = ("unauthorized", "invalid credential", "invalid key", "authentication")
        if status in (402, 403) and not any(w in low for w in auth_words):
            return DepthOutcome.DEPTH_2016_DENIED
        return DepthOutcome.AUTHENTICATION_FAILURE
    return DepthOutcome.NETWORK_OR_PROVIDER_ERROR


def run_execute(
    *,
    env: Optional[Mapping[str, str]] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    transport_override: Optional[TransportCallable] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Send at most one request, keep the response in memory, and return a report without bar values."""

    def report(outcome: DepthOutcome, detail: str, *, status: Optional[int] = None, bars: int = 0, requests: int = 0,
               rate_limit: Optional[Mapping[str, str]] = None,
               executed_utc: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
        return EXIT_CODES[outcome], {
            "mode": "execute",
            "outcome": outcome.value,
            "depth_2016_confirmed": outcome is DepthOutcome.DEPTH_2016_CONFIRMED,
            **_spec_fields(),
            "executed_utc": executed_utc,
            "http_status": status,
            "returned_bar_count": bars,
            "http_requests_made": requests,
            "rate_limit": dict(rate_limit or {}),
            "detail": _sanitize_text(detail),
        }

    try:
        check_contracts(now_fn())
    except Exception as exc:
        return report(DepthOutcome.PREFLIGHT_BLOCKED, f"contract check failed: {type(exc).__name__}: {exc}")
    try:
        cred = resolve_a1_env_credential(env)
    except AlpacaAuthError as exc:
        return report(DepthOutcome.AUTHENTICATION_FAILURE, str(exc))

    def wall_clock() -> float:
        return now_fn().timestamp()

    reg = RateLimiterRegistry(clock=lambda: 0.0, sleeper=lambda _: None)
    gate = _DepthProbeGate(wall_clock=wall_clock)
    budget = _MemoryOnlySingleRequestBudget(wall_clock=wall_clock, max_requests=MAX_REQUESTS)
    executed_utc: Optional[str] = None
    try:
        limiter = _OneRequestOnlyLimiter(reg.limiter(alpaca_basic_budget(account_scope="g6_depth_2016")),
                                         wall_clock=wall_clock, account_gate=gate, request_budget=budget)
        client = _PinnedBarsClient(credential=cred, rate_limiter=limiter, transport=transport_override,
                                   max_retries=MAX_RETRIES, sleeper=lambda _: None)
        hist = AlpacaHistoricalStocks(client=client, checkpoint_dir=None,
                                      calendar=build_verified_us_equity_calendar(calendar_id=CALENDAR_ID))
        executed_utc = now_fn().astimezone(UTC).isoformat()
        res = hist.fetch_bars([SYMBOL], timeframe=ALPACA_TIMEFRAME, start=WINDOW_START_UTC, end=WINDOW_END_UTC,
                              feed=FEED, adjustment=ADJUSTMENT, asof=ASOF_DATE, limit=MAX_BARS, max_pages=1)
        outcome, n, detail = classify_bars(res)
    except Exception as exc:
        status = gate.last_http_status
        outcome, n, detail = _classify_error(exc, status), 0, type(exc).__name__
        if status is not None and status != 200:
            detail = f"{detail}: {str(exc)[:200]}"      # provider error message; a 200 parse error may quote a bar value
    finally:
        reg.close()
    return report(outcome, detail, status=gate.last_http_status, bars=n, requests=budget.consumed,
                  rate_limit=gate.rate_limit_metadata, executed_utc=executed_utc if budget.consumed else None)


def run_cli(
    argv: Optional[Sequence[str]] = None,
    *,
    stdout: Optional[TextIO] = None,
    env: Optional[Mapping[str, str]] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    transport_override: Optional[TransportCallable] = None,
) -> int:
    parser = argparse.ArgumentParser(prog="python -B -m ml_data.pipeline.g6_depth_probe_2016",
                                     description="Memory-only G6 depth probe: AAPL 2016-01-04, SIP, at most 1 request.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true", help="offline checks only (0 HTTP requests)")
    mode.add_argument("--execute", action="store_true", help="send the single fixed request (owner only)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    source = os.environ if env is None else env
    if args.preflight:
        code, doc = run_preflight(env=source, now_fn=now_fn)
    else:
        code, doc = run_execute(env=source, now_fn=now_fn, transport_override=transport_override)
    out = stdout if stdout is not None else sys.stdout
    out.write(_sanitize_text(json.dumps(doc, indent=2, sort_keys=True)) + "\n")
    out.flush()
    return code


if __name__ == "__main__":
    raise SystemExit(run_cli())
