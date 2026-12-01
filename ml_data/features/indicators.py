"""Point-in-time technical, SMC/structure, liquidity, volatility, and MTF indicators (zero look-ahead)."""
from __future__ import annotations

import math
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple

from ..storage.canonical_schema import CanonicalCandle

FEATURE_SCHEMA_VERSION = "1.0.0"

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


def _safe_div(num: float, den: float, default: float = 0.0) -> float:
    return (num / den) if den != 0.0 and math.isfinite(den) else default


def _ema_series(values: Sequence[float], period: int) -> List[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [values[0]]
    for i in range(1, len(values)):
        out.append(alpha * values[i] + (1.0 - alpha) * out[-1])
    return out


def _rsi_series(closes: Sequence[float], period: int = 14) -> List[float]:
    n = len(closes)
    if n == 0:
        return []
    out = [0.5] * n
    avg_gain = 0.0
    avg_loss = 0.0
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        gain = max(0.0, diff)
        loss = max(0.0, -diff)
        if i <= period:
            avg_gain += gain / period
            avg_loss += loss / period
            if i == period:
                rs = _safe_div(avg_gain, avg_loss, 100.0 if avg_gain > 0 else 1.0)
                out[i] = 1.0 - (1.0 / (1.0 + rs)) if avg_loss > 0 else (1.0 if avg_gain > 0 else 0.5)
        else:
            avg_gain = ((avg_gain * (period - 1)) + gain) / period
            avg_loss = ((avg_loss * (period - 1)) + loss) / period
            if avg_loss == 0.0:
                out[i] = 1.0 if avg_gain > 0 else 0.5
            else:
                rs = avg_gain / avg_loss
                out[i] = 1.0 - (1.0 / (1.0 + rs))
    return out


def _causal_smc_features(
    highs: Sequence[float],
    lows: Sequence[float],
    opens: Sequence[float],
    closes: Sequence[float],
    swing_lag: int = 2,
) -> Tuple[List[float], List[float], List[float]]:
    """Compute strictly causal BOS/CHoCH, liquidity sweep, and FVG features at every bar k."""
    n = len(closes)
    bos_choch = [0.0] * n
    liq_sweep = [0.0] * n
    fvg = [0.0] * n

    last_sh: Optional[float] = None
    last_sl: Optional[float] = None
    trend_dir = 0  # +1 bull, -1 bear, 0 neutral

    for k in range(n):
        # Pivot at p = k - swing_lag is confirmed ONLY at k (strictly causal)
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

        # BOS / CHoCH at bar k
        if last_sh is not None and closes[k] > last_sh:
            if trend_dir == -1:
                bos_choch[k] = 2.0  # Bullish CHoCH
            else:
                bos_choch[k] = 1.0  # Bullish BOS
            trend_dir = 1
        elif last_sl is not None and closes[k] < last_sl:
            if trend_dir == 1:
                bos_choch[k] = -2.0  # Bearish CHoCH
            else:
                bos_choch[k] = -1.0  # Bearish BOS
            trend_dir = -1

        # Liquidity sweep at bar k (wick beyond confirmed swing, close back inside)
        if last_sh is not None and highs[k] > last_sh and closes[k] < last_sh:
            liq_sweep[k] = -1.0  # Bearish sweep of buy-side liquidity
        elif last_sl is not None and lows[k] < last_sl and closes[k] > last_sl:
            liq_sweep[k] = 1.0   # Bullish sweep of sell-side liquidity

        # 3-bar Fair Value Gap ending at bar k
        if k >= 2:
            if lows[k] > highs[k - 2] and closes[k - 1] > opens[k - 1]:
                fvg[k] = _safe_div(lows[k] - highs[k - 2], closes[k])
            elif highs[k] < lows[k - 2] and closes[k - 1] < opens[k - 1]:
                fvg[k] = -_safe_div(lows[k - 2] - highs[k], closes[k])

    return bos_choch, liq_sweep, fvg


def _mtf_context_arrays(
    candles_5m: Sequence[CanonicalCandle],
    ctx_candles: Sequence[CanonicalCandle],
    *,
    expected_instrument_id: Optional[str] = None,
) -> Tuple[List[float], List[float]]:
    """Align closed higher-timeframe context bars for a single instrument with zero look-ahead."""
    n = len(candles_5m)
    if not candles_5m or not ctx_candles:
        return [0.0] * n, [0.0] * n

    inst_id = expected_instrument_id or candles_5m[0].instrument_id
    scoped_ctx: List[CanonicalCandle] = []
    seen_ctx_end = set()
    for c in ctx_candles:
        if c.instrument_id != inst_id:
            continue
        if c.trading_session == "CLOSED":
            continue
        if c.timestamp_end_utc in seen_ctx_end:
            raise ValueError(f"Duplicate MTF context candle for {inst_id} ending at {c.timestamp_end_utc.isoformat()}")
        seen_ctx_end.add(c.timestamp_end_utc)
        scoped_ctx.append(c)

    if not scoped_ctx:
        return [0.0] * n, [0.0] * n

    ordered_ctx = sorted(scoped_ctx, key=lambda c: c.timestamp_end_utc)
    ctx_closes = [float(c.close) for c in ordered_ctx]
    ema_fast = _ema_series(ctx_closes, 5)
    ema_slow = _ema_series(ctx_closes, 13)

    ret_out = [0.0] * n
    spread_out = [0.0] * n
    j = -1
    for i, c5 in enumerate(candles_5m):
        if c5.instrument_id != inst_id:
            raise ValueError(f"Cross-instrument candle {c5.instrument_id!r} passed to _mtf_context_arrays for {inst_id!r}")
        while j + 1 < len(ordered_ctx) and ordered_ctx[j + 1].timestamp_end_utc <= c5.timestamp_end_utc:
            j += 1
        if j >= 0:
            c_cur = ctx_closes[j]
            c_prev = ctx_closes[j - 1] if j >= 1 else c_cur
            ret_out[i] = _safe_div(c_cur - c_prev, c_prev)
            spread_out[i] = _safe_div(ema_fast[j] - ema_slow[j], c_cur)
    return ret_out, spread_out


def _compute_single_instrument_features(
    ordered: Sequence[CanonicalCandle],
    *,
    candles_15m: Sequence[CanonicalCandle],
    candles_1h: Sequence[CanonicalCandle],
) -> List[Dict[str, Decimal]]:
    """Compute strictly isolated causal features for one instrument's chronologically sorted 5m bars."""
    n = len(ordered)
    inst_id = ordered[0].instrument_id

    seen_ts = set()
    for c in ordered:
        if c.instrument_id != inst_id:
            raise ValueError(f"Mixed instrument_id {c.instrument_id!r} inside single-instrument batch {inst_id!r}")
        if c.timestamp_start_utc in seen_ts:
            raise ValueError(f"Duplicate 5m timestamp for {inst_id!r}: {c.timestamp_start_utc.isoformat()}")
        seen_ts.add(c.timestamp_start_utc)

    opens = [float(c.open) for c in ordered]
    highs = [float(c.high) for c in ordered]
    lows = [float(c.low) for c in ordered]
    closes = [float(c.close) for c in ordered]
    vols = [float(c.volume) for c in ordered]

    ema9 = _ema_series(closes, 9)
    ema21 = _ema_series(closes, 21)
    ema50 = _ema_series(closes, 50)
    ema12 = _ema_series(closes, 12)
    ema26 = _ema_series(closes, 26)
    macd_line = [ema12[i] - ema26[i] for i in range(n)]
    macd_sig = _ema_series(macd_line, 9)
    rsi14 = _rsi_series(closes, 14)

    bos_choch, liq_sweep, fvg = _causal_smc_features(highs, lows, opens, closes)
    mtf15_ret, mtf15_sp = _mtf_context_arrays(ordered, candles_15m, expected_instrument_id=inst_id)
    mtf1h_ret, mtf1h_sp = _mtf_context_arrays(ordered, candles_1h, expected_instrument_id=inst_id)

    # True range for ATR(14)
    trs: List[float] = []
    for i in range(n):
        if i == 0:
            trs.append(highs[0] - lows[0])
        else:
            trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))

    # Session VWAP strictly isolated by (instrument_id, trading_date, trading_session, session_id)
    vwap_arr: List[float] = []
    cum_pv = 0.0
    cum_v = 0.0
    prev_vwap_key: Optional[Tuple[object, object, str, str]] = None
    for i, c in enumerate(ordered):
        vwap_key = (c.instrument_id, c.trading_date, c.trading_session, c.session_id)
        if prev_vwap_key is None or vwap_key != prev_vwap_key:
            cum_pv = 0.0
            cum_v = 0.0
            prev_vwap_key = vwap_key
        hlc3 = (highs[i] + lows[i] + closes[i]) / 3.0
        cum_pv += hlc3 * vols[i]
        cum_v += vols[i]
        vwap_arr.append(_safe_div(cum_pv, cum_v, closes[i]))

    rows: List[Dict[str, Decimal]] = []
    for i in range(n):
        c_px = closes[i]
        o_px = opens[i]
        h_px = highs[i]
        l_px = lows[i]
        rng = max(0.0, h_px - l_px)

        ret_1 = _safe_div(c_px - closes[i - 1], closes[i - 1]) if i >= 1 else 0.0
        ret_3 = _safe_div(c_px - closes[i - 3], closes[i - 3]) if i >= 3 else 0.0
        ret_6 = _safe_div(c_px - closes[i - 6], closes[i - 6]) if i >= 6 else 0.0
        ret_12 = _safe_div(c_px - closes[i - 12], closes[i - 12]) if i >= 12 else 0.0

        hl_range_pct = _safe_div(rng, c_px)
        body_ratio = _safe_div(c_px - o_px, rng)
        upper_wick_ratio = _safe_div(h_px - max(o_px, c_px), rng)
        lower_wick_ratio = _safe_div(min(o_px, c_px) - l_px, rng)
        close_pos_in_bar = _safe_div(c_px - l_px, rng, 0.5)

        v_win = vols[max(0, i - 19) : i + 1]
        v_mean = sum(v_win) / len(v_win) if v_win else 0.0
        rel_vol = _safe_div(vols[i], v_mean, 1.0)
        vol_delta_ratio = _safe_div((c_px - o_px) * vols[i], max(1.0, v_mean * c_px))
        vwap_dev = _safe_div(c_px - vwap_arr[i], vwap_arr[i])

        atr_win = trs[max(0, i - 13) : i + 1]
        atr_14_pct = _safe_div(sum(atr_win) / len(atr_win), c_px)

        r_win = [_safe_div(closes[j] - closes[j - 1], closes[j - 1]) for j in range(max(1, i - 11), i + 1)]
        if r_win:
            rm = sum(r_win) / len(r_win)
            rvol = math.sqrt(sum((x - rm) ** 2 for x in r_win) / len(r_win))
        else:
            rvol = 0.0

        bb_win = closes[max(0, i - 19) : i + 1]
        bb_mean = sum(bb_win) / len(bb_win)
        bb_std = math.sqrt(sum((x - bb_mean) ** 2 for x in bb_win) / len(bb_win))
        bb_z = _safe_div(c_px - bb_mean, bb_std)
        bb_bw = _safe_div(4.0 * bb_std, bb_mean)

        ema9_21 = _safe_div(ema9[i] - ema21[i], c_px)
        ema21_50 = _safe_div(ema21[i] - ema50[i], c_px)
        macd_h = _safe_div(macd_line[i] - macd_sig[i], c_px)

        raw_map = {
            "ret_1": ret_1,
            "ret_3": ret_3,
            "ret_6": ret_6,
            "ret_12": ret_12,
            "hl_range_pct": hl_range_pct,
            "body_ratio": body_ratio,
            "upper_wick_ratio": upper_wick_ratio,
            "lower_wick_ratio": lower_wick_ratio,
            "close_pos_in_bar": close_pos_in_bar,
            "rel_volume_20": rel_vol,
            "vol_delta_ratio": vol_delta_ratio,
            "vwap_dev": vwap_dev,
            "atr_14_pct": atr_14_pct,
            "realized_vol_12": rvol,
            "bb_zscore_20": bb_z,
            "bb_bandwidth_20": bb_bw,
            "ema_9_21_spread": ema9_21,
            "ema_21_50_spread": ema21_50,
            "rsi_14": rsi14[i],
            "macd_hist": macd_h,
            "smc_bos_choch": bos_choch[i],
            "smc_liq_sweep": liq_sweep[i],
            "smc_fvg": fvg[i],
            "mtf_15m_ret_1": mtf15_ret[i],
            "mtf_15m_ema_spread": mtf15_sp[i],
            "mtf_1h_ret_1": mtf1h_ret[i],
            "mtf_1h_ema_spread": mtf1h_sp[i],
        }
        rows.append({k: Decimal(f"{v:.8f}") for k, v in raw_map.items()})
    return rows


