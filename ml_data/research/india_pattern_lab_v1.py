"""Nifty / Bank Nifty pattern lab v1: price-action concepts as features (candlesticks, support / resistance, SMC,
indicators), a pattern catalogue, a walk-forward gradient-boosting model and its confidence table. Research only: no
strategy or trade comes out of this run.

    python -m ml_data.research.india_pattern_lab_v1 --root E:\\trading-bot\\us_equity_store

Pre-registered in docs/research/india_pattern_lab_v1.md before any real-data run.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO

import numpy as np

from . import india_index_v1 as V1
from . import india_smc_ob_v1 as S

VERSION = "india-pattern-lab-v1-1.0.0"
TF = "15m"
YEARS = tuple(range(2015, 2024))
ERAS = {"2016-2019": (2016, 2019), "2020-2023": (2020, 2023)}
OOS_YEARS = tuple(range(2018, 2024))
ROUND = {"NIFTY": 100.0, "BANKNIFTY": 500.0}
EXIT_OFF = S.EXIT_AT["15m"]
SIG_FROM, SIG_TO = 0, 300            # signal bar start offsets: entry (next bar) 09:30 .. 14:30
FVG_MIN_ATR, FVG_MAX_AGE = 0.1, 24
FLIP_BARS, FLIP_TOL = 30, 0.25
TOUCH_BARS, TOUCH_TOL = 100, 0.25
MIN_N, T_SINGLE, T_PAIR = 200, 2.0, 3.0
BUCKETS = ((0.50, 0.55), (0.55, 0.60), (0.60, 0.65), (0.65, 0.70), (0.70, 1.01))
THETAS = (0.55, 0.60, 0.65, 0.70)
T_LEVEL, MIN_TRADES, YEARS_NEEDED = 3.0, 100, 5
TREE = dict(max_depth=3, min_samples_leaf=1000, random_state=0)
K_CLUSTERS, SHAPE_BARS = 30, 6
DISC_TRAIN, DISC_TEST = (2016, 2019), (2020, 2023)
T_DISC = 3.0
HGB = dict(max_iter=300, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=200, l2_regularization=1.0,
           random_state=0)

BULL = ["hammer", "inv_hammer", "marubozu_bull", "engulf_bull", "harami_bull", "piercing", "morning_star",
        "three_soldiers", "doji_dragonfly", "sweep_bull", "fvg_bull_new", "in_bull_fvg", "in_bull_ob", "flip_up",
        "choch_up", "bos_up"]
BEAR = ["hanging_man", "shooting_star", "marubozu_bear", "engulf_bear", "harami_bear", "dark_cloud", "evening_star",
        "three_crows", "doji_gravestone", "sweep_bear", "fvg_bear_new", "in_bear_fvg", "in_bear_ob", "flip_down",
        "choch_down", "bos_down"]
NEUTRAL = ["doji", "doji_long_legged", "spinning_top", "inside_bar", "outside_bar"]


# --------------------------------------------------------------------------------------------- features

def rsi(c: np.ndarray, n: int = 14) -> np.ndarray:
    d = np.diff(c, prepend=c[0])
    up, dn = np.clip(d, 0, None), np.clip(-d, 0, None)
    a = 1.0 / n
    ru, rd = np.empty_like(c), np.empty_like(c)
    ru[0], rd[0] = up[0], dn[0]
    for i in range(1, len(c)):
        ru[i] = a * up[i] + (1 - a) * ru[i - 1]
        rd[i] = a * dn[i] + (1 - a) * rd[i - 1]
    return 100 - 100 / (1 + ru / np.where(rd == 0, 1e-12, rd))


def candles(b: S.Bars, e20: np.ndarray) -> Dict[str, np.ndarray]:
    O, H, L, C = b.o, b.h, b.l, b.c
    r = H - L
    rr = np.where(r > 0, r, np.nan)
    body = np.abs(C - O)
    u = H - np.maximum(O, C)
    w = np.minimum(O, C) - L
    bull, bear = C > O, C < O
    up_ctx = np.r_[False, C[:-1] > e20[:-1]]
    dn_ctx = np.r_[False, C[:-1] < e20[:-1]]
    p = lambda x: np.r_[np.full(1, np.nan), x[:-1]]  # noqa: E731
    p2 = lambda x: np.r_[np.full(2, np.nan), x[:-2]]  # noqa: E731
    with np.errstate(invalid="ignore"):
        doji = body <= 0.1 * rr
        lw = (body > 0.1 * rr) & (w >= 2 * body) & (u <= 0.25 * rr)
        uw = (body > 0.1 * rr) & (u >= 2 * body) & (w <= 0.25 * rr)
        big = lambda bb, rg: bb >= 0.5 * rg  # noqa: E731
        pO, pC, pH, pL, pB, pR = p(O), p(C), p(H), p(L), p(body), p(r)
        pbull, pbear = pC > pO, pC < pO
        f = {
            "doji": doji, "doji_long_legged": doji & (u >= 0.3 * rr) & (w >= 0.3 * rr),
            "doji_dragonfly": doji & (u <= 0.1 * rr) & (w >= 0.6 * rr),
            "doji_gravestone": doji & (w <= 0.1 * rr) & (u >= 0.6 * rr),
            "hammer": lw & dn_ctx, "hanging_man": lw & up_ctx, "inv_hammer": uw & dn_ctx, "shooting_star": uw & up_ctx,
            "marubozu_bull": bull & (body >= 0.9 * rr), "marubozu_bear": bear & (body >= 0.9 * rr),
            "spinning_top": (body > 0.1 * rr) & (body <= 0.3 * rr) & (u >= 0.25 * rr) & (w >= 0.25 * rr),
            "engulf_bull": pbear & bull & (O <= pC) & (C >= pO) & (body > pB),
            "engulf_bear": pbull & bear & (O >= pC) & (C <= pO) & (body > pB),
            "harami_bull": pbear & big(pB, pR) & bull & (np.maximum(O, C) <= pO) & (np.minimum(O, C) >= pC),
            "harami_bear": pbull & big(pB, pR) & bear & (np.maximum(O, C) <= pC) & (np.minimum(O, C) >= pO),
            "piercing": pbear & big(pB, pR) & (O <= pC) & (C > (pO + pC) / 2) & (C < pO),
            "dark_cloud": pbull & big(pB, pR) & (O >= pC) & (C < (pO + pC) / 2) & (C > pO),
            "inside_bar": (H < pH) & (L > pL), "outside_bar": (H > pH) & (L < pL),
        }
        p2O, p2C, p2B, p2R = p2(O), p2(C), p2(body), p2(r)
        f["morning_star"] = (p2C < p2O) & big(p2B, p2R) & (pB <= 0.3 * pR) & bull & (C > (p2O + p2C) / 2)
        f["evening_star"] = (p2C > p2O) & big(p2B, p2R) & (pB <= 0.3 * pR) & bear & (C < (p2O + p2C) / 2)
        sb = bull & big(body, r)
        sr = bear & big(body, r)
        f["three_soldiers"] = sb & np.r_[False, sb[:-1]] & np.r_[False, False, sb[:-2]] & (C > pC) & (pC > p2C)
        f["three_crows"] = sr & np.r_[False, sr[:-1]] & np.r_[False, False, sr[:-2]] & (C < pC) & (pC < p2C)
    return {k: np.nan_to_num(v.astype(float)) for k, v in f.items()}


def features(sym: str, g: V1.Grid) -> Dict[str, Any]:
    """All concept features of one symbol's 15-minute bars, plus labels. Arrays aligned to the bars."""
    b = S.bars_from_grid(g, TF)
    n = b.n
    A = S.atr(b)
    e20, e50 = S.ema(b.c, 20), S.ema(b.c, 50)
    F: Dict[str, np.ndarray] = dict(candles(b, e20))
    evs = {e["i"]: e for e in S.structure_events(b)}
    cols = ["d_swing_high", "d_swing_low", "touch_high", "touch_low", "d_pdh", "d_pdl", "d_pdc", "d_round",
            "flip_up", "flip_down", "trend", "choch_dir", "bars_since_choch", "bos_dir", "bars_since_bos",
            "bos_since_choch", "break_now", "choch_up", "choch_down", "bos_up", "bos_down", "sweep_bull", "sweep_bear",
            "fvg_bull_new", "fvg_bear_new", "in_bull_fvg", "in_bear_fvg", "in_bull_ob", "in_bear_ob"]
    for c in cols:
        F[c] = np.full(n, np.nan if c.startswith("d_") else 0.0)
    # previous-day levels
    day_change = np.r_[True, b.day[1:] != b.day[:-1]]
    pdh = pdl = pdc = np.nan
    cur_h, cur_l = -np.inf, np.inf
    sh = sl = None                         # (price, index) of last confirmed swings
    trend = choch_dir = bos_dir = 0
    last_choch = last_bos = -10 ** 9
    bos_since = 0
    last_break = None                      # (dir, level, i)
    fvg_bull: List[List[float]] = []       # [bottom, top, born]
    fvg_bear: List[List[float]] = []
    ob = {1: None, -1: None}               # armed zones: dict(hi, lo, stop, at)
    pend = {1: None, -1: None}
    fr = S.FRACTAL
    day_open = b.o[0]
    for i in range(n):
        if day_change[i] and i > 0:
            pdh, pdl, pdc = cur_h, cur_l, b.c[i - 1]
            cur_h, cur_l = -np.inf, np.inf
            day_open = b.o[i]
        cur_h, cur_l = max(cur_h, b.h[i]), min(cur_l, b.l[i])
        a = A[i]
        j = i - fr
        if j >= fr:
            if b.h[j] > b.h[j - fr:j].max() and b.h[j] >= b.h[j + 1:j + fr + 1].max():
                sh = (b.h[j], j)
            if b.l[j] < b.l[j - fr:j].min() and b.l[j] <= b.l[j + 1:j + fr + 1].min():
                sl = (b.l[j], j)
        ok = np.isfinite(a) and a > 0
        if ok:
            if sh:
                F["d_swing_high"][i] = (sh[0] - b.c[i]) / a
                lo = max(0, i - TOUCH_BARS)
                F["touch_high"][i] = float(np.sum(np.abs(b.h[lo:i + 1] - sh[0]) <= TOUCH_TOL * a))
            if sl:
                F["d_swing_low"][i] = (b.c[i] - sl[0]) / a
                lo = max(0, i - TOUCH_BARS)
                F["touch_low"][i] = float(np.sum(np.abs(b.l[lo:i + 1] - sl[0]) <= TOUCH_TOL * a))
            if np.isfinite(pdh):
                F["d_pdh"][i], F["d_pdl"][i], F["d_pdc"][i] = ((b.c[i] - x) / a for x in (pdh, pdl, pdc))
            rn = ROUND[sym]
            F["d_round"][i] = abs(b.c[i] - round(b.c[i] / rn) * rn) / a
            if sl and b.l[i] < sl[0] < b.c[i]:
                F["sweep_bull"][i] = 1.0
            if sh and b.h[i] > sh[0] > b.c[i]:
                F["sweep_bear"][i] = 1.0
        e = evs.get(i)
        if e is not None:
            d = e["dir"]
            if e["kind"] == "CHOCH":
                choch_dir, last_choch, bos_since = d, i, 0
                F["break_now"][i] = 2 * d
                F["choch_up" if d > 0 else "choch_down"][i] = 1.0
                pend[-d] = None
                s0 = e["swing_i"]
                if d > 0:
                    origin = s0 + int(np.argmin(b.l[s0:i + 1]))
                    ks = [k for k in range(origin, s0 - 1, -1) if b.c[k] < b.o[k]]
                    pend[1] = (b.h[ks[0]], b.l[ks[0]]) if ks else None
                else:
                    origin = s0 + int(np.argmax(b.h[s0:i + 1]))
                    ks = [k for k in range(origin, s0 - 1, -1) if b.c[k] > b.o[k]]
                    pend[-1] = (b.h[ks[0]], b.l[ks[0]]) if ks else None
            else:
                bos_dir, last_bos = d, i
                bos_since += 1
                F["break_now"][i] = d
                F["bos_up" if d > 0 else "bos_down"][i] = 1.0
                if pend[d] is not None and ok:
                    hi, lo = pend[d]
                    stop = lo - S.OB_BUFFER_ATR * a if d > 0 else hi + S.OB_BUFFER_ATR * a
                    ob[d] = {"hi": hi, "lo": lo, "stop": stop, "at": i}
                    pend[d] = None
            trend = d
            last_break = (d, e["level"], i)
        F["trend"][i], F["choch_dir"][i], F["bos_dir"][i] = trend, choch_dir, bos_dir
        F["bars_since_choch"][i] = min(i - last_choch, 500)
        F["bars_since_bos"][i] = min(i - last_bos, 500)
        F["bos_since_choch"][i] = bos_since
        if ok and last_break and 0 < i - last_break[2] <= FLIP_BARS:
            d, P, _ = last_break
            if d > 0 and b.l[i] <= P + FLIP_TOL * a and b.c[i] >= P:
                F["flip_up"][i] = 1.0
            if d < 0 and b.h[i] >= P - FLIP_TOL * a and b.c[i] <= P:
                F["flip_down"][i] = 1.0
        # FVGs
        if i >= 2 and ok:
            if b.l[i] > b.h[i - 2] and b.l[i] - b.h[i - 2] >= FVG_MIN_ATR * a:
                F["fvg_bull_new"][i] = 1.0
                fvg_bull.append([b.h[i - 2], b.l[i], i])
            if b.h[i] < b.l[i - 2] and b.l[i - 2] - b.h[i] >= FVG_MIN_ATR * a:
                F["fvg_bear_new"][i] = 1.0
                fvg_bear.append([b.h[i], b.l[i - 2], i])
        fvg_bull = [z for z in fvg_bull if i - z[2] <= FVG_MAX_AGE and b.c[i] >= z[0]]
        fvg_bear = [z for z in fvg_bear if i - z[2] <= FVG_MAX_AGE and b.c[i] <= z[1]]
        if any(z[2] < i and b.l[i] <= z[1] for z in fvg_bull):
            F["in_bull_fvg"][i] = 1.0
        if any(z[2] < i and b.h[i] >= z[0] for z in fvg_bear):
            F["in_bear_fvg"][i] = 1.0
        # order blocks (armed zones from CHoCH + BOS, as india_smc_ob_v1)
        for d in (1, -1):
            z = ob[d]
            if z is None or z["at"] == i:
                continue
            if i - z["at"] > S.EXPIRY["ob"] or (d > 0 and b.c[i] < z["stop"]) or (d < 0 and b.c[i] > z["stop"]):
                ob[d] = None
                continue
            if d > 0 and b.l[i] <= z["hi"] and b.c[i] >= z["lo"]:
                F["in_bull_ob"][i] = 1.0
            if d < 0 and b.h[i] >= z["lo"] and b.c[i] <= z["hi"]:
                F["in_bear_ob"][i] = 1.0
        F.setdefault("ret_day", np.full(n, np.nan))[i] = (b.c[i] - day_open) / a if ok else np.nan
    rs = rsi(b.c)
    with np.errstate(invalid="ignore", divide="ignore"):
        F["rsi14"] = rs
        F["ema20_slope"] = (e20 - np.r_[np.full(5, np.nan), e20[:-5]]) / A
        F["d_ema50"] = (b.c - e50) / A
        F["atr_bp"] = A / b.c * 1e4
    rank = np.full(n, np.nan)
    for i in range(250, n):
        w = A[i - 250:i]
        rank[i] = float(np.mean(w < A[i]))
    F["atr_rank"] = rank
    F["bar_of_day"] = (b.off / 15).astype(float)
    days = np.array(b.day, dtype="datetime64[D]")
    F["dow"] = ((days.astype("int64") + 3) % 7).astype(float)        # 0 = Monday
    exp_days = set(np.array([d.date() for d, m in zip(g.days, V1.expiry_mask(sym, g.days)) if m],
                            dtype="datetime64[D]").tolist())
    F["expiry_day"] = np.array([1.0 if d in exp_days else 0.0 for d in days.tolist()])
    first = np.r_[True, days[1:] != days[:-1]]
    gap = np.full(n, np.nan)
    prev_close = np.nan
    cur_gap = np.nan
    for i in range(n):
        if first[i]:
            cur_gap = (b.o[i] - prev_close) / A[i] if np.isfinite(prev_close) and np.isfinite(A[i]) else np.nan
        gap[i] = cur_gap
        if i + 1 < n and first[i + 1]:
            prev_close = b.c[i]
    F["day_gap"] = gap
    lab = labels(b, A, sym)
    shape = np.full((n, 3 * SHAPE_BARS), np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        for k in range(SHAPE_BARS):
            idx = np.arange(n) - k
            okk = idx >= 1
            ii = idx[okk]
            shape[okk, 3 * k] = (b.c[ii] - b.o[ii]) / A[okk]
            shape[okk, 3 * k + 1] = (b.h[ii] - b.l[ii]) / A[okk]
            shape[okk, 3 * k + 2] = (b.c[ii] - b.c[ii - 1]) / A[okk]
    return {"bars": b, "F": F, "shape": shape, "year": days.astype("datetime64[Y]").astype(int) + 1970, "day": days, **lab}


def labels(b: S.Bars, A: np.ndarray, sym: str) -> Dict[str, np.ndarray]:
    """Entry at the next bar's open, barriers +-1 ATR, first touch; both on a bar = 'both'; else time exit."""
    n = b.n
    y = np.full(n, np.nan)
    rl, rs_ = np.full(n, np.nan), np.full(n, np.nan)
    cost = np.full(n, np.nan)
    valid = np.zeros(n, bool)
    for t in range(n - 1):
        e = t + 1
        if b.day[e] != b.day[t] or not (S.ENTRY_FROM <= b.off[e] <= S.ENTRY_TO) or not np.isfinite(A[t]) or A[t] <= 0:
            continue
        a, px = A[t], b.o[e]
        up, dn = px + a, px - a
        res = None
        for k in range(e, n):
            if b.day[k] != b.day[e]:
                res = ("time", (b.c[k - 1] - px) / a)
                break
            if b.off[k] >= EXIT_OFF and k > e:
                res = ("time", (b.o[k] - px) / a)
                break
            hu, hd = b.h[k] >= up, b.l[k] <= dn
            if hu and hd:
                res = ("both", 0.0)
                break
            if hu:
                res = ("up", 1.0)
                break
            if hd:
                res = ("down", -1.0)
                break
        if res is None:
            res = ("time", (b.c[-1] - px) / a)
        how, r = res
        valid[t] = True
        if how == "up":
            y[t], rl[t], rs_[t] = 1.0, 1.0, -1.0
        elif how == "down":
            y[t], rl[t], rs_[t] = 0.0, -1.0, 1.0
        elif how == "both":
            rl[t], rs_[t] = -1.0, -1.0
        else:
            rl[t], rs_[t] = r, -r
        cost[t] = float(V1.round_trip_cost(sym, px)) * px / a
    return {"y": y, "r_long": rl, "r_short": rs_, "cost": cost, "valid": valid}


# ----------------------------------------------------------------------------------------------- tables

def _stats(r: np.ndarray, cost: np.ndarray) -> Dict[str, Any]:
    n = len(r)
    if n == 0:
        return {"n": 0}
    net = r - cost
    sd = float(net.std(ddof=1)) if n > 1 else 0.0
    return {"n": int(n), "gross_r": round(float(r.mean()), 4), "net_r": round(float(net.mean()), 4),
            "t": round(float(net.mean() / (sd / math.sqrt(n))), 2) if sd > 0 else 0.0}


def catalogue(D: Dict[str, Any]) -> Dict[str, Any]:
    """Single patterns and same-direction same-bar pairs, per era, traded in the pattern's direction."""
    F, yr, valid = D["F"], D["year"], D["valid"]
    out: Dict[str, Any] = {"single": {}, "pairs": {}, "base_up": {}}
    era_mask = {e: valid & (yr >= a) & (yr <= z) for e, (a, z) in ERAS.items()}
    for e, m in era_mask.items():
        res = m & np.isfinite(D["y"])
        out["base_up"][e] = round(float(D["y"][res].mean()), 4) if res.any() else None

    def one(mask, side):
        row = {}
        for e, m in era_mask.items():
            k = mask & m
            r = D["r_long"][k] if side > 0 else D["r_short"][k]
            st = _stats(r, D["cost"][k])
            res = k & np.isfinite(D["y"])
            st["p_up"] = round(float(D["y"][res].mean()), 4) if res.any() else None
            row[e] = st
        return row

    for name in BULL + BEAR:
        out["single"][name] = {"side": 1 if name in BULL else -1, **one(F[name] > 0, 1 if name in BULL else -1)}
    for name in NEUTRAL:
        out["single"][name + "|long"] = {"side": 1, **one(F[name] > 0, 1)}
        out["single"][name + "|short"] = {"side": -1, **one(F[name] > 0, -1)}
    for group, side in ((BULL, 1), (BEAR, -1)):
        for a, b2 in itertools.combinations(group, 2):
            mask = (F[a] > 0) & (F[b2] > 0)
            if int((mask & valid).sum()) >= MIN_N:
                out["pairs"][f"{a}+{b2}"] = {"side": side, **one(mask, side)}
    return out


def found(row: Dict[str, Any], t_bar: float) -> bool:
    return all(row[e].get("n", 0) >= MIN_N and row[e].get("net_r", -1) > 0 and row[e].get("t", 0) > t_bar for e in ERAS)


def merge_cat(cats: List[Dict[str, Any]], Ds: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Recompute the catalogue on both symbols pooled (concatenated arrays)."""
    keys = Ds[0]["F"].keys()
    pooled = {"F": {k: np.concatenate([d["F"][k] for d in Ds]) for k in keys}}
    for k in ("year", "valid", "y", "r_long", "r_short", "cost"):
        pooled[k] = np.concatenate([d[k] for d in Ds])
    return catalogue(pooled)


# ------------------------------------------------------------------------------------------------ model

def design(Ds: List[Dict[str, Any]]):
    import pandas as pd
    frames = []
    for si, d in enumerate(Ds):
        df = pd.DataFrame(d["F"])
        df["sym_id"] = float(si)
        df["_year"], df["_day"], df["_y"] = d["year"], d["day"], d["y"]
        df["_rl"], df["_rs"], df["_cost"], df["_valid"] = d["r_long"], d["r_short"], d["cost"], d["valid"]
        df["_sym"] = d["sym"]
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


def model_oos(df) -> Dict[str, Any]:
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.inspection import permutation_importance
    from sklearn.metrics import roc_auc_score
    feats = [c for c in df.columns if not c.startswith("_")]
    df = df[df["_valid"]].copy()
    df["_p"] = np.nan
    auc = {}
    last = None
    for y in OOS_YEARS:
        tr = df[(df["_year"] < y) & df["_y"].notna()]
        te = df["_year"] == y
        m = HistGradientBoostingClassifier(**HGB)
        m.fit(tr[feats].to_numpy(float), tr["_y"].to_numpy(int))
        df.loc[te, "_p"] = m.predict_proba(df.loc[te, feats].to_numpy(float))[:, 1]
        res = te & df["_y"].notna()
        auc[y] = round(float(roc_auc_score(df.loc[res, "_y"], df.loc[res, "_p"])), 4)
        last = (m, y)
    m, y = last
    te = (df["_year"] == y) & df["_y"].notna()
    X, Y = df.loc[te, feats].to_numpy(float), df.loc[te, "_y"].to_numpy(int)
    if len(Y) > 30000:
        idx = np.random.default_rng(0).choice(len(Y), 30000, replace=False)
        X, Y = X[idx], Y[idx]
    pi = permutation_importance(m, X, Y, scoring="roc_auc", n_repeats=3, random_state=0)
    imp = sorted(zip(feats, pi.importances_mean), key=lambda x: -x[1])
    return {"df": df[df["_year"].isin(OOS_YEARS)], "auc": auc,
            "importance_last_year": {"year": y, "top": [(k, round(float(v), 5)) for k, v in imp[:20]],
                                     "zero_or_negative": [k for k, v in imp if v <= 0]}}


def conf_tables(o) -> Dict[str, Any]:
    o = o.copy()
    o["_conf"] = np.maximum(o["_p"], 1 - o["_p"])
    o["_side"] = np.where(o["_p"] >= 0.5, 1, -1)
    o["_r"] = np.where(o["_side"] > 0, o["_rl"], o["_rs"])
    o["_net"] = o["_r"] - o["_cost"]
    o["_hit"] = np.where(o["_y"].isna(), np.nan, (o["_y"] == (o["_side"] > 0)).astype(float))
    ndays = o["_day"].nunique()

    def row(sub):
        if len(sub) == 0:
            return {"n": 0}
        daily = sub.groupby(["_day", "_sym"])["_net"].mean().groupby(level=0).sum() / 2
        alld = daily.reindex(sorted(o["_day"].unique()), fill_value=0.0)
        sd = float(alld.std(ddof=1))
        by_year = sub.groupby("_year")["_net"].mean()
        return {"n": int(len(sub)), "per_day": round(len(sub) / ndays / 2, 3),
                "mean_conf": round(float(sub["_conf"].mean()), 4),
                "hit_rate": round(float(sub["_hit"].mean()), 4) if sub["_hit"].notna().any() else None,
                "gross_r": round(float(sub["_r"].mean()), 4), "cost_r": round(float(sub["_cost"].mean()), 4),
                "net_r": round(float(sub["_net"].mean()), 4),
                "daily_t": round(float(alld.mean() / (sd / math.sqrt(len(alld)))), 2) if sd > 0 else 0.0,
                "net_r_by_year": {int(k): round(float(v), 4) for k, v in by_year.items()},
                "years_positive": int((by_year > 0).sum())}

    buckets = {f"{int(lo * 100)}-{min(int(hi * 100), 100)}%": row(o[(o["_conf"] >= lo) & (o["_conf"] < hi)])
               for lo, hi in BUCKETS}
    atleast = {}
    for th in THETAS:
        r = row(o[o["_conf"] >= th])
        r["worth_taking_forward"] = bool(r.get("n", 0) >= MIN_TRADES and r.get("net_r", -1) > 0
                                         and r.get("daily_t", 0) > T_LEVEL and r.get("years_positive", 0) >= YEARS_NEEDED)
        atleast[f">={int(th * 100)}%"] = r
    return {"buckets": buckets, "at_least": atleast}


# -------------------------------------------------------------------------------------------- discovery

def _side_stats(side, rl, rs, cost):
    r = rl if side > 0 else rs
    return _stats(r, cost)


def _tree_rules(tree, names) -> Dict[int, str]:
    t = tree.tree_
    out: Dict[int, str] = {}

    def walk(node, conds):
        if t.children_left[node] == t.children_right[node]:
            out[node] = " and ".join(conds) if conds else "all bars"
            return
        f, th = names[t.feature[node]], t.threshold[node]
        miss_left = bool(getattr(t, "missing_go_to_left", np.zeros(t.node_count, bool))[node])
        walk(t.children_left[node], conds + [f"{f} <= {th:.3g}" + (" (or missing)" if miss_left else "")])
        walk(t.children_right[node], conds + [f"{f} > {th:.3g}" + ("" if miss_left else " (or missing)")])

    walk(0, [])
    return out


def discovery(Ds: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Rules from a shallow tree and shape clusters, learned on 2016-19, judged on 2020-23."""
    from sklearn.cluster import KMeans
    from sklearn.preprocessing import StandardScaler
    from sklearn.tree import DecisionTreeClassifier
    names = list(Ds[0]["F"].keys())
    X = np.vstack([np.column_stack([d["F"][k] for k in names]) for d in Ds])
    SH = np.vstack([d["shape"] for d in Ds])
    cat = lambda k: np.concatenate([d[k] for d in Ds])  # noqa: E731
    yr, valid, y, rl, rs, cost = (cat(k) for k in ("year", "valid", "y", "r_long", "r_short", "cost"))
    tr = valid & (yr >= DISC_TRAIN[0]) & (yr <= DISC_TRAIN[1])
    te = valid & (yr >= DISC_TEST[0]) & (yr <= DISC_TEST[1])
    fit = tr & np.isfinite(y)

    base_te = {1: float(np.nanmean(rl[te])), -1: float(np.nanmean(rs[te]))}

    def judge(group, train_mask, test_mask, describe):
        rows = []
        for gid in np.unique(group[train_mask | test_mask]):
            a_, b_ = train_mask & (group == gid), test_mask & (group == gid)
            ra = a_ & np.isfinite(y)
            p_up = float(y[ra].mean()) if ra.any() else 0.5
            side = 1 if p_up >= 0.5 else -1
            st_a, st_b = _side_stats(side, rl[a_], rs[a_], cost[a_]), _side_stats(side, rl[b_], rs[b_], cost[b_])
            rb = b_ & np.isfinite(y)
            st_a["p_up"] = round(p_up, 4)
            st_b["p_up"] = round(float(y[rb].mean()), 4) if rb.any() else None
            rb_side = (rl if side > 0 else rs)[b_]
            ex = rb_side - base_te[side]
            sd = float(ex.std(ddof=1)) if len(ex) > 1 else 0.0
            st_b["excess_r"] = round(float(ex.mean()), 4) if len(ex) else None
            st_b["excess_t"] = round(float(ex.mean() / (sd / math.sqrt(len(ex)))), 2) if sd > 0 else 0.0
            ok = (st_b.get("n", 0) >= MIN_N and st_b.get("net_r", -1) > 0 and st_b.get("t", 0) > T_DISC
                  and st_b["excess_t"] > T_DISC)
            rows.append({"id": int(gid), "what": describe(gid), "side": side, "train_2016_19": st_a,
                         "test_2020_23": st_b, "found": bool(ok)})
        return sorted(rows, key=lambda r: -r["test_2020_23"].get("net_r", -9))

    tree = DecisionTreeClassifier(**TREE).fit(X[fit], y[fit].astype(int))
    rules_txt = _tree_rules(tree, names)
    leaf = tree.apply(X)
    rules = judge(leaf, tr, te, lambda g: rules_txt.get(int(g), "?"))

    okshape = np.all(np.isfinite(SH), axis=1)
    fit_s = tr & okshape
    sc = StandardScaler().fit(SH[fit_s])
    sample = np.where(fit_s)[0]
    if len(sample) > 60000:
        sample = np.random.default_rng(0).choice(sample, 60000, replace=False)
    km = KMeans(n_clusters=K_CLUSTERS, n_init=4, random_state=0).fit(sc.transform(SH[sample]))
    cl = np.full(len(SH), -1)
    cl[okshape] = km.predict(sc.transform(SH[okshape]))
    centers = sc.inverse_transform(km.cluster_centers_)

    def shape_txt(g):
        c = centers[int(g)]
        bars = []
        for k in range(SHAPE_BARS - 1, -1, -1):
            body, rng_, mv = c[3 * k], c[3 * k + 1], c[3 * k + 2]
            bars.append(f"t-{k}: body {body:+.2f} range {rng_:.2f} move {mv:+.2f}")
        return " | ".join(bars)

    clusters = judge(cl, tr & okshape, te & okshape, shape_txt)
    return {"rules": rules, "clusters": clusters,
            "found_rules": [r["what"] for r in rules if r["found"]],
            "found_clusters": [r["id"] for r in clusters if r["found"]]}


# ------------------------------------------------------------------------------------------------- run

def config_hash() -> str:
    cfg = {"v": VERSION, "smc": S.config_hash(), "tf": TF, "years": YEARS, "eras": ERAS, "oos": OOS_YEARS,
           "round": ROUND, "fvg": [FVG_MIN_ATR, FVG_MAX_AGE], "flip": [FLIP_BARS, FLIP_TOL],
           "touch": [TOUCH_BARS, TOUCH_TOL], "found": [MIN_N, T_SINGLE, T_PAIR], "buckets": BUCKETS, "th": THETAS,
           "rule": [T_LEVEL, MIN_TRADES, YEARS_NEEDED], "hgb": HGB, "tree": TREE,
           "disc": [K_CLUSTERS, SHAPE_BARS, DISC_TRAIN, DISC_TEST, T_DISC], "bull": BULL, "bear": BEAR, "neutral": NEUTRAL}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def _md(rep) -> str:
    c = rep["catalogue"]
    L = [f"# Nifty / Bank Nifty pattern lab v1 (15m), {rep['years'][0]}-{rep['years'][-1]}", "",
         f"config {rep['config_hash']} · base P(up first): {c['base_up']} · cost ~{rep['typical_cost_r']:.3f}R per trade", "",
         f"## Patterns found (both eras: n >= {MIN_N}, net R > 0, t > {T_SINGLE} single / {T_PAIR} pairs)", "",
         f"- single patterns tested: {len(c['single'])}, found: **{len(rep['found_single'])}** {rep['found_single']}",
         f"- same-bar pairs tested: {len(c['pairs'])}, found: **{len(rep['found_pairs'])}** {rep['found_pairs']}",
         f"- single patterns with gross R > 0 in both eras (before cost): {rep['gross_positive_single']}", "",
         "| Pattern | Side | 2016-19 n | p_up | gross R | net R | t | 2020-23 n | p_up | gross R | net R | t |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for name, r in c["single"].items():
        a, b = r["2016-2019"], r["2020-2023"]
        L.append(f"| {name} | {'+' if r['side'] > 0 else '-'} | {a.get('n', 0)} | {a.get('p_up')} | {a.get('gross_r')} | "
                 f"{a.get('net_r')} | {a.get('t')} | {b.get('n', 0)} | {b.get('p_up')} | {b.get('gross_r')} | "
                 f"{b.get('net_r')} | {b.get('t')} |")
    L += ["", "Top 15 pairs by the worse era's net R:", ""]
    top = sorted(c["pairs"].items(), key=lambda kv: -min(kv[1][e].get("net_r", -9) for e in ERAS))[:15]
    for name, r in top:
        L.append(f"- {name}: " + "; ".join(f"{e} n {r[e]['n']} gross {r[e]['gross_r']} net {r[e]['net_r']} t {r[e]['t']}"
                                            for e in ERAS))
    m = rep["model"]
    L += ["", "## Model (walk-forward, out of sample 2018-2023)", "", f"- AUC by year: {m['auc']}",
          f"- importance ({m['importance']['year']}, AUC drop): {m['importance']['top']}",
          f"- features with no importance: {m['importance']['zero_or_negative']}", "",
          "## Confidence table (out of sample)", "",
          "| Confidence | n | per day | mean conf | hit rate | gross R | cost R | net R | daily t | years + | net R by year |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for tbl in ("buckets", "at_least"):
        for k, r in m["confidence"][tbl].items():
            if r.get("n", 0):
                L.append(f"| {k}{' (worth taking forward)' if r.get('worth_taking_forward') else ''} | {r['n']} | "
                         f"{r['per_day']} | {r['mean_conf']} | {r['hit_rate']} | {r['gross_r']} | {r['cost_r']} | "
                         f"{r['net_r']} | {r['daily_t']} | {r['years_positive']}/6 | {r['net_r_by_year']} |")
            else:
                L.append(f"| {k} | 0 | | | | | | | | | |")
    L += ["", f"**Confidence levels worth taking forward:** {rep['worth'] or 'none'}"]
    d = rep["discovery"]
    L += ["", "## Discovery: patterns nobody named (learned 2016-19, judged 2020-23)", "",
          f"- tree rules: {len(d['rules'])}, found: **{len(d['found_rules'])}**",
          f"- shape clusters: {len(d['clusters'])}, found: **{len(d['found_clusters'])}** {d['found_clusters']}", "",
          "| Kind | Id | Side | 2016-19 n / p_up / net R | 2020-23 n / p_up / gross R / net R / t / excess t | Found | Rule or shape |",
          "|---|---|---|---|---|---|---|"]
    for kind in ("rules", "clusters"):
        for r in d[kind]:
            a_, b_ = r["train_2016_19"], r["test_2020_23"]
            L.append(f"| {kind[:-1]} | {r['id']} | {'+' if r['side'] > 0 else '-'} | {a_.get('n', 0)} / {a_.get('p_up')} / "
                     f"{a_.get('net_r')} | {b_.get('n', 0)} / {b_.get('p_up')} / {b_.get('gross_r')} / {b_.get('net_r')} / "
                     f"{b_.get('t')} / {b_.get('excess_t')} | {'YES' if r['found'] else ''} | {r['what']} |")
    L += ["", "Caveats:"] + \
         [f"- {x}" for x in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, out: TextIO) -> Dict[str, Any]:
    t0 = time.time()
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    grids = V1.load(root, YEARS)
    Ds = []
    for sym, g in grids.items():
        d = features(sym, g)
        d["sym"] = sym
        Ds.append(d)
        log(f"[lab] {sym}: {d['bars'].n} bars, {int(d['valid'].sum())} labelled ({time.time() - t0:.0f}s)")
    cat = merge_cat([], Ds)
    fs = [k for k, r in cat["single"].items() if found(r, T_SINGLE)]
    fp = [k for k, r in cat["pairs"].items() if found(r, T_PAIR)]
    gp = [k for k, r in cat["single"].items() if all(r[e].get("gross_r", -1) > 0 for e in ERAS)]
    log(f"[lab] catalogue: {len(cat['single'])} single, {len(cat['pairs'])} pairs ({time.time() - t0:.0f}s)")
    df = design(Ds)
    mo = model_oos(df)
    conf = conf_tables(mo["df"])
    log(f"[lab] model + confidence done ({time.time() - t0:.0f}s)")
    disc = discovery(Ds)
    log(f"[lab] discovery done ({time.time() - t0:.0f}s)")
    rep = {"version": VERSION, "config_hash": config_hash(), "years": list(YEARS), "catalogue": cat,
           "found_single": fs, "found_pairs": fp, "gross_positive_single": gp,
           "typical_cost_r": float(np.nanmedian(np.concatenate([d["cost"] for d in Ds]))),
           "model": {"auc": mo["auc"], "importance": mo["importance_last_year"], "confidence": conf},
           "worth": [k for k, r in conf["at_least"].items() if r.get("worth_taking_forward")],
           "discovery": disc,
           "caveats": [
               "Research only: overlapping bar-by-bar outcomes, not a trading backtest; t-stats of per-bar R overstate.",
               "Index spot stands in for futures; barriers are +-1 ATR from the next bar's open, intraday only.",
               "Concept definitions are fixed numeric rules; a discretionary trader may read the same chart differently.",
               "2024-2025 stay sealed; any level taken forward needs its own pre-registered trading study and confirm.",
           ]}
    rep["run_id"] = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    od = root / "derived" / "models" / "india_pattern_lab_v1" / rep["run_id"]
    od.mkdir(parents=True, exist_ok=True)
    (od / "report.json").write_text(json.dumps(rep, indent=1, default=str) + "\n", encoding="utf-8")
    (od / "report.md").write_text(_md(rep), encoding="utf-8")
    out.write(_md(rep))
    log(f"[lab] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.india_pattern_lab_v1", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    a = ap.parse_args(argv)
    from ..pipeline.bulk_us_cli import validate_destination_root
    run(validate_destination_root(Path(a.root)), out=stdout or sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
