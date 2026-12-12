"""Standalone, memory-only G6 historical depth probe: does this account return SIP bars for 2017-11-20 (W2_2017NOV)?

Separate from ``a1_entitlement_probe`` (2025) and ``g6_depth_probe_2016`` (2016-01-04), both of which remain unchanged;
only the shared in-memory single-request guards and environment credential checks are reused. Fixed scope, no CLI
overrides:

- Source     : ``W2_2017NOV`` in ``12_FINAL_BOUNDED_PILOT_SPECIFICATION.md`` / ``phase2_4_pilot_windows()[1]``
- Endpoint   : ``GET /v2/stocks/bars`` on ``https://data.alpaca.markets``
- Symbol     : ``AAPL``; feed ``sip``; timeframe ``5Min``; adjustment ``raw``; asof ``2017-11-20``
- Window UTC : ``[2017-11-20T14:30:00Z, 2017-11-20T14:55:00Z)`` (first 5 regular 5-minute bars of ``W2_2017NOV``)
- Requests   : at most 1 (``max_retries=0``, ``max_pages=1``, in-memory gate, budget and limiter)
- Storage    : none. Run with ``python -B`` so Python writes no bytecode cache either.

Reports never contain credentials, bar values, or HTTP 200 parser error text (which may quote a bar value).
A result characterizes this single symbol and window only and never grants G6, O-2, or G12 sign-off.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, TextIO, Tuple
from zoneinfo import ZoneInfo

from ..calendars.verified_schedules import build_verified_us_equity_calendar
from ..providers.account_rate_limit import AccountLimitConfig
from ..providers.alpaca_adapter import alpaca_basic_descriptor
from ..providers.alpaca_rate_limit import alpaca_basic_budget
from ..providers.contracts import BarsRequest
from ..providers.pilot_roster import pilot_resolver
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
NY_TZ = ZoneInfo("America/New_York")

PROBE_VERSION = "g6-depth-probe-2017-1.0.0"
SPEC_REF = "local_market_data/phase2_4_download_readiness_v1/12_FINAL_BOUNDED_PILOT_SPECIFICATION.md#W2_2017NOV"
SYMBOL = "AAPL"
FEED = "sip"
CANONICAL_TIMEFRAME = "5m"
ALPACA_TIMEFRAME = "5Min"
ADJUSTMENT = "raw"
WINDOW_START_UTC = datetime(2017, 11, 20, 14, 30, tzinfo=UTC)
WINDOW_END_UTC = datetime(2017, 11, 20, 14, 55, tzinfo=UTC)
ASOF_DATE = date(2017, 11, 20)
MAX_BARS = 5
MAX_REQUESTS = 1
MAX_RETRIES = 0
CALENDAR_ID = "XNYS"
BARS_PATH = "/v2/stocks/bars"
EXPECTED_BAR_STARTS = tuple(WINDOW_START_UTC + timedelta(minutes=5 * i) for i in range(MAX_BARS))
EXPECTED_PARAMS: Dict[str, Any] = {
    "symbols": SYMBOL,
    "timeframe": ALPACA_TIMEFRAME,
    "start": "2017-11-20T14:30:00Z",
    "end": "2017-11-20T14:55:00Z",
    "feed": FEED,
    "adjustment": ADJUSTMENT,
    "limit": MAX_BARS,
    "sort": "asc",
    "asof": "2017-11-20",
}


class DepthOutcome(str, Enum):
    READY_FOR_EXECUTION = "READY_FOR_EXECUTION"
    PREFLIGHT_BLOCKED = "PREFLIGHT_BLOCKED"
    DEPTH_2017_CONFIRMED = "DEPTH_2017_CONFIRMED"
    DEPTH_2017_DENIED = "DEPTH_2017_DENIED"
    AUTHENTICATION_FAILURE = "AUTHENTICATION_FAILURE"
    RATE_LIMIT_RESPONSE = "RATE_LIMIT_RESPONSE"
    EMPTY_INCONCLUSIVE = "EMPTY_INCONCLUSIVE"
    PARTIAL_INCONCLUSIVE = "PARTIAL_INCONCLUSIVE"
    UNEXPECTED_RESPONSE = "UNEXPECTED_RESPONSE"
    NETWORK_OR_PROVIDER_ERROR = "NETWORK_OR_PROVIDER_ERROR"


EXIT_CODES: Dict[DepthOutcome, int] = {
    DepthOutcome.READY_FOR_EXECUTION: 0,
    DepthOutcome.DEPTH_2017_CONFIRMED: 0,
    DepthOutcome.NETWORK_OR_PROVIDER_ERROR: 1,
    DepthOutcome.PREFLIGHT_BLOCKED: 2,
    DepthOutcome.AUTHENTICATION_FAILURE: 2,
    DepthOutcome.DEPTH_2017_DENIED: 3,
    DepthOutcome.RATE_LIMIT_RESPONSE: 4,
    DepthOutcome.EMPTY_INCONCLUSIVE: 5,
    DepthOutcome.PARTIAL_INCONCLUSIVE: 6,
    DepthOutcome.UNEXPECTED_RESPONSE: 7,
}


class _DepthProbeGate(_MemoryOnlySingleRequestGate):
    """Memory-only single-request gate under this probe's isolated label."""

    def __init__(self, *, wall_clock: Callable[[], float]) -> None:
        super().__init__(wall_clock=wall_clock)
        self.config = AccountLimitConfig(
            scope="alpaca:g6_depth_2017",
            owner_ceiling=MAX_REQUESTS,
            owner_ref="g6_depth_probe_2017 process label (not an owner authorization)",
        )


