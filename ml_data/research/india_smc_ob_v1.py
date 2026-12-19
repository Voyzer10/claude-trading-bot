"""Nifty / Bank Nifty price-action v1: order-block retest after CHoCH + BOS (owner's marked setup), the same with an
EMA filter, and the broken-level (S/R flip) retest. 15m and 5m, measured in R.

    python -m ml_data.research.india_smc_ob_v1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.india_smc_ob_v1 --root ... --mode confirm   # once, only after a dev PASS

Pre-registered in docs/research/india_smc_ob_v1.md before any of these rules was run. Paper research only.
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

VERSION = "india-smc-ob-v1-1.0.0"
SETUPS = ("ob", "ob_ema", "flip")
TFS = ("15m", "5m")
DEV_YEARS = V1.DEV_YEARS
CONFIRM_YEARS = V1.CONFIRM_YEARS
FRACTAL = 2
ATR_N = 14
EMA_N, EMA_SLOPE = 50, 10
OB_BUFFER_ATR = 0.1
FLIP_STOP_ATR = 1.0
EXPIRY = {"ob": 60, "ob_ema": 60, "flip": 30}
MIN_RR = 1.0
ENTRY_FROM, ENTRY_TO = 15, 315          # minutes after 09:15: bar start 09:30 .. 14:30
EXIT_AT = {"5m": 365, "15m": 360}       # 15:20 / 15:15 bar open
T_PASS = 3.0
MIN_TRADES = 100


# ------------------------------------------------------------------------------------------------ bars

class Bars:
    def __init__(self, o, h, l, c, day, off):
        self.o, self.h, self.l, self.c = (np.asarray(x, float) for x in (o, h, l, c))
        self.day = np.asarray(day)
        self.off = np.asarray(off, int)
        self.n = len(self.o)

    def mirrored(self) -> "Bars":
        return Bars(-self.o, -self.l, -self.h, -self.c, self.day, self.off)


def bars_from_grid(g: V1.Grid, tf: str) -> Bars:
    O, H, L, C, D, F = [], [], [], [], [], []
    step = 1 if tf == "5m" else 3
    for i, d in enumerate(g.days):
        for s in range(0, V1.SLOTS, step):
            sl = slice(s, s + step)
            o, h, l, c = g.o[i, sl], g.h[i, sl], g.l[i, sl], g.c[i, sl]
            if not (np.all(np.isfinite(o)) and np.all(np.isfinite(c))):
                continue
            O.append(o[0]); H.append(np.max(h)); L.append(np.min(l)); C.append(c[-1])
            D.append(np.datetime64(d.date(), "D")); F.append(5 * s)
    return Bars(O, H, L, C, D, F)


def atr(b: Bars) -> np.ndarray:
    pc = np.r_[np.nan, b.c[:-1]]
    tr = np.nanmax(np.vstack([b.h - b.l, np.abs(b.h - pc), np.abs(b.l - pc)]), axis=0)
    out = np.full(b.n, np.nan)
    cs = np.cumsum(np.r_[0.0, tr])
    out[ATR_N - 1:] = (cs[ATR_N:] - cs[:-ATR_N]) / ATR_N
    return out


def ema(x: np.ndarray, n: int) -> np.ndarray:
    a = 2.0 / (n + 1)
    out = np.empty_like(x)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


# ------------------------------------------------------------------------------------------- structure

def structure_events(b: Bars) -> List[Dict[str, Any]]:
    """Up/down breaks of the last confirmed fractal swing, with CHoCH/BOS kind. A swing at j is known at j+2."""
    ev, sh, sl, trend = [], None, None, 0
    f = FRACTAL
    for i in range(b.n):
        j = i - f
        if j >= f:
            if b.h[j] > b.h[j - f:j].max() and b.h[j] >= b.h[j + 1:j + f + 1].max():
                sh = {"p": b.h[j], "i": j, "broken": False}
            if b.l[j] < b.l[j - f:j].min() and b.l[j] <= b.l[j + 1:j + f + 1].min():
                sl = {"p": b.l[j], "i": j, "broken": False}
        if sh and not sh["broken"] and b.c[i] > sh["p"]:
            kind = "CHOCH" if trend == -1 else "BOS"
            trend = 1
            sh["broken"] = True
            ev.append({"i": i, "dir": 1, "kind": kind, "level": sh["p"], "swing_i": sh["i"]})
        elif sl and not sl["broken"] and b.c[i] < sl["p"]:
            kind = "CHOCH" if trend == 1 else "BOS"
            trend = -1
            sl["broken"] = True
            ev.append({"i": i, "dir": -1, "kind": kind, "level": sl["p"], "swing_i": sl["i"]})
    return ev


# --------------------------------------------------------------------------------------------- trading

def manage(b: Bars, j: int, fill: float, stop: float, target: float, exit_off: int) -> Dict[str, Any]:
    """Long position filled on bar j. Entry bar: stop only (conservative). Later bars: stop before target, time exit
    at the open of the exit bar, a day change exits at the previous close."""
    if b.l[j] <= stop:
        return {"exit": stop, "how": "stop", "k": j}
    for k in range(j + 1, b.n):
        if b.day[k] != b.day[j]:
            return {"exit": b.c[k - 1], "how": "time", "k": k - 1}
        if b.off[k] >= exit_off:
            return {"exit": b.o[k], "how": "time", "k": k}
        if b.l[k] <= stop:
            return {"exit": min(b.o[k], stop), "how": "stop", "k": k}
        if b.h[k] >= target:
            return {"exit": max(b.o[k], target), "how": "target", "k": k}
    return {"exit": b.c[-1], "how": "time", "k": b.n - 1}


def long_trades(b: Bars, setup: str, tf: str) -> List[Dict[str, Any]]:
    """Long trades of one setup on (possibly mirrored) bars."""
    A = atr(b)
    E = ema(b.c, EMA_N)
    exit_off = EXIT_AT[tf]
    evs = {e["i"]: e for e in structure_events(b)}
    trades = []
    pend = None          # ob: CHoCH-up seen, waiting for BOS
    arm = None
    busy_until = -1
    for i in range(b.n):
        e = evs.get(i)
        if e is not None:
            if e["dir"] == -1 and e["kind"] == "CHOCH":
                pend = None                # a CHoCH waiting for its BOS dies; an armed setup only dies by its stop
            elif e["dir"] == 1:
                if setup == "flip":
                    if np.isfinite(A[i]):
                        arm = {"P": e["level"], "stop": e["level"] - FLIP_STOP_ATR * A[i], "at": i, "from": i}
                elif e["kind"] == "CHOCH":
                    s = e["swing_i"]
                    origin = s + int(np.argmin(b.l[s:i + 1]))
                    ks = [k for k in range(origin, s - 1, -1) if b.c[k] < b.o[k]]
                    pend = ({"origin": origin, "hi": b.h[ks[0]], "lo": b.l[ks[0]]} if ks else None)
                    arm = None
                elif e["kind"] == "BOS" and pend is not None and np.isfinite(A[i]):
                    arm = {"P": pend["hi"], "stop": pend["lo"] - OB_BUFFER_ATR * A[i], "at": i,
                           "from": pend["origin"]}
                    pend = None
            continue                       # never enter on the break bar itself
        if arm is None or i <= busy_until:
            continue
        if i - arm["at"] > EXPIRY[setup]:
            arm = None
            continue
        ok_time = ENTRY_FROM <= b.off[i] <= ENTRY_TO
        ok_ema = setup != "ob_ema" or (i > EMA_SLOPE and E[i - 1] > E[i - 1 - EMA_SLOPE])
        if b.l[i] <= arm["P"] and ok_time and ok_ema:
            fill = min(b.o[i], arm["P"])
            stop = arm["stop"]
            target = float(np.max(b.h[arm["from"]:i]))
            risk = fill - stop
            if risk > 0 and (target - fill) / risk >= MIN_RR:
                m = manage(b, i, fill, stop, target, exit_off)
                trades.append({"i": i, "fill": fill, "stop": stop, "target": target, "risk": risk, **m})
                busy_until = m["k"]
            arm = None
            continue
        if b.c[i] < arm["stop"]:
            arm = None
    return trades


def mirror_r(bx: Bars, t: Dict[str, Any], tf: str) -> float:
    """Opposite side, same entry bar, same stop and target distances (bx = the other orientation)."""
    f = -t["fill"]
    m = manage(bx, t["i"], f, f - t["risk"], f + (t["target"] - t["fill"]), EXIT_AT[tf])
    return (m["exit"] - f) / t["risk"]


def symbol_trades(sym: str, g: V1.Grid, setup: str, tf: str) -> List[Dict[str, Any]]:
    b = bars_from_grid(g, tf)
    bm = b.mirrored()
    rows = []
    for side, bb, other in ((1, b, bm), (-1, bm, b)):
        for t in long_trades(bb, setup, tf):
            price = abs(t["fill"])
            cost_r = float(V1.round_trip_cost(sym, price)) * price / t["risk"]
            rows.append({"sym": sym, "date": np.datetime64(bb.day[t["i"]], "ns"), "i": t["i"], "k": t["k"],
                         "side": side, "how": t["how"], "ret": (t["exit"] - t["fill"]) / t["risk"], "cost": cost_r,
                         "mirror": mirror_r(other, t, tf), "rr": (t["target"] - t["fill"]) / t["risk"]})
    rows.sort(key=lambda r: r["i"])
    kept, last = [], -1
    for r in rows:                         # one position per symbol / setup / timeframe
        if r["i"] > last:
            kept.append(r)
            last = r["k"]
    return kept


# ------------------------------------------------------------------------------------------ evaluation

def _daily(t, days, col):
    import pandas as pd
    idx = pd.DatetimeIndex(days)
    if t.empty:
        return pd.Series(0.0, index=idx)
    return (t[col].groupby(t["date"]).sum() / len(V1.SYMBOLS)).reindex(idx, fill_value=0.0)


def _summ(d, n):
    sd = float(d.std(ddof=1)) if len(d) > 1 else 0.0
    return {"daily_mean_r": float(d.mean()), "tstat_daily": float(d.mean() / (sd / math.sqrt(len(d)))) if sd > 0 else 0.0,
            "trades": int(n), "by_year_mean_r": {int(y): round(float(s.mean()), 5) for y, s in d.groupby(d.index.year)}}


def coin(t) -> np.ndarray:
    h = t["sym"].astype(str) + "|" + t["date"].astype(str) + "|" + t["i"].astype(str)
    return h.map(lambda s: int(hashlib.sha256(s.encode()).hexdigest()[:8], 16) % 2 == 0).to_numpy()


def evaluate(t, days, years) -> Dict[str, Any]:
    t = t[t["date"].dt.year.isin(years)].copy() if len(t) else t
    days = [d for d in days if d.year in years]
    out: Dict[str, Any] = {}
    if len(t):
        t["net"] = t["ret"] - t["cost"]
        t["net2"] = t["ret"] - 2 * t["cost"]
        t["coin_net"] = np.where(coin(t), t["ret"], t["mirror"]) - t["cost"]
    for row, col in (("main", "net"), ("cost_x2", "net2"), ("no_cost", "ret"), ("mirror_coin", "coin_net")):
        out[row] = _summ(_daily(t, days, col) if len(t) else _daily(t, days, "ret"), len(t))
    m = out["main"]
    pos = sum(1 for y in years if m["by_year_mean_r"].get(y, -1) > 0)
    need = math.ceil(0.75 * len(years))
    netm = float(t["net"].mean()) if len(t) else -1
    out["verdict"] = {"pass": bool(len(t) >= MIN_TRADES and netm > 0 and m["tstat_daily"] > T_PASS and pos >= need),
                      "positive_years": pos, "needed": need}
    if len(t):
        w, l = t["net"][t["net"] > 0], t["net"][t["net"] <= 0]
        out.update({
            "gross_r": round(float(t["ret"].mean()), 4), "cost_r": round(float(t["cost"].mean()), 4),
            "net_r": round(netm, 4), "win_rate": round(float((t["net"] > 0).mean()), 3),
            "hit": {h: round(float((t["how"] == h).mean()), 3) for h in ("target", "stop", "time")},
            "avg_win_r": round(float(w.mean()), 3) if len(w) else None,
            "avg_loss_r": round(float(l.mean()), 3) if len(l) else None,
            "profit_factor": round(float(w.sum() / -l.sum()), 3) if len(l) and l.sum() < 0 else None,
            "avg_planned_rr": round(float(t["rr"].mean()), 2),
            "mirror_gross_r": round(float(t["mirror"].mean()), 4),
            "by_symbol_net_r": {s: round(float(v.mean()), 4) for s, v in t.groupby("sym")["net"]},
            "long_short_net_r": {("long" if k > 0 else "short"): round(float(v.mean()), 4)
                                 for k, v in t.groupby("side")["net"]},
            "trades_per_year": {int(y): int(v) for y, v in t.groupby(t["date"].dt.year).size().items()}})
    return out


def config_hash() -> str:
    cfg = {"v": VERSION, "v1": V1.config_hash(), "fr": FRACTAL, "atr": ATR_N, "ema": [EMA_N, EMA_SLOPE],
           "buf": OB_BUFFER_ATR, "flip": FLIP_STOP_ATR, "exp": EXPIRY, "rr": MIN_RR, "win": [ENTRY_FROM, ENTRY_TO],
           "exit": EXIT_AT, "t": T_PASS, "min": MIN_TRADES}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def _md(rep) -> str:
    L = [f"# Nifty / Bank Nifty price action v1 (OB retest, S/R flip), {rep['mode']} {rep['test_years']}", "",
         f"config {rep['config_hash']} · R-multiples, NSE futures cost (~6.9 bp of notional) in R · pass: net R > 0, "
         f"daily t > {T_PASS}, >= 6/8 years, >= {MIN_TRADES} trades", "",
         "| Test | Verdict | Row | Daily mean R | t | Trades | By year (daily mean R) |", "|---|---|---|---|---|---|---|"]
    for k, r in rep["tests"].items():
        v = r["verdict"]
        for row in ("main", "cost_x2", "no_cost", "mirror_coin"):
            s = r[row]
            L.append(f"| {k} | {'PASS' if v['pass'] else 'FAIL'} ({v['positive_years']}/{v['needed']}) | {row} | "
                     f"{s['daily_mean_r']:+.4f} | {s['tstat_daily']:.2f} | {s['trades']} | "
                     + ", ".join(f"{y}: {x:+.3f}" for y, x in s["by_year_mean_r"].items()) + " |")
    L.append("")
    for k, r in rep["tests"].items():
        if "net_r" in r:
            L.append(f"- {k}: gross {r['gross_r']:+.3f}R / cost {r['cost_r']:.3f}R / net {r['net_r']:+.3f}R per trade, "
                     f"win {r['win_rate']:.0%}, hit {r['hit']}, avg win {r['avg_win_r']}R / loss {r['avg_loss_r']}R, "
                     f"PF {r['profit_factor']}, planned R:R {r['avg_planned_rr']}, mirror gross {r['mirror_gross_r']:+.3f}R, "
                     f"by symbol {r['by_symbol_net_r']}, long/short {r['long_short_net_r']}, per year {r['trades_per_year']}")
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO, setups: Sequence[str] = SETUPS, tfs: Sequence[str] = TFS):
    t0 = time.time()
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    import pandas as pd
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    base = root / "derived" / "models" / "india_smc_ob_v1"
    if mode == "confirm":
        rs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        if not any(r.get("mode") == "dev" and r.get("config_hash") == config_hash()
                   and any(x["verdict"]["pass"] for x in r["tests"].values()) for r in rs):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    grids = V1.load(root, tuple(range(V1.FIRST_YEAR, max(years) + 1)))
    days = V1.session_days(grids)
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "tests": {}}
    for tf in tfs:
        for st in setups:
            rows = [r for s, g in grids.items() for r in symbol_trades(s, g, st, tf)]
            t = pd.DataFrame(rows, columns=["sym", "date", "i", "k", "side", "how", "ret", "cost", "mirror", "rr"])
            if len(t):
                t["date"] = pd.to_datetime(t["date"])
            rep["tests"][f"{st}_{tf}"] = evaluate(t, days, years)
            log(f"[smc] {st} {tf}: {len(t)} trades ({time.time() - t0:.0f}s)")
    rep["caveats"] = [
        "Index spot stands in for futures; fills at the OB / level price assume a resting limit order is filled.",
        "A bar touching both stop and target counts as a stop; the entry bar can only stop out (conservative).",
        "Structure uses 2-bar fractal swings; a discretionary trader's swings and OBs can differ.",
        "Costs are today's NSE futures round trip; an ATM option trade has other costs (spread, decay).",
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
    log(f"[smc] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.india_smc_ob_v1", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    a = ap.parse_args(argv)
    from ..pipeline.bulk_us_cli import validate_destination_root
    run(validate_destination_root(Path(a.root)), mode=a.mode, out=stdout or sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
