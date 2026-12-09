"""Post-close delayed SIP vs live IEX feed-quality comparator (mock/injectable HTTP only).

Quantifies bar count, OHLC, volume, missing bars, disconnects, and arrival delays between
separate IEX and delayed SIP feeds at T_close + 20m. Does NOT prove live SIP entitlement,
does NOT make live SIP requests automatically, and NEVER overwrites IEX with SIP records.
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from . import DATA_REST_HOST, FEED_SIP, SCHEMA_VERSION
from .aggregator import AggregatedBar5m, BarAggregationError, _require_decimal
from .config import (
    ShadowConfigError,
    ShadowDataCredential,
    ShadowSafetyError,
    check_data_only_http_request,
    validate_symbol_list,
)

DELAYED_SIP_MIN_AGE = timedelta(minutes=20)
ALPACA_SIP_EMBARGO = timedelta(minutes=15)

Transport = Callable[[str, str, Mapping[str, str]], Mapping[str, Any]]


class DelayedSipEligibilityError(PermissionError):
    """Raised when a delayed SIP query falls inside Alpaca's 15m/20m restriction buffer."""


class DelayedSipTransportError(RuntimeError):
    """Raised fail-closed when delayed SIP transport, JSON parsing, or HTTP status fails."""


def _reject_sip_non_finite(token: str) -> Any:
    raise DelayedSipTransportError(f"Non-finite JSON constant forbidden in SIP payload: {token!r}")


def parse_sip_json_payload(raw_data: str | bytes) -> Mapping[str, Any]:
    """Parse HTTP JSON payload strictly via Decimal (never float) and reject NaN/Infinity."""
    try:
        text = raw_data.decode("utf-8") if isinstance(raw_data, (bytes, bytearray)) else str(raw_data)
        obj = json.loads(text, parse_float=Decimal, parse_constant=_reject_sip_non_finite)
    except DelayedSipTransportError:
        raise
    except Exception as exc:
        raise DelayedSipTransportError(f"Malformed JSON in SIP response: {exc}") from exc
    if not isinstance(obj, dict):
        raise DelayedSipTransportError(f"SIP JSON root must be object/dict, got {type(obj).__name__}")
    return obj


