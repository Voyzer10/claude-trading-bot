"""Intraday v1.2: trade only event days (big opening gap or unusual early volume), per-stock costs, paper research.

    python -m ml_data.research.us_intraday_v1_2 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.us_intraday_v1_2 --root ... --mode confirm     # once, only after dev PASS

Why: v1/v1.1 showed a real but tiny edge (3-6 bps an hour) on ordinary days, below ~6 bps round-trip cost.
On event days (earnings/news) moves are several times larger while the cost per trade stays about the same.

Event (known by 10:00 ET, so usable from the 10:00 decision on): ``|gap| >= 2%`` or the volume traded by 10:00 is at
least 3x that day's cross-sectional median ``rel_vol`` at 10:00.

Two strategies, each scored separately (so the pass bar is raised to t > 2.3 for testing two):
* ``h60``: decisions 10:00, 11:00, ..., 15:00 ET on event names, 60-minute holds;
* ``to_close``: one decision at 10:00 on event names, hold to the session's last bar.
A regressor predicts the (clipped) forward return; a trade is taken when ``|prediction| >= margin x round-trip cost``,
long or short by sign, at most K per side per round, each slot 1/(2K) of capital. The margin is chosen on the year
before each test year (model trained on the years before that), never on the test year.

Pass rule (fixed in advance): net daily mean > 0, daily t-stat > 2.3, and >= 4 of 5 dev years (or both confirm years)
positive. Baselines on the same event trades: gap continuation, gap reversal, since-open momentum, 30m reversal.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

import numpy as np

from ..pipeline.us_intraday_samples import FEATURES_SYMBOL_V11, SAMPLES_DIR
from .us_intraday_v1 import config_hash
from .us_intraday_v1_1 import cost_per_side

VERSION = "us-intraday-v1.2-1.0.0"
GAP_EVENT = 0.02
RELVOL_EVENT_MULT = 3.0
CS_FEATURES = ["mkt_ret_open", "mkt_ret_30m", "cs_dispersion", "rel_ret_open", "abs_gap", "relvol_x_median",
               "n_events_today"]
FEATURES = FEATURES_SYMBOL_V11 + CS_FEATURES
STRATEGIES = {"h60": {"label": "fwd", "rounds": (30, 90, 150, 210, 270, 330)},
              "to_close": {"label": "fwd_close", "rounds": (30,)}}
MARGINS = (0.0, 0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0)
LABEL_CLIP = 0.10
T_PASS = 2.3
DEV_YEARS = (2019, 2020, 2021, 2022, 2023)
CONFIRM_YEARS = (2024, 2025)


# ------------------------------------------------------------------------------------------------------------ data

def load_events(root: Path):
    import pandas as pd
    d = root / "derived" / SAMPLES_DIR
    files = sorted(d.glob("????-??-??.parquet"))
    if not files:
        raise SystemExit(f"no samples in {d} (run ml_data.pipeline.us_intraday_samples first)")
    mp = root / "universe" / "intraday_top500_v1.membership.json"
    allowed = None
    if mp.exists():
        mem = json.loads(mp.read_text(encoding="utf-8"))["membership"]
        allowed = pd.DataFrame([(int(y), s) for y, v in mem.items() for s in v["symbols"]], columns=["_y", "symbol"])
    parts = []
    for f in files:
        q = pd.read_parquet(f, columns=["symbol", "date", "fwd", "fwd_close"] + FEATURES_SYMBOL_V11)
        q["date"] = pd.to_datetime(q["date"])
        if allowed is not None:
            q = q.assign(_y=q["date"].dt.year).merge(allowed, on=["_y", "symbol"], how="inner").drop(columns="_y")
        parts.append(flag_events(q))
    df = pd.concat(parts, ignore_index=True)
    if df["date"].max() >= pd.Timestamp("2026-01-01"):
        raise SystemExit("samples contain 2026+ rows: the holdout must stay sealed")
    return df.reset_index(drop=True)


def flag_events(q):
    """Keep only samples of (symbol, day) pairs that are events by 10:00; add market context first (all names)."""
    key = [q["date"], q["tod_min"]]
    g = q.groupby(key)
    q["mkt_ret_open"] = g["ret_open"].transform("mean").astype("float32")
    q["mkt_ret_30m"] = g["ret_30m"].transform("mean").astype("float32")
    q["cs_dispersion"] = g["ret_open"].transform("std").astype("float32")
    q["rel_ret_open"] = (q["ret_open"] - q["mkt_ret_open"]).astype("float32")
    first = q[q["tod_min"] == 30][["symbol", "date", "gap", "rel_vol"]].copy()
    med = first.groupby("date")["rel_vol"].transform("median")
    first["relvol_x_median"] = (first["rel_vol"] / med).astype("float32")
    first["is_event"] = (first["gap"].abs() >= GAP_EVENT) | (first["relvol_x_median"] >= RELVOL_EVENT_MULT)
    ev = first[first["is_event"]][["symbol", "date", "relvol_x_median"]]
    ev = ev.assign(n_events_today=ev.groupby("date")["symbol"].transform("count").astype("float32"))
    out = q.merge(ev, on=["symbol", "date"], how="inner")
    out["abs_gap"] = out["gap"].abs().astype("float32")
    out["cost_side"] = cost_per_side(out["spread_est"].to_numpy(dtype=float)).astype("float32")
    return out


# ------------------------------------------------------------------------------------------------------ simulation

def simulate(d, *, label: str, rounds: Sequence[int], margin: float, k: int, pred: str = "pred",
             cost_mult: float = 1.0, flat_cost: Optional[float] = None):
    """Trade sign(pred) when |pred| >= margin x round-trip cost; at most k per side per round (largest |pred|)."""
    import pandas as pd
    r = d[d["tod_min"].isin(rounds) & d[label].notna()]
    # trades are always selected with the estimated per-stock cost; cost_mult / flat_cost only change what is
    # charged, so the sensitivity rows show the SAME trades at a different cost
    sel_rt = 2 * r["cost_side"].astype(float)
    cost = (r["cost_side"].astype(float) if flat_cost is None else pd.Series(flat_cost, index=r.index)) * cost_mult
    rt = 2 * cost
    days = pd.DatetimeIndex(np.sort(d.loc[d["tod_min"].isin(rounds), "date"].unique()))
    take = r[r[pred].abs() >= margin * sel_rt]
    if take.empty:
        return pd.Series(0.0, index=days), 0
    side = np.sign(take[pred])
    take = take.assign(_side=side, _abs=take[pred].abs())
    rk = take.groupby(["date", "tod_min", "_side"])["_abs"].rank(ascending=False, method="first")
    take = take[(rk <= k) & (take["_side"] != 0)]
    pnl = (take["_side"] * take[label] - rt.loc[take.index]) / (2 * k)
    return pnl.groupby(take["date"]).sum().reindex(days, fill_value=0.0), int(len(take))


def summarize(daily, n: int, k: int) -> Dict[str, Any]:
    if len(daily) < 2:
        return {}
    sd = daily.std(ddof=1)
    eq = np.exp(np.log1p(daily.clip(lower=-0.99)).cumsum())
    return {"ann_return": float(np.expm1(np.log1p(daily.clip(lower=-0.99)).sum() * 252 / len(daily))),
            "daily_mean_bps": float(daily.mean() * 1e4),
            "tstat_daily": float(daily.mean() / (sd / math.sqrt(len(daily)))) if sd > 0 else 0.0,
            "sharpe": float(daily.mean() / sd * math.sqrt(252)) if sd > 0 else 0.0,
            "max_drawdown": float((eq / eq.cummax() - 1).min()), "trades": n, "trades_per_day": n / len(daily),
            "net_bps_per_trade": float(daily.sum() * 2 * k / n * 1e4) if n else 0.0,
            "by_year": {int(y): round(float(np.expm1(np.log1p(v.clip(lower=-0.99)).sum() * 252 / len(v))), 4)
                        for y, v in daily.groupby(daily.index.year)}}


def verdict(s: Dict[str, Any], years: Sequence[int]) -> Dict[str, Any]:
    pos = sum(1 for y in years if s.get("by_year", {}).get(y, -1) > 0)
    need = 4 if len(years) >= 5 else len(years)
    ok = s.get("daily_mean_bps", -1) > 0 and s.get("tstat_daily", 0) > T_PASS and pos >= need and s.get("trades", 0) > 0
    return {"pass": bool(ok), "positive_years": pos, "needed": need}


# ------------------------------------------------------------------------------------------------------ walk-forward

def default_reg(seed: int):
    from sklearn.ensemble import HistGradientBoostingRegressor
    return HistGradientBoostingRegressor(max_iter=250, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=500,
                                         l2_regularization=1.0, early_stopping=False, random_state=seed)


def _fit_predict(tr, te, label: str, seed: int, factory):
    feats = [f for f in FEATURES if tr[f].nunique(dropna=True) > 1]
    tr = tr[tr[label].notna()]
    m = factory(seed)
    m.fit(tr[feats].to_numpy(np.float32), tr[label].clip(-LABEL_CLIP, LABEL_CLIP).to_numpy(np.float32))
    te = te.copy()
    te["pred"] = m.predict(te[feats].to_numpy(np.float32))
    return te, [f for f in FEATURES if f not in feats]


def walk_forward(df, years: Sequence[int], strategy: str, *, k: int, max_train_rows: int, seed: int,
                 factory: Callable[[int], Any] = default_reg, log: Callable[[str], None] = print):
    import pandas as pd
    spec = STRATEGIES[strategy]
    label, rounds = spec["label"], spec["rounds"]
    d = df[df["tod_min"].isin(rounds)]
    rng = np.random.default_rng(seed)

    def sample(x):
        return x.iloc[np.sort(rng.choice(len(x), max_train_rows, replace=False))] if len(x) > max_train_rows else x
    preds, folds = [], []
    for y in years:
        ys, ye, vs = (pd.Timestamp(year=v, month=1, day=1) for v in (y, y + 1, y - 1))
        inner, val, te = d[d["date"] < vs], d[(d["date"] >= vs) & (d["date"] < ys)], d[(d["date"] >= ys) & (d["date"] < ye)]
        if inner.empty or val.empty or te.empty:
            continue
        t0 = time.time()
        vp, _ = _fit_predict(sample(inner), val, label, seed, factory)
        best_m, best = None, 0.0
        ndays = max(vp["date"].nunique(), 1)
        for mg in MARGINS:
            daily, n = simulate(vp, label=label, rounds=rounds, margin=mg, k=k)
            if n / ndays < 0.2:                                     # at least one trade a week
                continue
            if float(daily.mean()) > best:
                best_m, best = mg, float(daily.mean())
        tp, dropped = _fit_predict(sample(d[d["date"] < ys]), te, label, seed, factory)
        tp["margin"] = np.inf if best_m is None else best_m          # no profitable margin on validation -> no trades
        preds.append(tp)
        folds.append({"test_year": y, "validation_year": y - 1, "margin": best_m, "val_daily_bps": round(best * 1e4, 3),
                      "test_event_samples": int(len(te)), "features_dropped": dropped,
                      "seconds": round(time.time() - t0, 1)})
        log(f"[v1.2 {strategy}] fold {y}: margin {best_m} (chosen on {y - 1}), {len(te):,} event samples, "
            f"{time.time() - t0:.0f}s")
    return (pd.concat(preds, ignore_index=True) if preds else d.iloc[0:0]), folds


def score_folds(pred, strategy: str, k: int, **kw):
    import pandas as pd
    spec = STRATEGIES[strategy]
    dailies, n = [], 0
    for _, g in pred.groupby(pred["date"].dt.year):
        dly, m = simulate(g, label=spec["label"], rounds=spec["rounds"], margin=float(g["margin"].iloc[0]), k=k, **kw)
        dailies.append(dly)
        n += m
    return (pd.concat(dailies).sort_index() if dailies else pd.Series(dtype=float)), n


def baselines(pred, strategy: str, k: int) -> Dict[str, Dict[str, Any]]:
    spec = STRATEGIES[strategy]
    out = {}
    for name, col, sign in (("gap_continuation", "gap", 1), ("gap_reversal", "gap", -1),
                            ("momentum_since_open", "ret_open", 1), ("reversal_30m", "ret_30m", -1)):
        p = pred.assign(_b=sign * pred[col].fillna(0))
        out[name] = summarize(*simulate(p, label=spec["label"], rounds=spec["rounds"], margin=0.0, k=k, pred="_b"), k=k)
    return out


# ---------------------------------------------------------------------------------------------------------- report

def _pct(x):
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _md(rep: Dict[str, Any]) -> str:
    L = [f"# Intraday v1.2 event days ({rep['mode']}, run {rep['run_id']})", "",
         f"Test years {rep['test_years']}; event = |gap| >= {GAP_EVENT:.0%} or early volume >= {RELVOL_EVENT_MULT:g}x "
         f"the day's median; per-stock costs; K<={rep['k']} per side; pass bar t > {T_PASS}.", ""]
    if rep["mode"] == "confirm":
        L += [f"Confirm runs with different configs so far: {rep['confirm_configs_seen']} (1 = clean).", ""]
    for st, r in rep["strategies"].items():
        v = r["verdict"]
        L += [f"## {st}: {'PASS' if v['pass'] else 'FAIL'} (positive years {v['positive_years']}/{len(rep['test_years'])}, "
              f"t {r['model']['main'].get('tstat_daily', 0):.2f})", "",
              "| strategy | ann net | daily bps | t | Sharpe | max DD | trades/day | net bps/trade |",
              "|---|---|---|---|---|---|---|---|"]
        rows = [(f"model [{var}]", s) for var, s in r["model"].items()] + list(r["baselines"].items())
        for name, s in rows:
            if s:
                L.append(f"| {name} | {_pct(s['ann_return'])} | {s['daily_mean_bps']:.2f} | {s['tstat_daily']:.2f} | "
                         f"{s['sharpe']:.2f} | {_pct(s['max_drawdown'])} | {s['trades_per_day']:.2f} | "
                         f"{s['net_bps_per_trade']:.1f} |")
        L += ["", "| year | model net | no cost |", "|---|---|---|"]
        for y in rep["test_years"]:
            L.append(f"| {y} | {_pct(r['model']['main'].get('by_year', {}).get(y))} | "
                     f"{_pct(r['model']['no_cost'].get('by_year', {}).get(y))} |")
        L += ["", "Margins per fold: " + ", ".join(f"{f['test_year']}: {f['margin']}" for f in r["folds"]), ""]
    L += ["## Caveats", ""] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, k: int, max_train_rows: int, seed: int, mlflow_uri: Optional[str],
        out: TextIO) -> Dict[str, Any]:
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    t0 = time.time()
    df = load_events(root)
    nev = df[df["tod_min"] == 30].groupby("date").size()
    log(f"[v1.2] {len(df):,} event samples; events per day median {nev.median():.0f} "
        f"(10-90%: {nev.quantile(.1):.0f}-{nev.quantile(.9):.0f}); median cost/side "
        f"{np.nanmedian(df['cost_side']) * 1e4:.2f} bps ({time.time() - t0:.0f}s)")
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "k": k, "strategies": {}}
    for st in STRATEGIES:
        pred, folds = walk_forward(df, years, st, k=k, max_train_rows=max_train_rows, seed=seed, log=log)
        if pred.empty:
            continue
        model = {var: summarize(*score_folds(pred, st, k, **kw), k=k) for var, kw in
                 (("main", {}), ("cost_x1.5", {"cost_mult": 1.5}), ("no_cost", {"cost_mult": 0.0}),
                  ("flat_3bps", {"flat_cost": 3e-4}))}
        rep["strategies"][st] = {"model": model, "baselines": baselines(pred, st, k), "folds": folds,
                                 "verdict": verdict(model["main"], years)}
    cfg = {"version": VERSION, "features": FEATURES, "k": k, "margins": MARGINS, "gap": GAP_EVENT,
           "relvol": RELVOL_EVENT_MULT, "max_train_rows": max_train_rows, "seed": seed,
           "reg": repr(default_reg(seed).get_params())}
    rep["config_hash"] = config_hash(cfg)
    rep["run_id"] = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = root / "derived" / "models" / "us_intraday_v1_2"
    if mode == "confirm":
        base.mkdir(parents=True, exist_ok=True)
        lp = base / "confirm_log.jsonl"
        with open(lp, "a", encoding="utf-8") as f:
            f.write(json.dumps({"run_id": rep["run_id"], "config_hash": rep["config_hash"]}) + "\n")
        rep["confirm_configs_seen"] = len({json.loads(x)["config_hash"] for x in lp.read_text(encoding="utf-8").splitlines() if x})
    rep["caveats"] = [
        "Event days include earnings and news, where the opening minutes and spreads can be far worse than the "
        "estimated spread; the 1.5x cost row is the more realistic stress here.",
        "Shorting event names can be hard to borrow; read the long and short numbers with that in mind.",
        "Two strategies are tested, so the pass bar is t > 2.3 instead of 2.",
        "Universe: prior-year top-500 by dollar volume (partial survivorship bias).",
    ]
    od = base / rep["run_id"]
    od.mkdir(parents=True, exist_ok=True)
    (od / "report.json").write_text(json.dumps(rep, indent=2, default=str) + "\n", encoding="utf-8")
    (od / "report.md").write_text(_md(rep), encoding="utf-8")
    if mlflow_uri:
        try:
            from ..experiments.research_mlflow import get_mlflow
            mlflow = get_mlflow()
            mlflow.set_tracking_uri(mlflow_uri)
            mlflow.set_experiment("us_intraday_v1_2")
            with mlflow.start_run(run_name=f"{mode}_{rep['run_id']}"):
                mlflow.log_params({"mode": mode, "k": k, "config_hash": rep["config_hash"]})
                for st, r in rep["strategies"].items():
                    mlflow.log_param(f"{st}_verdict", "PASS" if r["verdict"]["pass"] else "FAIL")
                    for var, s in r["model"].items():
                        for key in ("ann_return", "tstat_daily", "daily_mean_bps", "trades_per_day"):
                            if s.get(key) is not None:
                                mlflow.log_metric(f"{st}_{var}_{key}".replace(".", "_"), float(s[key]))
                mlflow.log_artifact(str(od / "report.md"))
            log(f"[v1.2] logged to MLflow {mlflow_uri} (experiment us_intraday_v1_2)")
        except Exception as exc:
            log(f"[v1.2] MLflow logging skipped: {type(exc).__name__}: {exc}")
    log(f"[v1.2] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.us_intraday_v1_2", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--max-train-rows", type=int, default=2_000_000)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--mlflow-uri", default=None)
    a = ap.parse_args(argv)
    rep = run(Path(a.root), mode=a.mode, k=a.k, max_train_rows=a.max_train_rows, seed=a.seed,
              mlflow_uri=a.mlflow_uri, out=out)
    out.write(_md(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
