"""Nifty / Bank Nifty gamma exposure (GEX) v1: dealer net-gamma share from the NSE F&O bhavcopy, its link to the next
session's range, and three trading tests filtered by the GEX regime.

    python -m ml_data.research.india_gex_v1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.india_gex_v1 --root ... --mode confirm   # once, only after a dev PASS

Pre-registered in docs/research/india_gex_v1.md before any GEX number was computed. Paper research only.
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
from typing import Any, Dict, List, Optional, Sequence, TextIO

import numpy as np

from . import india_batch_v2 as B2
from . import india_index_v1 as V1

VERSION = "india-gex-v1-1.0.0"
RATE = 0.065
MAX_DTE, MIN_DTE = 45, 1
STRIKE_BAND = 0.15
IV_LO, IV_HI, IV_ITERS = 0.01, 3.0, 60
RANK_DAYS, RANK_MIN = 250, 200
SCALE_DAYS, SCALE_MIN = 60, 40
SIGNAL_SLOT = 24                    # 11:15
ORB_K = 0.25
Z_MIN = 1.0
TESTS = ("orb_short_gamma", "trend_short_gamma", "fade_long_gamma")
DEV_YEARS = V1.DEV_YEARS
CONFIRM_YEARS = V1.CONFIRM_YEARS


# --------------------------------------------------------------------------------------- Black-Scholes

def _ncdf(x):
    from scipy.special import ndtr
    return ndtr(x)


@np.errstate(divide="ignore", invalid="ignore")
def bs_price(S, K, T, sig, call):
    sq = sig * np.sqrt(T)
    d1 = (np.log(S / K) + (RATE + 0.5 * sig * sig) * T) / sq
    d2 = d1 - sq
    df = np.exp(-RATE * T)
    c = S * _ncdf(d1) - K * df * _ncdf(d2)
    return np.where(call, c, c - S + K * df)


def implied_vol(P, S, K, T, call) -> np.ndarray:
    """Vectorised bisection; NaN where the price is outside the no-arbitrage bounds."""
    df = np.exp(-RATE * T)
    lower = np.where(call, np.maximum(S - K * df, 0.0), np.maximum(K * df - S, 0.0))
    upper = np.where(call, S, K * df)
    ok = (P > lower) & (P < upper) & np.isfinite(P) & (T > 0)
    lo = np.full(P.shape, IV_LO)
    hi = np.full(P.shape, IV_HI)
    for _ in range(IV_ITERS):
        mid = 0.5 * (lo + hi)
        pm = bs_price(S, K, T, mid, call)
        up = pm > P
        hi = np.where(up, mid, hi)
        lo = np.where(up, lo, mid)
    iv = 0.5 * (lo + hi)
    ok &= (iv > IV_LO * 1.01) & (iv < IV_HI * 0.99)
    return np.where(ok, iv, np.nan)


@np.errstate(divide="ignore", invalid="ignore")
def bs_gamma(S, K, T, sig):
    sq = sig * np.sqrt(T)
    d1 = (np.log(S / K) + (RATE + 0.5 * sig * sig) * T) / sq
    return np.exp(-0.5 * d1 * d1) / np.sqrt(2 * np.pi) / (S * sq)


# ------------------------------------------------------------------------------------------------ GEX

def load_bhav(root: Path, years: Sequence[int]):
    import pandas as pd
    parts = []
    for y in years:
        p = root / "india" / "fo_bhav" / f"{y}.parquet"
        if p.exists():
            df = pd.read_parquet(p, columns=["date", "symbol", "inst", "expiry", "strike", "close", "settle", "oi"])
            parts.append(df[df["inst"].isin(["CE", "PE"])])
    if not parts:
        raise SystemExit("no india/fo_bhav data: run ml_data.pipeline.nse_fo_bhavcopy --download first")
    return pd.concat(parts, ignore_index=True)


def daily_close(grids: Dict[str, V1.Grid]):
    import pandas as pd
    return {s: pd.Series(g.c[:, V1.SLOTS - 1], index=pd.DatetimeIndex(g.days)) for s, g in grids.items()}


def gex_series(opt, closes) -> Dict[str, Any]:
    """{symbol: DataFrame(date, gex_norm, n_options)} from the bhavcopy option rows."""
    import pandas as pd
    out = {}
    for sym, d in opt.groupby("symbol"):
        if sym not in closes:
            continue
        d = d.copy()
        d["date"] = pd.to_datetime(d["date"])
        d["S"] = d["date"].map(closes[sym])
        d["dte"] = (pd.to_datetime(d["expiry"]) - d["date"]).dt.days
        price = d["settle"].where(d["settle"] > 0, d["close"])
        m = (d["S"].notna() & (d["strike"] > 0) & (d["dte"] >= MIN_DTE) & (d["dte"] <= MAX_DTE) & (d["oi"] > 0) & (price > 0)
             & ((d["strike"] / d["S"] - 1).abs() <= STRIKE_BAND))
        d, price = d[m], price[m]
        S, K = d["S"].to_numpy(float), d["strike"].to_numpy(float)
        T = d["dte"].to_numpy(float) / 365.0
        call = (d["inst"] == "CE").to_numpy()
        iv = implied_vol(price.to_numpy(float), S, K, T, call)
        g = bs_gamma(S, K, T, np.where(np.isfinite(iv), iv, 0.2)) * d["oi"].to_numpy(float)
        g = np.where(np.isfinite(iv), g, np.nan)
        d = d.assign(gc=np.where(call, g, 0.0), gp=np.where(call, 0.0, g), ok=np.isfinite(g))
        d = d[d["ok"]]
        agg = d.groupby("date").agg(gc=("gc", "sum"), gp=("gp", "sum"), n=("ok", "size"))
        agg["gex_norm"] = (agg["gc"] - agg["gp"]) / (agg["gc"] + agg["gp"])
        out[sym] = agg[["gex_norm", "n"]]
    return out


def regimes(gex) -> Dict[str, Any]:
    """Regime of each bhav date (to be used from the next session): -1 short gamma (bottom third of the previous
    RANK_DAYS values), +1 long gamma (top third), 0 middle, NaN while warming up."""
    out = {}
    for sym, g in gex.items():
        v = g["gex_norm"].to_numpy(float)
        reg = np.full(len(v), np.nan)
        for i in range(len(v)):
            h = v[max(0, i - RANK_DAYS):i]
            h = h[np.isfinite(h)]
            if len(h) >= RANK_MIN and np.isfinite(v[i]):
                q = float(np.mean(h < v[i]))
                reg[i] = -1 if q < 1 / 3 else (1 if q > 2 / 3 else 0)
        out[sym] = g.assign(regime=reg)
    return out


def regime_for_sessions(reg_df, days):
    """For each Kite session, the regime of the latest bhav date strictly before it."""
    import pandas as pd
    r = reg_df["regime"].dropna()
    s = pd.Series(r.to_numpy(), index=r.index + pd.Timedelta(hours=12)).sort_index()
    idx = pd.DatetimeIndex(days)
    pos = s.index.searchsorted(idx, side="left") - 1
    vals = np.where(pos >= 0, s.to_numpy()[np.clip(pos, 0, None)], np.nan) if len(s) else np.full(len(idx), np.nan)
    return pd.Series(vals, index=idx)


# --------------------------------------------------------------------------------------------- trades

def move_trades(grids, follow: bool) -> List[dict]:
    rows = []
    for sym, g in grids.items():
        m = g.o[:, SIGNAL_SLOT] / g.o[:, 0] - 1.0
        z = m / V1._scale(m)
        for i in np.where(np.isfinite(z) & (np.abs(z) >= Z_MIN))[0]:
            pe, px = g.o[i, SIGNAL_SLOT], g.o[i, V1.EXIT_SLOT]
            if np.isfinite(pe) and np.isfinite(px):
                s = int(np.sign(m[i])) * (1 if follow else -1)
                rows.append(B2._row(sym, g.days[i], s, s * (px / pe - 1), V1.round_trip_cost(sym, pe),
                                    "follow" if follow else "fade", SIGNAL_SLOT, abs(z[i])))
    return rows


def filt(t, reg_by_sym, want: int):
    if not len(t):
        return t
    keep = [reg_by_sym[s].get(d, np.nan) == want for s, d in zip(t["sym"], t["date"])]
    return t[np.array(keep, bool)]


def descriptive(grids, reg_by_sym, years) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for sym, g in grids.items():
        op = g.o[:, 0]
        rng = (np.nanmax(g.h, axis=1) - np.nanmin(g.l, axis=1)) / op
        mv = np.abs(g.c[:, V1.SLOTS - 1] / op - 1)
        rs, ms = rng / V1._scale(rng), mv / V1._scale(mv)
        reg = np.array([reg_by_sym[sym].get(d, np.nan) for d in g.days])
        yrs = np.array([d.year for d in g.days])
        res: Dict[str, Any] = {}
        for name, x in (("range", rs), ("abs_move", ms)):
            by = {}
            for y in years:
                k = yrs == y
                a = x[k & (reg == -1)]
                b = x[k & (reg == 1)]
                a, b = a[np.isfinite(a)], b[np.isfinite(b)]
                by[y] = {"short_gamma": round(float(a.mean()), 3) if len(a) else None,
                         "long_gamma": round(float(b.mean()), 3) if len(b) else None,
                         "ratio": round(float(a.mean() / b.mean()), 3) if len(a) and len(b) else None}
            k = np.isin(yrs, years)
            a, b = x[k & (reg == -1)], x[k & (reg == 1)]
            a, b = a[np.isfinite(a)], b[np.isfinite(b)]
            res[name] = {"all_years_ratio": round(float(a.mean() / b.mean()), 3) if len(a) and len(b) else None,
                         "years_ratio_above_1": sum(1 for v in by.values() if (v["ratio"] or 0) > 1), "by_year": by}
        res["days"] = {"short": int(np.sum(np.isin(yrs, years) & (reg == -1))),
                       "long": int(np.sum(np.isin(yrs, years) & (reg == 1))),
                       "no_regime": int(np.sum(np.isin(yrs, years) & ~np.isfinite(reg)))}
        out[sym] = res
    return out


# ------------------------------------------------------------------------------------------------- run

def config_hash() -> str:
    cfg = {"v": VERSION, "v1": V1.config_hash(), "r": RATE, "dte": [MIN_DTE, MAX_DTE], "band": STRIKE_BAND,
           "iv": [IV_LO, IV_HI, IV_ITERS], "rank": [RANK_DAYS, RANK_MIN], "scale": [SCALE_DAYS, SCALE_MIN],
           "slot": SIGNAL_SLOT, "k": ORB_K, "z": Z_MIN, "t": B2.T_PASS}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def _md(rep) -> str:
    L = [f"# Nifty / Bank Nifty GEX v1, {rep['mode']} {rep['test_years']}", "",
         f"config {rep['config_hash']} · NSE futures cost ~6.9 bp round trip · pass t > {B2.T_PASS}, >= 6/8 years", "",
         "## Coverage", ""]
    for s, c in rep["coverage"].items():
        L.append(f"- {s}: {c}")
    L += ["", "## Does short gamma mean bigger days? (next session vs long gamma, each in units of its 60-day median)", ""]
    for s, d in rep["descriptive"].items():
        for k in ("range", "abs_move"):
            L.append(f"- {s} {k}: ratio short/long all years {d[k]['all_years_ratio']}, years with ratio > 1: "
                     f"{d[k]['years_ratio_above_1']}/{len(rep['test_years'])}; by year "
                     + ", ".join(f"{y}: {v['ratio']}" for y, v in d[k]["by_year"].items()))
        L.append(f"- {s} days: {d['days']}")
    L += ["", "## Trading tests", "", "| Test | Verdict | Row | Daily mean bps | t | Trades/day | By year (daily bps) |",
          "|---|---|---|---|---|---|---|"]
    for name, r in rep["tests"].items():
        v = r["verdict"]
        for row in ("main", "cost_x2", "no_cost", "coin_flip"):
            s = r.get(row) or {}
            if s:
                L.append(f"| {name} | {'PASS' if v['pass'] else 'FAIL'} ({v['positive_years']}/{v['needed']}) | {row} | "
                         f"{s['daily_mean_bps']:.2f} | {s['tstat_daily']:.2f} | {s['trades_per_day']:.2f} | "
                         + ", ".join(f"{y}: {b:+.2f}" for y, b in s["by_year_mean_bps"].items()) + " |")
    L.append("")
    for name, r in {**rep["tests"], **{f"{k} (all days, no GEX filter)": v for k, v in rep["unfiltered"].items()}}.items():
        if "gross_bps_per_trade" in r:
            L.append(f"- {name}: trades {r['main']['trades']}, gross {r['gross_bps_per_trade']:+.2f} / cost "
                     f"{r['cost_bps_round_trip']:.2f} / net {r['net_bps_per_trade']:+.2f} bps per trade, win "
                     f"{r['win_rate']:.0%}, daily t {r['main']['tstat_daily']:.2f}; by symbol (gross) {r['by_symbol_gross_bps']}")
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO) -> Dict[str, Any]:
    import pandas as pd
    t0 = time.time()
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    base = root / "derived" / "models" / "india_gex_v1"
    if mode == "confirm":
        rs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        if not any(r.get("mode") == "dev" and r.get("config_hash") == config_hash()
                   and any(x["verdict"]["pass"] for x in r["tests"].values()) for r in rs):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    load_years = tuple(range(V1.FIRST_YEAR, max(years) + 1))
    grids = V1.load(root, load_years)
    days = V1.session_days(grids)
    opt = load_bhav(root, load_years)
    log(f"[gex] {len(opt)} option rows ({time.time() - t0:.0f}s)")
    gex = regimes(gex_series(opt, daily_close(grids)))
    reg_by_sym = {s: regime_for_sessions(gex[s], grids[s].days).to_dict() for s in grids if s in gex}
    for s in grids:
        reg_by_sym.setdefault(s, {})
    log(f"[gex] GEX computed ({time.time() - t0:.0f}s)")
    cov = {s: {"days": int(len(g)), "first": str(g.index.min().date()), "last": str(g.index.max().date()),
               "median_options": int(g["n"].median()), "mean_gex_norm": round(float(g["gex_norm"].mean()), 3),
               "share_negative": round(float((g["gex_norm"] < 0).mean()), 3)} for s, g in gex.items()}
    F = V1.frame
    raw = {"orb_short_gamma": F(V1.orb_candidates(grids, ORB_K)),
           "trend_short_gamma": F(move_trades(grids, True)),
           "fade_long_gamma": F(move_trades(grids, False))}
    want = {"orb_short_gamma": -1, "trend_short_gamma": -1, "fade_long_gamma": 1}
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "coverage": cov, "descriptive": descriptive(grids, reg_by_sym, years), "tests": {},
                           "unfiltered": {}}
    for name in TESTS:
        rep["tests"][name] = B2.evaluate(filt(raw[name], reg_by_sym, want[name]), days, years)
        rep["unfiltered"][name] = B2.evaluate(raw[name], days, years)
    rep["caveats"] = [
        "Dealer positioning is assumed (long calls, short puts); real dealer books are not public.",
        "GEX uses end-of-day bhavcopy OI and settle prices with a flat 6.5% rate; it is known only after the close.",
        "Index spot stands in for futures; costs are today's NSE futures round trip.",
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
    log(f"[gex] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.india_gex_v1", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    a = ap.parse_args(argv)
    from ..pipeline.bulk_us_cli import validate_destination_root
    run(validate_destination_root(Path(a.root)), mode=a.mode, out=stdout or sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
