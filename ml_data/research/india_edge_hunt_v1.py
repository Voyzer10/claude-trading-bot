"""Nifty / Bank Nifty edge hunt v1: every indicator, price-action concept, regime filter and an ML model we have,
tested at once on 5-minute index bars, with the multiple-testing problem handled up front.

    python -m ml_data.research.india_edge_hunt_v1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.india_edge_hunt_v1 --root ... --mode confirm   # once, only after dev survivors

Pre-registered in docs/research/india_edge_hunt_v1.md before any real-data run. Paper research only.

Protocol: ~1,000 rules (signal x follow/fade x holding time x day filter) plus two walk-forward ML models.
Discovery 2016-2020: Benjamini-Hochberg FDR 10% over ALL rules. Survivors must then hold, unchanged, in validation
2021-2023 (net mean > 0, t > 2, >= 2 of 3 years positive). Only those go to the sealed 2024-2025 confirm run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

import numpy as np

from . import india_index_v1 as V1

VERSION = "india-edge-hunt-v1-1.0.0"
S = V1.SLOTS
WIN = (3, 63)                          # signals from the 09:30 bar to the 14:30 bar (closed bar -> next open)
HORIZONS = (("30m", 6), ("1h", 12), ("eod", None))
MODES = ("follow", "fade")
DISCOVERY = tuple(range(2016, 2021))
VALIDATION = (2021, 2022, 2023)
CONFIRM_YEARS = V1.CONFIRM_YEARS
FDR_Q = 0.10
VAL_T = 2.0
VAL_POS = 2
ML_SLOTS = tuple(range(3, 58, 6))      # decision bars for the ML model: 09:30, 10:00, ... 13:45
ML_TOP = 0.10                          # trade the 10% most confident predictions (threshold from the prior year)
MIN_TRADES = 30                        # a rule with fewer discovery trades is reported but not tested


# ------------------------------------------------------------------------------------------- indicator kit

def _s(x):
    import pandas as pd
    return pd.Series(x)


def ema(x, n):
    return _s(x).ewm(span=n, adjust=False).mean().to_numpy()


def sma(x, n):
    return _s(x).rolling(n, min_periods=n).mean().to_numpy()


def rstd(x, n):
    return _s(x).rolling(n, min_periods=n).std(ddof=0).to_numpy()


def rmax(x, n):
    return _s(x).rolling(n, min_periods=n).max().to_numpy()


def rmin(x, n):
    return _s(x).rolling(n, min_periods=n).min().to_numpy()


def wilder(x, n):
    return _s(x).ewm(alpha=1.0 / n, adjust=False).mean().to_numpy()


def prev(x, k=1):
    out = np.full_like(x, np.nan, dtype=np.float64)
    out[k:] = x[:-k]
    return out


def xup(a, b):
    """a crosses above b on this bar."""
    a1, b1 = prev(a), prev(b) if np.ndim(b) else b
    with np.errstate(invalid="ignore"):
        return (a > b) & (a1 <= b1)


def xdn(a, b):
    a1, b1 = prev(a), prev(b) if np.ndim(b) else b
    with np.errstate(invalid="ignore"):
        return (a < b) & (a1 >= b1)


def ev(up, dn):
    """+1 / -1 / 0 event array from two boolean arrays (both -> 0)."""
    return up.astype(np.int8) - dn.astype(np.int8)


def rsi(c, n):
    d = np.diff(c, prepend=np.nan)
    up, dn = wilder(np.where(d > 0, d, 0.0), n), wilder(np.where(d < 0, -d, 0.0), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        return 100 - 100 / (1 + up / dn)


def atr(h, l, c, n):
    pc = prev(c)
    tr = np.nanmax(np.vstack([h - l, np.abs(h - pc), np.abs(l - pc)]), axis=0)
    return wilder(tr, n)


def supertrend(h, l, c, n=10, m=3.0):
    a = atr(h, l, c, n)
    mid = (h + l) / 2
    ub, lb = mid + m * a, mid - m * a
    fu, fl = ub.copy(), lb.copy()
    d = np.ones(len(c), dtype=np.int8)
    for i in range(1, len(c)):
        fu[i] = ub[i] if (ub[i] < fu[i - 1] or c[i - 1] > fu[i - 1]) else fu[i - 1]
        fl[i] = lb[i] if (lb[i] > fl[i - 1] or c[i - 1] < fl[i - 1]) else fl[i - 1]
        d[i] = 1 if c[i] > fu[i - 1] else (-1 if c[i] < fl[i - 1] else d[i - 1])
    return d


def heikin_run(o, h, l, c):
    hc = (o + h + l + c) / 4
    ho = np.empty_like(hc)
    ho[0] = (o[0] + c[0]) / 2
    for i in range(1, len(c)):
        ho[i] = (ho[i - 1] + hc[i - 1]) / 2
    col = np.sign(hc - ho)
    run = np.zeros(len(c))
    for i in range(1, len(c)):
        run[i] = run[i - 1] + col[i] if col[i] == np.sign(run[i - 1]) or run[i - 1] == 0 else col[i]
    return col, run


def adx(h, l, c, n=14):
    uh, dl = np.diff(h, prepend=np.nan), -np.diff(l, prepend=np.nan)
    pdm = np.where((uh > dl) & (uh > 0), uh, 0.0)
    ndm = np.where((dl > uh) & (dl > 0), dl, 0.0)
    a = atr(h, l, c, n)
    with np.errstate(divide="ignore", invalid="ignore"):
        pdi, ndi = 100 * wilder(pdm, n) / a, 100 * wilder(ndm, n) / a
        dx = 100 * np.abs(pdi - ndi) / (pdi + ndi)
    return pdi, ndi, wilder(np.nan_to_num(dx), n)


# ------------------------------------------------------------------------------------------- per symbol

class Sym:
    """One symbol: flat 5-minute arrays (days x 75 flattened, gaps forward-filled for indicators), day-level
    arrays, and the computed event matrices (days x 75, +1 / -1 / 0, at the bar's close)."""

    def __init__(self, sym: str, g: V1.Grid):
        import pandas as pd
        self.sym, self.g, self.days = sym, g, g.days
        D = len(g.days)
        f = lambda m: pd.Series(m.reshape(-1)).ffill().to_numpy()  # noqa: E731
        self.o, self.h, self.l, self.c = f(g.o), f(g.h), f(g.l), f(g.c)
        self.D = D
        dh, dl = np.nanmax(g.h, axis=1), np.nanmin(g.l, axis=1)
        dc = pd.Series(g.c[:, S - 1]).ffill().to_numpy()
        self.dh, self.dl, self.dc, self.do = dh, dl, dc, g.o[:, 0]
        self.pdh, self.pdl, self.pdc = prev(dh), prev(dl), prev(dc)

    def grid(self, x):
        return np.asarray(x, dtype=np.float64).reshape(self.D, S)

    def day_level(self, x):
        """Broadcast a per-day array to the 5-minute grid (flattened)."""
        return np.repeat(np.asarray(x, dtype=np.float64), S)


def signals(z: Sym) -> Dict[str, np.ndarray]:
    """Every signal family as a days x 75 int8 matrix (+1 up event, -1 down event at the bar's close)."""
    o, h, l, c = z.o, z.h, z.l, z.c
    slot = np.tile(np.arange(S), z.D)
    out: Dict[str, np.ndarray] = {}
    A14 = atr(h, l, c, 14)

    r14 = rsi(c, 14)
    out["rsi14_70_30"] = ev(xup(r14, 70), xdn(r14, 30))
    r2 = rsi(c, 2)
    with np.errstate(invalid="ignore"):
        out["rsi2_95_5"] = ev(xup(r2, 95), xdn(r2, 5))
    m = ema(c, 12) - ema(c, 26)
    sg = ema(m, 9)
    out["macd_cross"] = ev(xup(m, sg), xdn(m, sg))
    mid, sd = sma(c, 20), rstd(c, 20)
    out["bollinger_20_2"] = ev(xup(c, mid + 2 * sd), xdn(c, mid - 2 * sd))
    with np.errstate(divide="ignore", invalid="ignore"):
        zz = (c - mid) / sd
    out["zscore20_2"] = ev(xup(zz, 2.0), xdn(zz, -2.0))
    out["donchian20"] = ev(xup(c, prev(rmax(h, 20))), xdn(c, prev(rmin(l, 20))))
    e20, a20 = ema(c, 20), atr(h, l, c, 20)
    out["keltner_20_2"] = ev(xup(c, e20 + 2 * a20), xdn(c, e20 - 2 * a20))
    st = supertrend(h, l, c, 10, 3.0).astype(np.float64)
    out["supertrend_10_3"] = ev(xup(st, 0), xdn(st, 0))
    out["ema_9_21"] = ev(xup(ema(c, 9), ema(c, 21)), xdn(ema(c, 9), ema(c, 21)))
    out["ema_20_50"] = ev(xup(e20, ema(c, 50)), xdn(e20, ema(c, 50)))
    hh, ll = rmax(h, 14), rmin(l, 14)
    with np.errstate(divide="ignore", invalid="ignore"):
        k = 100 * (c - ll) / (hh - ll)
    ks = sma(k, 3)
    out["stoch_14_80_20"] = ev(xup(ks, 80), xdn(ks, 20))
    out["williams_r_14"] = ev(xup(k, 80), xdn(k, 20))   # %R = %K - 100: same thresholds, unsmoothed
    tp = (h + l + c) / 3
    mad = _s(tp).rolling(20, min_periods=20).apply(lambda w: np.abs(w - w.mean()).mean(), raw=True).to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        cci = (tp - sma(tp, 20)) / (0.015 * mad)
    out["cci20_100"] = ev(xup(cci, 100), xdn(cci, -100))
    pdi, ndi, ax = adx(h, l, c, 14)
    strong = ax > 25
    out["adx_dmi_25"] = ev(xup(pdi, ndi) & strong, xdn(pdi, ndi) & strong)
    tk = (rmax(h, 9) + rmin(l, 9)) / 2
    kj = (rmax(h, 26) + rmin(l, 26)) / 2
    out["ichimoku_tk"] = ev(xup(tk, kj), xdn(tk, kj))
    col, run = heikin_run(o, h, l, c)
    pr = prev(run)
    out["heikin_flip_3"] = ev((col > 0) & (pr <= -3), (col < 0) & (pr >= 3))
    roc = c / prev(c, 12) - 1
    scale = _s(np.abs(roc)).rolling(1500, min_periods=500).median().shift(1).to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        rz = roc / scale
    out["roc12_2x"] = ev(xup(rz, 2.0), xdn(rz, -2.0))
    out["three_bars"] = ev((c > prev(c)) & (prev(c) > prev(c, 2)) & (prev(c, 2) > prev(c, 3)),
                           (c < prev(c)) & (prev(c) < prev(c, 2)) & (prev(c, 2) < prev(c, 3)))
    o1, c1 = prev(o), prev(c)
    out["engulfing"] = ev((c > o) & (c1 < o1) & (c >= o1) & (o <= c1), (c < o) & (c1 > o1) & (c <= o1) & (o >= c1))
    h1, l1, h2, l2 = prev(h), prev(l), prev(h, 2), prev(l, 2)
    inside = (h1 < h2) & (l1 > l2)
    out["inside_bar_break"] = ev(inside & (c > h2), inside & (c < l2))

    # session-based concepts (no volume in index data: TWAP of the typical price stands in for VWAP)
    tpg = z.grid(tp)
    twap = (np.nancumsum(tpg, axis=1) / np.cumsum(np.isfinite(tpg), axis=1)).reshape(-1)
    same_day = slot > 0
    out["twap_cross"] = ev(xup(c, twap) & same_day, xdn(c, twap) & same_day)
    pdh, pdl = z.day_level(z.pdh), z.day_level(z.pdl)
    out["pdh_pdl_break"] = ev(xup(c, pdh) & same_day, xdn(c, pdl) & same_day)
    P = (z.pdh + z.pdl + z.pdc) / 3
    r1, s1 = z.day_level(2 * P - z.pdl), z.day_level(2 * P - z.pdh)
    out["pivot_r1_s1"] = ev(xup(c, r1) & same_day, xdn(c, s1) & same_day)
    for name, n in (("orb15", 3), ("orb30", 6)):
        gh, gl = z.grid(h), z.grid(l)
        orh = z.day_level(np.nanmax(gh[:, :n], axis=1))
        orl = z.day_level(np.nanmin(gl[:, :n], axis=1))
        after = slot >= n
        out[name] = ev(xup(c, orh) & after, xdn(c, orl) & after)
    rng = z.dh - z.dl
    nr7 = np.zeros(z.D, dtype=bool)
    for i in range(7, z.D):
        nr7[i] = rng[i - 1] <= np.nanmin(rng[i - 7:i - 1])
    out["nr7_orb30"] = out["orb30"] * z.day_level(nr7).astype(np.int8)
    gap = z.do / z.pdc - 1
    gs = _s(np.abs(gap)).rolling(60, min_periods=20).median().shift(1).to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        gz = gap / gs
    gev = np.zeros(z.D * S, dtype=np.int8)
    gev[np.arange(z.D) * S] = np.where(gz >= 1.0, 1, np.where(gz <= -1.0, -1, 0))
    out["gap_1x"] = gev

    for k_, v in out.items():
        v = np.nan_to_num(v).astype(np.int8)
        out[k_] = v.reshape(z.D, S)
    z.atr14 = A14
    return out


SIGNAL_WINDOWS = {"gap_1x": (0, 0)}


# ----------------------------------------------------------------------------------------------- filters

def day_filters(z: Sym, gex_reg=None) -> Dict[str, Callable[[int], np.ndarray]]:
    """name -> f(side) giving a per-day boolean: may a trade on this side be taken that day? Uses only data known
    before the session opens."""
    dc = z.dc
    sma50 = prev(sma(dc, 50))
    trend = np.sign(z.pdc - sma50)
    ret = np.diff(np.log(dc), prepend=np.nan)
    rv = prev(rstd(ret, 20))
    rv_med = _s(rv).rolling(250, min_periods=120).median().to_numpy()
    hi, lo = rv > rv_med, rv < rv_med
    exp = V1.expiry_mask(z.sym, z.days)
    f: Dict[str, Callable[[int], np.ndarray]] = {
        "all": lambda s: np.ones(z.D, dtype=bool),
        "with_trend50": lambda s: trend == s,
        "high_vol": lambda s: hi,
        "low_vol": lambda s: lo,
        "expiry_day": lambda s: exp,
    }
    if gex_reg is not None:
        r = np.asarray(gex_reg, dtype=np.float64)
        f["short_gamma"] = lambda s: r == -1
        f["long_gamma"] = lambda s: r == 1
    return f


# ------------------------------------------------------------------------------------------------ trades

def first_trades(z: Sym, E: np.ndarray, mode: str, hold: Optional[int], allow: Callable[[int], np.ndarray],
                 window: Tuple[int, int]):
    """First allowed event per day -> (day index, side, gross return, cost). Entry next bar's open."""
    side_m = E.astype(np.int8) * (1 if mode == "follow" else -1)
    a, b = window
    mask = np.zeros_like(side_m, dtype=bool)
    mask[:, a:b + 1] = side_m[:, a:b + 1] != 0
    lo, sh = allow(1), allow(-1)
    mask &= np.where(side_m > 0, lo[:, None], sh[:, None])
    has = mask.any(axis=1)
    di = np.where(has)[0]
    if not len(di):
        return di, di, np.zeros(0), np.zeros(0)
    s0 = mask[di].argmax(axis=1)
    side = side_m[di, s0].astype(np.int8)
    ent = s0 + 1
    ex = np.full_like(ent, V1.EXIT_SLOT) if hold is None else np.minimum(ent + hold, V1.EXIT_SLOT)
    ok = ent < ex
    di, side, ent, ex = di[ok], side[ok], ent[ok], ex[ok]
    pe, px = z.g.o[di, ent], z.g.o[di, ex]
    ok = np.isfinite(pe) & np.isfinite(px)
    di, side, pe, px = di[ok], side[ok], pe[ok], px[ok]
    return di, side, side * (px / pe - 1.0), V1.round_trip_cost(z.sym, pe)


class Book:
    """Common session calendar; turns per-symbol trades into the daily net series (sum over symbols / 2)."""

    def __init__(self, zs: Dict[str, Sym]):
        import pandas as pd
        self.days = pd.DatetimeIndex(sorted(set().union(*[set(z.days) for z in zs.values()])))
        self.pos = {s: self.days.get_indexer(z.days) for s, z in zs.items()}
        self.year = self.days.year.to_numpy()

    def daily(self, parts, cost_mult=1.0):
        d = np.zeros(len(self.days))
        for sym, di, ret, cost in parts:
            np.add.at(d, self.pos[sym][di], ret - cost * cost_mult)
        return d / len(V1.SYMBOLS)


def stats(book: Book, parts, years: Sequence[int], cost_mult=1.0) -> Dict[str, Any]:
    d = book.daily(parts, cost_mult)
    m = np.isin(book.year, years)
    x = d[m]
    n = int(sum(int(np.isin(book.year[book.pos[s][di]], years).sum()) for s, di, _, _ in parts))
    sd = float(x.std(ddof=1)) if len(x) > 1 else 0.0
    t = float(x.mean() / (sd / math.sqrt(len(x)))) if sd > 0 else 0.0
    by = {int(y): round(float(d[book.year == y].mean() * 1e4), 3) for y in years if (book.year == y).any()}
    gross = [r[np.isin(book.year[book.pos[s][di]], years)] for s, di, r, _ in parts]
    cost = [c[np.isin(book.year[book.pos[s][di]], years)] for s, di, _, c in parts]
    g, c = np.concatenate(gross) if gross else np.zeros(0), np.concatenate(cost) if cost else np.zeros(0)
    return {"daily_bps": round(float(x.mean() * 1e4), 4) if len(x) else 0.0, "t": round(t, 3), "trades": n,
            "by_year": by, "gross_bps": round(float(g.mean() * 1e4), 3) if len(g) else None,
            "cost_bps": round(float(c.mean() * 1e4), 3) if len(c) else None,
            "win": round(float((g - c > 0).mean()), 3) if len(g) else None}


def p_one_sided(t: float, n: int) -> float:
    from scipy import stats as ss
    return float(ss.t.sf(t, max(n - 1, 1)))


def bh(pvals: Sequence[float], q: float) -> np.ndarray:
    """Benjamini-Hochberg: boolean array of rejections at FDR q."""
    p = np.asarray(pvals, dtype=np.float64)
    n = len(p)
    if not n:
        return np.zeros(0, dtype=bool)
    order = np.argsort(p)
    thr = q * np.arange(1, n + 1) / n
    ok = p[order] <= thr
    k = np.max(np.where(ok)[0]) + 1 if ok.any() else 0
    rej = np.zeros(n, dtype=bool)
    rej[order[:k]] = True
    return rej


# ---------------------------------------------------------------------------------------------------- ML

FEATURES = ("rsi14", "rsi2", "macd_atr", "bb_z", "stoch", "cci", "adx", "di_diff", "e20_atr", "e50_atr", "tk_atr",
            "supertrend", "ha_run", "twap_atr", "pdh_atr", "pdl_atr", "r1_atr", "s1_atr", "orb_pos", "gap_z",
            "roc_z", "prev_day_ret", "rv_rel", "trend50", "expiry", "dow", "slot", "gex")


def features(z: Sym, gex_reg=None) -> np.ndarray:
    """days x 75 x F feature cube at each bar's close (all known at that close)."""
    o, h, l, c = z.o, z.h, z.l, z.c
    a = atr(h, l, c, 14)
    with np.errstate(divide="ignore", invalid="ignore"):
        A = lambda x: x / a  # noqa: E731
        m = ema(c, 12) - ema(c, 26)
        hh, ll = rmax(h, 14), rmin(l, 14)
        tp = (h + l + c) / 3
        tpg = z.grid(tp)
        twap = (np.nancumsum(tpg, axis=1) / np.cumsum(np.isfinite(tpg), axis=1)).reshape(-1)
        pdi, ndi, ax = adx(h, l, c, 14)
        P = (z.pdh + z.pdl + z.pdc) / 3
        gh, gl = z.grid(h), z.grid(l)
        orh = z.day_level(np.nanmax(gh[:, :3], axis=1))
        orl = z.day_level(np.nanmin(gl[:, :3], axis=1))
        gap = z.do / z.pdc - 1
        roc = c / prev(c, 12) - 1
        dc = z.dc
        ret = np.diff(np.log(dc), prepend=np.nan)
        rv = prev(rstd(ret, 20))
        cols = {
            "rsi14": rsi(c, 14), "rsi2": rsi(c, 2), "macd_atr": A(m - ema(m, 9)),
            "bb_z": (c - sma(c, 20)) / rstd(c, 20), "stoch": 100 * (c - ll) / (hh - ll),
            "cci": (tp - sma(tp, 20)) / (0.015 * rstd(tp, 20)), "adx": ax, "di_diff": pdi - ndi,
            "e20_atr": A(c - ema(c, 20)), "e50_atr": A(c - ema(c, 50)),
            "tk_atr": A((rmax(h, 9) + rmin(l, 9)) / 2 - (rmax(h, 26) + rmin(l, 26)) / 2),
            "supertrend": supertrend(h, l, c).astype(float), "ha_run": heikin_run(o, h, l, c)[1],
            "twap_atr": A(c - twap), "pdh_atr": A(c - z.day_level(z.pdh)), "pdl_atr": A(c - z.day_level(z.pdl)),
            "r1_atr": A(c - z.day_level(2 * P - z.pdl)), "s1_atr": A(c - z.day_level(2 * P - z.pdh)),
            "orb_pos": (c - orl) / (orh - orl),
            "gap_z": z.day_level(gap / _s(np.abs(gap)).rolling(60, min_periods=20).median().shift(1).to_numpy()),
            "roc_z": roc / _s(np.abs(roc)).rolling(1500, min_periods=500).median().shift(1).to_numpy(),
            "prev_day_ret": z.day_level(z.pdc / prev(z.pdc) - 1),
            "rv_rel": z.day_level(rv / _s(rv).rolling(250, min_periods=120).median().to_numpy()),
            "trend50": z.day_level(np.sign(z.pdc - prev(sma(dc, 50)))),
            "expiry": z.day_level(V1.expiry_mask(z.sym, z.days).astype(float)),
            "dow": z.day_level(z.days.day_of_week.to_numpy().astype(float)),
            "slot": np.tile(np.arange(S, dtype=float), z.D),
            "gex": z.day_level(np.full(z.D, np.nan) if gex_reg is None else np.asarray(gex_reg, float)),
        }
    X = np.stack([np.asarray(cols[k], dtype=np.float64) for k in FEATURES], axis=1)
    X[~np.isfinite(X)] = np.nan
    return X.reshape(z.D, S, len(FEATURES))


def ml_trades(zs: Dict[str, Sym], feats: Dict[str, np.ndarray], hold: Optional[int], years: Sequence[int],
              seed: int = 0):
    """Walk-forward by year: fit on years < y-1, set the confidence threshold on year y-1 (top ML_TOP), refit on
    years < y, trade year y. Per symbol a day: the first decision bar at or above the threshold, side = predicted
    direction, entry next open. Label = direction of the gross move over the same holding time."""
    from sklearn.ensemble import HistGradientBoostingClassifier
    rows_X, rows_y, rows_meta = [], [], []
    for sym, z in zs.items():
        X = feats[sym]
        for s0 in ML_SLOTS:
            ent = s0 + 1
            ex = V1.EXIT_SLOT if hold is None else min(ent + hold, V1.EXIT_SLOT)
            pe, px = z.g.o[:, ent], z.g.o[:, ex]
            r = px / pe - 1
            ok = np.isfinite(r)
            di = np.where(ok)[0]
            rows_X.append(X[di, s0, :])
            rows_y.append((r[di] > 0).astype(int))
            rows_meta.append(np.column_stack([np.full(len(di), list(zs).index(sym)), di, np.full(len(di), s0),
                                              r[di], z.days.year.to_numpy()[di], pe[di]]))
    Xa, ya, meta = np.vstack(rows_X), np.concatenate(rows_y), np.vstack(rows_meta)
    Xa = Xa[:, np.isfinite(Xa).any(axis=0)]          # e.g. the gamma column when there is no bhavcopy
    yr = meta[:, 4].astype(int)
    syms = list(zs)
    out: Dict[str, List[Tuple[int, int, float]]] = {s: [] for s in syms}
    thresholds = {}

    def fit(mask):
        m = HistGradientBoostingClassifier(max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
                                           min_samples_leaf=200, l2_regularization=1.0, random_state=seed)
        return m.fit(Xa[mask], ya[mask])

    for y in years:
        cal = yr == y - 1
        if not (yr < y - 1).any() or not cal.any():
            continue
        p_cal = fit(yr < y - 1).predict_proba(Xa[cal])[:, 1]
        thr = float(np.quantile(np.abs(p_cal - 0.5), 1 - ML_TOP))
        thresholds[y] = round(thr, 4)
        te = yr == y
        p = fit(yr < y).predict_proba(Xa[te])[:, 1]
        conf = np.abs(p - 0.5)
        mt = meta[te]
        take = conf >= thr
        seen = set()
        order = np.lexsort((mt[:, 2], mt[:, 1], mt[:, 0]))
        for i in order:
            if not take[i]:
                continue
            key = (int(mt[i, 0]), int(mt[i, 1]))
            if key in seen:
                continue
            seen.add(key)
            side = 1 if p[i] > 0.5 else -1
            out[syms[key[0]]].append((key[1], side * float(mt[i, 3]), float(mt[i, 5])))
    parts = []
    for sym, rows in out.items():
        if not rows:
            continue
        di = np.array([r[0] for r in rows], dtype=int)
        ret = np.array([r[1] for r in rows])
        cost = V1.round_trip_cost(sym, np.array([r[2] for r in rows]))
        parts.append((sym, di, ret, cost))
    return parts, thresholds


# ---------------------------------------------------------------------------------------------------- run

def config_hash() -> str:
    cfg = {"v": VERSION, "v1": V1.config_hash(), "win": WIN, "h": HORIZONS, "modes": MODES, "disc": DISCOVERY,
           "val": VALIDATION, "q": FDR_Q, "val_t": VAL_T, "val_pos": VAL_POS, "ml": [ML_SLOTS, ML_TOP, FEATURES],
           "min_trades": MIN_TRADES, "sw": SIGNAL_WINDOWS}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _gex(root: Path, grids, load_years, log):
    try:
        from . import india_gex_v1 as G
        opt = G.load_bhav(root, load_years)
        if opt is None or not len(opt):
            raise FileNotFoundError("no bhavcopy")
        reg = G.regimes(G.gex_series(opt, G.daily_close(grids)))
        return {s: G.regime_for_sessions(reg[s], grids[s].days).to_numpy() for s in grids if s in reg}
    except (FileNotFoundError, SystemExit, KeyError, ValueError) as e:
        log(f"[edge] GEX regime not available ({e}); the gamma filters are skipped")
        return {}


def build(root: Path, load_years, log, t0, with_gex=True):
    grids = V1.load(root, load_years)
    zs = {s: Sym(s, g) for s, g in grids.items()}
    gex = _gex(root, grids, load_years, log) if with_gex else {}
    sigs = {s: signals(z) for s, z in zs.items()}
    filt = {s: day_filters(z, gex.get(s)) for s, z in zs.items()}
    log(f"[edge] {', '.join(f'{s}: {z.D}' for s, z in zs.items())} sessions, {len(next(iter(sigs.values())))} "
        f"signals, filters {list(next(iter(filt.values())))} ({time.time() - t0:.0f}s)")
    return zs, gex, sigs, filt


def rule_parts(zs, sigs, filt, sig, mode, hold, fname):
    parts = []
    for s, z in zs.items():
        if fname not in filt[s]:
            continue
        di, side, ret, cost = first_trades(z, sigs[s][sig], mode, hold, filt[s][fname],
                                           SIGNAL_WINDOWS.get(sig, WIN))
        parts.append((s, di, ret, cost))
    return parts


def _md(rep: Dict[str, Any]) -> str:
    L = [f"# Nifty / Bank Nifty edge hunt v1, {rep['mode']}", "",
         f"config {rep['config_hash']} · {rep['n_tested']} rules tested (+ {rep['n_ml']} ML models) · "
         f"discovery {rep['discovery']} · validation {rep['validation']} · FDR {FDR_Q:.0%}", "",
         f"- Pure luck: with {rep['n_tested']} tries the best t is expected near **{rep['null_max_t']:.2f}** even "
         f"if nothing works.",
         f"- Discovery: {rep['n_disc_positive']} rules net-positive, best t {rep['best_disc_t']:.2f}; "
         f"**{rep['n_fdr']}** survive FDR.",
         f"- Of the discovery top 50 (by t), **{rep['top50_val_positive']}/50** stay net-positive in validation "
         f"(about 25 expected if they are luck).",
         f"- Gross (before costs): {rep['n_gross_fdr']} rules pass FDR on gross returns (signal exists, costs "
         f"may still eat it).",
         f"- **Final survivors (FDR + validation): {len(rep['survivors'])}**", ""]
    if rep["survivors"]:
        L += ["| Rule | Disc t | Disc bps/day | Val t | Val bps/day | Val by year | Gross / cost bps |",
              "|---|---|---|---|---|---|---|"]
        for r in rep["survivors"][:40]:
            L.append(f"| {r['rule']} | {r['disc']['t']:.2f} | {r['disc']['daily_bps']:.2f} | {r['val']['t']:.2f} | "
                     f"{r['val']['daily_bps']:.2f} | {r['val']['by_year']} | {r['val']['gross_bps']} / "
                     f"{r['val']['cost_bps']} |")
        if len(rep["survivors"]) > 40:
            L.append(f"\n({len(rep['survivors']) - 40} more in report.json)")
        L.append("")
    if rep.get("confirm"):
        L += ["## Confirm 2024-2025 (survivors only)", "", "| Rule | t | bps/day | by year | trades | PASS |",
              "|---|---|---|---|---|---|"]
        for r in rep["confirm"]:
            L.append(f"| {r['rule']} | {r['t']:.2f} | {r['daily_bps']:.2f} | {r['by_year']} | {r['trades']} | "
                     f"{'PASS' if r['pass'] else 'FAIL'} |")
        L.append("")
    L += ["## Top 25 by discovery t (net of costs)", "",
          "| Rule | Disc t | Disc bps/day | trades | win | FDR | Val t | Val bps/day | Val by year |",
          "|---|---|---|---|---|---|---|---|---|"]
    for r in rep["top"]:
        L.append(f"| {r['rule']} | {r['disc']['t']:.2f} | {r['disc']['daily_bps']:.2f} | {r['disc']['trades']} | "
                 f"{r['disc']['win']} | {'yes' if r['fdr'] else 'no'} | {r['val']['t']:.2f} | "
                 f"{r['val']['daily_bps']:.2f} | {r['val']['by_year']} |")
    L += ["", "## Top 15 by discovery gross t (no costs)", "",
          "| Rule | Gross t | Gross bps/trade | Cost bps | Net disc t | Val gross t |", "|---|---|---|---|---|---|"]
    for r in rep["top_gross"]:
        L.append(f"| {r['rule']} | {r['disc_gross']['t']:.2f} | {r['disc']['gross_bps']} | {r['disc']['cost_bps']} | "
                 f"{r['disc']['t']:.2f} | {r['val_gross']['t']:.2f} |")
    L += ["", "## Best per signal family (net, discovery)", "", "| Signal | Best rule | Disc t | Val t |",
          "|---|---|---|---|"]
    for f, r in rep["by_family"].items():
        L.append(f"| {f} | {r['rule']} | {r['disc']['t']:.2f} | {r['val']['t']:.2f} |")
    L += ["", "## ML (walk-forward, all features, top 10% confidence)", "",
          "| Model | Disc t | Disc bps/day | trades | win | FDR | Val t | Val bps/day | Val by year |",
          "|---|---|---|---|---|---|---|---|---|"]
    for r in rep["ml"]:
        L.append(f"| {r['rule']} | {r['disc']['t']:.2f} | {r['disc']['daily_bps']:.2f} | {r['disc']['trades']} | "
                 f"{r['disc']['win']} | {'yes' if r['fdr'] else 'no'} | {r['val']['t']:.2f} | "
                 f"{r['val']['daily_bps']:.2f} | {r['val']['by_year']} |")
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO, with_ml: bool = True, with_gex: bool = True) -> Dict[str, Any]:
    t0 = time.time()
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    base = root / "derived" / "models" / "india_edge_hunt_v1"
    dev_rep = None
    if mode == "confirm":
        rs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        ok = [r for r in rs if r.get("mode") == "dev" and r.get("config_hash") == config_hash() and r.get("survivors")]
        if not ok:
            raise SystemExit("confirm refused: no dev run with survivors and this exact config (2024-2025 stay sealed)")
        dev_rep = ok[-1]
    last = max(VALIDATION) if mode == "dev" else max(CONFIRM_YEARS)
    load_years = tuple(range(V1.FIRST_YEAR, last + 1))
    zs, gex, sigs, filt = build(root, load_years, log, t0, with_gex)
    book = Book(zs)
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "config_hash": config_hash(),
                           "discovery": list(DISCOVERY), "validation": list(VALIDATION)}
    fnames = list(next(iter(filt.values())))

    if mode == "confirm":
        res = []
        for r in dev_rep["survivors"]:
            sp = r["spec"]
            if sp.get("ml"):
                parts, _ = ml_trades(zs, {s: features(z, gex.get(s)) for s, z in zs.items()},
                                     None if sp["hold"] is None else sp["hold"], CONFIRM_YEARS)
            else:
                parts = rule_parts(zs, sigs, filt, sp["signal"], sp["mode"], sp["hold"], sp["filter"])
            s = stats(book, parts, CONFIRM_YEARS)
            s["rule"] = r["rule"]
            s["pass"] = bool(s["daily_bps"] > 0 and s["t"] > VAL_T and all(v > 0 for v in s["by_year"].values()))
            res.append(s)
        rep.update({"confirm": res, "survivors": dev_rep["survivors"], "n_tested": dev_rep["n_tested"],
                    "n_ml": dev_rep["n_ml"], "null_max_t": dev_rep["null_max_t"], "n_disc_positive":
                    dev_rep["n_disc_positive"], "best_disc_t": dev_rep["best_disc_t"], "n_fdr": dev_rep["n_fdr"],
                    "top50_val_positive": dev_rep["top50_val_positive"], "n_gross_fdr": dev_rep["n_gross_fdr"],
                    "top": [], "top_gross": [], "by_family": {}, "ml": []})
    else:
        rows = []
        for sig in sigs[next(iter(sigs))]:
            for mode_ in MODES:
                for hname, hold in HORIZONS:
                    for fn in fnames:
                        parts = rule_parts(zs, sigs, filt, sig, mode_, hold, fn)
                        disc = stats(book, parts, DISCOVERY)
                        rows.append({"rule": f"{sig}|{mode_}|{hname}|{fn}", "family": sig,
                                     "spec": {"signal": sig, "mode": mode_, "hold": hold, "filter": fn},
                                     "parts": parts, "disc": disc})
        log(f"[edge] {len(rows)} rules built ({time.time() - t0:.0f}s)")
        ml_rows = []
        if with_ml:
            feats = {s: features(z, gex.get(s)) for s, z in zs.items()}
            for hname, hold in (("1h", 12), ("eod", None)):
                parts, thr = ml_trades(zs, feats, hold, DISCOVERY + VALIDATION)
                ml_rows.append({"rule": f"ml_gbm|{hname}", "family": "ml", "thresholds": thr,
                                "spec": {"ml": True, "hold": hold}, "parts": parts,
                                "disc": stats(book, parts, DISCOVERY)})
                log(f"[edge] ML {hname} done ({time.time() - t0:.0f}s)")
        allr = [r for r in rows + ml_rows if r["disc"]["trades"] >= MIN_TRADES]
        n_days = int(np.isin(book.year, DISCOVERY).sum())
        pv = [p_one_sided(r["disc"]["t"], n_days) for r in allr]
        rej = bh(pv, FDR_Q)
        for r, p_, k in zip(allr, pv, rej):
            r["p"], r["fdr"] = p_, bool(k)
            r["val"] = stats(book, r["parts"], VALIDATION)
            r["disc_gross"] = stats(book, r["parts"], DISCOVERY, cost_mult=0.0)
        gp = [p_one_sided(r["disc_gross"]["t"], n_days) for r in allr]
        grej = bh(gp, FDR_Q)
        for r in allr:
            v = r["val"]
            pos = sum(1 for y in VALIDATION if v["by_year"].get(y, -1) > 0)
            r["survives"] = bool(r["fdr"] and v["daily_bps"] > 0 and v["t"] > VAL_T and pos >= VAL_POS)
        by_t = sorted(allr, key=lambda r: -r["disc"]["t"])
        clean = lambda r: {k: v for k, v in r.items() if k != "parts"}  # noqa: E731
        fam: Dict[str, Any] = {}
        for r in by_t:
            if r["family"] not in fam and r["family"] != "ml":
                fam[r["family"]] = clean(r)
        top_gross = sorted(allr, key=lambda r: -r["disc_gross"]["t"])[:15]
        for r in top_gross:
            r["val_gross"] = stats(book, r["parts"], VALIDATION, cost_mult=0.0)
        n_tested = len(allr)
        rep.update({
            "n_tested": n_tested, "n_ml": len(ml_rows), "n_skipped_few_trades": len(rows) + len(ml_rows) - n_tested,
            "null_max_t": math.sqrt(2 * math.log(max(n_tested, 2))),
            "n_disc_positive": sum(1 for r in allr if r["disc"]["daily_bps"] > 0),
            "best_disc_t": by_t[0]["disc"]["t"] if by_t else 0.0,
            "n_fdr": int(rej.sum()), "n_gross_fdr": int(grej.sum()),
            "top50_val_positive": sum(1 for r in by_t[:50] if r["val"]["daily_bps"] > 0),
            "survivors": [clean(r) for r in by_t if r["survives"]],
            "top": [clean(r) for r in by_t[:25]],
            "top_gross": [clean(r) for r in top_gross],
            "by_family": fam,
            "ml": [clean(r) for r in allr if r["family"] == "ml"],
        })
    rep["caveats"] = [
        "Index spot stands in for futures; costs are today's NSE futures round trip (~6.9 bp), charged per trade.",
        "No volume in Kite index bars: VWAP is a TWAP of the typical price; volume indicators (OBV, MFI) are absent.",
        "One trade per symbol per rule per day (the first allowed signal); no stops, fixed holding time.",
        "Filters (trend, volatility, expiry, gamma) use only data known before the session; gamma needs the bhavcopy.",
        "BH-FDR assumes the tests are roughly independent; these rules overlap heavily, so FDR is a guide, and the "
        "untouched validation years are the real check.",
        "Paper research only; going live needs the README checklist.",
    ]
    rep["run_id"] = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    od = base / rep["run_id"]
    od.mkdir(parents=True, exist_ok=True)
    if mode == "confirm":
        with open(base / "confirm_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"run_id": rep["run_id"], "config_hash": rep["config_hash"]}) + "\n")
    (od / "report.json").write_text(json.dumps(rep, indent=1, default=str) + "\n", encoding="utf-8")
    (od / "report.md").write_text(_md(rep), encoding="utf-8")
    out.write(_md(rep))
    log(f"[edge] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.india_edge_hunt_v1",
                                 description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    ap.add_argument("--no-ml", action="store_true")
    ap.add_argument("--no-gex", action="store_true")
    a = ap.parse_args(argv)
    from ..pipeline.bulk_us_cli import validate_destination_root
    run(validate_destination_root(Path(a.root)), mode=a.mode, out=stdout or sys.stdout, with_ml=not a.no_ml,
        with_gex=not a.no_gex)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