class _PinnedBarsClient(AlpacaDataClient):
    """Refuses everything except the single fixed W2_2017NOV bars request before creds or sockets are used."""

    def request(
        self,
        target: str,
        path: str,
        *,
        method: str = "GET",
        params: Optional[Dict[str, Any]] = None,
    ) -> AlpacaHTTPResponse:
        if target != "data" or path != BARS_PATH or method != "GET":
            raise AlpacaBlockedEndpointError("depth probe: only GET /v2/stocks/bars on the data host is allowed")
        if dict(params or {}) != EXPECTED_PARAMS:
            raise AlpacaBlockedEndpointError("depth probe: request parameters differ from the fixed 2017 specification")
        return super().request(target, path, method=method, params=params)


def build_depth_request() -> BarsRequest:
    return BarsRequest(
        symbols=(SYMBOL,),
        timeframe=CANONICAL_TIMEFRAME,
        start_utc=WINDOW_START_UTC,
        end_utc=WINDOW_END_UTC,
        feed=FEED,
        adjustment=ADJUSTMENT,
        asof=ASOF_DATE,
        require_asof=True,
    )


def check_contracts(now_utc: datetime) -> None:
    """Validate W2_2017NOV containment, verified XNYS calendar, AAPL PIT identity, and provider policy."""
    PilotWindow("G6_DEPTH_2017", WINDOW_START_UTC, WINDOW_END_UTC, ASOF_DATE)
    w2 = phase2_4_pilot_windows()[1]
    if w2.window_id != "W2_2017NOV":
        raise ValueError(f"unexpected second pilot window id {w2.window_id!r}")
    if not (w2.start_utc <= WINDOW_START_UTC and WINDOW_END_UTC <= w2.end_utc):
        raise ValueError("probe window is outside pilot window W2_2017NOV")

    cal = build_verified_us_equity_calendar(calendar_id=CALENDAR_ID)
    if not cal.is_year_verified(2017):
        raise ValueError("XNYS 2017 calendar is not verified")
    starts = expected_us_session_timestamps(cal, ALPACA_TIMEFRAME, WINDOW_START_UTC, WINDOW_END_UTC)
    if tuple(starts) != EXPECTED_BAR_STARTS:
        raise ValueError("verified calendar does not yield the 5 expected regular-session bars on 2017-11-20")

    # Verify AAPL point-in-time identity covers both the window and the full NY asof day
    ident = pilot_resolver().resolve(SYMBOL, WINDOW_START_UTC, WINDOW_END_UTC)
    if ident is None:
        raise ValueError(f"{SYMBOL} has no identity in pilot_resolver() for 2017-11-20")
    day_start = datetime(ASOF_DATE.year, ASOF_DATE.month, ASOF_DATE.day, tzinfo=NY_TZ).astimezone(UTC)
    next_day = ASOF_DATE + timedelta(days=1)
    day_end = datetime(next_day.year, next_day.month, next_day.day, tzinfo=NY_TZ).astimezone(UTC)
    if not (ident.valid_from_utc <= day_start and (ident.valid_to_utc is None or day_end <= ident.valid_to_utc)):
        raise ValueError(f"asof {ASOF_DATE.isoformat()} is outside AAPL identity validity interval")

    # Memory-only diagnostic: no disk writes or persistent storage rights claimed or needed
    authorize_bars_request(
        alpaca_basic_descriptor(),
        build_depth_request(),
        now_utc=now_utc,
        require_storage_rights=False,
    )


