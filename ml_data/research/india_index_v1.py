"""Nifty 50 / Bank Nifty intraday research v1 on Kite 5-minute index data (2015-2025): ORB, gap and expiry-day fade.

    python -m ml_data.research.india_index_v1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.india_index_v1 --root ... --mode confirm   # once, only after a dev PASS

Pre-registered in docs/research/india_index_v1.md before any result was seen. Paper research only.
Futures are proxied by index spot (Kite has no intraday data for expired futures). Costs are today's (Dec 2026) NSE
index-futures costs, STT 0.05% on the sell side included. Pass rule per strategy: dev 2016-2023, daily mean net > 0,
t > 2.5, >= 6 of 8 years positive. 2024-2025 sealed until a dev PASS; 2026+ never downloaded.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

import numpy as np

VERSION = "india-index-v1-1.0.0"
SYMBOLS = ("NIFTY", "BANKNIFTY")
TF = "5m"
SLOTS = 75                       # 09:15 .. 15:25 IST, 5-minute bars labelled by start
MIN_SLOTS = 70                   # a session needs >= 70 of them (special / Muhurat sessions dropped)
EXIT_SLOT = 73                   # open of the 15:20 bar
OR_SLOTS = 3                     # 09:15-09:30
ORB_LAST_SIGNAL = 32             # bars 09:30 .. 11:55 may trigger
EXPIRY_SLOT = 45                 # 13:00
SCALE_DAYS, SCALE_MIN = 60, 40
ORB_KS = (0.0, 0.25, 0.5)
GAP_GRID = tuple((m, k) for m in ("fade", "follow") for k in (1.0, 2.0, 3.0))
EXPIRY_KS = (0.5, 1.0, 1.5)
T_PASS = 2.5
DEV_YEARS = tuple(range(2016, 2024))
CONFIRM_YEARS = (2024, 2025)
FIRST_YEAR = 2015
STRATEGIES = ("orb", "gap", "expiry_fade")

# costs (Dec 2026), fractions of notional unless stated
LOT = {"NIFTY": 65, "BANKNIFTY": 30}
STT_SELL = 0.0005
EXCH = 0.0000173
SEBI = 10 / 1e7
STAMP_BUY = 0.00002
BROKERAGE_RS = 20.0
GST = 0.18
SLIP_SIDE = 0.00005


def slot_of(hh: int, mm: int) -> int:
    return ((hh - 9) * 60 + mm - 15) // 5


def round_trip_cost(sym: str, price) -> np.ndarray:
    """All-in round-trip cost of one futures lot as a fraction of notional."""
    notional = np.asarray(price, dtype=np.float64) * LOT[sym]
    brok = 2 * BROKERAGE_RS / notional
    fees = 2 * EXCH + 2 * SEBI
    return STT_SELL + STAMP_BUY + brok + fees + GST * (brok + 2 * EXCH + 2 * SEBI) + 2 * SLIP_SIDE


# ---------------------------------------------------------------------------------------------------- data

class Grid:
    """One symbol's sessions as a days x 75 matrix of open / high / low / close (NaN where a bar is missing)."""

    def __init__(self, days, o, h, l, c):
        self.days, self.o, self.h, self.l, self.c = days, o, h, l, c


def to_grid(df) -> Grid:
    import pandas as pd
    ts = pd.to_datetime(df["ts"])
    if ts.dt.tz is None:
        ts = ts.dt.tz_localize("Asia/Kolkata")
    ts = ts.dt.tz_convert("Asia/Kolkata")
    if (ts >= pd.Timestamp("2026-01-01", tz="Asia/Kolkata")).any():
        raise SystemExit("2026+ bars found: the holdout must stay sealed")
    slot = ((ts.dt.hour - 9) * 60 + ts.dt.minute - 15) // 5
    ok = (slot >= 0) & (slot < SLOTS) & ((ts.dt.minute % 5) == 0)
    day = ts.dt.tz_localize(None).dt.normalize()
    d = pd.DataFrame({"day": day[ok], "slot": slot[ok].astype(int), "o": df["open"][ok], "h": df["high"][ok],
                      "l": df["low"][ok], "c": df["close"][ok]}).drop_duplicates(["day", "slot"])
    counts = d.groupby("day")["slot"].count()
    keep = counts[counts >= MIN_SLOTS].index
    d = d[d["day"].isin(keep)]
    days = pd.DatetimeIndex(sorted(keep))
    di = days.get_indexer(d["day"])
    mats = []
    for col in ("o", "h", "l", "c"):
        m = np.full((len(days), SLOTS), np.nan)
        m[di, d["slot"].to_numpy()] = d[col].to_numpy(np.float64)
        mats.append(m)
    return Grid(days, *mats)


