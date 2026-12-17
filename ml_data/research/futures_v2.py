"""US futures research v2 on real CME 1-minute data (Databento, 2016-2025): three ideas only futures data can test.

    python -m ml_data.research.futures_v2 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.futures_v2 --root ... --mode confirm   # once, only after a dev PASS

Pre-registered in docs/research/futures_v2.md before any result was seen. Paper research only (Indian residents may
not trade foreign futures under LRS).

* ``macro_830``: US data releases (CPI, jobs, ...) hit at 08:30 ET, before the stock market opens. On ES, NQ and ZN,
  the 08:30-08:35 move, scaled by its own median size over the previous 60 sessions (z); if |z| >= k, follow it at
  08:35 and exit at 09:30. k in {3, 5, 8}, chosen on the prior year.
* ``europe_open``: the 03:00-03:30 ET move (London open) on ES, NQ, 6E and GC, scaled the same way; if |z| >= k,
  follow it at 03:30 and exit at 09:30. k in {2, 3, 4}, chosen on the prior year.
* ``cross_asset``: a gradient-boosting model predicts ES and NQ's next 30 minutes at 10:00, 10:30, ..., 15:30 ET from
  the 5/15/30/60-minute and overnight returns of all eight futures (ES NQ RTY YM ZN CL GC 6E) and the time of day;
  trained on all earlier years, traded when |pred| >= margin x round-trip cost, margin chosen on the prior year.

Common rules: prices from the volume-ranked front contract; any return that would cross a contract roll is dropped;
entry at the next 1-minute bar's open; at most 3 trades a day per strategy (earliest first, ties by |z| or |pred|);
daily return = sum of net trade returns / 3. Cost per side = (slippage + commission) / contract notional using the
micro contract (MES, MNQ, M2K, MYM, MCL, MGC, M6E; the full ZN): half a tick of slippage, a full tick at 08:30, and
$0.85 commission ($2.50 for ZN). Stress row x2.

Pass rule per strategy: dev test years 2018-2023, daily mean net > 0, t > 2.5, >= 4 of 6 years positive. 2024-2025
sealed until a dev PASS; 2026+ never read (not even downloaded).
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

VERSION = "futures-v2-1.0.0"
ROOTS = ("ES", "NQ", "RTY", "YM", "ZN", "CL", "GC", "6E")
#            multiplier, tick, commission per side (USD): micro contracts except ZN
SPEC = {"ES": (5, 0.25, 0.85), "NQ": (2, 0.25, 0.85), "RTY": (5, 0.1, 0.85), "YM": (0.5, 1.0, 0.85),
        "ZN": (1000, 1 / 64, 2.50), "CL": (100, 0.01, 0.85), "GC": (10, 0.1, 0.85), "6E": (12500, 0.0001, 0.85)}
MAX_TRADES_DAY, SLOTS = 3, 3
SCALE_DAYS = 60
MACRO = {"roots": ("ES", "NQ", "ZN"), "t0": "08:30", "t1": "08:35", "exit": "09:30", "ks": (3.0, 5.0, 8.0), "slip_ticks": 1.0}
EUROPE = {"roots": ("ES", "NQ", "6E", "GC"), "t0": "03:00", "t1": "03:30", "exit": "09:30", "ks": (2.0, 3.0, 4.0),
          "slip_ticks": 0.5}
XA_TARGETS = ("ES", "NQ")
XA_TIMES = tuple(f"{h:02d}:{m:02d}" for h in range(10, 16) for m in (0, 30))
XA_HORIZON_MIN = 30
XA_LAGS = (5, 15, 30, 60)
MARGINS = (0.0, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0)
T_PASS = 2.5
DEV_YEARS = (2018, 2019, 2020, 2021, 2022, 2023)
CONFIRM_YEARS = (2024, 2025)
STALE_NS = 5 * 60 * 10**9
MIN_NS = 60 * 10**9
STRATEGIES = ("macro_830", "europe_open", "cross_asset")


# ------------------------------------------------------------------------------------------------------------ data

class Bars:
    """One root's 1-minute bars as arrays (bar start ns UTC, open, close, contract id)."""

    def __init__(self, start_ns, o, c, iid):
        order = np.argsort(start_ns, kind="mergesort")
        self.start, self.o, self.c, self.iid = start_ns[order], o[order], c[order], iid[order]
        self.end = self.start + MIN_NS

    def close_at(self, t_ns):
        """Close of the last bar ending at or before t (<= 5 minutes stale) and its contract; NaN / -1 otherwise."""
        t = np.asarray(t_ns, dtype=np.int64)
        i = np.searchsorted(self.end, t, side="right") - 1
        ok = (i >= 0) & (t - self.end[np.clip(i, 0, None)] <= STALE_NS)
        i = np.clip(i, 0, len(self.end) - 1)
        return np.where(ok, self.c[i], np.nan), np.where(ok, self.iid[i], -1)

    def open_at(self, t_ns):
        """Open of the first bar starting at or after t (within 5 minutes) and its contract."""
        t = np.asarray(t_ns, dtype=np.int64)
        i = np.searchsorted(self.start, t, side="left")
        ok = (i < len(self.start)) & (self.start[np.clip(i, 0, len(self.start) - 1)] - t < STALE_NS)
        i = np.clip(i, 0, len(self.start) - 1)
        return np.where(ok, self.o[i], np.nan), np.where(ok, self.iid[i], -1)


