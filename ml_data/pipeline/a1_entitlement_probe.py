"""Standalone, memory-only A1 Alpaca SIP historical bars entitlement diagnostic probe.

Implements the exact fixed scope specified in ``A1_ENTITLEMENT_PROBE_RUNBOOK.md``:
- Endpoint   : ``GET /v2/stocks/bars`` (``https://data.alpaca.markets`` only; never trading/order endpoints)
- Symbol     : ``AAPL``
- Session    : Monday ``2025-06-02`` (EDT; regular session, strictly before the ``2026-01-01`` holdout)
- Window UTC : ``[2025-06-02T13:30:00Z, 2025-06-02T13:55:00Z)`` (at most 5 regular 5-minute bars)
- Timeframe  : ``5m`` (Alpaca ``5Min``)
- Feed       : ``sip``
- Adjustment : ``raw``
- Asof       : ``2025-06-02`` (``require_asof=True``)
- Storage    : Strictly memory-only (no files, caches, checkpoints, manifests, or temporary files on disk)
- Requests   : Exactly 1 HTTP request max on ``--execute`` (``max_retries=0``, ``max_pages=1``, ``OneRequestOnlyLimiter``)
- Auth       : Exclusively ``ALPACA_KEY_ID`` and ``ALPACA_SECRET_KEY`` with ``PK...`` paper-prefix enforcement
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, TextIO, Tuple

from ..calendars.verified_schedules import build_verified_us_equity_calendar
from ..providers.account_rate_limit import (
    AccountLimitConfig,
    AccountRateLimitError,
    AlpacaAccountRateGate,
)
from ..providers.alpaca_adapter import alpaca_basic_descriptor
from ..providers.alpaca_rate_limit import SharedAlpacaRateLimiter, alpaca_basic_budget
from ..providers.contracts import BarsRequest, RateLimitPolicy
from ..providers.policy import authorize_bars_request
from ..providers.rate_limit import RateLimiterRegistry
from ..providers.request_budget import (
    _GENESIS,
    REQUEST_BUDGET_VERSION,
    PersistentRequestBudget,
    RequestBudgetExhaustedError,
    _entry_hash,
)
from ..us.client import AlpacaDataClient, TransportCallable
from ..us.config import AlpacaCredential
from ..us.exceptions import (
    AlpacaAdapterError,
    AlpacaAuthError,
    AlpacaBlockedEndpointError,
    AlpacaInputError,
    AlpacaRateLimitError,
    AlpacaSubscriptionError,
)
from ..us.historical import AlpacaHistoricalStocks

UTC = timezone.utc

# Approved fixed A1 specification from A1_ENTITLEMENT_PROBE_RUNBOOK.md
A1_SPEC_SOURCE = "local_market_data/downloader_readiness_v2/A1_ENTITLEMENT_PROBE_RUNBOOK.md"
A1_PROBE_VERSION = "a1-entitlement-probe-1.0.0"
A1_SYMBOL = "AAPL"
A1_FEED = "sip"
A1_CANONICAL_TIMEFRAME = "5m"
A1_ALPACA_TIMEFRAME = "5Min"
A1_ADJUSTMENT = "raw"
A1_WINDOW_START_UTC = datetime(2025, 6, 2, 13, 30, tzinfo=UTC)
A1_WINDOW_END_UTC = datetime(2025, 6, 2, 13, 55, tzinfo=UTC)
A1_ASOF_DATE = date(2025, 6, 2)
A1_MAX_BARS = 5
A1_MAX_REQUESTS = 1
A1_CALENDAR_ID = "XNYS"

_SAFE_RATE_LIMIT_HEADERS = (
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "retry-after",
    "x-request-id",
    "apca-request-id",
)
_SECRET_SCRUB_RE = re.compile(
    r"(?i)(APCA-API-(?:KEY|SECRET)(?:-ID)?\s*[:=]\s*\S+|"
    r"\b(?:PK|AK|CK)[A-Z0-9]{8,}\b|"
    r"(?:secret[_-]?key|api[_-]?secret|key[_-]?id|password|bearer|authorization|cookie)\s*[:=]\s*\S+|"
    r"https?://[^\s/@]+:[^\s/@]+@)"
)
_OHLCV_LEAK_RE = re.compile(
    r"(?i)(?:['\"](?:o|h|l|c|v|vw|n|open|high|low|close|volume|vwap|raw_text|bars)['\"]\s*:\s*[^,}\]]+|"
    r"Invalid\s+(?:decimal|OHLC)\b[^\n;]*|"
    r"Negative\s+volume\b[^\n;]*)"
)


class ProbeOutcome(str, Enum):
    READY_FOR_EXECUTION = "READY_FOR_EXECUTION"
    PREFLIGHT_BLOCKED = "PREFLIGHT_BLOCKED"
    SIP_ENTITLEMENT_CONFIRMED = "SIP_ENTITLEMENT_CONFIRMED"
    SIP_ENTITLEMENT_DENIED = "SIP_ENTITLEMENT_DENIED"
    AUTHENTICATION_FAILURE = "AUTHENTICATION_FAILURE"
    RATE_LIMIT_RESPONSE = "RATE_LIMIT_RESPONSE"
    EMPTY_INCONCLUSIVE = "EMPTY_INCONCLUSIVE"
    NETWORK_OR_PROVIDER_ERROR = "NETWORK_OR_PROVIDER_ERROR"


_OUTCOME_EXIT_CODES: Dict[ProbeOutcome, int] = {
    ProbeOutcome.READY_FOR_EXECUTION: 0,
    ProbeOutcome.SIP_ENTITLEMENT_CONFIRMED: 0,
    ProbeOutcome.PREFLIGHT_BLOCKED: 2,
    ProbeOutcome.AUTHENTICATION_FAILURE: 2,
    ProbeOutcome.SIP_ENTITLEMENT_DENIED: 3,
    ProbeOutcome.RATE_LIMIT_RESPONSE: 4,
    ProbeOutcome.EMPTY_INCONCLUSIVE: 5,
    ProbeOutcome.NETWORK_OR_PROVIDER_ERROR: 1,
}


def _sanitize_text(text: Optional[str]) -> str:
    cleaned = _SECRET_SCRUB_RE.sub("<redacted>", str(text or ""))
    return _OHLCV_LEAK_RE.sub("<redacted_market_data>", cleaned)


def _extract_safe_rate_limit_metadata(headers: Mapping[str, str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    low_map = {str(k).strip().lower(): str(v).strip() for k, v in (headers or {}).items()}
    for hdr in _SAFE_RATE_LIMIT_HEADERS:
        if hdr in low_map and low_map[hdr]:
            out[hdr] = _sanitize_text(low_map[hdr])[:128]
    return out


@dataclass(frozen=True)
class EnvCredentialCheck:
    key_id_present: bool
    secret_key_present: bool
    paper_prefix_valid: bool
    status: str
    error_detail: Optional[str]


def inspect_a1_env_credentials(env: Optional[Mapping[str, str]] = None) -> EnvCredentialCheck:
    """Inspect ALPACA_KEY_ID and ALPACA_SECRET_KEY presence and PK prefix without exposing secrets."""
    src = os.environ if env is None else env
    key_id = str(src.get("ALPACA_KEY_ID", "") or "").strip()
    secret_key = str(src.get("ALPACA_SECRET_KEY", "") or "").strip()

    has_key = bool(key_id)
    has_sec = bool(secret_key)
    if not has_key and not has_sec:
        return EnvCredentialCheck(False, False, False, "ABSENT", "ALPACA_KEY_ID and ALPACA_SECRET_KEY are unset")
    if not has_key or not has_sec:
        return EnvCredentialCheck(
            has_key,
            has_sec,
            key_id.startswith("PK") if has_key else False,
            "INVALID",
            "Both ALPACA_KEY_ID and ALPACA_SECRET_KEY must be non-empty",
        )
    if not key_id.startswith("PK"):
        return EnvCredentialCheck(
            True,
            True,
            False,
            "NON_PAPER_REFUSED",
            "Paper-trading-only policy requires ALPACA_KEY_ID to start with 'PK'",
        )
    return EnvCredentialCheck(True, True, True, "PRESENT_PAPER_OK", None)


def resolve_a1_env_credential(env: Optional[Mapping[str, str]] = None) -> AlpacaCredential:
    """Resolve AlpacaCredential exclusively from ALPACA_KEY_ID and ALPACA_SECRET_KEY."""
    src = os.environ if env is None else env
    chk = inspect_a1_env_credentials(src)
    if chk.status != "PRESENT_PAPER_OK":
        raise AlpacaAuthError(chk.error_detail or "A1 environment credential check failed")
    key_id = str(src["ALPACA_KEY_ID"]).strip()
    secret_key = str(src["ALPACA_SECRET_KEY"]).strip()
    return AlpacaCredential(
        key_id=key_id,
        secret_key=secret_key,
        source="env:ALPACA_KEY_ID",
        is_paper=True,
    )


class _MemoryOnlySingleRequestGate(AlpacaAccountRateGate):
    """In-memory AlpacaAccountRateGate enforcing 1 request max with zero disk I/O."""

    def __init__(self, *, wall_clock: Callable[[], float]) -> None:
        self.config = AccountLimitConfig(
            scope="alpaca:a1_probe",
            owner_ceiling=1,
            owner_ref="A1_ENTITLEMENT_PROBE",
        )
        self.state_dir = None  # type: ignore[assignment]
        self.state_path = None  # type: ignore[assignment]
        self.lock_path = None  # type: ignore[assignment]
        self._wall = wall_clock
        self._sleep = lambda _: None
        self._lock_clock = wall_clock
        self.local_waits = []
        self._gate_lock = threading.Lock()
        self.acquire_calls = 0
        self.last_http_status: Optional[int] = None
        self.rate_limit_metadata: Dict[str, str] = {}

    def acquire(self, label: str = "") -> float:
        with self._gate_lock:
            self.acquire_calls += 1
            if self.acquire_calls > A1_MAX_REQUESTS:
                raise AccountRateLimitError("A1 ABORT: in-memory single-request gate refused a second attempt")
        return 0.0

    def observe_response(self, status_code: int, headers: Mapping[str, str]) -> None:
        with self._gate_lock:
            self.last_http_status = int(status_code)
            self.rate_limit_metadata = _extract_safe_rate_limit_metadata(headers)

    def snapshot(self) -> Dict[str, Any]:
        with self._gate_lock:
            return {
                "scope": self.config.scope,
                "acquire_calls": self.acquire_calls,
                "last_http_status": self.last_http_status,
                "rate_limit_metadata": dict(self.rate_limit_metadata),
            }


class _MemoryOnlySingleRequestBudget(PersistentRequestBudget):
    """In-memory PersistentRequestBudget (1 HTTP request hard cap) with hash-chained ledger and zero disk I/O."""

    def __init__(self, *, wall_clock: Callable[[], float], max_requests: int = A1_MAX_REQUESTS) -> None:
        if max_requests != 1:
            raise ValueError("A1 single-request budget requires max_requests=1")
        self.run_id = "a1-entitlement-probe"
        self.max_requests = 1
        self._wall = wall_clock
        self._mem_lock = threading.Lock()
        self._consumed = 0
        self._head = _GENESIS
        self._ledger: list[Dict[str, Any]] = []

    def consume(self, kind: str, detail: str = "") -> int:
        with self._mem_lock:
            if self._consumed >= self.max_requests:
                raise RequestBudgetExhaustedError("A1 ABORT: single HTTP request budget exhausted (no second request)")
            seq = self._consumed + 1
            ts = float(self._wall())
            h = _entry_hash(self._head, seq, kind, str(detail)[:200], ts)
            self._ledger.append({"seq": seq, "kind": kind, "detail": str(detail)[:200], "ts": round(ts, 6), "prev": self._head, "hash": h})
            self._consumed, self._head = seq, h
            return seq

    def state(self) -> Dict[str, Any]:
        with self._mem_lock:
            return {
                "run_id": self.run_id,
                "max_requests": self.max_requests,
                "consumed": self._consumed,
                "remaining": self.max_requests - self._consumed,
                "head": self._head,
                "version": REQUEST_BUDGET_VERSION,
            }

    @property
    def consumed(self) -> int:
        with self._mem_lock:
            return self._consumed

    @property
    def remaining(self) -> int:
        with self._mem_lock:
            return self.max_requests - self._consumed


class _OneRequestOnlyLimiter(SharedAlpacaRateLimiter):
    """Runbook-aligned limiter that hard-aborts before any second HTTP attempt is sent."""

    def __init__(
        self,
        shared,
        *,
        wall_clock: Callable[[], float],
        account_gate: _MemoryOnlySingleRequestGate,
        request_budget: _MemoryOnlySingleRequestBudget,
    ) -> None:
        super().__init__(shared, wall_clock=wall_clock, account_gate=account_gate, request_budget=request_budget)
        self._a1_lock = threading.Lock()
        self.requests = 0

    def acquire(self) -> float:
        with self._a1_lock:
            self.requests += 1
            if self.requests > A1_MAX_REQUESTS:
                raise AlpacaBlockedEndpointError("A1 ABORT: a second request (page or retry) was attempted")
        return super().acquire()


def build_a1_probe_request() -> BarsRequest:
    """Return the fixed, approved A1 entitlement probe BarsRequest."""
    return BarsRequest(
        symbols=(A1_SYMBOL,),
        timeframe=A1_CANONICAL_TIMEFRAME,
        start_utc=A1_WINDOW_START_UTC,
        end_utc=A1_WINDOW_END_UTC,
        feed=A1_FEED,
        adjustment=A1_ADJUSTMENT,
        asof=A1_ASOF_DATE,
        require_asof=True,
    )


def _format_a1_report(doc: Mapping[str, Any]) -> str:
    return json.dumps(doc, indent=2, sort_keys=True)


def run_a1_preflight(
    *,
    env: Optional[Mapping[str, str]] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Tuple[int, Dict[str, Any]]:
    """Run offline-only configuration, policy, calendar, and ALPACA_KEY_ID/ALPACA_SECRET_KEY presence checks."""
    req = build_a1_probe_request()
    cal = build_verified_us_equity_calendar(calendar_id=A1_CALENDAR_ID)
    cal_verified = cal.is_year_verified(A1_ASOF_DATE.year)
    desc = alpaca_basic_descriptor()

    policy_ok = False
    policy_error: Optional[str] = None
    try:
        # Memory-only entitlement check does not persist bars or authorize storage
        authorize_bars_request(desc, req, now_utc=now_fn(), require_storage_rights=False)
        policy_ok = True
    except Exception as exc:
        policy_error = f"{type(exc).__name__}: {_sanitize_text(str(exc))}"

    cred_chk = inspect_a1_env_credentials(env)
    all_ok = policy_ok and cal_verified and cred_chk.status == "PRESENT_PAPER_OK"
    outcome = ProbeOutcome.READY_FOR_EXECUTION if all_ok else ProbeOutcome.PREFLIGHT_BLOCKED
    doc: Dict[str, Any] = {
        "mode": "preflight",
        "outcome": outcome.value,
        "ready_for_execute": all_ok,
        "spec_source": A1_SPEC_SOURCE,
        "probe_version": A1_PROBE_VERSION,
        "endpoint": "GET /v2/stocks/bars (data.alpaca.markets)",
        "symbol": A1_SYMBOL,
        "feed": A1_FEED,
        "timeframe": A1_ALPACA_TIMEFRAME,
        "adjustment": A1_ADJUSTMENT,
        "window_utc": f"{A1_WINDOW_START_UTC.isoformat()}..{A1_WINDOW_END_UTC.isoformat()}",
        "asof": A1_ASOF_DATE.isoformat(),
        "max_bars": A1_MAX_BARS,
        "max_http_requests": A1_MAX_REQUESTS,
        "memory_only": True,
        "calendar_verified_2025": cal_verified,
        "policy_valid": policy_ok,
        "policy_error": policy_error,
        "credentials": {
            "source_policy": "ALPACA_KEY_ID + ALPACA_SECRET_KEY only (no file/V6 fallback)",
            "ALPACA_KEY_ID_present": cred_chk.key_id_present,
            "ALPACA_SECRET_KEY_present": cred_chk.secret_key_present,
            "paper_prefix_valid": cred_chk.paper_prefix_valid,
            "status": cred_chk.status,
            "error": _sanitize_text(cred_chk.error_detail) if cred_chk.error_detail else None,
        },
        "http_requests_made": 0,
    }
    return _OUTCOME_EXIT_CODES[outcome], doc


def run_a1_execute(
    *,
    env: Optional[Mapping[str, str]] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    clock: Callable[[], float] = lambda: 0.0,
    wall_clock: Callable[[], float] = lambda: 0.0,
    sleeper: Callable[[float], None] = lambda _: None,
    transport_override: Optional[TransportCallable] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Execute exactly one in-memory A1 historical SIP bars request and classify entitlement."""
    req = build_a1_probe_request()
    cal = build_verified_us_equity_calendar(calendar_id=A1_CALENDAR_ID)
    desc = alpaca_basic_descriptor()

    # Validate policy and credentials fail-closed before constructing client or making any request
    try:
        authorize_bars_request(desc, req, now_utc=now_fn(), require_storage_rights=False)
        cred = resolve_a1_env_credential(env)
    except AlpacaAuthError as exc:
        outcome = ProbeOutcome.AUTHENTICATION_FAILURE
        return _OUTCOME_EXIT_CODES[outcome], _build_exec_report(
            outcome=outcome,
            http_status=None,
            bar_count=0,
            requests_made=0,
            rate_limit={},
            detail=_sanitize_text(str(exc)),
        )
    except Exception as exc:
        outcome = ProbeOutcome.NETWORK_OR_PROVIDER_ERROR
        return _OUTCOME_EXIT_CODES[outcome], _build_exec_report(
            outcome=outcome,
            http_status=None,
            bar_count=0,
            requests_made=0,
            rate_limit={},
            detail=f"{type(exc).__name__}: {_sanitize_text(str(exc))}",
        )

    reg = RateLimiterRegistry(clock=clock, sleeper=sleeper)
    gate = _MemoryOnlySingleRequestGate(wall_clock=wall_clock)
    budget = _MemoryOnlySingleRequestBudget(wall_clock=wall_clock, max_requests=A1_MAX_REQUESTS)
    try:
        shared_lim = _OneRequestOnlyLimiter(
            reg.limiter(alpaca_basic_budget(account_scope="a1_probe")),
            wall_clock=wall_clock,
            account_gate=gate,
            request_budget=budget,
        )
        client = AlpacaDataClient(
            credential=cred,
            rate_limiter=shared_lim,
            transport=transport_override,
            max_retries=0,
            sleeper=sleeper,
        )
        hist = AlpacaHistoricalStocks(
            client=client,
            calendar=cal,
            checkpoint_dir=None,
        )

        res = hist.fetch_bars(
            [A1_SYMBOL],
            timeframe=A1_ALPACA_TIMEFRAME,
            start=A1_WINDOW_START_UTC,
            end=A1_WINDOW_END_UTC,
            feed=A1_FEED,
            adjustment=A1_ADJUSTMENT,
            asof=A1_ASOF_DATE,
            limit=A1_MAX_BARS,
            max_pages=1,
        )
        raw_bars = res.bars_by_symbol.get(A1_SYMBOL, [])
        # Enforce half-open [start, end) semantics consistently with BarsRequest / AlpacaBarsAdapter
        in_window = [b for b in raw_bars if A1_WINDOW_START_UTC <= b.ts_utc < A1_WINDOW_END_UTC]
        bar_count = len(in_window)

        if bar_count > A1_MAX_BARS:
            outcome = ProbeOutcome.NETWORK_OR_PROVIDER_ERROR
            detail = f"A1 stop condition: received {bar_count} bars (> {A1_MAX_BARS} limit)"
        elif bar_count == 0:
            outcome = ProbeOutcome.EMPTY_INCONCLUSIVE
            detail = "HTTP 200 returned 0 regular-window bars; SIP entitlement NOT confirmed"
        else:
            outcome = ProbeOutcome.SIP_ENTITLEMENT_CONFIRMED
            detail = f"SIP entitlement confirmed ({bar_count} bar(s) retrieved in 1 memory-only request)"

        return _OUTCOME_EXIT_CODES[outcome], _build_exec_report(
            outcome=outcome,
            http_status=gate.last_http_status,
            bar_count=bar_count,
            requests_made=shared_lim.requests,
            rate_limit=gate.rate_limit_metadata,
            detail=detail,
        )
    except AlpacaSubscriptionError as exc:
        outcome = ProbeOutcome.SIP_ENTITLEMENT_DENIED
        return _OUTCOME_EXIT_CODES[outcome], _build_exec_report(
            outcome=outcome,
            http_status=gate.last_http_status,
            bar_count=0,
            requests_made=budget.consumed,
            rate_limit=gate.rate_limit_metadata,
            detail=_sanitize_text(str(exc))[:200],
        )
    except AlpacaAuthError as exc:
        low_exc = str(exc).lower()
        if gate.last_http_status in (402, 403) and not any(
            tok in low_exc for tok in ("unauthorized", "invalid credential", "invalid key", "authentication")
        ):
            outcome = ProbeOutcome.SIP_ENTITLEMENT_DENIED
        else:
            outcome = ProbeOutcome.AUTHENTICATION_FAILURE
        return _OUTCOME_EXIT_CODES[outcome], _build_exec_report(
            outcome=outcome,
            http_status=gate.last_http_status,
            bar_count=0,
            requests_made=budget.consumed,
            rate_limit=gate.rate_limit_metadata,
            detail=_sanitize_text(str(exc))[:200],
        )
    except (AlpacaRateLimitError, RequestBudgetExhaustedError) as exc:
        outcome = ProbeOutcome.RATE_LIMIT_RESPONSE if gate.last_http_status == 429 or isinstance(exc, AlpacaRateLimitError) else ProbeOutcome.NETWORK_OR_PROVIDER_ERROR
        return _OUTCOME_EXIT_CODES[outcome], _build_exec_report(
            outcome=outcome,
            http_status=gate.last_http_status,
            bar_count=0,
            requests_made=budget.consumed,
            rate_limit=gate.rate_limit_metadata,
            detail=_sanitize_text(str(exc))[:200],
        )
    except (AlpacaAdapterError, AlpacaInputError, AlpacaBlockedEndpointError, Exception) as exc:
        outcome = ProbeOutcome.NETWORK_OR_PROVIDER_ERROR
        # Never expose parser/validation text from an HTTP 200 payload, which can quote bar prices or raw fields
        if gate.last_http_status == 200:
            detail_msg = f"{type(exc).__name__}: malformed or invalid HTTP 200 bars payload redacted"
        else:
            detail_msg = f"{type(exc).__name__}: {_sanitize_text(str(exc))[:200]}"
        return _OUTCOME_EXIT_CODES[outcome], _build_exec_report(
            outcome=outcome,
            http_status=gate.last_http_status,
            bar_count=0,
            requests_made=budget.consumed,
            rate_limit=gate.rate_limit_metadata,
            detail=detail_msg,
        )
    finally:
        reg.close()


