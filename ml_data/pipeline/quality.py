"""Workstream 7: Original Data-Quality Measurement and Canonical Normalization (SIP / XNAS & XNYS)."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..calendars.us_equity import USEquityCalendarAdapter
from ..storage.canonical_schema import CanonicalCandle
from ..us.config import NY_TZ, UTC_TZ
from ..us.historical import expected_us_session_timestamps

QUALITY_REPORT_SCHEMA_VERSION = "2.0.0"

# Normalization semantics, recorded in every quality report / canonical manifest written in the current mode, so a
# dataset is always replayed under the rules that produced it.
#   v1 (legacy; pilot cohorts 1 and 2): every returned bar is kept, even one at or beyond the requested end. Alpaca's
#       `end` is inclusive, so a bar starting exactly on a chunk boundary was stored in BOTH adjacent chunks.
#   v2 (current): requested windows are half-open [start, end); a bar starting outside is rejected as
#       OUT_OF_REQUESTED_WINDOW (counted, never stored), so adjacent chunks cannot overlap. The report also names the
#       session-classification rules it used.
NORMALIZATION_SEMANTICS_V1_LEGACY = "norm-v1-inclusive-window"
NORMALIZATION_SEMANTICS_V2 = "norm-v2-half-open-window"
CURRENT_NORMALIZATION_SEMANTICS = NORMALIZATION_SEMANTICS_V2
_NORMALIZATION_SEMANTICS = (NORMALIZATION_SEMANTICS_V1_LEGACY, NORMALIZATION_SEMANTICS_V2)


@dataclass(frozen=True)
class QualityReport:
    report_id: str
    schema_version: str
    symbol: str
    instrument_id: str
    provider: str
    feed: str
    calendar_id: str
    calendar_version: str
    calendar_verification_status: str
    original_row_count: int
    valid_unique_row_count: int
    out_of_order_count: int
    duplicate_count: int
    missing_expected_bars: int
    invalid_ohlcv_count: int
    missing_timestamp_count: int
    invalid_timestamp_count: int
    impossible_ohlc_count: int
    negative_volume_count: int
    invalid_instrument_count: int
    unexpected_timezone_count: int
    session_violation_count: int
    feed_mismatch_count: int
    historical_symbol_mismatch_count: int
    missing_provider_data_count: int
    valid_no_trade_count: int
    exchange_closure_count: int
    early_close_count: int
    incomplete_bucket_count: int
    report_sha256: str
    # v2-only fields (defaults describe a legacy v1 report, whose hash payload never contained them)
    out_of_window_count: int = 0
    normalization_semantics: str = NORMALIZATION_SEMANTICS_V1_LEGACY
    session_rules_version: str = ""
    session_rules_fingerprint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _parse_dec(val: Any) -> Optional[Decimal]:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _parse_raw_ts(raw_ts: Any) -> Tuple[Optional[datetime], bool, bool]:
    """Return (ts_utc, missing, unexpected_tz)."""
    if raw_ts is None or not str(raw_ts).strip():
        return None, True, False
    s = str(raw_ts).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None, False, False
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None, False, True
    return dt.astimezone(UTC_TZ), False, False


def verify_calendar_coverage(
    calendar: USEquityCalendarAdapter,
    *,
    exchange: str,
    start_utc: datetime,
    end_utc: datetime,
) -> None:
    """Verify exchange match and that every requested trading year is explicitly verified in calendar."""
    from ..calendars.verified_schedules import VERIFIED_CALENDAR_SPECS

    cal_meta = calendar.metadata
    if cal_meta.verification_status not in ("VERIFIED", "PARTIALLY_VERIFIED"):
        raise ValueError(f"Refusing unverified calendar {cal_meta.calendar_id} ({cal_meta.verification_status})")
    if exchange in ("XNAS", "XNYS") and cal_meta.calendar_id != exchange:
        raise ValueError(f"Calendar exchange mismatch: calendar={cal_meta.calendar_id!r}, requested={exchange!r}")
    start_y = start_utc.astimezone(NY_TZ).year
    end_y = end_utc.astimezone(NY_TZ).year
    if calendar.inner.verified_years:
        missing_years = [y for y in range(start_y, end_y + 1) if y not in calendar.inner.verified_years]
    else:
        missing_years = [y for y in range(start_y, end_y + 1) if (calendar._market_key, y) not in VERIFIED_CALENDAR_SPECS]
    if missing_years:
        raise ValueError(
            f"Calendar {cal_meta.calendar_id} lacks verified coverage for requested year(s): {missing_years}"
        )


def measure_and_normalize_raw_bars(
    raw_bars: Sequence[Mapping[str, Any]],
    *,
    instrument_id: str,
    symbol: str,
    exchange: str,
    asset_class: str = "EQUITY",
    expected_historical_tickers: Optional[Sequence[str]] = None,
    calendar: USEquityCalendarAdapter,
    requested_start_utc: datetime,
    requested_end_utc: datetime,
    provider: str = "alpaca",
    feed: str = "sip",
    timeframe: str = "5m",
    dataset_version: str = "v1",
    adjustment_mode: str = "RAW",
    retrieval_run_id: str = "run-1",
    source_snapshot_id: str = "raw-snap-1",
    require_verified_calendar: bool = True,
    normalization_semantics: str = NORMALIZATION_SEMANTICS_V1_LEGACY,
) -> Tuple[QualityReport, Tuple[CanonicalCandle, ...], Tuple[Dict[str, Any], ...]]:
    """Measure quality on raw provider bars BEFORE sorting/deduplication, then normalize valid bars.

    ``normalization_semantics`` (see NORMALIZATION_SEMANTICS_*): v2 rejects bars outside the half-open requested
    window; v1 reproduces datasets written before v2 existed, byte for byte."""
    if not isinstance(calendar, USEquityCalendarAdapter):
        raise ValueError("calendar must be a USEquityCalendarAdapter")
    if normalization_semantics not in _NORMALIZATION_SEMANTICS:
        raise ValueError(f"Unknown normalization_semantics {normalization_semantics!r}")
    strict_window = normalization_semantics == NORMALIZATION_SEMANTICS_V2
    win_start = requested_start_utc.astimezone(UTC_TZ)
    win_end = requested_end_utc.astimezone(UTC_TZ)
    out_of_window = 0
    cal_meta = calendar.metadata
    if require_verified_calendar:
        verify_calendar_coverage(
            calendar,
            exchange=exchange,
            start_utc=requested_start_utc,
            end_utc=requested_end_utc,
        )

    allowed_syms = {s.strip().upper() for s in (expected_historical_tickers or (symbol,))}
    step = timedelta(minutes=5) if timeframe == "5m" else timedelta(minutes=15) if timeframe == "15m" else timedelta(hours=1)
    out_of_order = 0
    duplicates = 0
    missing_ts = 0
    invalid_ts = 0
    unexpected_tz = 0
    impossible_ohlc = 0
    negative_vol = 0
    invalid_ohlcv = 0
    invalid_inst = 0
    session_viol = 0
    feed_mismatch = 0
    hist_sym_mismatch = 0
    valid_no_trade = 0

    prev_ts: Optional[datetime] = None
    seen_ts: set[datetime] = set()
    rejected: List[Dict[str, Any]] = []
    normalized: List[CanonicalCandle] = []

    for idx, bar in enumerate(raw_bars):
        bar_feed = bar.get("feed")
        if bar_feed is not None and str(bar_feed).strip().lower() != feed.lower():
            feed_mismatch += 1
            rejected.append({"index": idx, "reason": "FEED_MISMATCH", "feed": bar_feed})
            continue

        bar_sym = str(bar.get("S") or bar.get("symbol") or symbol).strip().upper()
        if bar_sym not in allowed_syms:
            hist_sym_mismatch += 1
            invalid_inst += 1
            rejected.append({"index": idx, "reason": "HISTORICAL_SYMBOL_MISMATCH", "symbol": bar_sym})
            continue

        ts_start, is_missing, is_bad_tz = _parse_raw_ts(bar.get("t"))
        if is_missing:
            missing_ts += 1
            rejected.append({"index": idx, "reason": "MISSING_TIMESTAMP"})
            continue
        if is_bad_tz:
            unexpected_tz += 1
            rejected.append({"index": idx, "reason": "UNEXPECTED_TIMEZONE"})
            continue
        if ts_start is None:
            invalid_ts += 1
            rejected.append({"index": idx, "reason": "INVALID_TIMESTAMP"})
            continue
        if strict_window and not (win_start <= ts_start < win_end):
            # belongs to the adjacent chunk (Alpaca's `end` is inclusive): never stored here
            out_of_window += 1
            rejected.append({"index": idx, "reason": "OUT_OF_REQUESTED_WINDOW", "t": ts_start.isoformat()})
            continue

        # Measure original order BEFORE sorting
        if prev_ts is not None and ts_start < prev_ts:
            out_of_order += 1
        prev_ts = ts_start

        if ts_start in seen_ts:
            duplicates += 1
            continue

        o = _parse_dec(bar.get("o"))
        h = _parse_dec(bar.get("h"))
        l = _parse_dec(bar.get("l"))
        c = _parse_dec(bar.get("c"))
        v = _parse_dec(bar.get("v"))
        if o is None or h is None or l is None or c is None or v is None:
            invalid_ohlcv += 1
            rejected.append({"index": idx, "reason": "INVALID_OHLCV_TYPE"})
            continue
        if v < 0:
            negative_vol += 1
            invalid_ohlcv += 1
            rejected.append({"index": idx, "reason": "NEGATIVE_VOLUME"})
            continue
        if o <= 0 or h <= 0 or l <= 0 or c <= 0 or h < l or h < max(o, c) or l > min(o, c):
            impossible_ohlc += 1
            invalid_ohlcv += 1
            rejected.append({"index": idx, "reason": "IMPOSSIBLE_OHLC"})
            continue

        ts_ny = ts_start.astimezone(NY_TZ)
        t_date = ts_ny.date()
        use_req_ver = require_verified_calendar and (t_date.year in calendar.inner.verified_years)
        sess = calendar.classify_session(ts_start, require_verified=use_req_ver)
        if sess == "CLOSED":
            session_viol += 1
            rejected.append({"index": idx, "reason": "SESSION_VIOLATION_CLOSED"})
            continue

        seen_ts.add(ts_start)

        ts_end = ts_start + step
        cal_ver = calendar.version_for_year(t_date.year, require_verified=use_req_ver)
        raw_tc = bar.get("n")
        tc = int(raw_tc) if raw_tc is not None and not isinstance(raw_tc, bool) else None
        is_no_trade = (v == 0) and (tc == 0 or bar.get("no_trade_verified") is True) and (o == h == l == c)
        if is_no_trade:
            valid_no_trade += 1

        normalized.append(
            CanonicalCandle(
                instrument_id=instrument_id,
                market="US",
                asset_class=asset_class,
                segment="US_EQUITY",
                exchange=exchange,
                provider=provider,
                provider_symbol=bar_sym,
                provider_instrument_id=bar_sym,
                timestamp_start_utc=ts_start,
                timestamp_end_utc=ts_end,
                event_time_utc=ts_end,
                received_at_utc=ts_end,
                timeframe=timeframe,
                trading_date=t_date,
                trading_session=sess,
                session_id=f"{cal_meta.calendar_id}_{t_date.isoformat()}",
                calendar_id=cal_meta.calendar_id,
                calendar_version=cal_ver,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=v,
                trade_count=tc,
                provider_feed=feed,
                source_snapshot_id=source_snapshot_id,
                source_record_id=f"{provider}:{bar_sym}:{ts_start.isoformat()}",
                dataset_version=dataset_version,
                adjustment_mode=adjustment_mode,
                retrieval_run_id=retrieval_run_id,
                quality_status="VERIFIED" if cal_meta.verification_status == "VERIFIED" else "PARTIALLY_VERIFIED_CALENDAR",
                quality_flags=("VALID_NO_TRADE",) if is_no_trade else (),
            )
        )

    normalized.sort(key=lambda x: x.timestamp_start_utc)

    req_ver_range = require_verified_calendar and bool(calendar.inner.verified_years)
    expected_ts = expected_us_session_timestamps(
        calendar.inner,
        "5Min" if timeframe == "5m" else "15Min" if timeframe == "15m" else "1Hour",
        requested_start_utc,
        requested_end_utc,
        require_verified=req_ver_range,
    )
    missing_expected = sum(1 for ts in expected_ts if ts not in seen_ts)

    closure_cnt = 0
    early_close_cnt = 0
    cur_d = requested_start_utc.astimezone(NY_TZ).date()
    end_d = requested_end_utc.astimezone(NY_TZ).date()
    while cur_d <= end_d:
        if not calendar.is_trading_day(cur_d, require_verified=req_ver_range):
            closure_cnt += 1
        elif cur_d in calendar.inner.early_closes:
            early_close_cnt += 1
        cur_d += timedelta(days=1)

    report_payload = {
        "schema_version": QUALITY_REPORT_SCHEMA_VERSION,
        "symbol": symbol,
        "instrument_id": instrument_id,
        "provider": provider,
        "feed": feed,
        "calendar_id": cal_meta.calendar_id,
        "calendar_version": cal_meta.calendar_version,
        "calendar_verification_status": cal_meta.verification_status,
        "original_row_count": len(raw_bars),
        "valid_unique_row_count": len(normalized),
        "out_of_order_count": out_of_order,
        "duplicate_count": duplicates,
        "missing_expected_bars": missing_expected,
        "invalid_ohlcv_count": invalid_ohlcv,
        "missing_timestamp_count": missing_ts,
        "invalid_timestamp_count": invalid_ts,
        "impossible_ohlc_count": impossible_ohlc,
        "negative_volume_count": negative_vol,
        "invalid_instrument_count": invalid_inst,
        "unexpected_timezone_count": unexpected_tz,
        "session_violation_count": session_viol,
        "feed_mismatch_count": feed_mismatch,
        "historical_symbol_mismatch_count": hist_sym_mismatch,
        "missing_provider_data_count": missing_expected,
        "valid_no_trade_count": valid_no_trade,
        "exchange_closure_count": closure_cnt,
        "early_close_count": early_close_cnt,
        "incomplete_bucket_count": 0,
    }
    rules_ver = rules_fp = ""
    if strict_window:
        from ..us.config import session_rules_fingerprint, session_rules_version

        rules_ver = session_rules_version(calendar.inner)
        rules_fp = session_rules_fingerprint(calendar.inner)
        report_payload.update(
            {
                "normalization_semantics": normalization_semantics,
                "out_of_window_count": out_of_window,
                "session_rules_version": rules_ver,
                "session_rules_fingerprint": rules_fp,
            }
        )
    sha = hashlib.sha256(json.dumps(report_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    report = QualityReport(
        report_id=f"qr_{symbol}_{sha[:16]}",
        schema_version=QUALITY_REPORT_SCHEMA_VERSION,
        symbol=symbol,
        instrument_id=instrument_id,
        provider=provider,
        feed=feed,
        calendar_id=cal_meta.calendar_id,
        calendar_version=cal_meta.calendar_version,
        calendar_verification_status=cal_meta.verification_status,
        original_row_count=len(raw_bars),
        valid_unique_row_count=len(normalized),
        out_of_order_count=out_of_order,
        duplicate_count=duplicates,
        missing_expected_bars=missing_expected,
        invalid_ohlcv_count=invalid_ohlcv,
        missing_timestamp_count=missing_ts,
        invalid_timestamp_count=invalid_ts,
        impossible_ohlc_count=impossible_ohlc,
        negative_volume_count=negative_vol,
        invalid_instrument_count=invalid_inst,
        unexpected_timezone_count=unexpected_tz,
        session_violation_count=session_viol,
        feed_mismatch_count=feed_mismatch,
        historical_symbol_mismatch_count=hist_sym_mismatch,
        missing_provider_data_count=missing_expected,
        valid_no_trade_count=valid_no_trade,
        exchange_closure_count=closure_cnt,
        early_close_count=early_close_cnt,
        incomplete_bucket_count=0,
        report_sha256=sha,
        out_of_window_count=out_of_window,
        normalization_semantics=normalization_semantics,
        session_rules_version=rules_ver,
        session_rules_fingerprint=rules_fp,
    )
    return report, tuple(normalized), tuple(rejected)
