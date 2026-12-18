"""Nifty 50 / Bank Nifty batch v2: five pre-registered ideas judged together (expiry continuation, pre-holiday,
volatility regime, overnight, daily trend) on Kite 5-minute index data 2015-2025.

    python -m ml_data.research.india_batch_v2 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.india_batch_v2 --root ... --mode confirm   # once, only after a dev PASS

Pre-registered in docs/research/india_batch_v2.md before any of these rules was run. Paper research only.
Futures proxied by index spot; today's NSE futures costs; 6%/yr cost of carry on positions held overnight.
Pass rule per strategy: dev 2016-2023, daily mean net > 0, t > 3.0, >= 6 of 8 years positive. 2024-2025 sealed
until a dev PASS; 2026+ never used.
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

from . import india_index_v1 as V1

VERSION = "india-batch-v2-1.0.0"
T_PASS = 3.0
DEV_YEARS = V1.DEV_YEARS
CONFIRM_YEARS = V1.CONFIRM_YEARS
STRATEGIES = ("expiry_cont", "pre_holiday", "vol_regime", "overnight", "trend")
CLOSE_SLOT = V1.SLOTS - 1          # 15:25 bar: its close is the session close
ENTRY_SLOT = 1                     # 09:20
EXIT_SLOT = V1.EXIT_SLOT           # 15:20
EXPIRY_SLOT = V1.EXPIRY_SLOT       # 13:00
VOL_SIGNAL_SLOT = 12               # 10:15
EXPIRY_KS = (0.5, 1.0, 1.5)
VOL_KS = (0.5, 1.0, 1.5)
RV_DAYS, RV_HIST, RV_MIN = 20, 250, 200
TREND_LS = (20, 50, 100)
CARRY_YEAR = 0.06
MAX_GAP_DAYS = 5


def carry_per_day() -> float:
    return CARRY_YEAR / 365.0


def _row(sym, day, side, ret, cost, param, slot=0, strength=0.0) -> Dict[str, Any]:
    return {"sym": sym, "date": day, "side": int(side), "entry_slot": int(slot), "strength": float(strength),
            "param": param, "ret": float(ret), "cost": float(cost)}


def _caldays(a, b) -> int:
    return int((b - a).days)


# ------------------------------------------------------------------------------------------------ rules

def expiry_cont(grids: Dict[str, V1.Grid], k: float) -> List[dict]:
    rows = []
    for sym, g in grids.items():
        m = g.o[:, EXPIRY_SLOT] / g.o[:, 0] - 1.0
        z = m / V1._scale(m)
        exp = V1.expiry_mask(sym, g.days)
        for i in np.where(exp & np.isfinite(z) & (np.abs(z) >= k))[0]:
            pe, px = g.o[i, EXPIRY_SLOT], g.o[i, EXIT_SLOT]
            if np.isfinite(pe) and np.isfinite(px):
                s = int(np.sign(m[i]))
                rows.append(_row(sym, g.days[i], s, s * (px / pe - 1), V1.round_trip_cost(sym, pe), k, EXPIRY_SLOT,
                                 abs(z[i])))
    return rows


def holiday_eve(days) -> np.ndarray:
    """True on a session whose next session is more than one weekday away (a weekday market holiday between)."""
    d = np.array(days, dtype="datetime64[D]")
    out = np.zeros(len(d), bool)
    if len(d) > 1:
        out[:-1] = np.busday_count(d[:-1] + np.timedelta64(1, 'D'), d[1:]) > 0
    return out


def pre_holiday(grids: Dict[str, V1.Grid], _p=None) -> List[dict]:
    rows = []
    for sym, g in grids.items():
        for i in np.where(holiday_eve(g.days))[0]:
            pe, px = g.o[i, ENTRY_SLOT], g.o[i, EXIT_SLOT]
            if np.isfinite(pe) and np.isfinite(px):
                rows.append(_row(sym, g.days[i], 1, px / pe - 1, V1.round_trip_cost(sym, pe), "fixed", ENTRY_SLOT))
    return rows


def daily_close(g: V1.Grid) -> np.ndarray:
    return g.c[:, CLOSE_SLOT]


def low_vol_regime(g: V1.Grid) -> np.ndarray:
    """1 = low realised vol, 0 = high, -1 = unknown. Uses only closes before the day."""
    c = daily_close(g)
    r = c / np.r_[np.nan, c[:-1]] - 1.0
    n = len(c)
    rv = np.full(n, np.nan)
    for i in range(n):
        w = r[max(0, i - RV_DAYS):i]
        w = w[np.isfinite(w)]
        if len(w) >= RV_DAYS - 2:
            rv[i] = np.std(w, ddof=1)
    out = np.full(n, -1)
    for i in range(n):
        h = rv[max(0, i - RV_HIST):i]
        h = h[np.isfinite(h)]
        if np.isfinite(rv[i]) and len(h) >= RV_MIN:
            out[i] = 1 if rv[i] <= np.median(h) else 0
    return out


def vol_regime(grids: Dict[str, V1.Grid], k: float) -> List[dict]:
    rows = []
    for sym, g in grids.items():
        m = g.o[:, VOL_SIGNAL_SLOT] / g.o[:, 0] - 1.0
        z = m / V1._scale(m)
        reg = low_vol_regime(g)
        for i in np.where((reg >= 0) & np.isfinite(z) & (np.abs(z) >= k))[0]:
            pe, px = g.o[i, VOL_SIGNAL_SLOT], g.o[i, EXIT_SLOT]
            if np.isfinite(pe) and np.isfinite(px):
                s = int(np.sign(m[i])) * (1 if reg[i] == 1 else -1)
                rows.append(_row(sym, g.days[i], s, s * (px / pe - 1), V1.round_trip_cost(sym, pe), k,
                                 VOL_SIGNAL_SLOT, abs(z[i])))
    return rows


def overnight(grids: Dict[str, V1.Grid], _p=None) -> List[dict]:
    rows = []
    for sym, g in grids.items():
        for i in range(len(g.days) - 1):
            gap = _caldays(g.days[i], g.days[i + 1])
            pe, px = g.o[i, EXIT_SLOT], g.o[i + 1, ENTRY_SLOT]
            if gap <= MAX_GAP_DAYS and np.isfinite(pe) and np.isfinite(px):
                cost = V1.round_trip_cost(sym, pe) + carry_per_day() * gap
                rows.append(_row(sym, g.days[i], 1, px / pe - 1, cost, "fixed", EXIT_SLOT))
    return rows


def trend(grids: Dict[str, V1.Grid], L: int) -> List[dict]:
    """One row per position-day, dated the day the return is earned. Cost = half a round trip per unit of position
    change, one round trip at each month change while holding (roll), and carry (long pays, short earns)."""
    rows = []
    for sym, g in grids.items():
        c = daily_close(g)
        n = len(c)
        pos = np.zeros(n)
        for t in range(n):
            w = c[max(0, t - L + 1):t + 1]
            if t >= L - 1 and np.all(np.isfinite(w)):
                pos[t] = 1.0 if c[t] > w.mean() else -1.0
        for t in range(1, n - 1):
            p, prev = pos[t], pos[t - 1]
            if p == 0 or not (np.isfinite(c[t]) and np.isfinite(c[t + 1])):
                continue
            rt = V1.round_trip_cost(sym, c[t])
            cost = abs(p - prev) / 2 * rt
            if g.days[t + 1].month != g.days[t].month:
                cost += rt
            cost += p * carry_per_day() * _caldays(g.days[t], g.days[t + 1])
            rows.append(_row(sym, g.days[t + 1], p, p * (c[t + 1] / c[t] - 1), cost, L))
    return rows


# ------------------------------------------------------------------------------------------- evaluation

def verdict(s: Dict[str, Any], years: Sequence[int]) -> Dict[str, Any]:
    pos = sum(1 for y in years if s.get("by_year_mean_bps", {}).get(y, -1) > 0)
    need = math.ceil(0.75 * len(years))
    ok = (s.get("daily_mean_bps", -1) > 0 and s.get("tstat_daily", 0) > T_PASS and pos >= need
          and s.get("trades", 0) > 0)
    return {"pass": bool(ok), "positive_years": pos, "needed": need}


def evaluate(t, days, years: Sequence[int]) -> Dict[str, Any]:
    out = V1.evaluate(t, days, years)
    out["verdict"] = verdict(out["main"], years)
    tt = t[t["date"].dt.year.isin(years)] if len(t) else t
    if len(tt):
        net = tt["ret"] - tt["cost"]
        w, l = net[net > 0], net[net <= 0]
        out["avg_win_bps"] = round(float(w.mean() * 1e4), 3) if len(w) else None
        out["avg_loss_bps"] = round(float(l.mean() * 1e4), 3) if len(l) else None
        out["profit_factor"] = round(float(w.sum() / -l.sum()), 3) if len(l) and l.sum() < 0 else None
    return out


def select(cands: Dict[Any, Any], days, years):
    """Fixed rules trade every year; parameterised rules use the v1 prior-year walk-forward."""
    if list(cands) == ["fixed"]:
        t = cands["fixed"]
        return t, {y: {"param": "fixed"} for y in years}
    return V1.walk_forward(cands, days, years)


def config_hash() -> str:
    cfg = {"v": VERSION, "v1": V1.config_hash(), "t": T_PASS, "slots": [CLOSE_SLOT, ENTRY_SLOT, EXIT_SLOT, EXPIRY_SLOT,
           VOL_SIGNAL_SLOT], "ks": [EXPIRY_KS, VOL_KS], "rv": [RV_DAYS, RV_HIST, RV_MIN], "trend": TREND_LS,
           "carry": CARRY_YEAR, "gap": MAX_GAP_DAYS}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _md(rep: Dict[str, Any]) -> str:
    L = [f"# Nifty / Bank Nifty batch v2 (five ideas), {rep['mode']} {rep['test_years']}", "",
         f"config {rep['config_hash']} · NSE futures cost ~{rep['typical_cost_bps']:.1f} bp round trip + "
         f"{CARRY_YEAR:.0%}/yr carry overnight · pass t > {T_PASS}, >= 6/8 years", "",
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
                     f"{r['net_bps_per_trade']:+.2f} bps per trade, win {r['win_rate']:.0%}, avg win "
                     f"{r.get('avg_win_bps')} / avg loss {r.get('avg_loss_bps')} bps, profit factor "
                     f"{r.get('profit_factor')}; by symbol (gross) {r['by_symbol_gross_bps']}; long/short (gross) "
                     f"{r['long_short_gross_bps']}")
        for y, c in (r.get("params") or {}).items():
            if c.get("param") != "fixed":
                L.append(f"  - {y}: {c}")
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO, strategies: Sequence[str] = STRATEGIES) -> Dict[str, Any]:
    t0 = time.time()
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    base = root / "derived" / "models" / "india_batch_v2"
    if mode == "confirm":
        ok = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        if not any(r.get("mode") == "dev" and r.get("config_hash") == config_hash() and
                   any(s["verdict"]["pass"] for s in r["strategies"].values()) for r in ok):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    load_years = tuple(range(V1.FIRST_YEAR, max(years) + 1))
    grids = V1.load(root, load_years)
    days = V1.session_days(grids)
    log(f"[india2] {', '.join(f'{s}: {len(g.days)}' for s, g in grids.items())} sessions "
        f"{load_years[0]}-{load_years[-1]} ({time.time() - t0:.0f}s)")
    typical = float(np.mean([V1.round_trip_cost(s, float(np.nanmedian(g.o[:, 0]))) for s, g in grids.items()])) * 1e4
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "typical_cost_bps": typical, "strategies": {}}
    F = V1.frame
    builders = {
        "expiry_cont": lambda: {k: F(expiry_cont(grids, k)) for k in EXPIRY_KS},
        "pre_holiday": lambda: {"fixed": F(pre_holiday(grids))},
        "vol_regime": lambda: {k: F(vol_regime(grids, k)) for k in VOL_KS},
        "overnight": lambda: {"fixed": F(overnight(grids))},
        "trend": lambda: {L_: F(trend(grids, L_)) for L_ in TREND_LS},
    }
    for name in STRATEGIES:
        if name not in strategies:
            continue
        sel, chosen = select(builders[name](), days, years)
        r = evaluate(sel, days, years)
        r["params"] = chosen
        rep["strategies"][name] = r
        log(f"[india2] {name} done ({time.time() - t0:.0f}s)")
    rep["caveats"] = [
        "Index spot stands in for futures; carry is a flat 6%/yr, not the actual daily basis.",
        "trend: a parameter switch at a year boundary may flip the position without a cost being charged.",
        "overnight / trend hold positions overnight: margin and gap risk are real, and are not in these numbers.",
        "Costs are today's (STT 0.05% sell side since 1 Apr 2026); earlier years actually paid less STT.",
        "expiry_cont mirrors v1's expiry_fade, which was seen before this pre-registration (not a blind idea).",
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
    log(f"[india2] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.india_batch_v2", description=__doc__.split("\n")[0])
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