def load_bars(root: Path, roots: Sequence[str], years: Sequence[int]) -> Dict[str, Bars]:
    import pandas as pd
    if max(years) >= 2026:
        raise SystemExit("2026+ is the holdout: refusing")
    out = {}
    for r in roots:
        parts = []
        for y in years:
            p = root / "futures" / "bars" / "1m" / r / f"{y}.parquet"
            if p.exists():
                parts.append(pd.read_parquet(p, columns=["ts_utc", "open", "close", "instrument_id"]))
        if not parts:
            continue
        df = pd.concat(parts, ignore_index=True)
        ts = pd.to_datetime(df["ts_utc"], utc=True)
        if ts.max() >= pd.Timestamp("2026-01-01", tz="UTC"):
            raise SystemExit("2026+ bars found: the holdout must stay sealed")
        out[r] = Bars(ts.dt.as_unit("ns").astype("int64").to_numpy(), df["open"].to_numpy(np.float64), df["close"].to_numpy(np.float64),
                      df["instrument_id"].to_numpy(np.int64))
    if "ES" not in out:
        raise SystemExit("no ES bars under <root>/futures: run ml_data.pipeline.futures_databento first")
    return out


def trading_days(bars: Dict[str, Bars], years: Sequence[int]):
    """US sessions = weekdays on which ES printed a bar between 09:30 and 09:35 ET."""
    import pandas as pd
    es = bars["ES"]
    ny = pd.to_datetime(es.start, utc=True).tz_convert("America/New_York")
    m = (ny.hour == 9) & (ny.minute >= 30) & (ny.minute < 35)
    days = pd.DatetimeIndex(ny[m].normalize().tz_localize(None).unique()).sort_values()
    return days[days.year.isin(list(years))]


def et_ns(days, hhmm: str):
    import pandas as pd
    h, m = map(int, hhmm.split(":"))
    t = (days + pd.Timedelta(hours=h, minutes=m)).tz_localize("America/New_York", ambiguous="NaT", nonexistent="NaT")
    return t.tz_convert("UTC").as_unit("ns").asi8


def cost_side(root: str, price, slip_ticks: float = 0.5):
    mult, tick, comm = SPEC[root]
    return (slip_ticks * tick * mult + comm) / (np.asarray(price, dtype=np.float64) * mult)


# ------------------------------------------------------------------------------------------------ event strategies