class _StrictNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every HTTP redirect (301, 302, 303, 307, 308) to block credential/host leakage."""

    def _deny(self, req: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise ShadowSafetyError(
            f"HTTP redirect ({code}) to {newurl!r} refused: delayed SIP transport never follows redirects"
        )

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        self._deny(req, code, msg, headers, newurl)

    def http_error_301(self, req, fp, code, msg, headers):
        self._deny(req, code, msg, headers, str(headers.get("Location") or ""))

    def http_error_302(self, req, fp, code, msg, headers):
        self._deny(req, code, msg, headers, str(headers.get("Location") or ""))

    def http_error_303(self, req, fp, code, msg, headers):
        self._deny(req, code, msg, headers, str(headers.get("Location") or ""))

    def http_error_307(self, req, fp, code, msg, headers):
        self._deny(req, code, msg, headers, str(headers.get("Location") or ""))

    def http_error_308(self, req, fp, code, msg, headers):
        self._deny(req, code, msg, headers, str(headers.get("Location") or ""))


def build_strict_https_sip_transport(
    *,
    timeout_seconds: float = 15.0,
    opener: Optional[Any] = None,
    rate_limiter: Optional[Any] = None,
    unbudgeted_test_opener: bool = False,
) -> Transport:
    """Build strict HTTPS GET delayed SIP transport (redirect-proof & Decimal-safe JSON).

    Intended only for later authorized online parity checks or offline mock-opener unit tests.

    Downloader Readiness V2, section 6: the transport needs the run's shared Alpaca budget
    (``SharedAlpacaRateLimiter``); every request, each page included, acquires from it, and every response's headers
    (success or HTTP error, e.g. 429 with Retry-After) are fed back to it so the other users of the budget slow down
    too. Without one the builder refuses before anything can be sent. The only exception is an injected offline test
    opener, which must say so explicitly (``unbudgeted_test_opener=True``): injecting an opener alone no longer
    skips the budget (R3-05).
    """
    from ..providers.alpaca_rate_limit import SharedAlpacaRateLimiter

    if not isinstance(rate_limiter, SharedAlpacaRateLimiter) and not (opener is not None and unbudgeted_test_opener):
        raise DelayedSipTransportError("SIP transport requires rate_limiter=SharedAlpacaRateLimiter (the run's shared "
                                       "Alpaca budget); only an explicit offline test opener may run without it")
    strict_opener = opener or urllib.request.build_opener(_StrictNoRedirectHandler)

    def _transport(method: str, url: str, headers: Mapping[str, str]) -> Mapping[str, Any]:
        check_data_only_http_request(method, url)
        if rate_limiter is not None:
            rate_limiter.acquire()
        req = urllib.request.Request(
            url,
            headers={**dict(headers), "Accept": "application/json"},
            method=str(method).upper(),
        )
        try:
            with strict_opener.open(req, timeout=float(timeout_seconds)) as resp:  # noqa: S310
                _feed_headers(rate_limiter, getattr(resp, "headers", None))
                status = getattr(resp, "status", 200)
                if int(status) in (301, 302, 303, 307, 308):
                    raise ShadowSafetyError(f"HTTP redirect status {status} rejected by delayed SIP guard")
                if int(status) >= 400:
                    raise DelayedSipTransportError(f"Delayed SIP HTTP error status {status}")
                body = resp.read()
        except (ShadowSafetyError, DelayedSipTransportError):
            raise
        except Exception as exc:
            _feed_headers(rate_limiter, getattr(exc, "headers", None))     # HTTPError (e.g. 429) carries headers
            raise DelayedSipTransportError(f"Delayed SIP request failed: {type(exc).__name__}") from exc
        return parse_sip_json_payload(body)

    return _transport


def _feed_headers(rate_limiter: Optional[Any], headers: Optional[Any]) -> None:
    """Pass response headers (Retry-After, X-RateLimit-*) to the shared budget, if there is one."""
    update = getattr(rate_limiter, "update_from_headers", None)
    if update is None or headers is None:
        return
    items = headers.items() if hasattr(headers, "items") else ()
    update({str(k): str(v) for k, v in items})


@dataclass(frozen=True)
class SipReferenceBar5m:
    schema_version: str
    symbol: str
    feed_identity: str
    timestamp_start_utc: datetime
    timestamp_end_utc: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class BarOhlcDrift:
    symbol: str
    timestamp_start_utc: datetime
    open_diff: Decimal
    high_diff: Decimal
    low_diff: Decimal
    close_diff: Decimal
    volume_iex: Decimal
    volume_sip: Decimal
    arrival_delay_ms: float


@dataclass(frozen=True)
class SipParityReport:
    symbol: str
    iex_feed_identity: str
    sip_feed_identity: str
    iex_bar_count: int
    sip_bar_count: int
    bar_count_diff: int
    matched_bar_count: int
    missing_in_iex_timestamps: Tuple[datetime, ...]
    missing_in_sip_timestamps: Tuple[datetime, ...]
    max_abs_high_diff: Decimal
    max_abs_low_diff: Decimal
    max_abs_close_diff: Decimal
    total_volume_iex: Decimal
    total_volume_sip: Decimal
    volume_ratio_iex_over_sip: Optional[Decimal]
    mean_arrival_delay_ms: Optional[float]
    feed_disconnect_count: int
    entitlement_notice: str
    matched_bar_diffs: Tuple[BarOhlcDrift, ...] = field(default_factory=tuple)


def validate_delayed_sip_window(
    *,
    start_utc: datetime,
    end_utc: datetime,
    now_utc: datetime,
    min_delay: timedelta = DELAYED_SIP_MIN_AGE,
) -> None:
    """Enforce end_utc <= now_utc - 20 minutes so queries stay cleanly outside 15m embargo."""
    s = start_utc.astimezone(timezone.utc)
    e = end_utc.astimezone(timezone.utc)
    n = now_utc.astimezone(timezone.utc)
    if e <= s:
        raise ShadowConfigError(f"end_utc ({e.isoformat()}) must be strictly after start_utc ({s.isoformat()})")
    age = n - e
    if age < ALPACA_SIP_EMBARGO:
        raise DelayedSipEligibilityError(
            f"Requested SIP end_utc={e.isoformat()} is only {age.total_seconds():.0f}s old (< 15m Alpaca Basic embargo)"
        )
    if age < min_delay:
        raise DelayedSipEligibilityError(
            f"Requested SIP end_utc={e.isoformat()} violates T_close + {int(min_delay.total_seconds() // 60)}m safety buffer"
        )


def build_delayed_sip_bars_url(
    *,
    symbol: str,
    start_utc: datetime,
    end_utc: datetime,
    now_utc: datetime,
    page_token: Optional[str] = None,
) -> str:
    """Build strictly validated HTTPS GET URL for delayed historical feed=sip 5m raw bars."""
    validated_syms = validate_symbol_list([symbol], feed=FEED_SIP)
    validate_delayed_sip_window(start_utc=start_utc, end_utc=end_utc, now_utc=now_utc)
    q = {
        "timeframe": "5Min",
        "start": start_utc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "end": end_utc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "feed": FEED_SIP,
        "adjustment": "raw",
        "limit": "10000",
        "sort": "asc",
    }
    if page_token:
        q["page_token"] = page_token
    url = f"https://{DATA_REST_HOST}/v2/stocks/{urllib.parse.quote(validated_syms[0])}/bars?{urllib.parse.urlencode(q)}"
    check_data_only_http_request("GET", url)
    return url


def fetch_delayed_sip_bars(
    *,
    symbol: str,
    start_utc: datetime,
    end_utc: datetime,
    now_utc: datetime,
    credential: ShadowDataCredential,
    transport: Transport,
) -> List[SipReferenceBar5m]:
    """Fetch delayed SIP bars solely via injected transport (never mixes or overwrites IEX)."""
    if transport is None:
        raise DelayedSipTransportError("Delayed SIP fetch requires an explicit injected transport")
    sym = symbol.strip().upper()
    out: List[SipReferenceBar5m] = []
    token: Optional[str] = None
    for _ in range(20):
        url = build_delayed_sip_bars_url(
            symbol=sym, start_utc=start_utc, end_utc=end_utc, now_utc=now_utc, page_token=token
        )
        try:
            payload = transport("GET", url, credential.rest_headers())
        except (ShadowSafetyError, DelayedSipTransportError, DelayedSipEligibilityError):
            raise
        except Exception as exc:
            raise DelayedSipTransportError(f"Injected SIP transport failed: {type(exc).__name__}") from exc

        if not isinstance(payload, Mapping):
            raise DelayedSipTransportError("SIP transport payload must be a mapping")
        rows = payload.get("bars")
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            raise DelayedSipTransportError("SIP payload 'bars' field must be a list")

        for row in rows:
            if not isinstance(row, Mapping):
                raise DelayedSipTransportError("SIP bar entry must be a mapping")
            t_raw = row.get("t")
            if not isinstance(t_raw, str) or not t_raw.strip():
                raise DelayedSipTransportError("SIP bar missing valid timestamp 't'")
            try:
                t_start = datetime.fromisoformat(t_raw.replace("Z", "+00:00"))
            except Exception as exc:
                raise DelayedSipTransportError(f"Malformed SIP timestamp {t_raw!r}") from exc
            if t_start.tzinfo is None:
                raise DelayedSipTransportError(f"Naive SIP timestamp rejected: {t_raw!r}")
            t_start = t_start.astimezone(timezone.utc)
            try:
                o = _require_decimal(row["o"], "sip.open")
                h = _require_decimal(row["h"], "sip.high")
                l = _require_decimal(row["l"], "sip.low")
                c = _require_decimal(row["c"], "sip.close")
                v = _require_decimal(row["v"], "sip.volume", allow_zero=True)
            except (KeyError, BarAggregationError) as exc:
                raise DelayedSipTransportError(f"Invalid SIP bar numeric field for {sym}: {exc}") from exc
            if h < max(o, c, l) or l > min(o, c, h):
                raise DelayedSipTransportError(f"SIP OHLC envelope violation for {sym} at {t_raw}")
            out.append(
                SipReferenceBar5m(
                    schema_version=SCHEMA_VERSION,
                    symbol=sym,
                    feed_identity="alpaca_rest_sip_delayed_eod",
                    timestamp_start_utc=t_start,
                    timestamp_end_utc=t_start + timedelta(minutes=5),
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=v,
                )
            )
        token = payload.get("next_page_token")
        if not token:
            return out
    raise ShadowConfigError(f"Exceeded pagination guard while querying delayed SIP for {sym}")


def compare_iex_vs_delayed_sip(
    *,
    symbol: str,
    iex_bars: Iterable[AggregatedBar5m],
    sip_bars: Iterable[SipReferenceBar5m],
    feed_disconnect_count: int = 0,
) -> SipParityReport:
    """Compare independently identified IEX and delayed SIP 5m sequences cleanly."""
    sym = symbol.strip().upper()
    iex_map: Dict[datetime, AggregatedBar5m] = {
        b.timestamp_start_utc.astimezone(timezone.utc): b for b in iex_bars if b.symbol == sym
    }
    sip_map: Dict[datetime, SipReferenceBar5m] = {
        b.timestamp_start_utc.astimezone(timezone.utc): b for b in sip_bars if b.symbol == sym
    }

    iex_keys = set(iex_map.keys())
    sip_keys = set(sip_map.keys())
    common = sorted(iex_keys & sip_keys)
    missing_in_iex = tuple(sorted(sip_keys - iex_keys))
    missing_in_sip = tuple(sorted(iex_keys - sip_keys))

    drifts: List[BarOhlcDrift] = []
    delays_ms: List[float] = []
    for ts in common:
        ib = iex_map[ts]
        sb = sip_map[ts]
        delay_ms = (ib.received_timestamp_utc.astimezone(timezone.utc) - ib.event_timestamp_utc.astimezone(timezone.utc)).total_seconds() * 1000.0
        delays_ms.append(delay_ms)
        drifts.append(
            BarOhlcDrift(
                symbol=sym,
                timestamp_start_utc=ts,
                open_diff=ib.open - sb.open,
                high_diff=ib.high - sb.high,
                low_diff=ib.low - sb.low,
                close_diff=ib.close - sb.close,
                volume_iex=ib.volume,
                volume_sip=sb.volume,
                arrival_delay_ms=round(delay_ms, 2),
            )
        )

    max_h = max((abs(d.high_diff) for d in drifts), default=Decimal("0"))
    max_l = max((abs(d.low_diff) for d in drifts), default=Decimal("0"))
    max_c = max((abs(d.close_diff) for d in drifts), default=Decimal("0"))
    vol_iex = sum((b.volume for b in iex_map.values()), Decimal("0"))
    vol_sip = sum((b.volume for b in sip_map.values()), Decimal("0"))
    vol_ratio = (vol_iex / vol_sip) if vol_sip > Decimal("0") else None
    mean_delay = round(sum(delays_ms) / len(delays_ms), 2) if delays_ms else None

    iex_feed_id = next((b.feed_identity for b in iex_map.values()), "alpaca_ws_iex_prospective")
    sip_feed_id = next((b.feed_identity for b in sip_map.values()), "alpaca_rest_sip_delayed_eod")

    return SipParityReport(
        symbol=sym,
        iex_feed_identity=iex_feed_id,
        sip_feed_identity=sip_feed_id,
        iex_bar_count=len(iex_map),
        sip_bar_count=len(sip_map),
        bar_count_diff=len(iex_map) - len(sip_map),
        matched_bar_count=len(common),
        missing_in_iex_timestamps=missing_in_iex,
        missing_in_sip_timestamps=missing_in_sip,
        max_abs_high_diff=max_h,
        max_abs_low_diff=max_l,
        max_abs_close_diff=max_c,
        total_volume_iex=vol_iex,
        total_volume_sip=vol_sip,
        volume_ratio_iex_over_sip=vol_ratio,
        mean_arrival_delay_ms=mean_delay,
        feed_disconnect_count=int(feed_disconnect_count),
        entitlement_notice=(
            "DIAGNOSTIC ONLY: Delayed historical SIP (>15m/20m post-close) measures feed parity only; "
            "it does NOT establish active live SIP entitlement or H5 strategy profitability."
        ),
        matched_bar_diffs=tuple(drifts),
    )
