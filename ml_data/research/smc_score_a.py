"""SMC score model A (owner, 17 Dec 2026): a fixed-weight rule score, 80% SMC + 18% indicators + 2% support/resistance.

    python -m ml_data.research.smc_score_a --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.smc_score_a --root ... --mode confirm      # once, only after a dev PASS

Pre-registered in docs/research/smc_score_a_v1.md before any result was seen. Nothing is fitted except the entry
threshold, chosen on the year before each test year. Weights and rules are fixed by the owner's 80 / 18 / 2 split.

Per 5-minute bar (regular session, every component in [-1, +1], + = bullish):

SMC (80%, mean of five)
  trend   direction of the last structure break (BOS or CHoCH) on 3-bar fractal swings
  break   a CHoCH in the last 6 bars = +-1, a BOS = +-0.5
  sweep   in the last 6 bars a wick through the last swing low (high) that closed back inside = +1 (-1)
  fvg     price trading back into the latest unfilled fair value gap (>= 0.1 ATR, <= 24 bars old)
  ob      price tapping the order block (last opposite candle before the latest break, <= 48 bars old)
Indicators (18%, mean of four)
  macd    MACD(12, 26, 9) histogram / (0.1 ATR), clipped
  rsi     (RSI(14) - 50) / 20, clipped
  vwap    close above / below the session VWAP
  flow    order-flow proxy from 5m bars (no tick footprint): EMA(3) of body / range x min(volume / avg, 3) / 3
S/R (2%)
  sr      within 0.3 ATR above the previous day's high, low or close = +1 (support); within 0.3 ATR below = -1

score = 0.80 SMC + 0.18 IND + 0.02 SR. Signal on a bar closing 10:00-15:00 ET: long if score >= theta, short if
score <= -theta. Entry at the next bar's open, exit at the close of the bar ending 60 minutes later (or the session's
last bar). One position per symbol at a time. Cost per side = max(1.5 bp, half the Abdi-Ranaldo spread of the
previous 5 days + 1 bp), default 3 bp (same as intraday v1.1 / v1.2).

Pass rule (fixed in advance): over the dev years 2019-2023, theta for year Y chosen on Y-1 (no trades in Y if no theta
was profitable on Y-1): daily mean net > 0, daily t-stat > 2.0, >= 4 of 5 years positive. The daily return is the
mean net return of the trades opened that day (0 on days without trades). 2024-2025 stay sealed until a dev PASS;
2026+ is never read.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

import numpy as np

VERSION = "smc-score-a-1.0.0"
OUT_DIR = "smc_score_a_v1"
WEIGHTS = {"A": (0.80, 0.18, 0.02), "smc_only": (1.0, 0.0, 0.0), "ind_only": (0.0, 1.0, 0.0)}   # A is tested
THETAS = (0.25, 0.35, 0.45, 0.55, 0.65)
SWING_L, RECENT, FVG_AGE, OB_AGE, FVG_MIN_ATR, SR_ATR = 3, 6, 24, 48, 0.1, 0.3
HORIZON_BARS = 12
SIG_TOD_MIN, SIG_TOD_MAX = 25, 325        # bar start minutes after 09:30 -> the bar closes 10:00 .. 15:00 ET
WARMUP_BARS = 156                          # ~2 sessions of structure and indicators before the first signal
COST_FLOOR, COST_DEFAULT, SLIPPAGE, SPREAD_CAP = 1.5e-4, 3e-4, 1e-4, 0.005
T_PASS = 2.0
DEV_YEARS = (2019, 2020, 2021, 2022, 2023)
CONFIRM_YEARS = (2024, 2025)
COMPONENTS = ("trend", "brk", "sweep", "fvg", "ob", "macd", "rsi", "vwap", "flow", "sr")

try:                                       # optional: ~50x faster (pip install numba); pure Python otherwise
    from numba import njit as _njit
except Exception:                          # pragma: no cover
    _njit = None


def _jit(f):
    return _njit(cache=True)(f) if _njit is not None else f


# ------------------------------------------------------------------------------------------------------------ kernel

@_jit
def components(o, h, l, c, v, day, tod, out):
    """Per-bar components for one symbol's regular-session bars in time order (causal: bar i uses bars <= i).
    out: float64[n, 11] -> COMPONENTS + atr."""
    n = len(c)
    # indicators
    atr = 0.0
    e12 = 0.0
    e26 = 0.0
    sig = 0.0
    avg_g = 0.0
    avg_l = 0.0
    vavg = 0.0
    flow = 0.0
    pv = 0.0
    vv = 0.0
    # previous / current day levels
    pdh = np.nan
    pdl = np.nan
    pdc = np.nan
    cdh = np.nan
    cdl = np.nan
    # structure
    sh = np.nan
    sh_i = -1
    sh_broken = True
    sl = np.nan
    sl_i = -1
    sl_broken = True
    trend = 0.0
    brk_i = -1000000
    brk_dir = 0.0
    brk_choch = False
    bull_sw = -1000000
    bear_sw = -1000000
    bf_top = np.nan
    bf_bot = np.nan
    bf_i = -1000000
    bf_on = False
    rf_top = np.nan
    rf_bot = np.nan
    rf_i = -1000000
    rf_on = False
    bo_hi = np.nan
    bo_lo = np.nan
    bo_i = -1000000
    bo_on = False
    so_hi = np.nan
    so_lo = np.nan
    so_i = -1000000
    so_on = False
    for i in range(n):
        if i == 0 or day[i] != day[i - 1]:
            if i > 0:
                pdh = cdh
                pdl = cdl
                pdc = c[i - 1]
            cdh = h[i]
            cdl = l[i]
            pv = 0.0
            vv = 0.0
        else:
            cdh = max(cdh, h[i])
            cdl = min(cdl, l[i])
        # ATR (Wilder 14), MACD, RSI (Wilder 14), volume average, VWAP
        tr = h[i] - l[i]
        if i > 0:
            tr = max(tr, abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        if i == 0:
            atr = tr
            e12 = c[i]
            e26 = c[i]
            vavg = v[i]
        else:
            atr += (tr - atr) / 14.0
            e12 += (c[i] - e12) * (2.0 / 13.0)
            e26 += (c[i] - e26) * (2.0 / 27.0)
            ch = c[i] - c[i - 1]
            avg_g += (max(ch, 0.0) - avg_g) / 14.0
            avg_l += (max(-ch, 0.0) - avg_l) / 14.0
            vavg += (v[i] - vavg) * (2.0 / 21.0)
        macd = e12 - e26
        sig += (macd - sig) * (2.0 / 10.0)
        hist = macd - sig
        rsi = 50.0 if avg_g + avg_l <= 0 else 100.0 * avg_g / (avg_g + avg_l)
        tp = (h[i] + l[i] + c[i]) / 3.0
        pv += tp * v[i]
        vv += v[i]
        vwap = pv / vv if vv > 0 else c[i]
        rng = h[i] - l[i]
        body = (c[i] - o[i]) / rng if rng > 0 else 0.0
        vr = min(v[i] / vavg, 3.0) / 3.0 if vavg > 0 else 0.0
        flow += (body * vr - flow) * 0.5
        # swings confirmed at j = i - L (L bars each side; strict on the left)
        j = i - SWING_L
        if j >= SWING_L:
            is_h = True
            is_l = True
            for k in range(j - SWING_L, j):
                if h[k] >= h[j]:
                    is_h = False
                if l[k] <= l[j]:
                    is_l = False
            for k in range(j + 1, i + 1):
                if h[k] > h[j]:
                    is_h = False
                if l[k] < l[j]:
                    is_l = False
            if is_h:
                sh = h[j]
                sh_i = j
                sh_broken = False
            if is_l:
                sl = l[j]
                sl_i = j
                sl_broken = False
        # sweeps: wick through the swing, close back inside
        if not sl_broken and l[i] < sl and c[i] > sl:
            bull_sw = i
        if not sh_broken and h[i] > sh and c[i] < sh:
            bear_sw = i
        # structure breaks (close beyond the last unbroken swing)
        if not sh_broken and c[i] > sh:
            brk_choch = trend <= 0
            trend = 1.0
            brk_dir = 1.0
            brk_i = i
            sh_broken = True
            start = max(sl_i, i - OB_AGE, 0)
            for k in range(i - 1, start - 1, -1):           # order block: last down candle before the break
                if c[k] < o[k]:
                    bo_hi = h[k]
                    bo_lo = l[k]
                    bo_i = i
                    bo_on = True
                    break
        elif not sl_broken and c[i] < sl:
            brk_choch = trend >= 0
            trend = -1.0
            brk_dir = -1.0
            brk_i = i
            sl_broken = True
            start = max(sh_i, i - OB_AGE, 0)
            for k in range(i - 1, start - 1, -1):
                if c[k] > o[k]:
                    so_hi = h[k]
                    so_lo = l[k]
                    so_i = i
                    so_on = True
                    break
        # fair value gaps (three-candle gaps >= 0.1 ATR); a close through the far side kills one
        if i >= 2 and atr > 0:
            if l[i] > h[i - 2] and l[i] - h[i - 2] >= FVG_MIN_ATR * atr:
                bf_top = l[i]
                bf_bot = h[i - 2]
                bf_i = i
                bf_on = True
            if h[i] < l[i - 2] and l[i - 2] - h[i] >= FVG_MIN_ATR * atr:
                rf_top = l[i - 2]
                rf_bot = h[i]
                rf_i = i
                rf_on = True
        if bf_on and c[i] < bf_bot:
            bf_on = False
        if rf_on and c[i] > rf_top:
            rf_on = False
        if bo_on and c[i] < bo_lo:
            bo_on = False
        if so_on and c[i] > so_hi:
            so_on = False
        # components
        brk = 0.0
        if i - brk_i < RECENT:
            brk = brk_dir * (1.0 if brk_choch else 0.5)
        sweep = (1.0 if i - bull_sw < RECENT else 0.0) - (1.0 if i - bear_sw < RECENT else 0.0)
        fvg = 0.0
        if bf_on and i > bf_i and i - bf_i <= FVG_AGE and l[i] <= bf_top:
            fvg += 1.0
        if rf_on and i > rf_i and i - rf_i <= FVG_AGE and h[i] >= rf_bot:
            fvg -= 1.0
        ob = 0.0
        if bo_on and i > bo_i and i - bo_i <= OB_AGE and l[i] <= bo_hi and c[i] >= bo_lo:
            ob += 1.0
        if so_on and i > so_i and i - so_i <= OB_AGE and h[i] >= so_lo and c[i] <= so_hi:
            ob -= 1.0
        mac = 0.0
        if atr > 0:
            mac = min(max(hist / (0.1 * atr), -1.0), 1.0)
        rs = min(max((rsi - 50.0) / 20.0, -1.0), 1.0)
        vw = 1.0 if c[i] > vwap else (-1.0 if c[i] < vwap else 0.0)
        sr = 0.0
        if atr > 0 and pdh == pdh:
            for lvl in (pdh, pdl, pdc):
                d = (c[i] - lvl) / atr
                if 0.0 <= d <= SR_ATR:
                    sr += 1.0
                elif -SR_ATR <= d < 0.0:
                    sr -= 1.0
            sr = min(max(sr, -1.0), 1.0)
        out[i, 0] = trend
        out[i, 1] = brk
        out[i, 2] = sweep
        out[i, 3] = fvg
        out[i, 4] = ob
        out[i, 5] = mac
        out[i, 6] = rs
        out[i, 7] = vw
        out[i, 8] = min(max(flow, -1.0), 1.0)
        out[i, 9] = sr
        out[i, 10] = atr


@_jit
def scan_trades(score, o, c, v, day, tod, theta, horizon, out_i, out_x):
    """Non-overlapping trades for one symbol: signal i, entry i+1 open (same day, next 5m slot, traded), exit at the
    last bar of the day with start <= tod[i] + 5 * horizon. Returns the count written to out_i / out_x."""
    n = len(score)
    m = 0
    nxt = WARMUP_BARS
    for i in range(WARMUP_BARS, n - 1):
        if i < nxt:
            continue
        if tod[i] < SIG_TOD_MIN or tod[i] > SIG_TOD_MAX:
            continue
        s = score[i]
        if s < theta and s > -theta:
            continue
        if day[i + 1] != day[i] or tod[i + 1] != tod[i] + 5 or v[i + 1] <= 0 or o[i + 1] <= 0:
            continue
        j = i + 1
        lim = tod[i] + 5 * horizon
        while j + 1 < n and day[j + 1] == day[i] and tod[j + 1] <= lim:
            j += 1
        out_i[m] = i
        out_x[m] = j
        m += 1
        nxt = j + 1
    return m


# ------------------------------------------------------------------------------------------------------- per symbol

def ar_spread_by_day(h, l, c, day) -> Dict[int, float]:
    """Abdi-Ranaldo spread per day (same estimator as intraday v1.1), capped at 50 bps."""
    out: Dict[int, float] = {}
    lc = np.log(c)
    eta = (np.log(h) + np.log(l)) / 2
    for d in np.unique(day):
        idx = np.nonzero(day == d)[0]
        if len(idx) < 3:
            continue
        a = (lc[idx[:-1]] - eta[idx[:-1]]) * (lc[idx[:-1]] - eta[idx[1:]])
        s2 = 4 * float(np.mean(a))
        out[int(d)] = min(math.sqrt(max(s2, 0.0)), SPREAD_CAP)
    return out


def cost_side_by_day(spreads: Dict[int, float]) -> Dict[int, float]:
    days = sorted(spreads)
    out = {}
    for k, d in enumerate(days):
        prev = [spreads[x] for x in days[max(0, k - 5):k]]
        out[d] = max(COST_FLOOR, 0.5 * (sum(prev) / len(prev)) + SLIPPAGE) if prev else COST_DEFAULT
    return out


def symbol_trades(sym: str, bars, *, thetas: Sequence[float] = THETAS, variants: Sequence[str] = tuple(WEIGHTS),
                  horizon: int = HORIZON_BARS) -> List[Any]:
    """bars: one symbol's regular-session 5m bars (columns ts_utc, open, high, low, close, volume), any order."""
    import pandas as pd
    b = bars.sort_values("ts_utc")
    b = b[(b["close"] > 0) & (b["high"] >= b["low"]) & (b["low"] > 0)]
    if len(b) <= WARMUP_BARS + 2:
        return []
    ny = b["ts_utc"].dt.tz_convert("America/New_York")
    day = (ny.dt.normalize().dt.tz_localize(None) - pd.Timestamp("1970-01-01")).dt.days.to_numpy(np.int64)
    tod = (((ny - ny.dt.normalize()).dt.total_seconds() // 60).astype(np.int64) - 570).to_numpy()
    o, h, l, c = (b[k].to_numpy(np.float64) for k in ("open", "high", "low", "close"))
    v = b["volume"].fillna(0).to_numpy(np.float64)
    comp = np.zeros((len(c), 11))
    components(o, h, l, c, v, day, tod, comp)
    smc = comp[:, 0:5].mean(axis=1)
    ind = comp[:, 5:9].mean(axis=1)
    sr = comp[:, 9]
    cost = cost_side_by_day(ar_spread_by_day(h, l, c, day))
    cost_bar = np.array([cost.get(int(d), COST_DEFAULT) for d in day], dtype=np.float64)
    nxt_day = np.append(day[1:], -1)
    frames = []
    oi = np.zeros(len(c), np.int64)
    ox = np.zeros(len(c), np.int64)
    for var in variants:
        ws, wi, wr = WEIGHTS[var]
        score = ws * smc + wi * ind + wr * sr
        for th in thetas:
            m = scan_trades(score, o, c, v, day, tod, float(th), horizon, oi, ox)
            if m == 0:
                continue
            i, x = oi[:m].copy(), ox[:m].copy()
            f = pd.DataFrame({"date": day[i].astype(np.int32), "tod_min": (tod[i] + 5).astype(np.int16),
                              "theta": np.float32(th), "side": np.where(score[i] > 0, 1, -1).astype(np.int8),
                              "score": score[i].astype(np.float32), "smc": smc[i].astype(np.float32),
                              "ind": ind[i].astype(np.float32), "sr": sr[i].astype(np.float32),
                              "fwd": (c[x] / o[i + 1] - 1).astype(np.float32),
                              "exit_is_close": nxt_day[x] != day[i], "cost_side": cost_bar[i].astype(np.float32)})
            for q, name in enumerate(COMPONENTS[:5]):
                f[f"c_{name}"] = comp[i, q].astype(np.float32)
            f.insert(0, "variant", var)
            f.insert(0, "symbol", sym)
            frames.append(f)
    return frames


# ----------------------------------------------------------------------------------------------------------- stage 1

def _years_allowed(mode: str) -> Tuple[int, ...]:
    return (2018,) + DEV_YEARS if mode == "dev" else (2023,) + CONFIRM_YEARS


def load_membership(root: Path) -> Dict[int, set]:
    """Point-in-time universe: the prior-year top-500 by dollar volume (same file as intraday v1.2); {} if absent."""
    mp = root / "universe" / "intraday_top500_v1.membership.json"
    if not mp.exists():
        return {}
    mem = json.loads(mp.read_text(encoding="utf-8"))["membership"]
    return {int(y): set(v["symbols"]) for y, v in mem.items()}


def build_trades(root: Path, *, mode: str, out: TextIO, limit_windows: Optional[int] = None) -> Path:
    """Stage 1 (resumable): candidate trades for every variant / theta, one parquet per quarter."""
    import pandas as pd
    from ..pipeline.bulk_us_cli import StoreLayout
    layout = StoreLayout(root)
    plans = sorted((root / "plans").glob("5m_*.json"), key=lambda p: p.stat().st_mtime)
    if not plans:
        raise SystemExit("no 5m plan found: run bulk_us_cli intraday first")
    plan = json.loads(plans[-1].read_text(encoding="utf-8"))
    by_window: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for ch in plan["chunks"]:
        by_window[re.search(r"_(\d{4}-\d{2}-\d{2})_", ch["chunk_id"]).group(1)].append(ch)
    years = _years_allowed(mode)
    windows = sorted(w for w in by_window if int(w[:4]) in years)[: limit_windows or None]
    if any(int(w[:4]) >= 2026 for w in windows):
        raise SystemExit("2026+ is the holdout: refusing")
    members = load_membership(root)
    od = root / "derived" / OUT_DIR
    od.mkdir(parents=True, exist_ok=True)
    tag = json.loads(json.dumps({"version": VERSION, "plan_sha256": plan["plan_sha256"], "config": config_hash()}))
    t0 = time.time()
    if _njit is None:
        out.write("[smc] numba not installed: pure Python is ~50x slower (pip install numba to speed up)\n")
    for wi, w in enumerate(windows, 1):
        outp, metap = od / f"{w}.parquet", od / f"{w}.json"
        if outp.exists() and metap.exists() and json.loads(metap.read_text())["tag"] == tag:
            continue
        frames: List[Any] = []
        days: set = set()
        keep = members.get(int(w[:4]))
        missing = 0
        for ch in by_window[w]:
            mp = layout.root / "manifests" / "5m" / f"{ch['chunk_id']}.json"
            if not mp.exists():
                missing += 1
                continue
            m = json.loads(mp.read_text(encoding="utf-8"))
            bars = pd.read_parquet(layout.root / m["files"]["parquet"]["path"],
                                   columns=["ts_utc", "symbol", "session", "open", "high", "low", "close", "volume"])
            bars = bars[bars["session"] == "regular"]
            if bars.empty:
                continue
            ny = bars["ts_utc"].dt.tz_convert("America/New_York")
            days.update(int(x) for x in ((ny.dt.normalize().dt.tz_localize(None) - pd.Timestamp("1970-01-01")).dt.days.unique()))
            for sym, g in bars.groupby("symbol", sort=False):
                if keep is not None and str(sym) not in keep:
                    continue
                frames.extend(symbol_trades(str(sym), g))
        df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        tmp = outp.with_name(outp.name + ".tmp")
        df.to_parquet(tmp, compression="zstd")
        tmp.replace(outp)
        metap.write_text(json.dumps({"tag": tag, "days": sorted(days), "missing": missing}), encoding="utf-8")
        out.write(f"[smc] {wi}/{len(windows)} {w}: {len(df):,} candidate trades ({time.time() - t0:.0f}s)\n")
        out.flush()
    return od


# ----------------------------------------------------------------------------------------------------------- stage 2

def daily_series(trades, days, *, cost_mult: float = 1.0, flip=None):
    """Daily return = mean net return of the trades opened that day; 0 on trading days without trades."""
    import pandas as pd
    idx = pd.DatetimeIndex(sorted(days))
    if trades.empty:
        return pd.Series(0.0, index=idx)
    side = trades["side"] if flip is None else flip
    net = side * trades["fwd"] - 2 * trades["cost_side"] * cost_mult
    return net.groupby(trades["dt"]).mean().reindex(idx, fill_value=0.0)


def summarize(daily, n: int) -> Dict[str, Any]:
    if len(daily) < 2:
        return {}
    sd = float(daily.std(ddof=1))
    return {"daily_mean_bps": float(daily.mean() * 1e4),
            "tstat_daily": float(daily.mean() / (sd / math.sqrt(len(daily)))) if sd > 0 else 0.0,
            "trades": int(n), "trades_per_day": n / len(daily),
            "by_year_mean_bps": {int(y): round(float(s.mean() * 1e4), 3) for y, s in daily.groupby(daily.index.year)}}


def verdict(s: Dict[str, Any], years: Sequence[int]) -> Dict[str, Any]:
    pos = sum(1 for y in years if s.get("by_year_mean_bps", {}).get(y, -1) > 0)
    need = 4 if len(years) >= 5 else len(years)
    ok = s.get("daily_mean_bps", -1) > 0 and s.get("tstat_daily", 0) > T_PASS and pos >= need and s.get("trades", 0) > 0
    return {"pass": bool(ok), "positive_years": pos, "needed": need}


def coin_flip(trades):
    h = (trades["symbol"].astype(str) + "|" + trades["dt"].astype(str) + "|" + trades["tod_min"].astype(str))
    return h.map(lambda s: 1 if int(hashlib.sha256(s.encode()).hexdigest()[:8], 16) % 2 == 0 else -1)


def walk_forward(tr, days_by_year: Dict[int, List[Any]], years: Sequence[int], variant: str) -> Tuple[Any, Dict[int, Any], Any]:
    """theta for year Y = the grid value with the best positive daily mean net on Y-1 (None -> no trades in Y)."""
    import pandas as pd
    chosen: Dict[int, Any] = {}
    parts = []
    for y in years:
        prev = tr[(tr["variant"] == variant) & (tr["year"] == y - 1)]
        best, best_v = None, 0.0
        grid = {}
        for th in THETAS:
            t = prev[prev["theta"] == th]
            m = float(daily_series(t, days_by_year.get(y - 1, [])).mean()) if len(days_by_year.get(y - 1, [])) else 0.0
            grid[th] = round(m * 1e4, 3)
            if m > best_v:
                best, best_v = th, m
        chosen[y] = {"theta": best, "prev_year_daily_bps": grid}
        if best is not None:
            parts.append(tr[(tr["variant"] == variant) & (tr["year"] == y) & (tr["theta"] == best)])
    sel = pd.concat(parts, ignore_index=True) if parts else tr.iloc[0:0]
    alldays = [d for y in years for d in days_by_year.get(y, [])]
    return sel, chosen, alldays


def load_trades(root: Path, years: Sequence[int], variant: Optional[str] = None):
    """Candidate trades of the given years (one variant at a time keeps memory small) and the trading days."""
    import pandas as pd
    od = root / "derived" / OUT_DIR
    if any(int(y) >= 2026 for y in years):
        raise SystemExit("2026+ is the holdout: refusing")
    frames, days = [], defaultdict(list)
    for p in sorted(od.glob("????-??-??.parquet")):
        meta = json.loads((od / (p.stem + ".json")).read_text(encoding="utf-8"))
        in_years = False
        for d in meta["days"]:
            dt = pd.Timestamp("1970-01-01") + pd.Timedelta(days=int(d))
            if dt.year in years:
                days[dt.year].append(dt)
                in_years = True
        if not in_years:
            continue
        f = pd.read_parquet(p, filters=[("variant", "==", variant)] if variant else None)
        if len(f):
            f["symbol"] = f["symbol"].astype("category")
            frames.append(f)
    if not frames:
        raise SystemExit(f"no candidate trades in {od}")
    tr = pd.concat(frames, ignore_index=True)
    tr["symbol"] = tr["symbol"].astype(str)
    tr["dt"] = pd.Timestamp("1970-01-01") + pd.to_timedelta(tr["date"], unit="D")
    tr["year"] = tr["dt"].dt.year
    if tr["year"].max() >= 2026:
        raise SystemExit("2026+ rows found: the holdout must stay sealed")
    tr = tr[tr["year"].isin(years)].reset_index(drop=True)
    members = load_membership(root)
    if members:
        allowed = pd.DataFrame([(y, s) for y, v in members.items() for s in v], columns=["year", "symbol"])
        tr = tr.merge(allowed, on=["year", "symbol"], how="inner")
    return tr, {y: sorted(set(v)) for y, v in days.items()}


def config_hash() -> str:
    cfg = {"version": VERSION, "weights": WEIGHTS, "thetas": THETAS, "swing": SWING_L, "recent": RECENT,
           "fvg_age": FVG_AGE, "ob_age": OB_AGE, "fvg_min_atr": FVG_MIN_ATR, "sr_atr": SR_ATR, "horizon": HORIZON_BARS,
           "sig": [SIG_TOD_MIN, SIG_TOD_MAX], "warmup": WARMUP_BARS, "cost": [COST_FLOOR, COST_DEFAULT, SLIPPAGE]}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def evaluate(root: Path, *, mode: str) -> Dict[str, Any]:
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "variants": {}}
    for var in WEIGHTS:
        tr, days = load_trades(root, tuple(years) + (years[0] - 1,), variant=var)
        sel, chosen, alldays = walk_forward(tr, days, years, var)
        del tr
        main = summarize(daily_series(sel, alldays), len(sel))
        r = {"main": main, "thresholds": chosen,
             "cost_x1.5": summarize(daily_series(sel, alldays, cost_mult=1.5), len(sel)),
             "no_cost": summarize(daily_series(sel, alldays, cost_mult=0.0), len(sel)),
             "coin_flip": summarize(daily_series(sel, alldays, flip=coin_flip(sel)) if len(sel) else daily_series(sel, alldays), len(sel)),
             "verdict": verdict(main, years) if var == "A" else {"pass": None, "note": "diagnostic only"}}
        if len(sel):
            net = sel["side"] * sel["fwd"] - 2 * sel["cost_side"]
            r["net_bps_per_trade"] = round(float(net.mean() * 1e4), 3)
            r["gross_bps_per_trade"] = round(float((sel["side"] * sel["fwd"]).mean() * 1e4), 3)
            r["long_short_net_bps"] = {("long" if k > 0 else "short"): round(float(v.mean() * 1e4), 3)
                                       for k, v in net.groupby(sel["side"])}
            if var == "A":
                diag = {}
                for comp_name in ("c_brk", "c_sweep", "c_fvg", "c_ob"):
                    on = (sel[comp_name] * sel["side"]) > 0
                    diag[comp_name[2:]] = {"share": round(float(on.mean()), 3),
                                           "net_bps_with": round(float(net[on].mean() * 1e4), 3) if on.any() else None,
                                           "net_bps_without": round(float(net[~on].mean() * 1e4), 3) if (~on).any() else None}
                r["component_diagnostics"] = diag
        rep["variants"][var] = r
    rep["caveats"] = [
        "Weights are the owner's 80/18/2 split, not fitted; only the entry threshold is chosen (on the prior year).",
        "Order flow is a proxy from 5m bars (body / range x relative volume); a true footprint needs tick bid/ask data.",
        "Structure resets at each quarter's file boundary (first ~2 sessions of a quarter are warm-up, no signals).",
        "Universe: prior-year top-500 by dollar volume (partial survivorship bias). Shorts assume borrow is available.",
        "smc_only and ind_only are diagnostics; only variant A is judged by the pass rule.",
    ]
    return rep


def _md(rep: Dict[str, Any]) -> str:
    L = [f"# SMC score model A ({rep['mode']}, years {rep['test_years']})", "",
         f"config {rep['config_hash']} · version {rep['version']}", ""]
    a = rep["variants"]["A"]
    v = a["verdict"]
    L += [f"**Verdict: {'PASS' if v['pass'] else 'FAIL'}** (positive years {v['positive_years']}/{v['needed']} needed, "
          f"t {a['main'].get('tstat_daily', 0):.2f} vs {T_PASS})", "",
          "| Variant | Row | Daily mean bps | t | Trades/day | By year (daily bps) |", "|---|---|---|---|---|---|"]
    for var, r in rep["variants"].items():
        for row in ("main", "cost_x1.5", "no_cost", "coin_flip"):
            s = r.get(row) or {}
            if not s:
                continue
            L.append(f"| {var} | {row} | {s['daily_mean_bps']:.2f} | {s['tstat_daily']:.2f} | {s['trades_per_day']:.1f} | "
                     + ", ".join(f"{y}: {b:+.2f}" for y, b in s["by_year_mean_bps"].items()) + " |")
    L += ["", "Thresholds (chosen on the prior year):"]
    for y, c in a["thresholds"].items():
        L.append(f"- {y}: theta {c['theta']} (prior-year daily bps by theta: {c['prev_year_daily_bps']})")
    for var, r in rep["variants"].items():
        if "net_bps_per_trade" in r:
            L.append(f"- {var}: net {r['net_bps_per_trade']:+.2f} bps/trade, gross {r['gross_bps_per_trade']:+.2f}, "
                     f"long/short net {r['long_short_net_bps']}")
    if a.get("component_diagnostics"):
        L += ["", "Variant A trades, SMC component agreeing with the side (diagnostic):"]
        for k, d in a["component_diagnostics"].items():
            L.append(f"- {k}: in {d['share'] * 100:.0f}% of trades; net with {d['net_bps_with']} vs without {d['net_bps_without']} bps")
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO, limit_windows: Optional[int] = None) -> Dict[str, Any]:
    t0 = time.time()
    base = root / "derived" / "models" / OUT_DIR
    if mode == "confirm":
        dev = sorted(base.glob("*/report.json"))
        ok = [json.loads(p.read_text(encoding="utf-8")) for p in dev]
        if not any(r.get("mode") == "dev" and r["variants"]["A"]["verdict"]["pass"] and r["config_hash"] == config_hash()
                   for r in ok):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    build_trades(root, mode=mode, out=out, limit_windows=limit_windows)
    rep = evaluate(root, mode=mode)
    rep["run_id"] = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    od = base / rep["run_id"]
    od.mkdir(parents=True, exist_ok=True)
    if mode == "confirm":
        with open(base / "confirm_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"run_id": rep["run_id"], "config_hash": rep["config_hash"]}) + "\n")
    (od / "report.json").write_text(json.dumps(rep, indent=2, default=str) + "\n", encoding="utf-8")
    (od / "report.md").write_text(_md(rep), encoding="utf-8")
    out.write(_md(rep))
    out.write(f"[smc] report: {od / 'report.md'} ({time.time() - t0:.0f}s)\n")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.smc_score_a", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    ap.add_argument("--limit-windows", type=int, default=None, help="only the first N quarters (quick check)")
    a = ap.parse_args(argv)
    from ..pipeline.bulk_us_cli import validate_destination_root
    run(validate_destination_root(Path(a.root)), mode=a.mode, out=out, limit_windows=a.limit_windows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
