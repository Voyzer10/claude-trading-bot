"""Nifty / Bank Nifty delta-hedged ATM straddle, one session at a time (variance risk premium), with the GEX regime
as a filter. End-of-day NSE bhavcopy option prices, Kite index closes.

    python -m ml_data.research.india_vrp_v1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.india_vrp_v1 --root ... --mode confirm   # once, only after a dev PASS

Pre-registered in docs/research/india_vrp_v1.md before any straddle P&L was computed. Paper research only.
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

VERSION = "india-vrp-v1-1.0.0"
MAX_DTE = 45
STT_O = 0.0015
EXCH_O = 0.0003503
SEBI = 10 / 1e7
STAMP_O = 0.00003
BROK = 20.0
GST = 0.18
SLIP_PCT = 0.003
SLIP_MIN = {"NIFTY": 0.5, "BANKNIFTY": 1.0}
TESTS = ("sell_all", "sell_long_gamma", "buy_short_gamma")
DD_SHARE = 1 / 3
DEV_YEARS = V1.DEV_YEARS
CONFIRM_YEARS = V1.CONFIRM_YEARS


def bs_delta(S, K, T, sig, call):
    sq = sig * math.sqrt(T)
    d1 = (math.log(S / K) + (G.RATE + 0.5 * sig * sig) * T) / sq
    n = float(G._ncdf(np.array([d1]))[0])
    return n if call else n - 1.0


def leg_cost(sym: str, p_open: float, p_close: float, short: bool) -> float:
    """Index points per unit for one option leg opened and closed once (short: sold at open, bought at close)."""
    lot = V1.LOT[sym]
    sell_px, buy_px = (p_open, p_close) if short else (p_close, p_open)
    brok = 2 * BROK / lot
    fees = EXCH_O * (p_open + p_close) + SEBI * (p_open + p_close)
    slip = max(SLIP_PCT * p_open, SLIP_MIN[sym]) + max(SLIP_PCT * p_close, SLIP_MIN[sym])
    return STT_O * sell_px + STAMP_O * buy_px + brok + fees + GST * (brok + fees) + slip


def straddles(opt, closes, sym: str) -> List[Dict[str, Any]]:
    """One row per session pair (t, next): short-straddle gross P&L, hedge, costs, IV, realised move."""
    import pandas as pd
    d = opt[opt["symbol"] == sym].copy()
    if d.empty or sym not in closes:
        return []
    d["date"] = pd.to_datetime(d["date"])
    d["expiry"] = pd.to_datetime(d["expiry"])
    d["px"] = d["settle"].where(d["settle"] > 0, d["close"])
    dte = (d["expiry"] - d["date"]).dt.days
    d = d[(d["px"] > 0) & (dte >= 1) & (dte <= MAX_DTE)]
    px = {k: g.set_index(["expiry", "strike", "inst"])["px"] for k, g in d.groupby("date")}
    cl = closes[sym]
    dates = [x for x in sorted(px) if x in cl.index and np.isfinite(cl[x])]
    rows = []
    for t, t1 in zip(dates, dates[1:]):
        if (t1 - t).days > 7:
            continue
        a, b = px[t], px[t1]
        S0, S1 = float(cl[t]), float(cl[t1])
        exps = sorted({e for e in a.index.get_level_values(0) if e > t1 and (e - t).days <= MAX_DTE})
        if not exps:
            continue
        e = exps[0]
        ks = sorted({k for (ee, k, i) in a.index if ee == e})
        best = None
        for k in sorted(ks, key=lambda k: abs(k - S0)):
            keys = [(e, k, "CE"), (e, k, "PE")]
            if all(x in a.index and x in b.index for x in keys):
                best = k
                break
        if best is None:
            continue
        C0, P0 = float(a[(e, best, "CE")]), float(a[(e, best, "PE")])
        C1, P1 = float(b[(e, best, "CE")]), float(b[(e, best, "PE")])
        T = (e - t).days / 365.0
        ivc = float(G.implied_vol(np.array([C0]), np.array([S0]), np.array([best]), np.array([T]), np.array([True]))[0])
        ivp = float(G.implied_vol(np.array([P0]), np.array([S0]), np.array([best]), np.array([T]), np.array([False]))[0])
        if not (np.isfinite(ivc) and np.isfinite(ivp)):
            continue
        h = bs_delta(S0, best, T, ivc, True) + bs_delta(S0, best, T, ivp, False)
        gross_short = (C0 + P0) - (C1 + P1) + h * (S1 - S0)
        hedge = abs(h) * float(V1.round_trip_cost(sym, S0)) * S0
        c_short = leg_cost(sym, C0, C1, True) + leg_cost(sym, P0, P1, True) + hedge
        c_long = leg_cost(sym, C0, C1, False) + leg_cost(sym, P0, P1, False) + hedge
        tau = (t1 - t).days / 365.0
        iv = 0.5 * (ivc + ivp)
        rows.append({"sym": sym, "t": t, "date": t1, "strike": best, "expiry": e, "S0": S0, "S1": S1, "h": h,
                     "iv": iv, "gross_short": gross_short / S0, "cost_short": c_short / S0, "cost_long": c_long / S0,
                     "exp_move": iv * math.sqrt(tau) * math.sqrt(2 / math.pi), "act_move": abs(math.log(S1 / S0)),
                     "premium": (C0 + P0) / S0})
    return rows


def to_frame(rows, side: int):
    import pandas as pd
    out = [{"sym": r["sym"], "date": r["date"], "side": side, "entry_slot": 0, "strength": 0.0, "param": "vrp",
            "ret": r["gross_short"] * side, "cost": r["cost_short"] if side > 0 else r["cost_long"]} for r in rows]
    df = V1.frame(out)
    if len(df):
        df["date"] = pd.to_datetime(df["date"])
    return df


def risk(t, days, years) -> Dict[str, Any]:
    tt = t[t["date"].dt.year.isin(years)] if len(t) else t
    d = V1.daily(tt, [x for x in days if x.year in years])
    cum = d.cumsum()
    dd = float((cum.cummax() - cum).max()) if len(cum) else 0.0
    total = float(cum.iloc[-1]) if len(cum) else 0.0
    worst = d.nsmallest(5)
    return {"total_bps": round(total * 1e4, 1), "max_drawdown_bps": round(dd * 1e4, 1),
            "worst_day_bps": round(float(worst.iloc[0]) * 1e4, 1) if len(worst) else None,
            "worst_5_days": [(str(k.date()), round(float(v) * 1e4, 1)) for k, v in worst.items()],
            "dd_ok": bool(total > 0 and dd <= DD_SHARE * total),
            "max_drawdown_by_year_bps": {int(y): round(float((c.cumsum().cummax() - c.cumsum()).max()) * 1e4, 1)
                                         for y, c in d.groupby(d.index.year)}}


def vrp_table(rows, reg_by_sym, years) -> Dict[str, Any]:
    out = {}
    for sym in sorted({r["sym"] for r in rows}):
        rs = [r for r in rows if r["sym"] == sym and r["date"].year in years]
        by = {}
        for y in years:
            ry = [r for r in rs if r["date"].year == y]
            if ry:
                e, a = np.mean([r["exp_move"] for r in ry]), np.mean([r["act_move"] for r in ry])
                by[y] = {"implied_bp": round(e * 1e4, 1), "actual_bp": round(a * 1e4, 1), "ratio": round(a / e, 3)}
        reg = {}
        for name, want in (("short_gamma", -1), ("long_gamma", 1)):
            rr = [r for r in rs if reg_by_sym.get(sym, {}).get(r["t"], np.nan) == want]
            if rr:
                e, a = np.mean([r["exp_move"] for r in rr]), np.mean([r["act_move"] for r in rr])
                reg[name] = {"n": len(rr), "implied_bp": round(e * 1e4, 1), "actual_bp": round(a * 1e4, 1),
                             "ratio": round(a / e, 3)}
        out[sym] = {"by_year": by, "by_regime": reg, "mean_iv": round(float(np.mean([r["iv"] for r in rs])), 4) if rs else None,
                    "mean_premium_bp": round(float(np.mean([r["premium"] for r in rs])) * 1e4, 1) if rs else None}
    return out


def config_hash() -> str:
    cfg = {"v": VERSION, "gex": G.config_hash(), "dte": MAX_DTE, "o": [STT_O, EXCH_O, SEBI, STAMP_O, BROK, GST],
           "slip": [SLIP_PCT, SLIP_MIN], "lot": V1.LOT, "dd": DD_SHARE, "t": B2.T_PASS}
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def _md(rep) -> str:
    L = [f"# Nifty / Bank Nifty delta-hedged straddle v1, {rep['mode']} {rep['test_years']}", "",
         f"config {rep['config_hash']} · one-session hold, daily delta hedge with futures · pass t > {B2.T_PASS}, "
         f">= 6/8 years, max drawdown <= 1/3 of total", "", "## Implied vs actual move (next session)", ""]
    for s, v in rep["vrp"].items():
        L.append(f"- {s}: mean IV {v['mean_iv']}, straddle premium {v['mean_premium_bp']} bp of notional; by regime "
                 f"{v['by_regime']}")
        L.append(f"  - by year (actual / implied): " + ", ".join(f"{y}: {x['ratio']}" for y, x in v["by_year"].items()))
    L += ["", "## Tests", "", "| Test | Verdict | Row | Daily mean bps | t | Trades/day | By year (daily bps) |",
          "|---|---|---|---|---|---|---|"]
    for n, r in rep["tests"].items():
        v = r["verdict"]
        for row in ("main", "cost_x2", "no_cost"):
            s = r.get(row) or {}
            if s:
                L.append(f"| {n} | {'PASS' if v['pass'] else 'FAIL'} ({v['positive_years']}/{v['needed']}) | {row} | "
                         f"{s['daily_mean_bps']:.2f} | {s['tstat_daily']:.2f} | {s['trades_per_day']:.2f} | "
                         + ", ".join(f"{y}: {b:+.2f}" for y, b in s["by_year_mean_bps"].items()) + " |")
    L.append("")
    for n, r in rep["tests"].items():
        k = r["risk"]
        if "gross_bps_per_trade" in r:
            L.append(f"- {n}: trades {r['main']['trades']}, gross {r['gross_bps_per_trade']:+.2f} / cost "
                     f"{r['cost_bps_round_trip']:.2f} / net {r['net_bps_per_trade']:+.2f} bp per trade, win "
                     f"{r['win_rate']:.0%}, avg win {r.get('avg_win_bps')} / loss {r.get('avg_loss_bps')}; total "
                     f"{k['total_bps']} bp, max drawdown {k['max_drawdown_bps']} bp (ok: {k['dd_ok']}), worst day "
                     f"{k['worst_day_bps']} bp, worst 5 {k['worst_5_days']}; by symbol (gross) {r['by_symbol_gross_bps']}")
    L += ["", "Caveats:"] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, out: TextIO) -> Dict[str, Any]:
    t0 = time.time()
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    base = root / "derived" / "models" / "india_vrp_v1"
    if mode == "confirm":
        rs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(base.glob("*/report.json"))]
        if not any(r.get("mode") == "dev" and r.get("config_hash") == config_hash()
                   and any(x["verdict"]["pass"] for x in r["tests"].values()) for r in rs):
            raise SystemExit("confirm refused: no dev PASS with this exact config (2024-2025 stay sealed)")
    load_years = tuple(range(V1.FIRST_YEAR, max(years) + 1))
    grids = V1.load(root, load_years)
    days = V1.session_days(grids)
    closes = G.daily_close(grids)
    opt = G.load_bhav(root, load_years)
    reg = G.regimes(G.gex_series(opt, closes))
    reg_by_sym = {s: reg[s]["regime"].to_dict() for s in reg}
    log(f"[vrp] data + GEX ready ({time.time() - t0:.0f}s)")
    rows = [r for s in grids for r in straddles(opt, closes, s)]
    log(f"[vrp] {len(rows)} straddle days ({time.time() - t0:.0f}s)")
    lg = [r for r in rows if reg_by_sym.get(r["sym"], {}).get(r["t"], np.nan) == 1]
    sg = [r for r in rows if reg_by_sym.get(r["sym"], {}).get(r["t"], np.nan) == -1]
    frames = {"sell_all": to_frame(rows, 1), "sell_long_gamma": to_frame(lg, 1), "buy_short_gamma": to_frame(sg, -1)}
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "config_hash": config_hash(),
                           "vrp": vrp_table(rows, reg_by_sym, years), "tests": {}}
    for n in TESTS:
        r = B2.evaluate(frames[n], days, years)
        r["risk"] = risk(frames[n], days, years)
        r["verdict"]["pass"] = bool(r["verdict"]["pass"] and r["risk"]["dd_ok"])
        rep["tests"][n] = r
    rep["caveats"] = [
        "End-of-day bhavcopy prices (settle, else close); real fills at the close can be worse than the slippage used.",
        "One-session holds with one delta hedge at the close; gaps between closes are fully taken.",
        "Returns are on the underlying's notional, not on margin; selling options needs a large margin.",
        "Costs are today's NSE charges (options STT 0.15% of premium on the sell side, futures STT 0.05%).",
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
    log(f"[vrp] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.india_vrp_v1", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    a = ap.parse_args(argv)
    from ..pipeline.bulk_us_cli import validate_destination_root
    run(validate_destination_root(Path(a.root)), mode=a.mode, out=stdout or sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