def event_candidates(bars: Dict[str, Bars], days, spec: Dict[str, Any]):
    """One candidate per root and day: move t0 -> t1, its z vs the previous 60 sessions, and the trade t1 -> exit."""
    import pandas as pd
    t0, t1, tx = et_ns(days, spec["t0"]), et_ns(days, spec["t1"]), et_ns(days, spec["exit"])
    rows = []
    for r in spec["roots"]:
        if r not in bars:
            continue
        b = bars[r]
        c0, i0 = b.close_at(t0)
        c1, i1 = b.close_at(t1)
        eo, ie = b.open_at(t1)
        cx, ix = b.close_at(tx)
        same = (i0 == i1) & (i1 == ie) & (ie == ix) & (i0 >= 0)
        mv = np.where(same, c1 / c0 - 1, np.nan)
        scale = pd.Series(np.abs(mv)).shift(1).rolling(SCALE_DAYS, min_periods=40).median().to_numpy()
        z = mv / scale
        ret = np.sign(mv) * (cx / eo - 1)
        f = pd.DataFrame({"root": r, "date": days, "sig_tod": spec["t1"], "z": z, "strength": np.abs(z),
                          "side": np.sign(mv), "ret": ret,
                          "cost_side": cost_side(r, eo, spec["slip_ticks"]), "entry_ns": t1, "exit_ns": tx})
        rows.append(f[np.isfinite(f["ret"]) & np.isfinite(f["z"]) & (f["side"] != 0)])
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def cap_per_day(t, k: int = MAX_TRADES_DAY):
    """At most k trades a day: earliest signals first, ties by strength; one open trade per root."""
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
            if busy.get(r.root, -1) > int(r.entry_ns):
                continue
            keep.append(i)
            busy[r.root] = int(r.exit_ns)
            n += 1
    return t.loc[keep]


def daily(t, days, *, cost_mult: float = 1.0, flip=None):
    """Daily return = sum of the day's net trade returns / 3 (0 on sessions without trades)."""
    import pandas as pd
    idx = pd.DatetimeIndex(days)
    if t.empty:
        return pd.Series(0.0, index=idx)
    ret = t["ret"] if flip is None else t["ret"] * flip
    net = ret - 2 * t["cost_side"] * cost_mult
    return (net.groupby(t["date"]).sum() / SLOTS).reindex(idx, fill_value=0.0)


def summarize(d, n: int) -> Dict[str, Any]:
    if len(d) < 2:
        return {}
    sd = float(d.std(ddof=1))
    return {"daily_mean_bps": float(d.mean() * 1e4), "tstat_daily": float(d.mean() / (sd / math.sqrt(len(d)))) if sd > 0 else 0.0,
            "trades": int(n), "trades_per_day": n / len(d),
            "by_year_mean_bps": {int(y): round(float(s.mean() * 1e4), 3) for y, s in d.groupby(d.index.year)}}


def verdict(s: Dict[str, Any], years: Sequence[int]) -> Dict[str, Any]:
    pos = sum(1 for y in years if s.get("by_year_mean_bps", {}).get(y, -1) > 0)
    need = 4 if len(years) >= 6 else len(years)
    ok = s.get("daily_mean_bps", -1) > 0 and s.get("tstat_daily", 0) > T_PASS and pos >= need and s.get("trades", 0) > 0
    return {"pass": bool(ok), "positive_years": pos, "needed": need}


def coin(t):
    h = t["root"].astype(str) + "|" + t["date"].astype(str) + "|" + t["sig_tod"].astype(str)
    return h.map(lambda s: 1 if int(hashlib.sha256(s.encode()).hexdigest()[:8], 16) % 2 == 0 else -1).to_numpy()


def evaluate(trades, days, years: Sequence[int]) -> Dict[str, Any]:
    t = cap_per_day(trades[trades["date"].dt.year.isin(years)]) if len(trades) else trades
    tdays = [d for d in days if d.year in years]
    main = summarize(daily(t, tdays), len(t))
    out = {"main": main, "cost_x2": summarize(daily(t, tdays, cost_mult=2.0), len(t)),
           "no_cost": summarize(daily(t, tdays, cost_mult=0.0), len(t)),
           "coin_flip": summarize(daily(t, tdays, flip=coin(t)) if len(t) else daily(t, tdays), len(t)),
           "verdict": verdict(main, years)}
    if len(t):
        out["gross_bps_per_trade"] = round(float(t["ret"].mean() * 1e4), 3)
        out["cost_bps_round_trip"] = round(float((2 * t["cost_side"]).mean() * 1e4), 3)
        out["net_bps_per_trade"] = round(float((t["ret"] - 2 * t["cost_side"]).mean() * 1e4), 3)
        out["by_root_gross_bps"] = {r: round(float(v.mean() * 1e4), 3) for r, v in t.groupby("root")["ret"]}
        out["long_short_gross_bps"] = {("long" if k > 0 else "short"): round(float(v.mean() * 1e4), 3)
                                       for k, v in t.groupby("side")["ret"]}
    return out