def compute_point_in_time_feature_matrix(
    candles_5m: Sequence[CanonicalCandle],
    *,
    candles_15m: Sequence[CanonicalCandle] = (),
    candles_1h: Sequence[CanonicalCandle] = (),
) -> List[Dict[str, Decimal]]:
    """Compute deterministic, instrument-isolated causal feature dicts ordered by `(timestamp_start_utc, instrument_id)`."""
    if not candles_5m:
        return []

    by_inst_5m: Dict[str, List[CanonicalCandle]] = {}
    for c in candles_5m:
        by_inst_5m.setdefault(c.instrument_id, []).append(c)

    by_inst_15m: Dict[str, List[CanonicalCandle]] = {}
    for c in candles_15m:
        by_inst_15m.setdefault(c.instrument_id, []).append(c)

    by_inst_1h: Dict[str, List[CanonicalCandle]] = {}
    for c in candles_1h:
        by_inst_1h.setdefault(c.instrument_id, []).append(c)

    row_by_key: Dict[Tuple[str, object], Dict[str, Decimal]] = {}
    for iid in sorted(by_inst_5m.keys()):
        inst_5m = sorted(by_inst_5m[iid], key=lambda c: c.timestamp_start_utc)
        inst_rows = _compute_single_instrument_features(
            inst_5m,
            candles_15m=by_inst_15m.get(iid, ()),
            candles_1h=by_inst_1h.get(iid, ()),
        )
        for c, row in zip(inst_5m, inst_rows):
            row_by_key[(c.instrument_id, c.timestamp_start_utc)] = row

    ordered_all = sorted(candles_5m, key=lambda c: (c.timestamp_start_utc, c.instrument_id))
    return [row_by_key[(c.instrument_id, c.timestamp_start_utc)] for c in ordered_all]
