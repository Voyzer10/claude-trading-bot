"""Three classic low-frequency equity anomalies from Quantpedia's free list, on our daily US panel (paper research).

    python -m ml_data.research.quantpedia_daily_v1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.quantpedia_daily_v1 --root ... --mode confirm   # once, only after a dev PASS

Pre-registered in docs/research/quantpedia_daily_v1.md. Nothing is fitted: lookbacks, deciles and schedules are the
textbook ones, fixed in advance.

* ``momentum_12_1`` (Quantpedia #14): monthly; signal = return from t-252 to t-21 sessions; long the top decile.
* ``st_reversal`` (#13): weekly; signal = last 5 sessions' return; long the bottom decile (last week's losers).
* ``low_vol`` (#7): monthly; signal = 252-session volatility of daily returns; long the lowest-volatility decile.

Universe at each signal date: ``tradable_v1`` (price >= $5, $1M+ median dollar volume, 1 year of history, common
stock, all known the day before), then the 1,000 largest by 20-day median dollar volume. Signals at the close of the
last session of the month / week; trades at the next session's open; equal weight, buy-and-hold until the next
rebalance. Cost 5 bp per side on the traded weight (stress 10 bp).

Judged: the long-only portfolio's return minus the equal-weight universe (what the owner could actually hold, net of
costs), per day. Pass rule per strategy (three tested): mean > 0, t > 2.3, >= 4 of 5 dev years 2019-2023 positive.
Also reported: long-short (top minus bottom decile, net of both legs' costs, no borrow fee), raw long-only, the
benchmark itself, and beta to the benchmark. 2024-2025 sealed until a dev PASS; 2026+ never read.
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
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

import numpy as np

VERSION = "quantpedia-daily-v1-1.0.0"
STRATEGIES = {
    "momentum_12_1": {"freq": "M", "signal": "mom", "long": "high"},
    "st_reversal": {"freq": "W", "signal": "rev", "long": "low"},
    "low_vol": {"freq": "M", "signal": "vol", "long": "low"},
}
TOP_N_LIQUID, DECILE = 1000, 0.10
MOM_LONG, MOM_SKIP, REV_DAYS, VOL_DAYS = 252, 21, 5, 252
COST_SIDE, COST_SIDE_STRESS = 5e-4, 10e-4
T_PASS = 2.3
DEV_YEARS = (2019, 2020, 2021, 2022, 2023)
CONFIRM_YEARS = (2024, 2025)


# ------------------------------------------------------------------------------------------------------------ data

def load_wide(root: Path, start: str, end: str):
    """Wide (date x symbol) float32 matrices from the daily panel: r (close-to-close total return), ri (open-to-close),
    tradable, dollar volume; restricted to symbols ever tradable in the window."""
    import pandas as pd
    path = root / "derived" / "us_daily_panel_v1.parquet"
    if not path.exists():
        raise SystemExit(f"{path} missing: run ml_data.pipeline.us_daily_panel first")
    if pd.Timestamp(end) >= pd.Timestamp("2026-01-01"):
        raise SystemExit("2026+ is the holdout: refusing")
    cols = ["symbol", "date", "open", "close", "ret_1d", "tradable_v1", "dollar_vol_20d_prev", "instrument_hint", "etf_hint"]
    df = pd.read_parquet(path, columns=cols, filters=[("date", ">=", pd.Timestamp(start).date()),
                                                     ("date", "<=", pd.Timestamp(end).date())])
    df = df[(df["instrument_hint"] == "common_or_fund") & ~df["etf_hint"]]
    df["date"] = pd.to_datetime(df["date"])
    ever = df.groupby("symbol")["tradable_v1"].transform("any")
    df = df[ever].drop_duplicates(["date", "symbol"], keep="last")
    ri = (df["close"] / df["open"] - 1).where((df["open"] > 0) & (df["close"] > 0))
    out = {}
    for name, s in (("r", df["ret_1d"]), ("ri", ri), ("trad", df["tradable_v1"].astype("float32")),
                    ("dv", df["dollar_vol_20d_prev"])):
        out[name] = pd.DataFrame({"date": df["date"], "symbol": df["symbol"], "v": s.astype("float32")}) \
            .pivot(index="date", columns="symbol", values="v").astype("float32")
    idx = out["r"].index
    for k in out:
        out[k] = out[k].reindex(index=idx, columns=out["r"].columns)
    return out


def signals(w) -> Dict[str, Any]:
    lr = np.log1p(w["r"].clip(lower=-0.99))
    mom = lr.shift(MOM_SKIP).rolling(MOM_LONG - MOM_SKIP, min_periods=int(0.8 * (MOM_LONG - MOM_SKIP))).sum()
    rev = lr.rolling(REV_DAYS, min_periods=REV_DAYS).sum()
    vol = w["r"].rolling(VOL_DAYS, min_periods=int(0.8 * VOL_DAYS)).std()
    return {"mom": mom, "rev": rev, "vol": vol}


def signal_dates(index, freq: str) -> List[Any]:
    """Last session of each month ('M') or ISO week ('W')."""
    import pandas as pd
    s = pd.Series(index, index=index)
    key = s.dt.to_period("M") if freq == "M" else s.dt.isocalendar().year * 100 + s.dt.isocalendar().week
    return list(s.groupby(key).max())


def picks(w, sig, day, long_side: str) -> Tuple[List[str], List[str], List[str]]:
    """(long decile, short decile, whole eligible universe) at the close of `day`."""
    trad = w["trad"].loc[day] > 0
    sv = sig.loc[day]
    dv = w["dv"].loc[day]
    ok = trad & sv.notna() & dv.notna()
    if ok.sum() < 50:
        return [], [], []
    uni = dv[ok].sort_values(ascending=False).index[:TOP_N_LIQUID]
    s = sv[uni].sort_values(kind="mergesort")
    k = max(1, int(len(s) * DECILE))
    lo, hi = list(s.index[:k]), list(s.index[-k:])
    return (hi, lo, list(uni)) if long_side == "high" else (lo, hi, list(uni))


def simulate(w, holdings_by_entry: Dict[Any, List[str]], days, *, cost_side: float) -> Any:
    """Daily returns of an equal-weight, buy-and-hold book rebalanced at the open of each entry day.
    On an entry day the old book earns the overnight move (previous close -> open) and is sold at the open; the new
    book is bought at the open and earns open -> close. Cost = traded weight x cost_side. Missing returns count as 0."""
    import pandas as pd
    R, RI = w["r"].to_numpy(np.float64), w["ri"].to_numpy(np.float64)
    col = {c: j for j, c in enumerate(w["r"].columns)}
    row = {d: i for i, d in enumerate(w["r"].index)}
    out = pd.Series(0.0, index=pd.DatetimeIndex(days))
    cols = np.zeros(0, dtype=np.int64)
    vals = np.zeros(0)
    for d in days:
        i = row[d]
        r = np.nan_to_num(R[i, cols], nan=0.0)
        if d in holdings_by_entry:
            ri = np.nan_to_num(RI[i, cols], nan=0.0)
            on = np.where(ri > -1, (1 + r) / (1 + ri) - 1, 0.0)
            tot = vals.sum()
            ret_on = float((vals * on).sum() / tot) if tot > 0 else 0.0
            grown = vals * (1 + on)
            old_w = dict(zip(cols.tolist(), (grown / grown.sum()).tolist())) if grown.sum() > 0 else {}
            new = [col[s_] for s_ in holdings_by_entry[d] if s_ in col]
            nw = {j: 1.0 / len(new) for j in new} if new else {}
            turnover = sum(abs(nw.get(j, 0.0) - old_w.get(j, 0.0)) for j in set(nw) | set(old_w))
            cols = np.array(new, dtype=np.int64)
            rn = np.nan_to_num(RI[i, cols], nan=0.0)
            intra = float(rn.mean()) if len(cols) else 0.0
            vals = (1.0 / max(len(cols), 1)) * (1 + rn)
            out[d] = (1 + ret_on) * (1 + intra) - 1 - turnover * cost_side
            continue
        tot = vals.sum()
        if tot <= 0:
            continue
        out[d] = float((vals * r).sum() / tot)
        vals = vals * (1 + r)
    return out


def summarize(d) -> Dict[str, Any]:
    if len(d) < 2:
        return {}
    sd = float(d.std(ddof=1))
    eq = (1 + d).cumprod()
    return {"daily_mean_bps": float(d.mean() * 1e4), "tstat_daily": float(d.mean() / (sd / math.sqrt(len(d)))) if sd > 0 else 0.0,
            "ann_return": float(d.mean() * 252), "ann_vol": float(sd * math.sqrt(252)),
            "max_drawdown": float((eq / eq.cummax() - 1).min()),
            "by_year_ann": {int(y): round(float(s.mean() * 252), 4) for y, s in d.groupby(d.index.year)}}


def verdict(s: Dict[str, Any], years: Sequence[int]) -> Dict[str, Any]:
    pos = sum(1 for y in years if s.get("by_year_ann", {}).get(y, -1) > 0)
    need = 4 if len(years) >= 5 else len(years)
    ok = s.get("daily_mean_bps", -1) > 0 and s.get("tstat_daily", 0) > T_PASS and pos >= need
    return {"pass": bool(ok), "positive_years": pos, "needed": need}


def run_strategy(w, sigs, name: str, years: Sequence[int]) -> Dict[str, Any]:
    import pandas as pd
    spec = STRATEGIES[name]
    sig = sigs[spec["signal"]]
    idx = w["r"].index
    test_days = [d for d in idx if d.year in years]
    if not test_days:
        return {}
    first = test_days[0]
    sdates = [d for d in signal_dates(idx, spec["freq"]) if d < test_days[-1]]
    prev_sig = [d for d in sdates if d < first]
    if prev_sig:
        sdates = [prev_sig[-1]] + [d for d in sdates if d >= first]   # the book held on the first test day
    longs, shorts, unis = {}, {}, {}
    pos = {d: i for i, d in enumerate(idx)}
    nsel = []
    for sd in sdates:
        nxt = pos[sd] + 1
        if nxt >= len(idx):
            continue
        entry = idx[nxt]
        lo, sh, uni = picks(w, sig, sd, spec["long"])
        if not lo:
            continue
        longs[entry], shorts[entry], unis[entry] = lo, sh, uni
        nsel.append(len(lo))
    sim_days = [d for d in idx if d >= min(longs) and d <= test_days[-1]] if longs else []
    res = {}
    for label, c in (("base", COST_SIDE), ("stress", COST_SIDE_STRESS)):
        L = simulate(w, longs, sim_days, cost_side=c).reindex(test_days, fill_value=0.0)
        S = simulate(w, shorts, sim_days, cost_side=c).reindex(test_days, fill_value=0.0)
        B = simulate(w, unis, sim_days, cost_side=0.0).reindex(test_days, fill_value=0.0)
        res[label] = (L, S, B)
    L, S, B = res["base"]
    ex = L - B
    beta = float(np.cov(L, B)[0, 1] / np.var(B, ddof=1)) if B.var() > 0 else float("nan")
    main = summarize(ex)
    return {"judged_long_minus_benchmark": main, "verdict": verdict(main, years),
            "long_minus_benchmark_cost_x2": summarize(res["stress"][0] - res["stress"][2]),
            "long_short": summarize(L - S), "long_only_raw": summarize(L), "benchmark_ew": summarize(B),
            "beta_long_vs_benchmark": round(beta, 3), "rebalances": len(longs),
            "names_per_decile_median": int(np.median(nsel)) if nsel else 0}


def config_hash() -> str:
    cfg = {"v": VERSION, "s": STRATEGIES, "n": TOP_N_LIQUID, "dec": DECILE, "mom": [MOM_LONG, MOM_SKIP], "rev": REV_DAYS,
           "vol": VOL_DAYS, "cost": [COST_SIDE, COST_SIDE_STRESS], "t": T_PASS}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def _md(rep: Dict[str, Any]) -> str:
    L = [f"# Quantpedia daily anomalies ({rep['mode']}, {rep['test_years']})", "",
         f"config {rep['config_hash']} · top {TOP_N_LIQUID} liquid · decile · cost {COST_SIDE * 1e4:.0f} bp/side · pass t > {T_PASS}", "",
         "| Strategy | Verdict | Row | Ann. return | t | Max DD | By year (ann.) |", "|---|---|---|---|---|---|---|"]
    for st, r in rep["strategies"].items():
        v = r["verdict"]
        for row in ("judged_long_minus_benchmark", "long_minus_benchmark_cost_x2", "long_short", "long_only_raw", "benchmark_ew"):
            s = r.get(row) or {}
            if s:
                L.append(f"| {st} | {'PASS' if v['pass'] else 'FAIL'} ({v['positive_years']}/{v['needed']}) | {row} | "
                         f"{s['ann_return'] * 100:+.1f}% | {s['tstat_daily']:.2f} | {s['max_drawdown'] * 100:.0f}% | "
                         + ", ".join(f"{y}: {b * 100:+.1f}%" for y, b in s["by_year_ann"].items()) + " |")
        L.append(f"| {st} | | beta {r['beta_long_vs_benchmark']} · {r['rebalances']} rebalances · "
                 f"{r['names_per_decile_median']} names | | | | |")
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO) -> Dict[str, Any]:
    t0 = time.time()
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    base = root / "derived" / "models" / "quantpedia_daily_v1"
    if mode == "confirm":
        ok = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        if not any(r.get("mode") == "dev" and r.get("config_hash") == config_hash() and
                   any(s["verdict"]["pass"] for s in r["strategies"].values()) for r in ok):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    start = f"{min(years) - 2}-01-01"
    w = load_wide(root, start, f"{max(years)}-12-31")
    out.write(f"[qp] panel {w['r'].shape[0]} sessions x {w['r'].shape[1]} symbols ({time.time() - t0:.0f}s)\n")
    out.flush()
    sigs = signals(w)
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "strategies": {}}
    for name in STRATEGIES:
        rep["strategies"][name] = run_strategy(w, sigs, name, years)
        out.write(f"[qp] {name} done ({time.time() - t0:.0f}s)\n")
        out.flush()
    rep["caveats"] = [
        "Survivorship: the panel's QA says Alpaca's inactive list covers only part of the names delisted since 2016, "
        "so dead companies are under-represented; this flatters low_vol and momentum's short leg least, reversal's "
        "long leg (last week's losers) most.",
        "A missing return (delisting, halt, data hole) counts as 0, not as the delisting loss.",
        "Long-short ignores borrow fees and short availability; only the long-only excess is judged.",
        "The benchmark (equal-weight top-1000) is charged no cost, which makes the judged excess conservative.",
        "Cost 5 bp/side is a flat assumption for the 1,000 most liquid names; the cost_x2 row is the stress case.",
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
    out.write(f"[qp] report: {od / 'report.md'} ({time.time() - t0:.0f}s)\n")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.quantpedia_daily_v1", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    a = ap.parse_args(argv)
    from ..pipeline.bulk_us_cli import validate_destination_root
    run(validate_destination_root(Path(a.root)), mode=a.mode, out=stdout or sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