def threshold_walk_forward(c, days, years, ks):
    import pandas as pd
    chosen, parts = {}, []
    for y in years:
        prev = c[c["date"].dt.year == y - 1]
        pdays = [d for d in days if d.year == y - 1]
        best, best_v, grid = None, 0.0, {}
        for k in ks:
            m = float(daily(cap_per_day(prev[prev["strength"] >= k]), pdays).mean()) if pdays else 0.0
            grid[k] = round(m * 1e4, 3)
            if m > best_v:
                best, best_v = k, m
        chosen[y] = {"k": best, "prev_year_daily_bps": grid}
        if best is not None:
            parts.append(c[(c["date"].dt.year == y) & (c["strength"] >= best)])
    return (pd.concat(parts, ignore_index=True) if parts else c.iloc[0:0]), chosen


# --------------------------------------------------------------------------------------------- cross-asset model

def xa_samples(bars: Dict[str, Bars], days):
    """One row per (target, decision time): lagged and overnight returns of every root (roll-safe), label = next 30 min."""
    import pandas as pd
    prev_days = pd.DatetimeIndex([days[0] - pd.Timedelta(days=1)]).append(days[:-1])
    t_open, t_prev_close = et_ns(days, "09:30"), et_ns(prev_days, "16:00")
    rows = []
    for hhmm in XA_TIMES:
        t = et_ns(days, hhmm)
        feats: Dict[str, Any] = {"date": days, "tod": int(hhmm[:2]) * 60 + int(hhmm[3:]) - 570, "t_ns": t}
        for r, b in bars.items():
            c, ic = b.close_at(t)
            for lag in XA_LAGS:
                cl, il = b.close_at(t - lag * MIN_NS)
                feats[f"{r}_r{lag}"] = np.where((ic == il) & (ic >= 0), c / cl - 1, np.nan)
            co, io = b.close_at(t_open)
            cp, ip = b.close_at(t_prev_close)
            feats[f"{r}_rday"] = np.where((ic == io) & (ic >= 0), c / co - 1, np.nan)
            feats[f"{r}_ron"] = np.where((io == ip) & (io >= 0), co / cp - 1, np.nan)
        base = pd.DataFrame(feats)
        for k, r in enumerate(XA_TARGETS):
            b = bars[r]
            eo, ie = b.open_at(base["t_ns"].to_numpy())
            cx, ix = b.close_at(base["t_ns"].to_numpy() + XA_HORIZON_MIN * MIN_NS)
            f = base.copy()
            f["root"], f["target_id"] = r, k
            f["fwd"] = np.where((ie == ix) & (ie >= 0), cx / eo - 1, np.nan)
            f["cost_side"] = cost_side(r, eo)
            f["sig_tod"] = hhmm
            f["entry_ns"] = f["t_ns"]
            f["exit_ns"] = f["t_ns"] + XA_HORIZON_MIN * MIN_NS
            rows.append(f)
    return pd.concat(rows, ignore_index=True)


def xa_features(df) -> List[str]:
    return ["tod", "target_id"] + [c for c in df.columns if "_r" in c and c.split("_")[0] in ROOTS]


def cross_asset(bars, days, years, log: Callable[[str], None], factory=None):
    import pandas as pd
    from .etf_intraday_v1 import default_reg
    factory = factory or default_reg
    d = xa_samples(bars, days)
    d = d[np.isfinite(d["fwd"])].reset_index(drop=True)
    feats = xa_features(d)

    def fit_pred(tr, te):
        fs = [f for f in feats if tr[f].nunique(dropna=True) > 1]
        m = factory(7)
        m.fit(tr[fs].to_numpy(np.float32), tr["fwd"].clip(-0.03, 0.03).to_numpy(np.float32))
        te = te.copy()
        te["pred"] = m.predict(te[fs].to_numpy(np.float32))
        return te

    def to_trades(p, margin):
        p = p[p["pred"].abs() >= margin * 2 * p["cost_side"]]
        return pd.DataFrame({"root": p["root"], "date": p["date"], "sig_tod": p["sig_tod"],
                             "side": np.sign(p["pred"]), "strength": p["pred"].abs(), "ret": np.sign(p["pred"]) * p["fwd"],
                             "cost_side": p["cost_side"], "entry_ns": p["entry_ns"], "exit_ns": p["exit_ns"]})
    out, folds = [], {}
    for y in years:
        ys, vs = pd.Timestamp(year=y, month=1, day=1), pd.Timestamp(year=y - 1, month=1, day=1)
        inner, val, te = d[d["date"] < vs], d[(d["date"] >= vs) & (d["date"] < ys)], d[d["date"].dt.year == y]
        if inner.empty or val.empty or te.empty:
            folds[y] = {"margin": None, "note": "not enough history"}
            continue
        vp = fit_pred(inner, val)
        vdays = [x for x in days if x.year == y - 1]
        best, best_v, grid = None, 0.0, {}
        for mg in MARGINS:
            tt = cap_per_day(to_trades(vp, mg))
            m = float(daily(tt, vdays).mean())
            grid[mg] = round(m * 1e4, 3)
            if len(tt) / max(len(vdays), 1) >= 0.2 and m > best_v:
                best, best_v = mg, m
        folds[y] = {"margin": best, "prev_year_daily_bps": grid}
        log(f"[fut2 xa] {y}: margin {best} (chosen on {y - 1})")
        if best is not None:
            out.append(to_trades(fit_pred(d[d["date"] < ys], te), best))
    return (pd.concat(out, ignore_index=True) if out else pd.DataFrame(columns=["root", "date", "sig_tod", "side", "strength",
                                                                                "ret", "cost_side", "entry_ns", "exit_ns"])), folds