def _build_exec_report(
    *,
    outcome: ProbeOutcome,
    http_status: Optional[int],
    bar_count: int,
    requests_made: int,
    rate_limit: Mapping[str, str],
    detail: str,
) -> Dict[str, Any]:
    """Build sanitized diagnostic output without credentials or OHLCV values."""
    return {
        "mode": "execute",
        "outcome": outcome.value,
        "sip_entitlement_confirmed": outcome is ProbeOutcome.SIP_ENTITLEMENT_CONFIRMED,
        "http_status": http_status,
        "requested_feed": A1_FEED,
        "symbol": A1_SYMBOL,
        "timeframe": A1_ALPACA_TIMEFRAME,
        "adjustment": A1_ADJUSTMENT,
        "window_utc": f"{A1_WINDOW_START_UTC.isoformat()}..{A1_WINDOW_END_UTC.isoformat()}",
        "asof": A1_ASOF_DATE.isoformat(),
        "returned_bar_count": int(bar_count),
        "http_requests_made": int(requests_made),
        "rate_limit": dict(rate_limit),
        "memory_only": True,
        "detail": _sanitize_text(detail),
    }


def run_a1_probe_cli(
    argv: Optional[Sequence[str]] = None,
    *,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
    env: Optional[Mapping[str, str]] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    clock: Callable[[], float] = lambda: 0.0,
    wall_clock: Callable[[], float] = lambda: 0.0,
    sleeper: Callable[[float], None] = lambda _: None,
    transport_override: Optional[TransportCallable] = None,
) -> int:
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    parser = argparse.ArgumentParser(
        prog="python -m ml_data.pipeline.a1_entitlement_probe",
        description="Standalone memory-only A1 Alpaca SIP entitlement probe (A1_ENTITLEMENT_PROBE_RUNBOOK.md).",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--preflight",
        action="store_true",
        help="Verify probe configuration and ALPACA_KEY_ID/ALPACA_SECRET_KEY readiness offline (0 HTTP requests)",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help="Execute exactly one in-memory SIP bars entitlement request (AAPL 2025-06-02 5Min)",
    )

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.preflight:
        code, doc = run_a1_preflight(env=env, now_fn=now_fn)
    else:
        code, doc = run_a1_execute(
            env=env,
            now_fn=now_fn,
            clock=clock,
            wall_clock=wall_clock,
            sleeper=sleeper,
            transport_override=transport_override,
        )

    out.write(_sanitize_text(_format_a1_report(doc)) + "\n")
    out.flush()
    return code


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_a1_probe_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
