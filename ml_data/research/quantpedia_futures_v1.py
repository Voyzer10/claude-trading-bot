"""Three Quantpedia futures strategies on our CME data (owner, 18 Dec 2026: "find an F&O strategy on Quantpedia").

    python -m ml_data.research.quantpedia_futures_v1 --root E:\\trading-bot\\us_equity_store --mode dev --strategies tom
    python -m ml_data.research.quantpedia_futures_v1 --root ... --mode dev            # all three (needs the 1d data)
    python -m ml_data.research.quantpedia_futures_v1 --root ... --mode confirm        # once, only after a dev PASS

Pre-registered in docs/research/quantpedia_futures_v1.md before any result was seen. Paper research only (Indian
residents may not trade foreign futures under LRS). Textbook rules, nothing fitted:

* ``tom`` (Quantpedia #0041, turn of the month): long ES, NQ, RTY and YM from the 16:00 ET close of the session
  before the month's last session to the 16:00 ET close of the third session of the next month (4 sessions).
  Equal weight, 1x notional. Uses the 1-minute data already downloaded.
* ``tsmom`` (#0118, time-series momentum): at each month end, for each of the 28 daily futures, the sign of the
  last 252 sessions' return; position = sign x 10% / (60-session annualised vol), capped at 5x; portfolio = mean over
  instruments; rebalanced monthly.
* ``st_reversal`` (#0071, simplified): each Friday, long the quarter of instruments with the lowest 5-session return
  and short the quarter with the highest, risk-weighted as above; held one week.

Returns never cross a contract roll (a roll-day return is dropped). Costs: micro-contract tick + commission for the
index trades in ``tom``; 1 bp per side of traded notional for the daily strategies (stress x2). Pass rule per
strategy: dev test years 2018-2023, mean > 0, t > 2.5, >= 4 of 6 years positive. 2024-2025 sealed until a dev PASS;
2026+ never read.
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

from . import futures_v2 as F2

VERSION = "quantpedia-futures-v1-1.0.0"
TOM_ROOTS = ("ES", "NQ", "RTY", "YM")
TOM_BEFORE, TOM_AFTER = 2, 3          # enter at the close 2 sessions before month end... exit at the 3rd session's close
DAILY_ROOTS = ("ES", "NQ", "RTY", "YM", "ZT", "ZF", "ZN", "ZB", "6E", "6J", "6B", "6A", "6C", "6S",
               "CL", "NG", "RB", "HO", "GC", "SI", "HG", "ZC", "ZS", "ZW", "ZL", "ZM", "LE", "HE")
LOOKBACK, VOL_DAYS, TARGET_VOL, MAX_LEV = 252, 60, 0.10, 5.0
REV_DAYS, REV_FRAC = 5, 0.25
COST_SIDE_DAILY = 1e-4
T_PASS = 2.5
DEV_YEARS = (2018, 2019, 2020, 2021, 2022, 2023)
CONFIRM_YEARS = (2024, 2025)
STRATEGIES = ("tom", "tsmom", "st_reversal")


# ------------------------------------------------------------------------------------------------------- common

def summarize(s, periods_per_year: float) -> Dict[str, Any]:
    if len(s) < 2:
        return {}
    sd = float(s.std(ddof=1))
    eq = (1 + s).cumprod()
    return {"mean_bps": float(s.mean() * 1e4), "tstat": float(s.mean() / (sd / math.sqrt(len(s)))) if sd > 0 else 0.0,
            "ann_return": float(s.mean() * periods_per_year), "ann_vol": float(sd * math.sqrt(periods_per_year)),
            "max_drawdown": float((eq / eq.cummax() - 1).min()), "n": int(len(s)),
            "by_year_ann": {int(y): round(float(v.mean() * periods_per_year), 4) for y, v in s.groupby(s.index.year)}}


def verdict(s: Dict[str, Any], years: Sequence[int]) -> Dict[str, Any]:
    pos = sum(1 for y in years if s.get("by_year_ann", {}).get(y, -1) > 0)
    need = 4 if len(years) >= 6 else len(years)
    ok = s.get("mean_bps", -1) > 0 and s.get("tstat", 0) > T_PASS and pos >= need
    return {"pass": bool(ok), "positive_years": pos, "needed": need}


# ---------------------------------------------------------------------------------------------- turn of the month

def tom_trades(bars: Dict[str, "F2.Bars"], days) -> Any:
    """One trade per index future per month: close of the session before the month's last session -> close of the
    third session of the next month (16:00 ET closes, same contract)."""
    import pandas as pd
    s = pd.Series(days, index=days)
    month = s.dt.to_period("M")
    rows = []
    groups = [g for _, g in s.groupby(month)]
    for prev, nxt in zip(groups[:-1], groups[1:]):
        if len(prev) < TOM_BEFORE or len(nxt) < TOM_AFTER:
            continue
        d_in, d_out = prev.iloc[-TOM_BEFORE], nxt.iloc[TOM_AFTER - 1]
        t_in = F2.et_ns(pd.DatetimeIndex([d_in]), "16:00")
        t_out = F2.et_ns(pd.DatetimeIndex([d_out]), "16:00")
        for r in TOM_ROOTS:
            if r not in bars:
                continue
            ci, ii = bars[r].close_at(t_in)
            co, io = bars[r].close_at(t_out)
            if not (np.isfinite(ci[0]) and np.isfinite(co[0])) or ii[0] != io[0] or ii[0] < 0:
                continue
            gross = co[0] / ci[0] - 1
            rows.append({"root": r, "entry_date": d_in, "exit_date": d_out, "month": str(nxt.iloc[0].to_period("M")),
                         "gross": gross, "cost": 2 * float(F2.cost_side(r, ci[0])[()])})
    return pd.DataFrame(rows)


def unconditional_4day(bars: Dict[str, "F2.Bars"], days) -> Dict[str, float]:
    """Average return of holding each index future over every 4-session window (16:00 -> 16:00), for comparison."""
    import pandas as pd
    out = {}
    t = F2.et_ns(pd.DatetimeIndex(days), "16:00")
    span = TOM_BEFORE + TOM_AFTER - 1
    for r in TOM_ROOTS:
        if r not in bars:
            continue
        c, i = bars[r].close_at(t)
        a, b = c[:-span], c[span:]
        ok = np.isfinite(a) & np.isfinite(b) & (i[:-span] == i[span:]) & (i[:-span] >= 0)
        out[r] = float(np.mean(b[ok] / a[ok] - 1)) if ok.any() else float("nan")
    return out


def run_tom(root: Path, years: Sequence[int]) -> Dict[str, Any]:
    import pandas as pd
    load_years = tuple(range(min(years) - 1, max(years) + 1))
    bars = F2.load_bars(root, TOM_ROOTS, load_years)
    days = F2.trading_days(bars, load_years)
    t = tom_trades(bars, days)
    t = t[pd.PeriodIndex(t["month"], freq="M").year.isin(list(years))]
    t["net"] = t["gross"] - t["cost"]
    by_month = t.groupby("month")
    port = by_month["net"].mean()
    port.index = pd.PeriodIndex(port.index, freq="M").to_timestamp()
    main = summarize(port, 12)
    gross = by_month["gross"].mean()
    gross.index = port.index
    stress = (t["gross"] - 2 * t["cost"]).groupby(t["month"]).mean()
    stress.index = port.index
    base = unconditional_4day(bars, [d for d in days if d.year in years])
    return {"rebalance": "monthly (one 4-session window)", "judged": main, "verdict": verdict(main, years),
            "gross": summarize(gross, 12), "cost_x2": summarize(stress, 12),
            "per_trade_bps": {"gross": round(float(t["gross"].mean() * 1e4), 2), "cost": round(float(t["cost"].mean() * 1e4), 2),
                              "net": round(float(t["net"].mean() * 1e4), 2)},
            "by_root_gross_bps": {r: round(float(v.mean() * 1e4), 2) for r, v in t.groupby("root")["gross"]},
            "any_4_sessions_long_bps": {r: round(v * 1e4, 2) for r, v in base.items()},
            "win_rate": round(float((t["net"] > 0).mean()), 3), "trades": int(len(t))}


# ------------------------------------------------------------------------------------------------ daily futures

def load_daily(root: Path, years: Sequence[int]):
    """Wide daily close-to-close returns (dropped across rolls) for the 28 roots from <root>/futures/bars/1d."""
    import pandas as pd
    if max(years) >= 2026:
        raise SystemExit("2026+ is the holdout: refusing")
    rets = {}
    for r in DAILY_ROOTS:
        parts = [pd.read_parquet(p, columns=["ts_utc", "close", "instrument_id"])
                 for y in years for p in [root / "futures" / "bars" / "1d" / r / f"{y}.parquet"] if p.exists()]
        if not parts:
            continue
        df = pd.concat(parts).sort_values("ts_utc")
        d = pd.to_datetime(df["ts_utc"], utc=True).dt.tz_localize(None).dt.normalize()
        if d.max() >= pd.Timestamp("2026-01-01"):
            raise SystemExit("2026+ bars found: the holdout must stay sealed")
        c, iid = df["close"].to_numpy(float), df["instrument_id"].to_numpy()
        r_ = np.full(len(c), np.nan)
        same = iid[1:] == iid[:-1]
        r_[1:] = np.where(same, c[1:] / c[:-1] - 1, np.nan)
        rets[r] = pd.Series(r_, index=d.to_numpy()).groupby(level=0).last()
    if not rets:
        raise SystemExit("no daily futures bars: run ml_data.pipeline.futures_databento --tf 1d first")
    return pd.DataFrame(rets).sort_index()


def risk_weights(rets, signal, day):
    vol = rets.loc[:day].tail(VOL_DAYS).std() * math.sqrt(252)
    w = (TARGET_VOL / vol).clip(upper=MAX_LEV) * signal
    return w.replace([np.inf, -np.inf], np.nan).dropna()


def book_returns(rets, weights_by_day: Dict[Any, Any], cost_side: float):
    """Daily portfolio return: weights set at a rebalance close apply from the next session; turnover costs."""
    import pandas as pd
    days = rets.index
    out = pd.Series(0.0, index=days)
    w = pd.Series(dtype=float)
    reb = sorted(weights_by_day)
    k = 0
    for i, d in enumerate(days):
        if len(w):
            out.iloc[i] = float((w * rets.loc[d].reindex(w.index).fillna(0.0)).sum() / max(len(w), 1))
        if k < len(reb) and d >= reb[k]:
            nw = weights_by_day[reb[k]]
            turnover = (nw.reindex(nw.index.union(w.index)).fillna(0) - w.reindex(nw.index.union(w.index)).fillna(0)).abs().sum()
            out.iloc[i] -= cost_side * turnover / max(len(nw), 1)
            w = nw
            k += 1
    return out


def run_tsmom(rets, years) -> Dict[str, Any]:
    import pandas as pd
    lr = np.log1p(rets.fillna(0.0))
    s = pd.Series(rets.index, index=rets.index)
    ends = list(s.groupby(s.dt.to_period("M")).max())
    wts = {}
    for d in ends:
        hist = rets.loc[:d]
        if len(hist) < LOOKBACK:
            continue
        mom = lr.loc[:d].tail(LOOKBACK).sum()
        valid = hist.tail(LOOKBACK).notna().sum() >= 0.8 * LOOKBACK
        wts[d] = risk_weights(rets, np.sign(mom[valid]), d)
    return _book_report(rets, wts, years, "monthly")


def run_streversal(rets, years) -> Dict[str, Any]:
    import pandas as pd
    s = pd.Series(rets.index, index=rets.index)
    iso = s.dt.isocalendar()
    ends = list(s.groupby(iso.year * 100 + iso.week).max())
    lr = np.log1p(rets.fillna(0.0))
    wts = {}
    for d in ends:
        if len(rets.loc[:d]) < VOL_DAYS + REV_DAYS:
            continue
        past = lr.loc[:d].tail(REV_DAYS).sum()
        past = past[rets.loc[:d].tail(REV_DAYS).notna().sum() >= REV_DAYS - 1]
        k = max(1, int(len(past) * REV_FRAC))
        order = past.sort_values()
        sig = pd.Series(0.0, index=past.index)
        sig[order.index[:k]] = 1.0
        sig[order.index[-k:]] = -1.0
        wts[d] = risk_weights(rets, sig[sig != 0], d)
    return _book_report(rets, wts, years, "weekly")


def _book_report(rets, wts, years, rebalance: str) -> Dict[str, Any]:
    test = rets.index[rets.index.year.isin(list(years))]
    base = book_returns(rets, wts, COST_SIDE_DAILY).reindex(test)
    gross = book_returns(rets, wts, 0.0).reindex(test)
    stress = book_returns(rets, wts, 2 * COST_SIDE_DAILY).reindex(test)
    main = summarize(base, 252)
    return {"rebalance": rebalance, "judged": main, "verdict": verdict(main, years), "gross": summarize(gross, 252),
            "cost_x2": summarize(stress, 252), "instruments": int(rets.shape[1])}


# ----------------------------------------------------------------------------------------------------------- run

def config_hash() -> str:
    cfg = {"v": VERSION, "tom": [TOM_ROOTS, TOM_BEFORE, TOM_AFTER], "daily": DAILY_ROOTS,
           "p": [LOOKBACK, VOL_DAYS, TARGET_VOL, MAX_LEV, REV_DAYS, REV_FRAC, COST_SIDE_DAILY], "t": T_PASS}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def _md(rep) -> str:
    L = [f"# Quantpedia futures strategies ({rep['mode']}, {rep['test_years']})", "", f"config {rep['config_hash']} · pass t > {T_PASS}", "",
         "| Strategy | Verdict | Row | Ann. return | Ann. vol | t | Max DD | By year (ann.) |", "|---|---|---|---|---|---|---|---|"]
    for st, r in rep["strategies"].items():
        if "error" in r:
            L.append(f"| {st} | — | {r['error']} | | | | | |")
            continue
        v = r["verdict"]
        for row in ("judged", "gross", "cost_x2"):
            s = r.get(row) or {}
            if s:
                L.append(f"| {st} | {'PASS' if v['pass'] else 'FAIL'} ({v['positive_years']}/{v['needed']}) | {row} | "
                         f"{s['ann_return'] * 100:+.1f}% | {s['ann_vol'] * 100:.1f}% | {s['tstat']:.2f} | {s['max_drawdown'] * 100:.0f}% | "
                         + ", ".join(f"{y}: {b * 100:+.1f}%" for y, b in s["by_year_ann"].items()) + " |")
    L.append("")
    t = rep["strategies"].get("tom") or {}
    if "per_trade_bps" in t:
        L += [f"- tom: per trade gross {t['per_trade_bps']['gross']:+.1f} / cost {t['per_trade_bps']['cost']:.1f} / net "
              f"{t['per_trade_bps']['net']:+.1f} bps; win rate {t['win_rate'] * 100:.0f}%; {t['trades']} trades",
              f"  - by root (gross bps): {t['by_root_gross_bps']}",
              f"  - any 4-session long window, same years (bps): {t['any_4_sessions_long_bps']}"]
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO, strategies: Sequence[str] = STRATEGIES) -> Dict[str, Any]:
    t0 = time.time()
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    base = root / "derived" / "models" / "quantpedia_futures_v1"
    if mode == "confirm":
        ok = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        if not any(r.get("mode") == "dev" and r.get("config_hash") == config_hash() and
                   any(s.get("verdict", {}).get("pass") for s in r["strategies"].values()) for r in ok):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "strategies": {}}
    if "tom" in strategies:
        rep["strategies"]["tom"] = run_tom(root, years)
        out.write(f"[qpf] tom done ({time.time() - t0:.0f}s)\n")
    daily_wanted = [s for s in ("tsmom", "st_reversal") if s in strategies]
    if daily_wanted:
        try:
            rets = load_daily(root, tuple(range(2016, max(years) + 1)))
            out.write(f"[qpf] daily: {rets.shape[1]} futures, {rets.shape[0]} sessions\n")
            if "tsmom" in daily_wanted:
                rep["strategies"]["tsmom"] = run_tsmom(rets, years)
            if "st_reversal" in daily_wanted:
                rep["strategies"]["st_reversal"] = run_streversal(rets, years)
        except SystemExit as exc:
            for s in daily_wanted:
                rep["strategies"][s] = {"error": str(exc)}
    rep["caveats"] = [
        "Volume-ranked front contracts with raw prices; roll-day returns are dropped (a slight understatement of carry).",
        "Daily bars are Databento ohlcv-1d (UTC day), so a daily close is the last trade of the UTC day, not settlement.",
        "tom uses 16:00 ET closes of ES/NQ/RTY/YM (RTY has no CME data before mid-2017).",
        "Daily strategies: flat 1 bp/side cost on traded notional; positions risk-scaled to 10% vol each, capped 5x.",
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
    out.write(f"[qpf] report: {od / 'report.md'} ({time.time() - t0:.0f}s)\n")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.quantpedia_futures_v1", description=__doc__.split("\n")[0])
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
