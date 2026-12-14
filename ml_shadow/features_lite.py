"""Zero-dependency pure-Python computation of the 23 core 5m causal features matching ml_data.features.indicators."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .config import CORE_23_FEATURES

NY_TZ = ZoneInfo("America/New_York")
UTC_TZ = timezone.utc


def _observed_fixed_holiday(year: int, month: int, day: int) -> date:
    d = date(year, month, day)
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _easter_sunday(year: int) -> date:
    # Anonymous Gregorian Easter algorithm (pure integer stdlib)
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _nyse_holidays(year: int) -> set[date]:
    holidays = {
        _observed_fixed_holiday(year, 1, 1),   # New Year's Day
        _nth_weekday(year, 1, 0, 3),           # MLK Jr. Day
        _nth_weekday(year, 2, 0, 3),           # Presidents' Day
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),             # Memorial Day
        _observed_fixed_holiday(year, 7, 4),   # Independence Day
        _nth_weekday(year, 9, 0, 1),           # Labor Day
        _nth_weekday(year, 11, 3, 4),          # Thanksgiving
        _observed_fixed_holiday(year, 12, 25), # Christmas Day
    }
    if year >= 2022:
        holidays.add(_observed_fixed_holiday(year, 6, 19))  # Juneteenth
    return holidays


def _nyse_early_closes(year: int) -> set[date]:
    early = set()
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    early.add(thanksgiving + timedelta(days=1))  # Day after Thanksgiving
    jul3 = date(year, 7, 3)
    if jul3.weekday() < 5 and jul3 not in _nyse_holidays(year):
        early.add(jul3)
    dec24 = date(year, 12, 24)
    if dec24.weekday() < 5 and dec24 not in _nyse_holidays(year):
        early.add(dec24)
    return early


class LiteUSCalendar:
    """Zero-dependency pure-stdlib NYSE/NASDAQ regular-session calendar (09:30-16:00 ET)."""

    def is_trading_day(self, day: date, *, require_verified: bool = False) -> bool:
        if day.weekday() >= 5:
            return False
        return day not in _nyse_holidays(day.year)

    def regular_bounds(self, day: date) -> Optional[Tuple[datetime, datetime]]:
        if not self.is_trading_day(day):
            return None
        close_t = dt_time(13, 0) if day in _nyse_early_closes(day.year) else dt_time(16, 0)
        return (
            datetime.combine(day, dt_time(9, 30), tzinfo=NY_TZ),
            datetime.combine(day, close_t, tzinfo=NY_TZ),
        )

    def classify_session(self, ts: datetime, *, require_verified: bool = False) -> str:
        ny_dt = ts.astimezone(NY_TZ) if ts.tzinfo else ts.replace(tzinfo=NY_TZ)
        bounds = self.regular_bounds(ny_dt.date())
        if bounds is None:
            return "CLOSED"
        reg_open, reg_close = bounds
        if reg_open <= ny_dt < reg_close:
            return "REGULAR"
        if dt_time(4, 0) <= ny_dt.time() < dt_time(9, 30):
            return "PRE_MARKET"
        if reg_close <= ny_dt and ny_dt.time() < dt_time(20, 0):
            return "POST_MARKET"
        return "CLOSED"

    def trade_date_for(self, ts: datetime) -> date:
        ny = ts.astimezone(NY_TZ) if ts.tzinfo else ts.replace(tzinfo=NY_TZ)
        return ny.date()


@dataclass(frozen=True)
class LiteBar:
    """Minimal regular-session 5m bar structure for zero-dependency feature extraction."""

    symbol: str
    timestamp_start_utc: datetime
    timestamp_end_utc: datetime
    trading_date: date
    open: float
    high: float
    low: float
    close: float
    volume: float


def _parse_iso_dt(raw: Any) -> datetime:
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC_TZ)
    return dt.astimezone(UTC_TZ)


def bars_to_lite_bars(
    symbol: str,
    raw_bars: Sequence[Mapping[str, Any]],
    *,
    calendar: LiteUSCalendar,
) -> List[LiteBar]:
    """Filter raw bars to deduplicated, ascending REGULAR-session 5m bars."""
    out: List[LiteBar] = []
    seen: set[datetime] = set()
    for b in sorted(raw_bars, key=lambda x: str(x.get("t") or "")):
        try:
            t_start = _parse_iso_dt(b["t"])
            if t_start in seen:
                continue
            seen.add(t_start)
            t_end = t_start + timedelta(minutes=5)
            if calendar.classify_session(t_start, require_verified=False) != "REGULAR":
                continue
            tdate = calendar.trade_date_for(t_start)
            o = float(b["o"])
            h = float(b["h"])
            l = float(b["l"])
            c = float(b["c"])
            v = float(b.get("v", 0))
            if not (o > 0 and h > 0 and l > 0 and c > 0 and v >= 0):
                continue
            if not all(math.isfinite(x) for x in (o, h, l, c, v)):
                continue
            out.append(
                LiteBar(
                    symbol=symbol,
                    timestamp_start_utc=t_start,
                    timestamp_end_utc=t_end,
                    trading_date=tdate,
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=v,
                )
            )
        except Exception:
            continue
    return out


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


def _rsi_series(
    closes: Sequence[float],
    opens: Sequence[float],
    is_boundary: Sequence[bool],
    period: int = 14,
) -> List[Optional[float]]:
    n = len(closes)
    out: List[Optional[float]] = [None] * n
    avg_gain = 0.0
    avg_loss = 0.0
    for i in range(1, n):
        diff = (closes[i] - opens[i]) if is_boundary[i] else (closes[i] - closes[i - 1])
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


def _smc_series(
    highs: Sequence[float],
    lows: Sequence[float],
    opens: Sequence[float],
    closes: Sequence[float],
    contig: Sequence[int],
    swing_lag: int = 2,
) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    n = len(closes)
    bos: List[Optional[float]] = [None] * n
    liq: List[Optional[float]] = [None] * n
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
            bos[k] = 0.0
            liq[k] = 0.0
            if last_sh is not None and closes[k] > last_sh:
                bos[k] = 2.0 if trend_dir == -1 else 1.0
                trend_dir = 1
            elif last_sl is not None and closes[k] < last_sl:
                bos[k] = -2.0 if trend_dir == 1 else -1.0
                trend_dir = -1
            if last_sh is not None and highs[k] > last_sh and closes[k] < last_sh:
                liq[k] = -1.0
            elif last_sl is not None and lows[k] < last_sl and closes[k] > last_sl:
                liq[k] = 1.0
        if contig[k] >= 3:
            fvg[k] = 0.0
            if lows[k] > highs[k - 2] and closes[k - 1] > opens[k - 1]:
                fvg[k] = _safe_div(lows[k] - highs[k - 2], closes[k], 0.0)
            elif highs[k] < lows[k - 2] and closes[k - 1] < opens[k - 1]:
                val = _safe_div(lows[k - 2] - highs[k], closes[k], 0.0)
                fvg[k] = -val if val is not None else None
    return bos, liq, fvg


def _dec8_float(val: Optional[float]) -> Optional[float]:
    if val is None or not math.isfinite(val):
        return None
    return float(Decimal(f"{val:.8f}"))


def compute_latest_core_23_features(
    bars: Sequence[LiteBar],
) -> Tuple[Optional[LiteBar], Dict[str, float], bool, Tuple[str, ...]]:
    """Compute exact 23 causal 5m features on the latest bar cleanly with explicit rejection reasons."""
    if not bars:
        return None, {}, False, ("MISSING_BAR:no_regular_session_bars",)

    ordered = sorted(bars, key=lambda b: b.timestamp_start_utc)
    n = len(ordered)
    opens = [b.open for b in ordered]
    highs = [b.high for b in ordered]
    lows = [b.low for b in ordered]
    closes = [b.close for b in ordered]
    vols = [b.volume for b in ordered]

    is_sess_first = [False] * n
    is_boundary_or_gap = [True] * n
    contig = [0] * n
    for i, b in enumerate(ordered):
        new_sess = i == 0 or b.trading_date != ordered[i - 1].trading_date
        is_sess_first[i] = new_sess
        gap = (not new_sess) and (i > 0) and (b.timestamp_start_utc != ordered[i - 1].timestamp_end_utc)
        is_boundary_or_gap[i] = new_sess or gap
        contig[i] = 1 if (new_sess or gap) else contig[i - 1] + 1

    ema9 = _ema_series(closes, 9)
    ema21 = _ema_series(closes, 21)
    ema50 = _ema_series(closes, 50)
    ema12 = _ema_series(closes, 12)
    ema26 = _ema_series(closes, 26)
    macd_line = [ema12[j] - ema26[j] for j in range(n)]
    macd_sig = _ema_series(macd_line, 9)
    rsi14 = _rsi_series(closes, opens, is_boundary_or_gap, 14)
    bos_choch, liq_sweep, fvg = _smc_series(highs, lows, opens, closes, contig)

    trs: List[float] = []
    for j in range(n):
        if j == 0 or is_boundary_or_gap[j]:
            trs.append(highs[j] - lows[j])
        else:
            trs.append(max(highs[j] - lows[j], abs(highs[j] - closes[j - 1]), abs(lows[j] - closes[j - 1])))

    # Session VWAP strictly isolated per trading_date
    vwap_last: Optional[float] = None
    cum_pv = 0.0
    cum_v = 0.0
    prev_date: Optional[date] = None
    for j in range(n):
        if prev_date is None or ordered[j].trading_date != prev_date:
            cum_pv = 0.0
            cum_v = 0.0
            prev_date = ordered[j].trading_date
        hlc3 = (highs[j] + lows[j] + closes[j]) / 3.0
        cum_pv += hlc3 * vols[j]
        cum_v += vols[j]
        vwap_last = _safe_div(cum_pv, cum_v)

    j = n - 1
    c_px = closes[j]
    o_px = opens[j]
    h_px = highs[j]
    l_px = lows[j]
    rng = max(0.0, h_px - l_px)
    sc = contig[j]

    raw: Dict[str, Optional[float]] = {k: None for k in CORE_23_FEATURES}
    raw["hl_range_pct"] = _safe_div(rng, c_px)
    raw["body_ratio"] = _safe_div(c_px - o_px, rng, 0.0 if c_px > 0 else None)
    raw["upper_wick_ratio"] = _safe_div(h_px - max(o_px, c_px), rng, 0.0 if c_px > 0 else None)
    raw["lower_wick_ratio"] = _safe_div(min(o_px, c_px) - l_px, rng, 0.0 if c_px > 0 else None)
    raw["close_pos_in_bar"] = _safe_div(c_px - l_px, rng, 0.5 if c_px > 0 else None)

    raw["ret_1"] = _safe_div(c_px - closes[j - 1], closes[j - 1]) if sc >= 2 else None
    raw["ret_3"] = _safe_div(c_px - closes[j - 3], closes[j - 3]) if sc >= 4 else None
    raw["ret_6"] = _safe_div(c_px - closes[j - 6], closes[j - 6]) if sc >= 7 else None
    raw["ret_12"] = _safe_div(c_px - closes[j - 12], closes[j - 12]) if sc >= 13 else None

    if sc >= 13:
        r_win = [
            r
            for k2 in range(j - 11, j + 1)
            if (r := _safe_div(closes[k2] - closes[k2 - 1], closes[k2 - 1])) is not None
        ]
        if len(r_win) == 12:
            rm = sum(r_win) / 12.0
            raw["realized_vol_12"] = math.sqrt(sum((x - rm) ** 2 for x in r_win) / 12.0)

    raw["vwap_dev"] = _safe_div(c_px - vwap_last, vwap_last) if vwap_last is not None else None

    if j >= 19:
        v_win = vols[j - 19 : j + 1]
        v_mean = sum(v_win) / 20.0
        raw["rel_volume_20"] = _safe_div(vols[j], v_mean)
        raw["vol_delta_ratio"] = _safe_div((c_px - o_px) * vols[j], max(1.0, v_mean * c_px)) if v_mean > 0 else None

        bb_win = closes[j - 19 : j + 1]
        bb_mean = sum(bb_win) / 20.0
        bb_std = math.sqrt(sum((x - bb_mean) ** 2 for x in bb_win) / 20.0)
        raw["bb_zscore_20"] = _safe_div(c_px - bb_mean, bb_std, 0.0 if bb_mean > 0 else None)
        raw["bb_bandwidth_20"] = _safe_div(4.0 * bb_std, bb_mean)

    if j >= 13:
        atr_val = sum(trs[j - 13 : j + 1]) / 14.0
        raw["atr_14_pct"] = _safe_div(atr_val, c_px)

    if j >= 20:
        raw["ema_9_21_spread"] = _safe_div(ema9[j] - ema21[j], c_px)
    if j >= 49:
        raw["ema_21_50_spread"] = _safe_div(ema21[j] - ema50[j], c_px)
    if j >= 33:
        raw["macd_hist"] = _safe_div(macd_line[j] - macd_sig[j], c_px)

    raw["rsi_14"] = rsi14[j]
    raw["smc_bos_choch"] = bos_choch[j]
    raw["smc_liq_sweep"] = liq_sweep[j]
    raw["smc_fvg"] = fvg[j]

    reasons: List[str] = []
    if is_boundary_or_gap[j] and not is_sess_first[j]:
        reasons.append("INTRA_SESSION_MISSING_BAR")

    feat_map: Dict[str, float] = {}
    for name in CORE_23_FEATURES:
        val = _dec8_float(raw.get(name))
        if val is None:
            reasons.append(f"WARMUP_INCOMPLETE:{name}")
        else:
            feat_map[name] = val

    ok = len(feat_map) == len(CORE_23_FEATURES)
    return ordered[j], feat_map, ok, tuple(dict.fromkeys(reasons))