def _spec_fields() -> Dict[str, Any]:
    return {
        "probe_version": PROBE_VERSION,
        "spec_ref": SPEC_REF,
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


def run_preflight(
    *,
    env: Optional[Mapping[str, str]] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Tuple[int, Dict[str, Any]]:
    """Offline checks only. Constructs no HTTP client and sends nothing."""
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
    """Classify an HTTP 200 result strictly from bar timestamps (never OHLCV values)."""
    total = sum(len(v) for v in res.bars_by_symbol.values())
    bars = res.bars_by_symbol.get(SYMBOL, [])
    in_window = [b.ts_utc for b in bars if WINDOW_START_UTC <= b.ts_utc < WINDOW_END_UTC]
    n = len(in_window)
    if (
        total != len(bars)
        or total > MAX_BARS
        or res.out_of_range_dropped
        or res.duplicates_dropped
        or not set(in_window) <= set(EXPECTED_BAR_STARTS)
    ):
        return (
            DepthOutcome.UNEXPECTED_RESPONSE,
            n,
            "HTTP 200 with unexpected symbols, excess bars, or duplicate/out-of-range/off-grid timestamps",
        )
    if n == 0:
        return DepthOutcome.EMPTY_INCONCLUSIVE, 0, "HTTP 200 with 0 bars in window; 2017 depth NOT confirmed"
    if n < MAX_BARS:
        return (
            DepthOutcome.PARTIAL_INCONCLUSIVE,
            n,
            f"only {n} of {MAX_BARS} expected regular bars returned; 2017 depth inconclusive",
        )
    return DepthOutcome.DEPTH_2017_CONFIRMED, n, "all 5 expected SIP bars returned for AAPL 2017-11-20 (W2_2017NOV)"


def _classify_error(exc: Exception, status: Optional[int]) -> DepthOutcome:
    if status == 200:
        return DepthOutcome.UNEXPECTED_RESPONSE
    if status == 429 or isinstance(exc, AlpacaRateLimitError):
        return DepthOutcome.RATE_LIMIT_RESPONSE
    if isinstance(exc, AlpacaSubscriptionError):
        return DepthOutcome.DEPTH_2017_DENIED
    if isinstance(exc, AlpacaAuthError):
        low = str(exc).lower()
        auth_words = ("unauthorized", "invalid credential", "invalid key", "authentication")
        if status in (402, 403) and not any(w in low for w in auth_words):
            return DepthOutcome.DEPTH_2017_DENIED
        return DepthOutcome.AUTHENTICATION_FAILURE
    return DepthOutcome.NETWORK_OR_PROVIDER_ERROR


def run_execute(
    *,
    env: Optional[Mapping[str, str]] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    transport_override: Optional[TransportCallable] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Send at most one HTTP request in memory and emit a sanitized metadata-only report."""

    def report(
        outcome: DepthOutcome,
        detail: str,
        *,
        status: Optional[int] = None,
        bars: int = 0,
        requests: int = 0,
        rate_limit: Optional[Mapping[str, str]] = None,
        executed_utc: Optional[str] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        return EXIT_CODES[outcome], {
            "mode": "execute",
            "outcome": outcome.value,
            "depth_2017_confirmed": outcome is DepthOutcome.DEPTH_2017_CONFIRMED,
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
        limiter = _OneRequestOnlyLimiter(
            reg.limiter(alpaca_basic_budget(account_scope="g6_depth_2017")),
            wall_clock=wall_clock,
            account_gate=gate,
            request_budget=budget,
        )
        client = _PinnedBarsClient(
            credential=cred,
            rate_limiter=limiter,
            transport=transport_override,
            max_retries=MAX_RETRIES,
            sleeper=lambda _: None,
        )
        hist = AlpacaHistoricalStocks(
            client=client,
            checkpoint_dir=None,
            calendar=build_verified_us_equity_calendar(calendar_id=CALENDAR_ID),
        )
        executed_utc = now_fn().astimezone(UTC).isoformat()
        res = hist.fetch_bars(
            [SYMBOL],
            timeframe=ALPACA_TIMEFRAME,
            start=WINDOW_START_UTC,
            end=WINDOW_END_UTC,
            feed=FEED,
            adjustment=ADJUSTMENT,
            asof=ASOF_DATE,
            limit=MAX_BARS,
            max_pages=1,
        )
        outcome, n, detail = classify_bars(res)
    except Exception as exc:
        status = gate.last_http_status
        outcome, n, detail = _classify_error(exc, status), 0, type(exc).__name__
        if status is not None and status != 200:
            detail = f"{detail}: {str(exc)[:200]}"  # suppress 200 parse messages that might quote OHLCV text
    finally:
        reg.close()
    return report(
        outcome,
        detail,
        status=gate.last_http_status,
        bars=n,
        requests=budget.consumed,
        rate_limit=gate.rate_limit_metadata,
        executed_utc=executed_utc if budget.consumed else None,
    )


def run_cli(
    argv: Optional[Sequence[str]] = None,
    *,
    stdout: Optional[TextIO] = None,
    env: Optional[Mapping[str, str]] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    transport_override: Optional[TransportCallable] = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -B -m ml_data.pipeline.g6_depth_probe_2017",
        description="Memory-only G6 depth probe: AAPL 2017-11-20 (W2_2017NOV), SIP, at most 1 request.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true", help="offline checks only (0 HTTP requests)")
    mode.add_argument("--execute", action="store_true", help="send the single fixed W2_2017NOV request (owner only)")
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
