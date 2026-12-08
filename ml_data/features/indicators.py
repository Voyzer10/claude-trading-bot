"""Point-in-time technical, SMC/structure, liquidity, volatility, and MTF indicators (zero look-ahead)."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..calendars.base import ExchangeCalendar
from ..calendars.us_equity import USEquityCalendarAdapter
from ..storage.canonical_schema import CanonicalCandle

FEATURE_SCHEMA_VERSION = "1.0.0"
FEATURE_MASK_CONTRACT_VERSION = "2.0.0"
_UTC = timezone.utc

FEATURE_NAMES: Tuple[str, ...] = (
    "ret_1",
    "ret_3",
    "ret_6",
    "ret_12",
    "hl_range_pct",
    "body_ratio",
    "upper_wick_ratio",
    "lower_wick_ratio",
    "close_pos_in_bar",
    "rel_volume_20",
    "vol_delta_ratio",
    "vwap_dev",
    "atr_14_pct",
    "realized_vol_12",
    "bb_zscore_20",
    "bb_bandwidth_20",
    "ema_9_21_spread",
    "ema_21_50_spread",
    "rsi_14",
    "macd_hist",
    "smc_bos_choch",
    "smc_liq_sweep",
    "smc_fvg",
    "mtf_15m_ret_1",
    "mtf_15m_ema_spread",
    "mtf_1h_ret_1",
    "mtf_1h_ema_spread",
)

_SPLIT_ACTION_TYPES = frozenset({"SPLIT", "FORWARD_SPLIT", "REVERSE_SPLIT"})
_CONFIRMED_CA_STATUSES = frozenset({"PROCESSED", "FINALIZED", "CONFIRMED", "UPDATED", "UNSPECIFIED"})
_UNRESOLVED_CA_ACTION_TYPES = frozenset({
    "SPIN_OFF",
    "UNIT_SPLIT",
    "CASH_MERGER",
    "STOCK_MERGER",
    "STOCK_AND_CASH_MERGER",
    "MERGER",
    "REDEMPTION",
    "WORTHLESS_REMOVAL",
    "RIGHTS_DISTRIBUTION",
    "DELISTING",
    "STOCK_DIVIDEND",
})
_CA_RESTRICTED_QUALITY_FLAGS = frozenset({
    "UNRESOLVED_CORPORATE_ACTION",
    "ADJUSTMENT_RESTRICTED",
    "UNSUPPORTED_CA_PERIOD",
    "CA_EVENT_COVERAGE_UNVERIFIED",
})

# Explicit feature-state policy contract covering all 27 features.
FEATURE_STATE_POLICIES: Dict[str, Dict[str, Any]] = {
    "ret_1": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 2,
        "warmup_bars": 2,
        "causal_timestamp": "timestamp_end_utc",
    },
    "ret_3": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 4,
        "warmup_bars": 4,
        "causal_timestamp": "timestamp_end_utc",
    },
    "ret_6": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 7,
        "warmup_bars": 7,
        "causal_timestamp": "timestamp_end_utc",
    },
    "ret_12": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 13,
        "warmup_bars": 13,
        "causal_timestamp": "timestamp_end_utc",
    },
    "hl_range_pct": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": False,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 1,
        "warmup_bars": 1,
        "causal_timestamp": "timestamp_end_utc",
    },
    "body_ratio": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": False,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 1,
        "warmup_bars": 1,
        "causal_timestamp": "timestamp_end_utc",
    },
    "upper_wick_ratio": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": False,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 1,
        "warmup_bars": 1,
        "causal_timestamp": "timestamp_end_utc",
    },
    "lower_wick_ratio": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": False,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 1,
        "warmup_bars": 1,
        "causal_timestamp": "timestamp_end_utc",
    },
    "close_pos_in_bar": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": False,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 1,
        "warmup_bars": 1,
        "causal_timestamp": "timestamp_end_utc",
    },
    "rel_volume_20": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 20,
        "warmup_bars": 20,
        "causal_timestamp": "timestamp_end_utc",
    },
    "vol_delta_ratio": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 20,
        "warmup_bars": 20,
        "causal_timestamp": "timestamp_end_utc",
    },
    "vwap_dev": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 78,
        "warmup_bars": 1,
        "causal_timestamp": "timestamp_end_utc",
    },
    "atr_14_pct": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "overnight_tr_guarded": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 14,
        "warmup_bars": 14,
        "causal_timestamp": "timestamp_end_utc",
    },
    "realized_vol_12": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 13,
        "warmup_bars": 13,
        "causal_timestamp": "timestamp_end_utc",
    },
    "bb_zscore_20": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 20,
        "warmup_bars": 20,
        "causal_timestamp": "timestamp_end_utc",
    },
    "bb_bandwidth_20": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 20,
        "warmup_bars": 20,
        "causal_timestamp": "timestamp_end_utc",
    },
    "ema_9_21_spread": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 21,
        "warmup_bars": 21,
        "causal_timestamp": "timestamp_end_utc",
    },
    "ema_21_50_spread": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 50,
        "warmup_bars": 50,
        "causal_timestamp": "timestamp_end_utc",
    },
    "rsi_14": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "overnight_delta_guarded": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 15,
        "warmup_bars": 15,
        "causal_timestamp": "timestamp_end_utc",
    },
    "macd_hist": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 34,
        "warmup_bars": 34,
        "causal_timestamp": "timestamp_end_utc",
    },
    "smc_bos_choch": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 5,
        "warmup_bars": 5,
        "causal_timestamp": "timestamp_end_utc",
    },
    "smc_liq_sweep": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 5,
        "warmup_bars": 5,
        "causal_timestamp": "timestamp_end_utc",
    },
    "smc_fvg": {
        "classification": "SESSION_LOCAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": False,
        "crosses_missing_gap": False,
        "input_bars": "5m_REGULAR",
        "allowed_window_bars": 3,
        "warmup_bars": 3,
        "causal_timestamp": "timestamp_end_utc",
    },
    "mtf_15m_ret_1": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "15m_REGULAR_CLOSED",
        "allowed_window_bars": 2,
        "warmup_bars": 2,
        "causal_timestamp": "timestamp_end_utc",
    },
    "mtf_15m_ema_spread": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "15m_REGULAR_CLOSED",
        "allowed_window_bars": 13,
        "warmup_bars": 13,
        "causal_timestamp": "timestamp_end_utc",
    },
    "mtf_1h_ret_1": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "1h_REGULAR_CLOSED",
        "allowed_window_bars": 2,
        "warmup_bars": 2,
        "causal_timestamp": "timestamp_end_utc",
    },
    "mtf_1h_ema_spread": {
        "classification": "REGULAR_SESSION_HISTORICAL",
        "symbol_reset": True,
        "corporate_action_reset": True,
        "crosses_session": True,
        "crosses_missing_gap": True,
        "input_bars": "1h_REGULAR_CLOSED",
        "allowed_window_bars": 13,
        "warmup_bars": 13,
        "causal_timestamp": "timestamp_end_utc",
    },
}

_CORE_5M_FEATURES: Tuple[str, ...] = tuple(
    n for n in FEATURE_NAMES if not n.startswith("mtf_")
)


@dataclass(frozen=True)
class FeatureComputationRow:
    """Computed feature vector with explicit validity mask and null preservation (no silent zero fill)."""

    values: Dict[str, Optional[Decimal]]
    valid_mask: Dict[str, bool]
    warmup_valid: bool
    all_features_valid: bool
    invalid_reasons: Tuple[str, ...]
    session_id: str
    trading_date: date
    is_session_first_bar: bool
    is_session_last_bar: bool
    ca_reset_applied: bool
    unresolved_ca_blocked: bool


_US_CAL_CACHE: Dict[str, USEquityCalendarAdapter] = {}


def _resolve_us_calendar(c: CanonicalCandle, calendar: Optional[ExchangeCalendar]) -> Optional[ExchangeCalendar]:
    if calendar is not None:
        return calendar
    if c.segment == "US_EQUITY" or c.market == "US":
        cal_id = None
        for raw_tok in (c.calendar_id, c.exchange):
            token = (raw_tok or "").strip().upper()
            if token in ("XNAS", "NASDAQ"):
                cal_id = "XNAS"
                break
            if token in ("XNYS", "NYSE"):
                cal_id = "XNYS"
                break
        if cal_id is None:
            return None
        if cal_id not in _US_CAL_CACHE:
            _US_CAL_CACHE[cal_id] = USEquityCalendarAdapter(calendar_id=cal_id)
        return _US_CAL_CACHE[cal_id]
    return None


def is_eligible_regular_candle(
    c: CanonicalCandle,
    *,
    calendar: Optional[ExchangeCalendar] = None,
    verify_calendar: bool = True,
) -> bool:
    """Return True iff candle is an eligible REGULAR-session bar verified against exchange calendar when applicable."""
    if c.timestamp_start_utc.tzinfo is None or c.timestamp_end_utc.tzinfo is None:
        raise ValueError("Candle timestamps must be timezone-aware UTC")
    if c.timestamp_end_utc <= c.timestamp_start_utc:
        raise ValueError(
            f"Invalid candle timestamp interval for {c.instrument_id}: "
            f"{c.timestamp_start_utc.isoformat()}..{c.timestamp_end_utc.isoformat()}"
        )
    if c.trading_session != "REGULAR":
        return False
    if not verify_calendar:
        return True

    cal = _resolve_us_calendar(c, calendar)
    if cal is None:
        return True

    try:
        if not cal.is_trading_day(c.trading_date, require_verified=True):
            return False
        sess = cal.classify_session(c.timestamp_start_utc, require_verified=True)
        if sess != "REGULAR":
            return False
        inner = getattr(cal, "inner", None)
        if inner is not None and hasattr(inner, "session_bounds"):
            bounds = inner.session_bounds(c.trading_date, require_verified=True)
            if bounds is None:
                return False
            open_utc, close_utc = bounds[0].astimezone(_UTC), bounds[1].astimezone(_UTC)
            if c.timestamp_start_utc < open_utc or c.timestamp_end_utc > close_utc:
                return False
    except Exception:
        return False
    return True


def _safe_div(num: float, den: float, default: Optional[float] = None) -> Optional[float]:
    if den == 0.0 or not math.isfinite(den) or not math.isfinite(num):
        return default
    out = num / den
    return out if math.isfinite(out) else default


def _ema_series(values: Sequence[float], period: int) -> List[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [values[0]]
    for i in range(1, len(values)):
        out.append(alpha * values[i] + (1.0 - alpha) * out[-1])
    return out


def _rsi_series_epoch(
    closes: Sequence[float],
    opens: Sequence[float],
    is_new_session_or_gap: Sequence[bool],
    period: int = 14,
) -> List[Optional[float]]:
    """Causal RSI(14) within one CA epoch; replaces cross-session/gap close-to-close delta with intraday close-open."""
    n = len(closes)
    if n == 0:
        return []
    out: List[Optional[float]] = [None] * n
    avg_gain = 0.0
    avg_loss = 0.0
    for i in range(1, n):
        # Guard overnight/gap discontinuity by using intraday bar move on boundary bar
        diff = (closes[i] - opens[i]) if is_new_session_or_gap[i] else (closes[i] - closes[i - 1])
        gain = max(0.0, diff)
        loss = max(0.0, -diff)
        if i <= period:
            avg_gain += gain / period
            avg_loss += loss / period
            if i == period:
                if avg_loss == 0.0:
                    out[i] = 1.0 if avg_gain > 0.0 else 0.5
                else:
                    rs = avg_gain / avg_loss
                    out[i] = 1.0 - (1.0 / (1.0 + rs))
        else:
            avg_gain = ((avg_gain * (period - 1)) + gain) / period
            avg_loss = ((avg_loss * (period - 1)) + loss) / period
            if avg_loss == 0.0:
                out[i] = 1.0 if avg_gain > 0.0 else 0.5
            else:
                rs = avg_gain / avg_loss
                out[i] = 1.0 - (1.0 / (1.0 + rs))
    return out


def _causal_smc_features_epoch(
    highs: Sequence[float],
    lows: Sequence[float],
    opens: Sequence[float],
    closes: Sequence[float],
    sess_contig_len: Sequence[int],
    swing_lag: int = 2,
) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    """Causal BOS/CHoCH, liquidity sweep, and session-local FVG inside one CA epoch."""
    n = len(closes)
    bos_choch: List[Optional[float]] = [None] * n
    liq_sweep: List[Optional[float]] = [None] * n
    fvg: List[Optional[float]] = [None] * n

    last_sh: Optional[float] = None
    last_sl: Optional[float] = None
    trend_dir = 0

    for k in range(n):
        p = k - swing_lag
        if p >= swing_lag:
            is_sh = all(highs[p] > highs[j] for j in range(p - swing_lag, p)) and all(
                highs[p] >= highs[j] for j in range(p + 1, k + 1)
            )
            is_sl = all(lows[p] < lows[j] for j in range(p - swing_lag, p)) and all(
                lows[p] <= lows[j] for j in range(p + 1, k + 1)
            )
            if is_sh:
                last_sh = highs[p]
            if is_sl:
                last_sl = lows[p]

        if k >= 2 * swing_lag:
            bos_choch[k] = 0.0
            liq_sweep[k] = 0.0
            if last_sh is not None and closes[k] > last_sh:
                bos_choch[k] = 2.0 if trend_dir == -1 else 1.0
                trend_dir = 1
            elif last_sl is not None and closes[k] < last_sl:
                bos_choch[k] = -2.0 if trend_dir == 1 else -1.0
                trend_dir = -1

            if last_sh is not None and highs[k] > last_sh and closes[k] < last_sh:
                liq_sweep[k] = -1.0
            elif last_sl is not None and lows[k] < last_sl and closes[k] > last_sl:
                liq_sweep[k] = 1.0

        # FVG is strictly intraday contiguous (must never jump an overnight close or intra-session missing gap)
        if sess_contig_len[k] >= 3:
            fvg[k] = 0.0
            if lows[k] > highs[k - 2] and closes[k - 1] > opens[k - 1]:
                fvg[k] = _safe_div(lows[k] - highs[k - 2], closes[k], 0.0)
            elif highs[k] < lows[k - 2] and closes[k - 1] < opens[k - 1]:
                val = _safe_div(lows[k - 2] - highs[k], closes[k], 0.0)
                fvg[k] = -val if val is not None else None

    return bos_choch, liq_sweep, fvg


def _parse_ex_date(ev: Any) -> Optional[date]:
    if isinstance(ev, Mapping):
        raw_d = ev.get("ex_date")
        if raw_d:
            return date.fromisoformat(str(raw_d))
        eff = ev.get("effective_ts_utc")
        if eff:
            return datetime.fromisoformat(str(eff).replace("Z", "+00:00")).date()
        return None
    raw_d = getattr(ev, "ex_date", None)
    if raw_d:
        return date.fromisoformat(str(raw_d))
    eff = getattr(ev, "effective_ts_utc", None)
    if isinstance(eff, datetime):
        return eff.astimezone(_UTC).date()
    return None


def _event_action_type_str(ev: Any) -> str:
    at = ev.get("action_type") if isinstance(ev, Mapping) else getattr(ev, "action_type", "")
    return str(getattr(at, "value", at) or "").strip().upper()


def _event_instrument_id(ev: Any) -> Optional[str]:
    return ev.get("instrument_id") if isinstance(ev, Mapping) else getattr(ev, "instrument_id", None)


def _event_is_pit_visible(ev: Any, *, bar_end: datetime, bar_date: date) -> bool:
    """Enforce zero future corporate-action leakage relative to bar close."""
    status = ev.get("event_status") if isinstance(ev, Mapping) else getattr(ev, "event_status", "PROCESSED")
    if status and str(status).strip().upper() not in _CONFIRMED_CA_STATUSES:
        return False
    eff = ev.get("effective_ts_utc") if isinstance(ev, Mapping) else getattr(ev, "effective_ts_utc", None)
    if isinstance(eff, str):
        eff = datetime.fromisoformat(eff.replace("Z", "+00:00")).astimezone(_UTC)
    if isinstance(eff, datetime) and eff.astimezone(_UTC) > bar_end:
        return False
    ann = ev.get("announcement_date_utc") if isinstance(ev, Mapping) else getattr(ev, "announcement_date_utc", None)
    if isinstance(ann, str):
        ann = datetime.fromisoformat(ann.replace("Z", "+00:00")).astimezone(_UTC)
    if isinstance(ann, datetime) and ann.astimezone(_UTC) > bar_end:
        return False
    decl = ev.get("declaration_date") if isinstance(ev, Mapping) else getattr(ev, "declaration_date", None)
    if decl and date.fromisoformat(str(decl)) > bar_date:
        return False
    return True


def _split_and_unresolved_for_instrument(
    inst_5m: Sequence[CanonicalCandle],
    *,
    corporate_action_events: Sequence[Any],
    split_reset_dates: Optional[Mapping[str, Sequence[date]]],
    unresolved_ca_dates: Optional[Mapping[str, Sequence[date]]],
) -> Tuple[Set[date], Set[date]]:
    """Determine PIT split ex-dates and unresolved CA dates visible by the corresponding bar timestamps."""
    if not inst_5m:
        return set(), set()
    iid = inst_5m[0].instrument_id
    by_date_end: Dict[date, datetime] = {}
    for c in inst_5m:
        cur = by_date_end.get(c.trading_date)
        if cur is None or c.timestamp_end_utc > cur:
            by_date_end[c.trading_date] = c.timestamp_end_utc

    splits: Set[date] = set((split_reset_dates or {}).get(iid, ()))
    unresolved: Set[date] = set((unresolved_ca_dates or {}).get(iid, ()))

    for ev in corporate_action_events:
        if _event_instrument_id(ev) != iid:
            continue
        ex_d = _parse_ex_date(ev)
        if ex_d is None or ex_d not in by_date_end:
            continue
        if not _event_is_pit_visible(ev, bar_end=by_date_end[ex_d], bar_date=ex_d):
            continue
        at = _event_action_type_str(ev)
        ver = str(ev.get("verification_status") if isinstance(ev, Mapping) else getattr(ev, "verification_status", "VERIFIED")).upper()
        if ver != "VERIFIED" or at in _UNRESOLVED_CA_ACTION_TYPES:
            unresolved.add(ex_d)
        elif at in _SPLIT_ACTION_TYPES:
            splits.add(ex_d)
    return splits, unresolved


def _mtf_context_arrays_with_epochs(
    candles_5m: Sequence[CanonicalCandle],
    ctx_candles: Sequence[CanonicalCandle],
    ca_epoch_per_5m: Sequence[int],
    ca_epoch_start_date: Sequence[date],
    *,
    expected_instrument_id: str,
    calendar: Optional[ExchangeCalendar],
    verify_calendar: bool,
    filter_regular_only: bool,
) -> Tuple[List[Optional[float]], List[Optional[float]]]:
    """Align closed REGULAR higher-timeframe context bars cleanly across symbols & split-reset epochs."""
    n = len(candles_5m)
    if n == 0 or not ctx_candles:
        return [None] * n, [None] * n

    scoped_ctx: List[CanonicalCandle] = []
    seen_ctx_end = set()
    for c in ctx_candles:
        if c.instrument_id != expected_instrument_id:
            continue
        if filter_regular_only and not is_eligible_regular_candle(c, calendar=calendar, verify_calendar=verify_calendar):
            continue
        elif not filter_regular_only and c.trading_session == "CLOSED":
            continue
        if c.timestamp_end_utc in seen_ctx_end:
            raise ValueError(
                f"Duplicate MTF context candle for {expected_instrument_id} ending at {c.timestamp_end_utc.isoformat()}"
            )
        seen_ctx_end.add(c.timestamp_end_utc)
        scoped_ctx.append(c)

    if not scoped_ctx:
        return [None] * n, [None] * n

    ordered_ctx = sorted(scoped_ctx, key=lambda c: c.timestamp_end_utc)
    # Partition MTF bars across CA split epochs matching the 5m CA split dates
    split_dates = sorted({d for idx, d in enumerate(ca_epoch_start_date) if idx > 0})

    def _epoch_of_date(d: date) -> int:
        ep = 0
        for sd in split_dates:
            if d >= sd:
                ep += 1
        return ep

    ctx_closes_by_ep: Dict[int, List[float]] = {}
    ctx_ep_pos: List[Tuple[int, int]] = []
    for c in ordered_ctx:
        ep = _epoch_of_date(c.trading_date)
        arr = ctx_closes_by_ep.setdefault(ep, [])
        pos = len(arr)
        arr.append(float(c.close))
        ctx_ep_pos.append((ep, pos))

    ema5_by_ep = {ep: _ema_series(arr, 5) for ep, arr in ctx_closes_by_ep.items()}
    ema13_by_ep = {ep: _ema_series(arr, 13) for ep, arr in ctx_closes_by_ep.items()}

    ret_out: List[Optional[float]] = [None] * n
    spread_out: List[Optional[float]] = [None] * n
    j = -1
    for i, c5 in enumerate(candles_5m):
        if c5.instrument_id != expected_instrument_id:
            raise ValueError(f"Cross-instrument candle {c5.instrument_id!r} passed for {expected_instrument_id!r}")
        while j + 1 < len(ordered_ctx) and ordered_ctx[j + 1].timestamp_end_utc <= c5.timestamp_end_utc:
            j += 1
        if j >= 0:
            ctx_ep, pos = ctx_ep_pos[j]
            cur_ep = ca_epoch_per_5m[i]
            if ctx_ep == cur_ep:
                ep_closes = ctx_closes_by_ep[cur_ep]
                if pos >= 1:
                    ret_out[i] = _safe_div(ep_closes[pos] - ep_closes[pos - 1], ep_closes[pos - 1])
                if pos >= 12:
                    spread_out[i] = _safe_div(ema5_by_ep[cur_ep][pos] - ema13_by_ep[cur_ep][pos], ep_closes[pos])
    return ret_out, spread_out


def _dec8(val: Optional[float]) -> Optional[Decimal]:
    if val is None or not math.isfinite(val):
        return None
    return Decimal(f"{val:.8f}")


def _compute_single_instrument_feature_rows(
    ordered: Sequence[CanonicalCandle],
    *,
    candles_15m: Sequence[CanonicalCandle],
    candles_1h: Sequence[CanonicalCandle],
    calendar: Optional[ExchangeCalendar],
    verify_calendar: bool,
    filter_regular_only: bool,
    corporate_action_events: Sequence[Any],
    split_reset_dates: Optional[Mapping[str, Sequence[date]]],
    unresolved_ca_dates: Optional[Mapping[str, Sequence[date]]],
    adjustment_restricted_instruments: Sequence[str],
    fail_closed_unresolved_ca: bool,
) -> List[FeatureComputationRow]:
    """Compute strictly isolated causal FeatureComputationRows for one symbol."""
    n = len(ordered)
    inst_id = ordered[0].instrument_id

    seen_ts = set()
    for c in ordered:
        if c.instrument_id != inst_id:
            raise ValueError(f"Mixed instrument_id {c.instrument_id!r} inside single-instrument batch {inst_id!r}")
        if c.timestamp_start_utc in seen_ts:
            raise ValueError(f"Duplicate 5m timestamp for {inst_id!r}: {c.timestamp_start_utc.isoformat()}")
        seen_ts.add(c.timestamp_start_utc)

    split_dates, unres_dates = _split_and_unresolved_for_instrument(
        ordered,
        corporate_action_events=corporate_action_events,
        split_reset_dates=split_reset_dates,
        unresolved_ca_dates=unresolved_ca_dates,
    )
    inst_adj_restricted = inst_id in set(adjustment_restricted_instruments)

    # Compute contiguous session, missing-gap, and CA-epoch boundaries
    ca_epoch_per_bar: List[int] = [0] * n
    ca_epoch_start_date: List[date] = [ordered[0].trading_date]
    sess_contig_len: List[int] = [0] * n
    is_sess_first: List[bool] = [False] * n
    is_sess_last: List[bool] = [False] * n
    is_boundary_or_gap: List[bool] = [True] * n
    ca_reset_bar: List[bool] = [False] * n
    unresolved_blocked_bar: List[bool] = [False] * n

    cur_epoch = 0
    seen_splits: Set[date] = set()
    for i, c in enumerate(ordered):
        new_sess = i == 0 or (c.trading_date, c.trading_session, c.session_id) != (
            ordered[i - 1].trading_date,
            ordered[i - 1].trading_session,
            ordered[i - 1].session_id,
        )
        is_sess_first[i] = new_sess
        if i > 0 and new_sess:
            is_sess_last[i - 1] = True
        if i == n - 1:
            is_sess_last[i] = True

        if c.trading_date in split_dates and c.trading_date not in seen_splits:
            seen_splits.add(c.trading_date)
            if i > 0:
                cur_epoch += 1
                ca_epoch_start_date.append(c.trading_date)
            ca_reset_bar[i] = True

        ca_epoch_per_bar[i] = cur_epoch

        gap = (not new_sess) and (i > 0) and (c.timestamp_start_utc != ordered[i - 1].timestamp_end_utc)
        ca_split_now = (i > 0) and (ca_epoch_per_bar[i] != ca_epoch_per_bar[i - 1])
        is_boundary_or_gap[i] = new_sess or gap or ca_split_now
        if new_sess or gap or ca_split_now:
            sess_contig_len[i] = 1
        else:
            sess_contig_len[i] = sess_contig_len[i - 1] + 1

        qflags = set(c.quality_flags or ())
        has_flag_block = bool(qflags & _CA_RESTRICTED_QUALITY_FLAGS)
        mode_block = inst_adj_restricted and str(c.adjustment_mode).upper() == "FULLY_ADJUSTED"
        unres_hit = c.trading_date in unres_dates or has_flag_block or mode_block
        unresolved_blocked_bar[i] = bool(unres_hit and fail_closed_unresolved_ca)

    # Split candles by CA epoch so EMA/RSI/ATR/BB/Volume/SMC never leak pre-split RAW prices post-split
    epoch_indices: Dict[int, List[int]] = {}
    for i, ep in enumerate(ca_epoch_per_bar):
        epoch_indices.setdefault(ep, []).append(i)

    raw_float_rows: List[Dict[str, Optional[float]]] = [{k: None for k in FEATURE_NAMES} for _ in range(n)]

    for ep, idxs in sorted(epoch_indices.items()):
        m = len(idxs)
        opens = [float(ordered[idx].open) for idx in idxs]
        highs = [float(ordered[idx].high) for idx in idxs]
        lows = [float(ordered[idx].low) for idx in idxs]
        closes = [float(ordered[idx].close) for idx in idxs]
        vols = [float(ordered[idx].volume) for idx in idxs]
        boundary_flags = [is_boundary_or_gap[idx] for idx in idxs]
        contig_ep = [sess_contig_len[idx] for idx in idxs]

        ema9 = _ema_series(closes, 9)
        ema21 = _ema_series(closes, 21)
        ema50 = _ema_series(closes, 50)
        ema12 = _ema_series(closes, 12)
        ema26 = _ema_series(closes, 26)
        macd_line = [ema12[j] - ema26[j] for j in range(m)]
        macd_sig = _ema_series(macd_line, 9)
        rsi14 = _rsi_series_epoch(closes, opens, boundary_flags, 14)
        bos_choch, liq_sweep, fvg = _causal_smc_features_epoch(highs, lows, opens, closes, contig_ep)

        trs: List[float] = []
        for j in range(m):
            if j == 0 or boundary_flags[j]:
                # Never compute overnight/gap |H - prev_close| true range spikes
                trs.append(highs[j] - lows[j])
            else:
                trs.append(max(highs[j] - lows[j], abs(highs[j] - closes[j - 1]), abs(lows[j] - closes[j - 1])))

        # Session VWAP strictly isolated per session & CA epoch
        vwap_arr: List[Optional[float]] = []
        cum_pv = 0.0
        cum_v = 0.0
        prev_vwap_key: Optional[Tuple[object, object, str, str, int]] = None
        for j, idx in enumerate(idxs):
            c = ordered[idx]
            vkey = (c.instrument_id, c.trading_date, c.trading_session, c.session_id, ep)
            if prev_vwap_key is None or vkey != prev_vwap_key:
                cum_pv = 0.0
                cum_v = 0.0
                prev_vwap_key = vkey
            hlc3 = (highs[j] + lows[j] + closes[j]) / 3.0
            cum_pv += hlc3 * vols[j]
            cum_v += vols[j]
            vwap_arr.append(_safe_div(cum_pv, cum_v))

        for j, idx in enumerate(idxs):
            c_px = closes[j]
            o_px = opens[j]
            h_px = highs[j]
            l_px = lows[j]
            rng = max(0.0, h_px - l_px)
            sc = contig_ep[j]

            row = raw_float_rows[idx]
            # Intra-bar anatomy (zero range flat bars safely yield exact 0.0 / 0.5)
            row["hl_range_pct"] = _safe_div(rng, c_px)
            row["body_ratio"] = _safe_div(c_px - o_px, rng, 0.0 if c_px > 0 else None)
            row["upper_wick_ratio"] = _safe_div(h_px - max(o_px, c_px), rng, 0.0 if c_px > 0 else None)
            row["lower_wick_ratio"] = _safe_div(min(o_px, c_px) - l_px, rng, 0.0 if c_px > 0 else None)
            row["close_pos_in_bar"] = _safe_div(c_px - l_px, rng, 0.5 if c_px > 0 else None)

            # Session-local returns & volatility (never cross session or intra-session missing gap)
            row["ret_1"] = _safe_div(c_px - closes[j - 1], closes[j - 1]) if sc >= 2 else None
            row["ret_3"] = _safe_div(c_px - closes[j - 3], closes[j - 3]) if sc >= 4 else None
            row["ret_6"] = _safe_div(c_px - closes[j - 6], closes[j - 6]) if sc >= 7 else None
            row["ret_12"] = _safe_div(c_px - closes[j - 12], closes[j - 12]) if sc >= 13 else None

            if sc >= 13:
                r_win = [
                    r
                    for k2 in range(j - 11, j + 1)
                    if (r := _safe_div(closes[k2] - closes[k2 - 1], closes[k2 - 1])) is not None
                ]
                if len(r_win) == 12:
                    rm = sum(r_win) / 12.0
                    row["realized_vol_12"] = math.sqrt(sum((x - rm) ** 2 for x in r_win) / 12.0)

            vp = vwap_arr[j]
            row["vwap_dev"] = _safe_div(c_px - vp, vp) if vp is not None else None

            # Regular-session historical indicators within CA epoch (with exact warmup requirements)
            if j >= 19:
                v_win = vols[j - 19 : j + 1]
                v_mean = sum(v_win) / 20.0
                row["rel_volume_20"] = _safe_div(vols[j], v_mean)
                row["vol_delta_ratio"] = _safe_div((c_px - o_px) * vols[j], max(1.0, v_mean * c_px)) if v_mean > 0 else None

                bb_win = closes[j - 19 : j + 1]
                bb_mean = sum(bb_win) / 20.0
                bb_std = math.sqrt(sum((x - bb_mean) ** 2 for x in bb_win) / 20.0)
                row["bb_zscore_20"] = _safe_div(c_px - bb_mean, bb_std, 0.0 if bb_mean > 0 else None)
                row["bb_bandwidth_20"] = _safe_div(4.0 * bb_std, bb_mean)

            if j >= 13:
                atr_val = sum(trs[j - 13 : j + 1]) / 14.0
                row["atr_14_pct"] = _safe_div(atr_val, c_px)

            if j >= 20:
                row["ema_9_21_spread"] = _safe_div(ema9[j] - ema21[j], c_px)
            if j >= 49:
                row["ema_21_50_spread"] = _safe_div(ema21[j] - ema50[j], c_px)
            if j >= 33:
                row["macd_hist"] = _safe_div(macd_line[j] - macd_sig[j], c_px)

            row["rsi_14"] = rsi14[j]
            row["smc_bos_choch"] = bos_choch[j]
            row["smc_liq_sweep"] = liq_sweep[j]
            row["smc_fvg"] = fvg[j]

    mtf15_ret, mtf15_sp = _mtf_context_arrays_with_epochs(
        ordered,
        candles_15m,
        ca_epoch_per_bar,
        ca_epoch_start_date,
        expected_instrument_id=inst_id,
        calendar=calendar,
        verify_calendar=verify_calendar,
        filter_regular_only=filter_regular_only,
    )
    mtf1h_ret, mtf1h_sp = _mtf_context_arrays_with_epochs(
        ordered,
        candles_1h,
        ca_epoch_per_bar,
        ca_epoch_start_date,
        expected_instrument_id=inst_id,
        calendar=calendar,
        verify_calendar=verify_calendar,
        filter_regular_only=filter_regular_only,
    )

    out_rows: List[FeatureComputationRow] = []
    for i, c in enumerate(ordered):
        raw = raw_float_rows[i]
        raw["mtf_15m_ret_1"] = mtf15_ret[i]
        raw["mtf_15m_ema_spread"] = mtf15_sp[i]
        raw["mtf_1h_ret_1"] = mtf1h_ret[i]
        raw["mtf_1h_ema_spread"] = mtf1h_sp[i]

        dec_map: Dict[str, Optional[Decimal]] = {}
        mask_map: Dict[str, bool] = {}
        reasons: List[str] = []

        if unresolved_blocked_bar[i]:
            for name in FEATURE_NAMES:
                dec_map[name] = None
                mask_map[name] = False
            reasons.append("UNRESOLVED_CORPORATE_ACTION")
        else:
            if ca_reset_bar[i]:
                reasons.append("CA_SPLIT_RESET")
            if is_boundary_or_gap[i] and not is_sess_first[i] and not ca_reset_bar[i]:
                reasons.append("INTRA_SESSION_MISSING_BAR")
            for name in FEATURE_NAMES:
                d_val = _dec8(raw[name])
                if d_val is None:
                    dec_map[name] = None
                    mask_map[name] = False
                    if name.startswith("mtf_"):
                        reasons.append(f"MTF_CONTEXT_MISSING:{name}")
                    else:
                        reasons.append(f"WARMUP_INCOMPLETE:{name}")
                else:
                    dec_map[name] = d_val
                    mask_map[name] = True

        warmup_ok = (not unresolved_blocked_bar[i]) and all(mask_map[n] for n in _CORE_5M_FEATURES)
        all_ok = (not unresolved_blocked_bar[i]) and all(mask_map[n] for n in FEATURE_NAMES)
        out_rows.append(
            FeatureComputationRow(
                values=dec_map,
                valid_mask=mask_map,
                warmup_valid=warmup_ok,
                all_features_valid=all_ok,
                invalid_reasons=tuple(dict.fromkeys(reasons)),
                session_id=c.session_id,
                trading_date=c.trading_date,
                is_session_first_bar=is_sess_first[i],
                is_session_last_bar=is_sess_last[i],
                ca_reset_applied=ca_reset_bar[i],
                unresolved_ca_blocked=unresolved_blocked_bar[i],
            )
        )
    return out_rows


def compute_point_in_time_feature_rows(
    candles_5m: Sequence[CanonicalCandle],
    *,
    candles_15m: Sequence[CanonicalCandle] = (),
    candles_1h: Sequence[CanonicalCandle] = (),
    calendar: Optional[ExchangeCalendar] = None,
    verify_calendar: bool = True,
    filter_regular_only: bool = True,
    corporate_action_events: Sequence[Any] = (),
    split_reset_dates: Optional[Mapping[str, Sequence[date]]] = None,
    unresolved_ca_dates: Optional[Mapping[str, Sequence[date]]] = None,
    adjustment_restricted_instruments: Sequence[str] = (),
    fail_closed_unresolved_ca: bool = True,
) -> List[Tuple[CanonicalCandle, FeatureComputationRow]]:
    """Compute eligible ordered `(CanonicalCandle, FeatureComputationRow)` pairs with explicit validity masks and nulls."""
    if not candles_5m:
        return []

    eligible_5m: List[CanonicalCandle] = []
    for c in candles_5m:
        if filter_regular_only:
            if not is_eligible_regular_candle(c, calendar=calendar, verify_calendar=verify_calendar):
                continue
        else:
            if c.timestamp_start_utc.tzinfo is None or c.timestamp_end_utc.tzinfo is None:
                raise ValueError("Candle timestamps must be timezone-aware UTC")
            if c.timestamp_end_utc <= c.timestamp_start_utc:
                raise ValueError("Candle timestamp_end_utc must exceed timestamp_start_utc")
            if c.trading_session == "CLOSED":
                continue
        eligible_5m.append(c)

    if not eligible_5m:
        return []

    by_inst_5m: Dict[str, List[CanonicalCandle]] = {}
    for c in eligible_5m:
        by_inst_5m.setdefault(c.instrument_id, []).append(c)

    by_inst_15m: Dict[str, List[CanonicalCandle]] = {}
    for c in candles_15m:
        by_inst_15m.setdefault(c.instrument_id, []).append(c)

    by_inst_1h: Dict[str, List[CanonicalCandle]] = {}
    for c in candles_1h:
        by_inst_1h.setdefault(c.instrument_id, []).append(c)

    row_by_key: Dict[Tuple[str, object], FeatureComputationRow] = {}
    for iid in sorted(by_inst_5m.keys()):
        inst_5m = sorted(by_inst_5m[iid], key=lambda c: c.timestamp_start_utc)
        inst_rows = _compute_single_instrument_feature_rows(
            inst_5m,
            candles_15m=by_inst_15m.get(iid, ()),
            candles_1h=by_inst_1h.get(iid, ()),
            calendar=calendar,
            verify_calendar=verify_calendar,
            filter_regular_only=filter_regular_only,
            corporate_action_events=corporate_action_events,
            split_reset_dates=split_reset_dates,
            unresolved_ca_dates=unresolved_ca_dates,
            adjustment_restricted_instruments=adjustment_restricted_instruments,
            fail_closed_unresolved_ca=fail_closed_unresolved_ca,
        )
        for c, row in zip(inst_5m, inst_rows):
            row_by_key[(c.instrument_id, c.timestamp_start_utc)] = row

    ordered_all = sorted(eligible_5m, key=lambda c: (c.timestamp_start_utc, c.instrument_id))
    return [(c, row_by_key[(c.instrument_id, c.timestamp_start_utc)]) for c in ordered_all]


def compute_point_in_time_feature_matrix(
    candles_5m: Sequence[CanonicalCandle],
    *,
    candles_15m: Sequence[CanonicalCandle] = (),
    candles_1h: Sequence[CanonicalCandle] = (),
    calendar: Optional[ExchangeCalendar] = None,
    verify_calendar: bool = True,
    filter_regular_only: bool = True,
    corporate_action_events: Sequence[Any] = (),
    split_reset_dates: Optional[Mapping[str, Sequence[date]]] = None,
    unresolved_ca_dates: Optional[Mapping[str, Sequence[date]]] = None,
    adjustment_restricted_instruments: Sequence[str] = (),
    fail_closed_unresolved_ca: bool = True,
) -> List[Dict[str, Optional[Decimal]]]:
    """Compute deterministic causal feature dicts (None for invalid/warmup entries; never silent zero fill)."""
    pairs = compute_point_in_time_feature_rows(
        candles_5m,
        candles_15m=candles_15m,
        candles_1h=candles_1h,
        calendar=calendar,
        verify_calendar=verify_calendar,
        filter_regular_only=filter_regular_only,
        corporate_action_events=corporate_action_events,
        split_reset_dates=split_reset_dates,
        unresolved_ca_dates=unresolved_ca_dates,
        adjustment_restricted_instruments=adjustment_restricted_instruments,
        fail_closed_unresolved_ca=fail_closed_unresolved_ca,
    )
    return [row.values for _, row in pairs]