def load(root: Path, years: Sequence[int]) -> Dict[str, Grid]:
    import pandas as pd
    if max(years) >= 2026:
        raise SystemExit("2026+ is the holdout: refusing")
    out = {}
    for s in SYMBOLS:
        parts = [pd.read_parquet(p) for y in years
                 if (p := root / "india" / "bars" / TF / s / f"{y}.parquet").exists()]
        if parts:
            out[s] = to_grid(pd.concat(parts, ignore_index=True))
    if not out:
        raise SystemExit("no india/bars/5m data under <root>: run ml_data.pipeline.kite_india first")
    return out


# ---------------------------------------------------------------------------------------------- calendar

def _last_weekday(y: int, m: int, wd: int) -> date:
    d = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - wd) % 7)


def scheduled_expiries(sym: str, start: date, end: date) -> List[date]:
    """Scheduled (pre-holiday) weekly-or-monthly expiry dates as pre-registered."""
    out, d = [], start
    TH, WE, TU = 3, 2, 1
    while d <= end:
        if sym == "NIFTY":
            if d < date(2019, 2, 11):
                hit = d == _last_weekday(d.year, d.month, TH)
            elif d < date(2025, 9, 1):
                hit = d.weekday() == TH
            else:
                hit = d.weekday() == TU
        else:
            if d < date(2016, 5, 23):
                hit = d == _last_weekday(d.year, d.month, TH)
            elif d < date(2023, 9, 4):
                hit = d.weekday() == TH
            elif d <= date(2024, 11, 13):
                hit = d.weekday() == WE
            elif d < date(2025, 1, 1):
                hit = d == _last_weekday(d.year, d.month, WE)
            elif d < date(2025, 9, 1):
                hit = d == _last_weekday(d.year, d.month, TH)
            else:
                hit = d == _last_weekday(d.year, d.month, TU)
        if hit:
            out.append(d)
        d += timedelta(days=1)
    return out


def expiry_mask(sym: str, days) -> np.ndarray:
    """True on the session that is the expiry (a holiday moves it to the previous session)."""
    if len(days) == 0:
        return np.zeros(0, bool)
    sess = [d.date() for d in days]
    pos = {d: i for i, d in enumerate(sess)}
    m = np.zeros(len(sess), bool)
    for e in scheduled_expiries(sym, sess[0], sess[-1]):
        i = pos.get(e)
        if i is None:
            j = int(np.searchsorted(np.array(sess, dtype="datetime64[D]"), np.datetime64(e))) - 1
            if j >= 0 and (e - sess[j]).days <= 4:
                i = j
        if i is not None:
            m[i] = True
    return m


# ----------------------------------------------------------------------------------------------- signals

def _scale(x: np.ndarray) -> np.ndarray:
    """Median |x| over the previous SCALE_DAYS sessions (>= SCALE_MIN finite), NaN otherwise. Causal."""
    out = np.full(len(x), np.nan)
    a = np.abs(x)
    for i in range(len(x)):
        w = a[max(0, i - SCALE_DAYS):i]
        w = w[np.isfinite(w)]
        if len(w) >= SCALE_MIN:
            out[i] = np.median(w)
    return out


def _trades(sym, g: Grid, idx, side, entry_slot, strength, param) -> List[dict]:
    rows = []
    for i, s, e, st in zip(idx, side, entry_slot, strength):
        pe, px = g.o[i, e], g.o[i, EXIT_SLOT]
        if not (np.isfinite(pe) and np.isfinite(px) and s != 0):
            continue
        rows.append({"sym": sym, "date": g.days[i], "side": int(s), "entry_slot": int(e), "strength": float(st),
                     "param": param, "ret": s * (px / pe - 1.0), "cost": float(round_trip_cost(sym, pe))})
    return rows


def orb_candidates(grids: Dict[str, Grid], k: float) -> List[dict]:
    rows = []
    for sym, g in grids.items():
        H = np.nanmax(g.h[:, :OR_SLOTS], axis=1)
        L = np.nanmin(g.l[:, :OR_SLOTS], axis=1)
        W = H - L
        idx, side, ent, st = [], [], [], []
        for i in range(len(g.days)):
            if not (np.isfinite(W[i]) and W[i] > 0):
                continue
            for j in range(OR_SLOTS, ORB_LAST_SIGNAL + 1):
                c = g.c[i, j]
                if not np.isfinite(c):
                    continue
                s = 1 if c > H[i] + k * W[i] else (-1 if c < L[i] - k * W[i] else 0)
                if s:
                    idx.append(i), side.append(s), ent.append(j + 1), st.append(abs(c - (H[i] + L[i]) / 2) / W[i])
                    break
        rows += _trades(sym, g, idx, side, ent, st, k)
    return rows


