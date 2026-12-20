"""Nifty / Bank Nifty GEX levels v1: per-strike gamma (call wall, put wall, gamma flip) from the NSE bhavcopy, whether
walls stop price more than other strikes, and three level-based tests.

    python -m ml_data.research.india_gex_levels_v1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.india_gex_levels_v1 --root ... --mode confirm   # once, only after a dev PASS

Pre-registered in docs/research/india_gex_levels_v1.md before any level was computed. Paper research only.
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
from . import india_gex_v1 as G
from . import india_index_v1 as V1

VERSION = "india-gex-levels-v1-1.0.0"
FLIP_GRID = np.arange(-0.10, 0.10001, 0.0025)
STOP_PCT = 0.003
WIN_FROM, WIN_TO = 3, 63            # 09:30 .. 14:30 bar starts (5-minute slots)
TESTS = ("wall_fade", "trend_below_flip", "orb_below_flip")
DEV_YEARS = V1.DEV_YEARS
CONFIRM_YEARS = V1.CONFIRM_YEARS


def levels(opt, closes) -> Dict[str, Dict[Any, Dict[str, float]]]:
    """{sym: {bhav date: {cw, pw, flip, S}}}."""
    import pandas as pd
    out: Dict[str, Dict[Any, Dict[str, float]]] = {}
    for sym, d in opt.groupby("symbol"):
        if sym not in closes:
            continue
        d = d.copy()
        d["date"] = pd.to_datetime(d["date"])
        d["S"] = d["date"].map(closes[sym])
        d["dte"] = (pd.to_datetime(d["expiry"]) - d["date"]).dt.days
        price = d["settle"].where(d["settle"] > 0, d["close"])
        m = (d["S"].notna() & (d["strike"] > 0) & (d["dte"] >= G.MIN_DTE) & (d["dte"] <= G.MAX_DTE) & (d["oi"] > 0)
             & (price > 0) & ((d["strike"] / d["S"] - 1).abs() <= G.STRIKE_BAND))
        d, price = d[m].copy(), price[m]
        S, K, T = d["S"].to_numpy(float), d["strike"].to_numpy(float), d["dte"].to_numpy(float) / 365.0
        call = (d["inst"] == "CE").to_numpy()
        d["iv"] = G.implied_vol(price.to_numpy(float), S, K, T, call)
        d = d[np.isfinite(d["iv"])]
        res: Dict[Any, Dict[str, float]] = {}
        for t, g in d.groupby("date"):
            S0 = float(g["S"].iloc[0])
            K, T, iv, oi = (g[c].to_numpy(float) for c in ("strike", "dte", "iv", "oi"))
            T = T / 365.0
            c = (g["inst"] == "CE").to_numpy()
            gam = G.bs_gamma(np.full(len(K), S0), K, T, iv) * oi
            by = g.assign(gc=np.where(c, gam, 0.0), gp=np.where(c, 0.0, gam)).groupby("strike")[["gc", "gp"]].sum()
            up, dn = by[by.index >= S0], by[by.index <= S0]
            cw = float(up["gc"].idxmax()) if len(up) and up["gc"].max() > 0 else np.nan
            pw = float(dn["gp"].idxmax()) if len(dn) and dn["gp"].max() > 0 else np.nan
            sgn = np.where(c, 1.0, -1.0)
            Sg = (S0 * (1 + FLIP_GRID))[:, None]
            net = (G.bs_gamma(Sg, K[None, :], T[None, :], iv[None, :]) * (sgn * oi)[None, :]).sum(axis=1)
            cross = np.where(np.sign(net[:-1]) * np.sign(net[1:]) < 0)[0]
            flip = np.nan
            if len(cross):
                xs = [(FLIP_GRID[k] + FLIP_GRID[k + 1]) / 2 for k in cross]
                xb = min(xs, key=abs)
                flip = S0 * (1 + xb)
            res[t] = {"S": S0, "cw": cw, "pw": pw, "flip": flip}
        out[sym] = res
    return out


def for_sessions(lv: Dict[Any, Dict[str, float]], days) -> Dict[Any, Dict[str, float]]:
    """Each session gets the levels of the latest bhav date strictly before it."""
    keys = sorted(lv)
    out, j = {}, -1
    for d in days:
        while j + 1 < len(keys) and keys[j + 1] < d:
            j += 1
        if j >= 0 and (d - keys[j]).days <= 7:
            out[d] = lv[keys[j]]
    return out


def wall_touch_stats(grids, lv_s, years) -> Dict[str, Any]:
    """Rejection rate at the wall vs every other touched strike, by symbol and year."""
    out = {}
    for sym, g in grids.items():
        step = 50.0 if sym == "NIFTY" else 100.0
        rows = {y: {"cw": [0, 0], "cs": [0, 0], "pw": [0, 0], "ps": [0, 0]} for y in years}
        for i, d in enumerate(g.days):
            if d.year not in years or d not in lv_s[sym]:
                continue
            L = lv_s[sym][d]
            op, hi, lo, cl = g.o[i, 0], np.nanmax(g.h[i]), np.nanmin(g.l[i]), g.c[i, V1.SLOTS - 1]
            if not all(np.isfinite([op, hi, lo, cl])):
                continue
            r = rows[d.year]
            for k in np.arange(math.ceil(op / step) * step, hi + 1e-9, step):
                if k <= op:
                    continue
                key = "cw" if np.isfinite(L["cw"]) and abs(k - L["cw"]) < 1e-6 else "cs"
                r[key][0] += 1
                r[key][1] += int(cl < k)
            for k in np.arange(math.floor(op / step) * step, lo - 1e-9, -step):
                if k >= op:
                    continue
                key = "pw" if np.isfinite(L["pw"]) and abs(k - L["pw"]) < 1e-6 else "ps"
                r[key][0] += 1
                r[key][1] += int(cl > k)

        def z(a, b):
            n1, x1, n2, x2 = a[0], a[1], b[0], b[1]
            if n1 == 0 or n2 == 0:
                return None
            p = (x1 + x2) / (n1 + n2)
            se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2)) if 0 < p < 1 else 0
            return round((x1 / n1 - x2 / n2) / se, 2) if se else None

        tot = {k: [sum(rows[y][k][0] for y in years), sum(rows[y][k][1] for y in years)] for k in ("cw", "cs", "pw", "ps")}
        rate = lambda v: round(v[1] / v[0], 4) if v[0] else None  # noqa: E731
        out[sym] = {"call_wall": {"n": tot["cw"][0], "reject": rate(tot["cw"]), "other_n": tot["cs"][0],
                                  "other_reject": rate(tot["cs"]), "z": z(tot["cw"], tot["cs"])},
                    "put_wall": {"n": tot["pw"][0], "reject": rate(tot["pw"]), "other_n": tot["ps"][0],
                                 "other_reject": rate(tot["ps"]), "z": z(tot["pw"], tot["ps"])},
                    "by_year": {y: {"call_wall": rate(rows[y]["cw"]), "call_other": rate(rows[y]["cs"]),
                                    "put_wall": rate(rows[y]["pw"]), "put_other": rate(rows[y]["ps"])} for y in years}}
    return out


def flip_stats(grids, lv_s, years) -> Dict[str, Any]:
    out = {}
    for sym, g in grids.items():
        op = g.o[:, 0]
        rng = (np.nanmax(g.h, axis=1) - np.nanmin(g.l, axis=1)) / op
        mv = np.abs(g.c[:, V1.SLOTS - 1] / op - 1)
        rs, ms = rng / V1._scale(rng), mv / V1._scale(mv)
        side = np.array([np.nan if (d not in lv_s[sym] or not np.isfinite(lv_s[sym][d]["flip"]))
                         else (-1.0 if op[i] < lv_s[sym][d]["flip"] else 1.0) for i, d in enumerate(g.days)])
        yrs = np.array([d.year for d in g.days])
        res = {}
        for name, x in (("range", rs), ("abs_move", ms)):
            by = {}
            for y in years:
                a, b = x[(yrs == y) & (side == -1)], x[(yrs == y) & (side == 1)]
                a, b = a[np.isfinite(a)], b[np.isfinite(b)]
                by[y] = round(float(a.mean() / b.mean()), 3) if len(a) and len(b) else None
            k = np.isin(yrs, years)
            a, b = x[k & (side == -1)], x[k & (side == 1)]
            a, b = a[np.isfinite(a)], b[np.isfinite(b)]
            res[name] = {"below_over_above": round(float(a.mean() / b.mean()), 3) if len(a) and len(b) else None,
                         "years_above_1": sum(1 for v in by.values() if (v or 0) > 1), "by_year": by}
        k = np.isin(yrs, years)
        res["days"] = {"below": int(np.sum(k & (side == -1))), "above": int(np.sum(k & (side == 1))),
                       "no_flip": int(np.sum(k & ~np.isfinite(side)))}
        out[sym] = res
    return out


def wall_fade(grids, lv_s) -> List[dict]:
    rows = []
    for sym, g in grids.items():
        for i, d in enumerate(g.days):
            L = lv_s[sym].get(d)
            if L is None or not np.isfinite(g.o[i, 0]):
                continue
            op = g.o[i, 0]
            cw = L["cw"] if np.isfinite(L["cw"]) and op < L["cw"] else None
            pw = L["pw"] if np.isfinite(L["pw"]) and op > L["pw"] else None
            if cw is None and pw is None:
                continue
            for j in range(WIN_FROM, WIN_TO + 1):
                if not np.isfinite(g.h[i, j]):
                    continue
                side = -1 if cw is not None and g.h[i, j] >= cw else (1 if pw is not None and g.l[i, j] <= pw else 0)
                if side == 0:
                    continue
                if side < 0:
                    fill = max(g.o[i, j], cw)
                    stop = fill * (1 + STOP_PCT)
                    hit = lambda k: g.h[i, k] >= stop  # noqa: E731
                else:
                    fill = min(g.o[i, j], pw)
                    stop = fill * (1 - STOP_PCT)
                    hit = lambda k: g.l[i, k] <= stop  # noqa: E731
                ex, how = None, "time"
                for k in range(j, V1.EXIT_SLOT):
                    if np.isfinite(g.h[i, k]) and hit(k):
                        ex, how = (stop if k == j else (max(g.o[i, k], stop) if side < 0 else min(g.o[i, k], stop))), "stop"
                        break
                if ex is None:
                    ex = g.o[i, V1.EXIT_SLOT]
                if np.isfinite(ex):
                    r = B2._row(sym, d, side, side * (ex / fill - 1), V1.round_trip_cost(sym, fill), how, j)
                    rows.append(r)
                break
    return rows


def below_flip(t, lv_s, grids):
    if not len(t):
        return t
    keep = []
    for s, d in zip(t["sym"], t["date"]):
        L = lv_s[s].get(d)
        i = grids[s].days.get_loc(d) if L is not None else None
        keep.append(bool(L is not None and np.isfinite(L["flip"]) and grids[s].o[i, 0] < L["flip"]))
    return t[np.array(keep, bool)]


def config_hash() -> str:
    cfg = {"v": VERSION, "gex": G.config_hash(), "grid": [float(FLIP_GRID[0]), float(FLIP_GRID[-1]), len(FLIP_GRID)],
           "stop": STOP_PCT, "win": [WIN_FROM, WIN_TO], "t": B2.T_PASS}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def _md(rep) -> str:
    L = [f"# Nifty / Bank Nifty GEX levels v1, {rep['mode']} {rep['test_years']}", "",
         f"config {rep['config_hash']} · NSE futures cost ~6.9 bp · pass t > {B2.T_PASS}, >= 6/8 years", "",
         "## Do walls stop price? (rejection = the day closes back on the near side of a touched strike)", ""]
    for s, w in rep["walls"].items():
        for k in ("call_wall", "put_wall"):
            v = w[k]
            L.append(f"- {s} {k}: wall reject {v['reject']} (n {v['n']}) vs other strikes {v['other_reject']} "
                     f"(n {v['other_n']}), z {v['z']}")
        L.append(f"  - by year: {w['by_year']}")
    L += ["", "## Open below vs above the gamma flip (next session, ratio below / above)", ""]
    for s, f in rep["flip"].items():
        L.append(f"- {s}: range {f['range']['below_over_above']} ({f['range']['years_above_1']} years > 1), |move| "
                 f"{f['abs_move']['below_over_above']} ({f['abs_move']['years_above_1']} years > 1), days {f['days']}")
    L += ["", "## Trading tests", "", "| Test | Verdict | Row | Daily mean bps | t | Trades/day | By year (daily bps) |",
          "|---|---|---|---|---|---|---|"]
    for n, r in rep["tests"].items():
        v = r["verdict"]
        for row in ("main", "cost_x2", "no_cost", "coin_flip"):
            s = r.get(row) or {}
            if s:
                L.append(f"| {n} | {'PASS' if v['pass'] else 'FAIL'} ({v['positive_years']}/{v['needed']}) | {row} | "
                         f"{s['daily_mean_bps']:.2f} | {s['tstat_daily']:.2f} | {s['trades_per_day']:.2f} | "
                         + ", ".join(f"{y}: {b:+.2f}" for y, b in s["by_year_mean_bps"].items()) + " |")
    L.append("")
    for n, r in {**rep["tests"], **{f"{k} (no level filter)": v for k, v in rep["unfiltered"].items()}}.items():
        if "gross_bps_per_trade" in r:
            L.append(f"- {n}: trades {r['main']['trades']}, gross {r['gross_bps_per_trade']:+.2f} / cost "
                     f"{r['cost_bps_round_trip']:.2f} / net {r['net_bps_per_trade']:+.2f} bp, win {r['win_rate']:.0%}, "
                     f"daily t {r['main']['tstat_daily']:.2f}; by symbol (gross) {r['by_symbol_gross_bps']}"
                     + (f"; stop rate {r['stop_rate']}" if "stop_rate" in r else ""))
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO) -> Dict[str, Any]:
    t0 = time.time()
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    base = root / "derived" / "models" / "india_gex_levels_v1"
    if mode == "confirm":
        rs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        if not any(r.get("mode") == "dev" and r.get("config_hash") == config_hash()
                   and any(x["verdict"]["pass"] for x in r["tests"].values()) for r in rs):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    load_years = tuple(range(V1.FIRST_YEAR, max(years) + 1))
    grids = V1.load(root, load_years)
    days = V1.session_days(grids)
    lv = levels(G.load_bhav(root, load_years), G.daily_close(grids))
    lv_s = {s: for_sessions(lv.get(s, {}), grids[s].days) for s in grids}
    log(f"[levels] levels computed ({time.time() - t0:.0f}s)")
    F = V1.frame
    wf = F(wall_fade(grids, lv_s))
    trend = F(G.move_trades(grids, True))
    orb = F(V1.orb_candidates(grids, G.ORB_K))
    frames = {"wall_fade": wf, "trend_below_flip": below_flip(trend, lv_s, grids),
              "orb_below_flip": below_flip(orb, lv_s, grids)}
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "walls": wall_touch_stats(grids, lv_s, years), "flip": flip_stats(grids, lv_s, years),
                           "tests": {}, "unfiltered": {}}
    for n in TESTS:
        rep["tests"][n] = B2.evaluate(frames[n], days, years)
    tw = wf[wf["date"].dt.year.isin(years)] if len(wf) else wf
    if len(tw):
        rep["tests"]["wall_fade"]["stop_rate"] = round(float((tw["param"] == "stop").mean()), 3)
    rep["unfiltered"]["trend_below_flip"] = B2.evaluate(trend, days, years)
    rep["unfiltered"]["orb_below_flip"] = B2.evaluate(orb, days, years)
    rep["caveats"] = [
        "Dealer positioning is assumed (long calls, short puts); walls and flip come from end-of-day OI of day t.",
        "Wall-touch statistics use the 50 (NIFTY) / 100 (BANKNIFTY) strike grid; walls on other strikes are skipped.",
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
    log(f"[levels] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.india_gex_levels_v1", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    a = ap.parse_args(argv)
    from ..pipeline.bulk_us_cli import validate_destination_root
    run(validate_destination_root(Path(a.root)), mode=a.mode, out=stdout or sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