# ----------------------------------------------------------------------------------------------------------- run

def config_hash() -> str:
    cfg = {"v": VERSION, "spec": SPEC, "macro": MACRO, "europe": EUROPE, "xa": [XA_TARGETS, XA_TIMES, XA_HORIZON_MIN, XA_LAGS],
           "margins": MARGINS, "max": MAX_TRADES_DAY, "scale": SCALE_DAYS, "t": T_PASS}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _md(rep: Dict[str, Any]) -> str:
    L = [f"# US futures v2 (CME 1m, Databento), {rep['mode']} {rep['test_years']}", "",
         f"config {rep['config_hash']} · micro-futures cost · max {MAX_TRADES_DAY} trades/day · pass t > {T_PASS}", "",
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
            L.append(f"- {st}: gross {r['gross_bps_per_trade']:+.2f} / cost {r['cost_bps_round_trip']:.2f} / net "
                     f"{r['net_bps_per_trade']:+.2f} bps per trade; by root (gross) {r['by_root_gross_bps']}; "
                     f"long/short (gross) {r['long_short_gross_bps']}")
        for y, c in (r.get("params") or {}).items():
            L.append(f"  - {y}: {c}")
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO, strategies: Sequence[str] = STRATEGIES) -> Dict[str, Any]:
    t0 = time.time()
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    base = root / "derived" / "models" / "futures_v2"
    if mode == "confirm":
        ok = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        if not any(r.get("mode") == "dev" and r.get("config_hash") == config_hash() and
                   any(s["verdict"]["pass"] for s in r["strategies"].values()) for r in ok):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    load_years = tuple(range(2016, max(years) + 1))
    bars = load_bars(root, ROOTS, load_years)
    days = trading_days(bars, load_years)
    log(f"[fut2] {len(bars)} roots, {len(days)} sessions {load_years[0]}-{load_years[-1]} ({time.time() - t0:.0f}s)")
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "strategies": {}}
    for name, spec in (("macro_830", MACRO), ("europe_open", EUROPE)):
        if name in strategies:
            sel, chosen = threshold_walk_forward(event_candidates(bars, days, spec), days, years, spec["ks"])
            r = evaluate(sel, days, years)
            r["params"] = chosen
            rep["strategies"][name] = r
            log(f"[fut2] {name} done ({time.time() - t0:.0f}s)")
    if "cross_asset" in strategies:
        tr, folds = cross_asset(bars, days, years, log)
        r = evaluate(tr, days, years)
        r["params"] = folds
        rep["strategies"]["cross_asset"] = r
    rep["caveats"] = [
        "Front contract by previous-day volume (Databento ROOT.v.0), raw prices; returns across a roll are dropped.",
        "Cost uses micro contracts (full ZN) with half a tick of slippage (a full tick at 08:30) plus commission; "
        "fast markets can slip more (cost_x2 row).",
        "RTY trades on CME only from mid-2017 (no 2016 data).",
        "Databento flags 2025-09-17, 2025-09-24 and 2025-11-28 as degraded (confirm years only).",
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
    log(f"[fut2] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.futures_v2", description=__doc__.split("\n")[0])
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