def gap_candidates(grids: Dict[str, Grid], mode: str, k: float) -> List[dict]:
    rows = []
    for sym, g in grids.items():
        prev = np.r_[np.nan, g.c[:-1, SLOTS - 1]]
        gap = g.o[:, 0] / prev - 1.0
        z = gap / _scale(gap)
        sel = np.where(np.isfinite(z) & (np.abs(z) >= k))[0]
        sgn = np.sign(gap[sel]).astype(int) * (1 if mode == "follow" else -1)
        rows += _trades(sym, g, sel, sgn, np.full(len(sel), 1), np.abs(z[sel]), f"{mode}:{k:g}")
    return rows


def expiry_candidates(grids: Dict[str, Grid], k: float) -> List[dict]:
    rows = []
    for sym, g in grids.items():
        m = g.o[:, EXPIRY_SLOT] / g.o[:, 0] - 1.0
        z = m / _scale(m)
        exp = expiry_mask(sym, g.days)
        sel = np.where(exp & np.isfinite(z) & (np.abs(z) >= k))[0]
        rows += _trades(sym, g, sel, -np.sign(m[sel]).astype(int), np.full(len(sel), EXPIRY_SLOT),
                        np.abs(z[sel]), k)
    return rows


# -------------------------------------------------------------------------------------------- evaluation

def frame(rows: List[dict]):
    import pandas as pd
    cols = ["sym", "date", "side", "entry_slot", "strength", "param", "ret", "cost"]
    return pd.DataFrame(rows, columns=cols)


def daily(t, days, *, cost_mult: float = 1.0, flip=None):
    import pandas as pd
    idx = pd.DatetimeIndex(days)
    if t.empty:
        return pd.Series(0.0, index=idx)
    ret = t["ret"] if flip is None else t["ret"] * flip
    net = ret - t["cost"] * cost_mult
    return (net.groupby(t["date"]).sum() / len(SYMBOLS)).reindex(idx, fill_value=0.0)


def summarize(d, n: int) -> Dict[str, Any]:
    if len(d) < 2:
        return {}
    sd = float(d.std(ddof=1))
    return {"daily_mean_bps": float(d.mean() * 1e4),
            "tstat_daily": float(d.mean() / (sd / math.sqrt(len(d)))) if sd > 0 else 0.0,
            "trades": int(n), "trades_per_day": n / len(d),
            "by_year_mean_bps": {int(y): round(float(s.mean() * 1e4), 3) for y, s in d.groupby(d.index.year)}}


def verdict(s: Dict[str, Any], years: Sequence[int]) -> Dict[str, Any]:
    pos = sum(1 for y in years if s.get("by_year_mean_bps", {}).get(y, -1) > 0)
    need = math.ceil(0.75 * len(years))
    ok = (s.get("daily_mean_bps", -1) > 0 and s.get("tstat_daily", 0) > T_PASS and pos >= need
          and s.get("trades", 0) > 0)
    return {"pass": bool(ok), "positive_years": pos, "needed": need}


def coin(t) -> np.ndarray:
    h = t["sym"].astype(str) + "|" + t["date"].astype(str)
    return h.map(lambda s: 1 if int(hashlib.sha256(s.encode()).hexdigest()[:8], 16) % 2 == 0 else -1).to_numpy()


def evaluate(t, days, years: Sequence[int]) -> Dict[str, Any]:
    t = t[t["date"].dt.year.isin(years)] if len(t) else t
    tdays = [d for d in days if d.year in years]
    main = summarize(daily(t, tdays), len(t))
    out = {"main": main, "cost_x2": summarize(daily(t, tdays, cost_mult=2.0), len(t)),
           "no_cost": summarize(daily(t, tdays, cost_mult=0.0), len(t)),
           "coin_flip": summarize(daily(t, tdays, flip=coin(t)) if len(t) else daily(t, tdays), len(t)),
           "verdict": verdict(main, years)}
    if len(t):
        out["gross_bps_per_trade"] = round(float(t["ret"].mean() * 1e4), 3)
        out["cost_bps_round_trip"] = round(float(t["cost"].mean() * 1e4), 3)
        out["net_bps_per_trade"] = round(float((t["ret"] - t["cost"]).mean() * 1e4), 3)
        out["win_rate"] = round(float((t["ret"] - t["cost"] > 0).mean()), 3)
        out["by_symbol_gross_bps"] = {s: round(float(v.mean() * 1e4), 3) for s, v in t.groupby("sym")["ret"]}
        out["long_short_gross_bps"] = {("long" if k > 0 else "short"): round(float(v.mean() * 1e4), 3)
                                       for k, v in t.groupby("side")["ret"]}
    return out


