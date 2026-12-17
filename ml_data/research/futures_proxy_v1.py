"""US index futures, paper research v1 (owner, 17 Dec 2026): ES / NQ / RTY / YM proxied by SPY / QQQ / IWM / DIA.

    python -m ml_data.research.futures_proxy_v1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.futures_proxy_v1 --root ... --mode confirm   # once, only after a dev PASS

Pre-registered in docs/research/futures_proxy_v1.md. Paper research only: an Indian resident may not trade foreign
futures under LRS, and we have no futures data yet. During regular hours an index ETF and its future move together
(the basis changes by a fraction of a basis point a day), so the ETF 5m bars stand in for the futures, priced with a
micro-futures cost: **0.75 bp per side** (about one tick plus commission on MES/MNQ/M2K/MYM; stress row 1.5 bp).

Rules shared by all three strategies: regular session only, signals on closed 5m bars, entry at the next bar's open,
nothing overnight, **at most 3 trades a day** across the four instruments (the first three in time; ties by signal
strength), one open trade per instrument. Daily return = sum of the day's net trade returns / 3 (each trade 1/3 of
capital, 1x notional).

* ``orb``: 30-minute opening range breakout. After 10:00 ET, the first 5m close above the 09:30-10:00 high goes long
  (below the low: short); stop = a 5m close back through the far side of the range (exit at the next bar's open);
  otherwise exit at the session's last bar. Last entry signal on the bar closing 15:00. No parameters.
* ``gap_fade``: open gap vs the previous regular close >= g: fade it at 09:35 (the second bar's open); exit at the
  close of the first bar that trades back to the previous close, else at the 11:30 bar close. g in {0.25, 0.5, 0.75,
  1.0}% chosen on the prior year (best positive mean daily net; none -> no trades that year).
* ``model``: the ETF-timing gradient-boosting model (etf_intraday_v1 features + market breadth, 60-minute horizon,
  decisions 10:00-15:00 hourly), trained walk-forward on all 25 ETFs, traded only on the four index ETFs when
  |pred| >= margin x round-trip futures cost; margin chosen on the prior year.

Pass rule per strategy (three tested, and this dev data was already used by etf_intraday_v1, so a stricter bar):
daily mean net > 0, t > 2.5, >= 4 of 5 dev years positive. 2024-2025 sealed until a dev PASS; 2026+ never read.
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

VERSION = "futures-proxy-v1-1.0.0"
INSTRUMENTS = {"SPY": "ES", "QQQ": "NQ", "IWM": "RTY", "DIA": "YM"}
COST_SIDE, COST_SIDE_STRESS = 0.75e-4, 1.5e-4
MAX_TRADES_DAY, SLOTS = 3, 3
OR_MIN, LAST_SIG_TOD = 30, 325          # range 09:30-10:00; last signal bar starts 14:55 (closes 15:00)
GAP_EXIT_TOD = 115                      # the bar starting 11:25 closes 11:30
GAPS = (0.0025, 0.005, 0.0075, 0.01)
MODEL_ROUNDS = (30, 90, 150, 210, 270, 330)
T_PASS = 2.5
DEV_YEARS = (2019, 2020, 2021, 2022, 2023)
CONFIRM_YEARS = (2024, 2025)
STRATEGIES = ("orb", "gap_fade", "model")


# ------------------------------------------------------------------------------------------------------------ data

def load_index_bars(root: Path, years: Sequence[int]):
    """Regular-session 5m bars of the four index ETFs: symbol, date (datetime64), tod (minutes after 09:30), o h l c."""
    import pandas as pd
    from . import etf_intraday_v1 as E
    _, files = E._etf_chunks(root / "etf")
    parts = []
    for f in files:
        b = pd.read_parquet(f, columns=["symbol", "ts_utc", "session", "open", "high", "low", "close", "volume"])
        b = b[(b["session"] == "regular") & b["symbol"].isin(list(INSTRUMENTS))]
        if b.empty:
            continue
        ny = b["ts_utc"].dt.tz_convert("America/New_York")
        b = b.assign(date=ny.dt.normalize().dt.tz_localize(None),
                     tod=((ny - ny.dt.normalize()).dt.total_seconds() // 60).astype(int) - 570)
        b = b[b["date"].dt.year.isin(years)]
        parts.append(b[["symbol", "date", "tod", "open", "high", "low", "close", "volume"]])
    if not parts:
        raise SystemExit("no index-ETF bars for these years under <root>/etf")
    df = pd.concat(parts, ignore_index=True).drop_duplicates(["symbol", "date", "tod"])
    if df["date"].max() >= pd.Timestamp("2026-01-01"):
        raise SystemExit("2026+ bars found: the holdout must stay sealed")
    return df.sort_values(["symbol", "date", "tod"]).reset_index(drop=True)


# ------------------------------------------------------------------------------------------------ rule strategies

def orb_trades(df):
    """One candidate per instrument-day (see module doc). Columns: symbol, date, sig_tod, side, strength, ret."""
    import pandas as pd
    rows = []
    for (sym, day), g in df.groupby(["symbol", "date"], sort=False):
        tod, o, h, l, c = (g[k].to_numpy() for k in ("tod", "open", "high", "low", "close"))
        rng = tod < OR_MIN
        if rng.sum() < 6 or len(tod) < 20:
            continue
        orh, orl = h[rng].max(), l[rng].min()
        idx = np.nonzero((tod >= OR_MIN) & (tod <= LAST_SIG_TOD))[0]
        for i in idx:
            side = 1 if c[i] > orh else (-1 if c[i] < orl else 0)
            if side == 0 or i + 1 >= len(tod) or tod[i + 1] != tod[i] + 5:
                continue
            entry = o[i + 1]
            exit_px, ex = c[-1], len(tod) - 1
            for j in range(i + 1, len(tod)):
                if (side > 0 and c[j] < orl) or (side < 0 and c[j] > orh):
                    if j + 1 < len(tod):
                        exit_px, ex = o[j + 1], j + 1
                    else:
                        exit_px, ex = c[j], j
                    break
            rows.append({"symbol": sym, "date": day, "sig_tod": int(tod[i]) + 5, "side": side,
                         "strength": float(abs(c[i] / (orh if side > 0 else orl) - 1)),
                         "ret": float(side * (exit_px / entry - 1)), "exit_tod": int(tod[ex]) + 5})
            break
    return pd.DataFrame(rows, columns=["symbol", "date", "sig_tod", "side", "strength", "ret", "exit_tod"])


def gap_trades(df):
    """Every instrument-day with its gap; the threshold is applied later. Columns as orb_trades plus gap."""
    import pandas as pd
    rows = []
    prev_close: Dict[str, float] = {}
    for (sym, day), g in df.groupby(["symbol", "date"], sort=True):
        tod, o, h, l, c = (g[k].to_numpy() for k in ("tod", "open", "high", "low", "close"))
        pc = prev_close.get(sym)
        prev_close[sym] = float(c[-1])
        if pc is None or len(tod) < 2 or tod[0] != 0 or tod[1] != 5:
            continue
        gap = o[0] / pc - 1
        if gap == 0:
            continue
        side = -1 if gap > 0 else 1                       # fade
        entry = o[1]
        exit_px, ex = None, None
        for j in range(1, len(tod)):
            if tod[j] > GAP_EXIT_TOD:
                break
            if (side < 0 and l[j] <= pc) or (side > 0 and h[j] >= pc):
                exit_px, ex = c[j], j
                break
            exit_px, ex = c[j], j
        if exit_px is None:
            continue
        rows.append({"symbol": sym, "date": day, "sig_tod": 5, "side": side, "strength": float(abs(gap)),
                     "gap": float(gap), "ret": float(side * (exit_px / entry - 1)), "exit_tod": int(tod[ex]) + 5})
    return pd.DataFrame(rows, columns=["symbol", "date", "sig_tod", "side", "strength", "gap", "ret", "exit_tod"])


def cap_per_day(t, k: int = MAX_TRADES_DAY):
    """At most k trades a day: earliest signals first, ties by strength; one open trade per instrument."""
    if t.empty:
        return t
    t = t.sort_values(["date", "sig_tod", "strength"], ascending=[True, True, False])
    keep = []
    for _, g in t.groupby("date", sort=False):
        busy: Dict[str, int] = {}
        n = 0
        for i, r in zip(g.index, g.itertuples(index=False)):
            if n >= k:
                break
            if busy.get(r.symbol, -1) > r.sig_tod:
                continue
            keep.append(i)
            busy[r.symbol] = int(r.exit_tod)
            n += 1
    return t.loc[keep]


def daily(t, days, *, cost_side: float = COST_SIDE, flip=None):
    import pandas as pd
    idx = pd.DatetimeIndex(sorted(days))
    if t.empty:
        return pd.Series(0.0, index=idx)
    ret = t["ret"] if flip is None else t["ret"] * flip
    net = ret - 2 * cost_side
    return (net.groupby(t["date"]).sum() / SLOTS).reindex(idx, fill_value=0.0)


def summarize(d, n: int) -> Dict[str, Any]:
    if len(d) < 2:
        return {}
    sd = float(d.std(ddof=1))
    return {"daily_mean_bps": float(d.mean() * 1e4), "tstat_daily": float(d.mean() / (sd / math.sqrt(len(d)))) if sd > 0 else 0.0,
            "ann_return": float(d.mean() * 252), "trades": int(n), "trades_per_day": n / len(d),
            "by_year_mean_bps": {int(y): round(float(s.mean() * 1e4), 3) for y, s in d.groupby(d.index.year)}}


def verdict(s: Dict[str, Any], years: Sequence[int]) -> Dict[str, Any]:
    pos = sum(1 for y in years if s.get("by_year_mean_bps", {}).get(y, -1) > 0)
    need = 4 if len(years) >= 5 else len(years)
    ok = s.get("daily_mean_bps", -1) > 0 and s.get("tstat_daily", 0) > T_PASS and pos >= need and s.get("trades", 0) > 0
    return {"pass": bool(ok), "positive_years": pos, "needed": need}


def coin(t):
    h = t["symbol"].astype(str) + "|" + t["date"].astype(str) + "|" + t["sig_tod"].astype(str)
    return h.map(lambda s: 1 if int(hashlib.sha256(s.encode()).hexdigest()[:8], 16) % 2 == 0 else -1).to_numpy()


def evaluate(trades, days_by_year: Dict[int, list], years: Sequence[int]) -> Dict[str, Any]:
    import pandas as pd
    t = cap_per_day(trades[trades["date"].dt.year.isin(years)])
    days = [d for y in years for d in days_by_year.get(y, [])]
    main = summarize(daily(t, days), len(t))
    out = {"main": main, "cost_x2": summarize(daily(t, days, cost_side=COST_SIDE_STRESS), len(t)),
           "no_cost": summarize(daily(t, days, cost_side=0.0), len(t)),
           "coin_flip": summarize(daily(t, days, flip=coin(t)) if len(t) else daily(t, days), len(t)),
           "verdict": verdict(main, years)}
    if len(t):
        out["gross_bps_per_trade"] = round(float(t["ret"].mean() * 1e4), 3)
        out["net_bps_per_trade"] = round(float((t["ret"] - 2 * COST_SIDE).mean() * 1e4), 3)
        out["by_instrument_gross_bps"] = {INSTRUMENTS[s]: round(float(v.mean() * 1e4), 3) for s, v in t.groupby("symbol")["ret"]}
        out["long_short_gross_bps"] = {("long" if k > 0 else "short"): round(float(v.mean() * 1e4), 3)
                                       for k, v in t.groupby("side")["ret"]}
    return out


def gap_walk_forward(gt, days_by_year, years):
    import pandas as pd
    chosen, parts = {}, []
    for y in years:
        prev = gt[gt["date"].dt.year == y - 1]
        best, best_v, grid = None, 0.0, {}
        for g in GAPS:
            m = float(daily(cap_per_day(prev[prev["strength"] >= g]), days_by_year.get(y - 1, [])).mean()) \
                if days_by_year.get(y - 1) else 0.0
            grid[g] = round(m * 1e4, 3)
            if m > best_v:
                best, best_v = g, m
        chosen[y] = {"gap": best, "prev_year_daily_bps": grid}
        if best is not None:
            parts.append(gt[(gt["date"].dt.year == y) & (gt["strength"] >= best)])
    return (pd.concat(parts, ignore_index=True) if parts else gt.iloc[0:0]), chosen


# ------------------------------------------------------------------------------------------------------ model

def model_trades(root: Path, years: Sequence[int], log: Callable[[str], None]):
    """Walk-forward ETF-timing model; returns candidate trades on the index ETFs and the chosen margins."""
    import pandas as pd
    from . import etf_intraday_v1 as E
    df, _ = E.build_samples(root, log)
    d = df[df["tod_min"].isin(MODEL_ROUNDS)].copy()
    d["date"] = pd.to_datetime(d["date"])
    rt = 2 * COST_SIDE

    def fit_pred(tr, te):
        feats = [f for f in E.FEATURES if tr[f].nunique(dropna=True) > 1]
        tr = tr[tr["fwd"].notna()]
        m = E.default_reg(7)
        m.fit(tr[feats].to_numpy(np.float32), tr["fwd"].clip(-0.05, 0.05).to_numpy(np.float32))
        te = te[te["symbol"].isin(list(INSTRUMENTS)) & te["fwd"].notna()].copy()
        te["pred"] = m.predict(te[feats].to_numpy(np.float32))
        return te

    def to_trades(p, margin):
        p = p[p["pred"].abs() >= margin * rt]
        return pd.DataFrame({"symbol": p["symbol"], "date": p["date"], "sig_tod": p["tod_min"].astype(int),
                             "side": np.sign(p["pred"]).astype(int), "strength": p["pred"].abs(),
                             "ret": np.sign(p["pred"]) * p["fwd"], "exit_tod": p["tod_min"].astype(int) + 65})
    from .us_intraday_v1_2 import MARGINS
    out, folds = [], {}
    for y in years:
        ys, ye, vs = (pd.Timestamp(year=v, month=1, day=1) for v in (y, y + 1, y - 1))
        inner, val, te = d[d["date"] < vs], d[(d["date"] >= vs) & (d["date"] < ys)], d[(d["date"] >= ys) & (d["date"] < ye)]
        if inner.empty or val.empty or te.empty:
            continue
        vp = fit_pred(inner, val)
        vdays = sorted(val["date"].unique())
        best, best_v, grid = None, 0.0, {}
        for mg in MARGINS:
            tt = cap_per_day(to_trades(vp, mg))
            m = float(daily(tt, vdays).mean())
            grid[mg] = round(m * 1e4, 3)
            if len(tt) / max(len(vdays), 1) >= 0.2 and m > best_v:
                best, best_v = mg, m
        folds[y] = {"margin": best, "prev_year_daily_bps": grid}
        log(f"[fut model] {y}: margin {best} (chosen on {y - 1})")
        if best is not None:
            out.append(to_trades(fit_pred(d[d["date"] < ys], te), best))
    return (pd.concat(out, ignore_index=True) if out else pd.DataFrame(
        columns=["symbol", "date", "sig_tod", "side", "strength", "ret", "exit_tod"])), folds


# ----------------------------------------------------------------------------------------------------------- run

def config_hash() -> str:
    cfg = {"v": VERSION, "inst": INSTRUMENTS, "cost": [COST_SIDE, COST_SIDE_STRESS], "max": MAX_TRADES_DAY,
           "or": OR_MIN, "last": LAST_SIG_TOD, "gap_exit": GAP_EXIT_TOD, "gaps": GAPS, "rounds": MODEL_ROUNDS,
           "t": T_PASS}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def _md(rep: Dict[str, Any]) -> str:
    L = [f"# US index futures (ETF proxy), {rep['mode']} {rep['test_years']}", "",
         f"config {rep['config_hash']} · cost {COST_SIDE * 1e4:.2f} bp/side · max {MAX_TRADES_DAY} trades/day · pass t > {T_PASS}", "",
         "| Strategy | Verdict | Row | Daily mean bps | t | Trades/day | By year (daily bps) |", "|---|---|---|---|---|---|---|"]
    for st, r in rep["strategies"].items():
        v = r["verdict"]
        for row in ("main", "cost_x2", "no_cost", "coin_flip"):
            s = r.get(row) or {}
            if s:
                L.append(f"| {st} | {'PASS' if v['pass'] else 'FAIL'} ({v['positive_years']}/{v['needed']}) | {row} | "
                         f"{s['daily_mean_bps']:.2f} | {s['tstat_daily']:.2f} | {s['trades_per_day']:.2f} | "
                         + ", ".join(f"{y}: {b:+.2f}" for y, b in s["by_year_mean_bps"].items()) + " |")
    L.append("")
    for st, r in rep["strategies"].items():
        if "gross_bps_per_trade" in r:
            L.append(f"- {st}: gross {r['gross_bps_per_trade']:+.2f} / net {r['net_bps_per_trade']:+.2f} bps per trade; "
                     f"by instrument (gross) {r['by_instrument_gross_bps']}; long/short (gross) {r['long_short_gross_bps']}")
        if r.get("params"):
            for y, c in r["params"].items():
                L.append(f"  - {y}: {c}")
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO, strategies: Sequence[str] = STRATEGIES) -> Dict[str, Any]:
    import pandas as pd
    t0 = time.time()
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    base = root / "derived" / "models" / "futures_proxy_v1"
    if mode == "confirm":
        ok = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        if not any(r.get("mode") == "dev" and r.get("config_hash") == config_hash() and
                   any(s["verdict"]["pass"] for s in r["strategies"].values()) for r in ok):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    load_years = tuple(range(min(years) - 1, max(years) + 1))
    bars = load_index_bars(root, load_years)
    days_by_year = {int(y): sorted(g.unique()) for y, g in bars["date"].groupby(bars["date"].dt.year)}
    log(f"[fut] {len(bars):,} index-ETF bars, {sum(len(v) for v in days_by_year.values())} sessions ({time.time() - t0:.0f}s)")
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "strategies": {}}
    if "orb" in strategies:
        rep["strategies"]["orb"] = evaluate(orb_trades(bars), days_by_year, years)
    if "gap_fade" in strategies:
        sel, chosen = gap_walk_forward(gap_trades(bars), days_by_year, years)
        r = evaluate(sel, days_by_year, years)
        r["params"] = chosen
        rep["strategies"]["gap_fade"] = r
    if "model" in strategies:
        mt, folds = model_trades(root, years, log)
        r = evaluate(mt, days_by_year, years)
        r["params"] = folds
        rep["strategies"]["model"] = r
    rep["caveats"] = [
        "ETF bars stand in for futures (regular hours only); futures also trade overnight, which is not tested.",
        "Cost 0.75 bp/side assumes micro futures (one tick ~0.1-0.9 bp depending on contract and year, plus "
        "commission); the cost_x2 row is the stress case.",
        "ETF previous closes are raw, so ex-dividend days (about 4 a year per ETF) show a small artificial gap.",
        "The model strategy reuses the dev years already seen by etf_intraday_v1 (FAIL there at ETF costs); hence t > 2.5.",
        "Paper research only: Indian residents may not trade foreign futures under LRS.",
    ]
    rep["run_id"] = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    od = base / rep["run_id"]
    od.mkdir(parents=True, exist_ok=True)
    if mode == "confirm":
        with open(base / "confirm_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"run_id": rep["run_id"], "config_hash": rep["config_hash"]}) + "\n")
    (od / "report.json").write_text(json.dumps(rep, indent=2, default=str) + "\n", encoding="utf-8")
    (od / "report.md").write_text(_md(rep), encoding="utf-8")
    out.write(_md(rep))
    log(f"[fut] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.futures_proxy_v1", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    ap.add_argument("--strategies", default=",".join(STRATEGIES))
    a = ap.parse_args(argv)
    from ..pipeline.bulk_us_cli import validate_destination_root
    run(validate_destination_root(Path(a.root)), mode=a.mode, out=stdout or sys.stdout,
        strategies=[s for s in a.strategies.split(",") if s])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