def walk_forward(cands: Dict[Any, Any], days, years: Sequence[int]) -> Tuple[Any, Dict[int, Any]]:
    """cands: param -> trade frame (all years). Each test year uses the param with the best positive prior-year
    mean daily net; none positive -> no trades that year."""
    import pandas as pd
    chosen, parts = {}, []
    for y in years:
        pdays = [d for d in days if d.year == y - 1]
        best, best_v, grid = None, 0.0, {}
        for p, t in cands.items():
            prev = t[t["date"].dt.year == y - 1] if len(t) else t
            m = float(daily(prev, pdays).mean()) if pdays else 0.0
            grid[str(p)] = round(m * 1e4, 3)
            if m > best_v:
                best, best_v = p, m
        chosen[y] = {"param": None if best is None else str(best), "prev_year_daily_bps": grid}
        if best is not None:
            t = cands[best]
            parts.append(t[t["date"].dt.year == y])
    parts = [p for p in parts if len(p)]
    return (pd.concat(parts, ignore_index=True) if parts else frame([])), chosen


def session_days(grids: Dict[str, Grid]):
    import pandas as pd
    return pd.DatetimeIndex(sorted(set().union(*[set(g.days) for g in grids.values()])))


# --------------------------------------------------------------------------------------------------- run

def config_hash() -> str:
    cfg = {"v": VERSION, "sym": SYMBOLS, "tf": TF, "slots": [SLOTS, MIN_SLOTS, EXIT_SLOT, OR_SLOTS, ORB_LAST_SIGNAL,
           EXPIRY_SLOT], "scale": [SCALE_DAYS, SCALE_MIN], "orb": ORB_KS, "gap": GAP_GRID, "exp": EXPIRY_KS,
           "t": T_PASS, "cost": [LOT, STT_SELL, EXCH, SEBI, STAMP_BUY, BROKERAGE_RS, GST, SLIP_SIDE]}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _md(rep: Dict[str, Any]) -> str:
    L = [f"# Nifty / Bank Nifty intraday v1 (Kite 5m), {rep['mode']} {rep['test_years']}", "",
         f"config {rep['config_hash']} · current NSE futures cost (~{rep['typical_cost_bps']:.1f} bp round trip) · "
         f"pass t > {T_PASS}", "",
         "| Strategy | Verdict | Row | Daily mean bps | t | Trades/day | By year (daily bps) |",
         "|---|---|---|---|---|---|---|"]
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
                     f"{r['net_bps_per_trade']:+.2f} bps per trade, win {r['win_rate']:.0%}; by symbol (gross) "
                     f"{r['by_symbol_gross_bps']}; long/short (gross) {r['long_short_gross_bps']}")
        for y, c in (r.get("params") or {}).items():
            L.append(f"  - {y}: {c}")
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO, strategies: Sequence[str] = STRATEGIES) -> Dict[str, Any]:
    t0 = time.time()
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    base = root / "derived" / "models" / "india_index_v1"
    if mode == "confirm":
        ok = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        if not any(r.get("mode") == "dev" and r.get("config_hash") == config_hash() and
                   any(s["verdict"]["pass"] for s in r["strategies"].values()) for r in ok):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    load_years = tuple(range(FIRST_YEAR, max(years) + 1))
    grids = load(root, load_years)
    days = session_days(grids)
    log(f"[india] {', '.join(f'{s}: {len(g.days)}' for s, g in grids.items())} sessions "
        f"{load_years[0]}-{load_years[-1]} ({time.time() - t0:.0f}s)")
    typical = float(np.mean([round_trip_cost(s, float(np.nanmedian(g.o[:, 0]))) for s, g in grids.items()])) * 1e4
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "typical_cost_bps": typical, "strategies": {}}
    builders = {"orb": lambda: {k: frame(orb_candidates(grids, k)) for k in ORB_KS},
                "gap": lambda: {f"{m}:{k:g}": frame(gap_candidates(grids, m, k)) for m, k in GAP_GRID},
                "expiry_fade": lambda: {k: frame(expiry_candidates(grids, k)) for k in EXPIRY_KS}}
    for name in STRATEGIES:
        if name not in strategies:
            continue
        sel, chosen = walk_forward(builders[name](), days, years)
        r = evaluate(sel, days, years)
        r["params"] = chosen
        rep["strategies"][name] = r
        log(f"[india] {name} done ({time.time() - t0:.0f}s)")
    rep["caveats"] = [
        "Index spot 5-minute bars stand in for futures (Kite has no intraday data of expired futures); the intraday "
        "basis change is ignored.",
        "Costs are today's (STT 0.05% sell side since 1 Apr 2026); earlier years actually paid less STT.",
        "Exit at the 15:20 open with no stop; a real trader would also face margin and gap risk overnight (none here).",
        "Expiry calendar is rule-based (holiday -> previous session); one-off exchange date changes may be missed.",
        "Paper research only; going live needs the README checklist.",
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
    log(f"[india] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.india_index_v1", description=__doc__.split("\n")[0])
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
