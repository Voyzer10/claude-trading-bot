"""Intraday v1.1: cost-aware conviction trades with per-stock costs (paper research only).

    python -m ml_data.research.us_intraday_v1_1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.us_intraday_v1_1 --root ... --mode confirm     # once, after dev passes

Changes from v1 (``us_intraday_v1``):
* per-stock cost: per side = max(1.5 bps, half the Abdi-Ranaldo spread estimate from previous days + 1 bp slippage);
  3 bps when no estimate exists. Reported results also show a 1.5x cost stress;
* two classifiers per fold: P(long wins after cost) = P(fwd > round-trip cost) and P(short wins after cost);
* trade only when the probability clears a threshold chosen on an inner validation year (the last year before the
  test year, model trained on the years before that), so no test data is used to pick it;
* only three rounds a day (10:00, 12:00, 15:00 ET, 60-minute holds, flat in between and overnight), at most K names
  per side, each position 1/(2K) of capital, unused slots stay in cash.

Pass rule, fixed before looking at results: net daily P&L positive, daily t-stat > 2, and at least 4 of 5 dev years
(or both confirm years) positive. The report states PASS or FAIL.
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

VERSION = "us-intraday-v1.1-1.0.0"
ROUND_TIMES = (30, 150, 330)                      # 10:00, 12:00, 15:00 ET
CS_FEATURES = ["mkt_ret_open", "mkt_ret_30m", "cs_dispersion", "rel_ret_open", "cs_ret_open", "cs_ret_30m",
               "cs_dist_vwap", "cs_rel_vol", "cs_gap"]
FEATURES = FEATURES_SYMBOL_V11 + CS_FEATURES
DEV_YEARS = (2019, 2020, 2021, 2022, 2023)
CONFIRM_YEARS = (2024, 2025)
THRESHOLDS = tuple(round(x, 2) for x in np.arange(0.20, 0.91, 0.02))
MIN_TRADES_PER_DAY = 1.0
COST_FLOOR, COST_DEFAULT, SLIPPAGE = 1.5e-4, 3e-4, 1e-4


# ------------------------------------------------------------------------------------------------------------ data

def cost_per_side(spread_est):
    c = 0.5 * spread_est + SLIPPAGE
    return np.where(np.isfinite(c), np.maximum(c, COST_FLOOR), COST_DEFAULT)


def load_samples(root: Path):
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
        q = pd.read_parquet(f, columns=["symbol", "date", "fwd"] + FEATURES_SYMBOL_V11)
        q["date"] = pd.to_datetime(q["date"])
        if allowed is not None:
            q = q.assign(_y=q["date"].dt.year).merge(allowed, on=["_y", "symbol"], how="inner").drop(columns="_y")
        parts.append(q)
    df = pd.concat(parts, ignore_index=True)
    if df["date"].max() >= pd.Timestamp("2026-01-01"):
        raise SystemExit("samples contain 2026+ rows: the holdout must stay sealed")
    return prepare(df)


def prepare(df):
    key = [df["date"], df["tod_min"]]
    g = df.groupby(key)
    df["mkt_ret_open"] = g["ret_open"].transform("mean").astype("float32")
    df["mkt_ret_30m"] = g["ret_30m"].transform("mean").astype("float32")
    df["cs_dispersion"] = g["ret_open"].transform("std").astype("float32")
    df["rel_ret_open"] = (df["ret_open"] - df["mkt_ret_open"]).astype("float32")
    for src, dst in (("ret_open", "cs_ret_open"), ("ret_30m", "cs_ret_30m"), ("dist_vwap", "cs_dist_vwap"),
                     ("rel_vol", "cs_rel_vol"), ("gap", "cs_gap")):
        df[dst] = g[src].rank(pct=True).astype("float32")
    df["cost_side"] = cost_per_side(df["spread_est"].to_numpy(dtype=float)).astype("float32")
    rt = 2 * df["cost_side"]
    df["y_long"] = (df["fwd"] > rt).astype(np.int8)
    df["y_short"] = (df["fwd"] < -rt).astype(np.int8)
    return df.reset_index(drop=True)


# ------------------------------------------------------------------------------------------------------ simulation

def _leg(r, cost, *, col: str, th: float, k: int, sign: float):
    """One side: per (date, round) take names with prob >= th, top k by prob. Returns per-day P&L and trade count."""
    import pandas as pd
    c = r[r[col] >= th]
    if c.empty:
        return pd.Series(dtype=float), 0
    rk = c.groupby(["date", "tod_min"])[col].rank(ascending=False, method="first")
    c = c[rk <= k]
    pnl = (sign * c["fwd"] - 2 * cost.loc[c.index]) / (2 * k)
    return pnl.groupby(c["date"]).sum(), int(len(c))


def simulate(d, *, th_long: float, th_short: float, k: int, cost_mult: float = 1.0, flat_cost: Optional[float] = None,
             p_long: str = "p_long", p_short: str = "p_short"):
    """Longs with p_long >= th_long and shorts with p_short >= th_short, at most k per side per round;
    every slot is 1/(2k) of capital and unused slots stay in cash."""
    import pandas as pd
    r = d[d["tod_min"].isin(ROUND_TIMES)]
    cost = (r["cost_side"].astype(float) if flat_cost is None else pd.Series(flat_cost, index=r.index)) * cost_mult
    days = pd.DatetimeIndex(np.sort(r["date"].unique()))
    lo, n1 = _leg(r, cost, col=p_long, th=th_long, k=k, sign=1.0)
    sh, n2 = _leg(r, cost, col=p_short, th=th_short, k=k, sign=-1.0)
    daily = lo.reindex(days, fill_value=0.0) + sh.reindex(days, fill_value=0.0)
    return daily, n1 + n2


def summarize(daily, n_trades: int, k: int = 10) -> Dict[str, Any]:
    if len(daily) < 2:
        return {}
    sd = daily.std(ddof=1)
    eq = np.exp(np.log1p(daily.clip(lower=-0.99)).cumsum())
    years = {int(y): round(float(np.expm1(np.log1p(v.clip(lower=-0.99)).sum() * 252 / len(v))), 4)
             for y, v in daily.groupby(daily.index.year)}
    return {"ann_return": float(np.expm1(np.log1p(daily.clip(lower=-0.99)).sum() * 252 / len(daily))),
            "daily_mean_bps": float(daily.mean() * 1e4),
            "tstat_daily": float(daily.mean() / (sd / math.sqrt(len(daily)))) if sd > 0 else 0.0,
            "sharpe": float(daily.mean() / sd * math.sqrt(252)) if sd > 0 else 0.0,
            "max_drawdown": float((eq / eq.cummax() - 1).min()), "trades": n_trades,
            "trades_per_day": n_trades / len(daily),
            "net_bps_per_trade": float(daily.sum() * 2 * k / n_trades * 1e4) if n_trades else 0.0,
            "positive_days": float((daily > 0).mean()), "by_year": years}


def choose_thresholds(val, k: int) -> Tuple[float, float, Dict[str, Any]]:
    """Each side separately: the threshold with the best validation P&L per day among those trading at least
    MIN_TRADES_PER_DAY / 2 times a day on that side. If no threshold is profitable the side is switched off (1.01)."""
    r = val[val["tod_min"].isin(ROUND_TIMES)]
    cost = r["cost_side"].astype(float)
    ndays = max(r["date"].nunique(), 1)
    out = {}
    for side, col, sign in (("long", "p_long", 1.0), ("short", "p_short", -1.0)):
        best_th, best = 1.01, 0.0
        for th in THRESHOLDS:
            pnl, n = _leg(r, cost, col=col, th=th, k=k, sign=sign)
            if n / ndays < MIN_TRADES_PER_DAY / 2:
                continue
            m = float(pnl.sum()) / ndays
            if m > best:
                best_th, best = th, m
        out[side] = (best_th, best)
    return out["long"][0], out["short"][0], {"val_daily_mean_bps": round((out["long"][1] + out["short"][1]) * 1e4, 3)}


# ------------------------------------------------------------------------------------------------------ walk-forward

def default_clf(seed: int):
    from sklearn.ensemble import HistGradientBoostingClassifier
    return HistGradientBoostingClassifier(max_iter=250, learning_rate=0.05, max_leaf_nodes=63, min_samples_leaf=2000,
                                          l2_regularization=1.0, early_stopping=False, random_state=seed)


def _fit_predict(tr, te_frames: List[Any], seed: int, factory: Callable[[int], Any]):
    feats = [f for f in FEATURES if tr[f].nunique(dropna=True) > 1]
    X = tr[feats].to_numpy(np.float32)
    out = []
    models = {}
    for y in ("y_long", "y_short"):
        if tr[y].nunique() < 2:
            models[y] = None
            continue
        m = factory(seed)
        m.fit(X, tr[y].to_numpy())
        models[y] = m
    for te in te_frames:
        Xt = te[feats].to_numpy(np.float32)
        te = te.copy()
        te["p_long"] = models["y_long"].predict_proba(Xt)[:, 1] if models["y_long"] is not None else 0.0
        te["p_short"] = models["y_short"].predict_proba(Xt)[:, 1] if models["y_short"] is not None else 0.0
        out.append(te)
    return out, [f for f in FEATURES if f not in feats]


def walk_forward(df, years: Sequence[int], *, k: int, max_train_rows: int, seed: int,
                 factory: Callable[[int], Any] = default_clf, log: Callable[[str], None] = print):
    import pandas as pd
    rng = np.random.default_rng(seed)
    preds, folds = [], []

    def sample(x):
        return x.iloc[np.sort(rng.choice(len(x), max_train_rows, replace=False))] if len(x) > max_train_rows else x
    for y in years:
        ys, ye = pd.Timestamp(year=y, month=1, day=1), pd.Timestamp(year=y + 1, month=1, day=1)
        vs = pd.Timestamp(year=y - 1, month=1, day=1)
        inner_tr, val = df[df["date"] < vs], df[(df["date"] >= vs) & (df["date"] < ys)]
        te = df[(df["date"] >= ys) & (df["date"] < ye)]
        if inner_tr.empty or val.empty or te.empty:
            continue
        t0 = time.time()
        (val_p,), _ = _fit_predict(sample(inner_tr), [val], seed, factory)
        tl, ts, vinfo = choose_thresholds(val_p, k)
        (te_p,), dropped = _fit_predict(sample(df[df["date"] < ys]), [te], seed, factory)
        te_p["th_long"], te_p["th_short"] = tl, ts
        preds.append(te_p)
        folds.append({"test_year": y, "validation_year": y - 1, "th_long": tl, "th_short": ts, **vinfo,
                      "features_dropped": dropped, "seconds": round(time.time() - t0, 1)})
        log(f"[v1.1] fold {y}: thresholds long {tl} short {ts} (chosen on {y - 1}), {time.time() - t0:.0f}s"
            + (f", features left out: {dropped}" if dropped else ""))
    return (pd.concat(preds, ignore_index=True) if preds else df.iloc[0:0]), folds


def simulate_folds(pred, k: int, **kw):
    import pandas as pd
    dailies, n = [], 0
    for y, g in pred.groupby(pred["date"].dt.year):
        dly, m = simulate(g, th_long=float(g["th_long"].iloc[0]), th_short=float(g["th_short"].iloc[0]), k=k, **kw)
        dailies.append(dly)
        n += m
    return (pd.concat(dailies).sort_index() if dailies else pd.Series(dtype=float)), n


def baseline_daily(pred, col: str, k: int, **kw):
    """Same rounds, costs and sizing; long top-k / short bottom-k of a plain score (no threshold)."""
    import pandas as pd
    r = pred[pred["tod_min"].isin(ROUND_TIMES)].copy()
    pct = r.groupby(["date", "tod_min"])[col].rank(pct=True)
    r["bl_long"], r["bl_short"] = pct, 1 - pct
    return simulate(r, th_long=0.0, th_short=0.0, k=k, p_long="bl_long", p_short="bl_short", **kw)


def verdict(s: Dict[str, Any], years: Sequence[int]) -> Dict[str, Any]:
    pos_years = sum(1 for y in years if s.get("by_year", {}).get(y, -1) > 0)
    need = 4 if len(years) >= 5 else len(years)
    ok = s.get("daily_mean_bps", -1) > 0 and s.get("tstat_daily", 0) > 2 and pos_years >= need
    return {"pass": bool(ok), "positive_years": pos_years, "needed_positive_years": need,
            "rule": "net daily mean > 0 AND daily t-stat > 2 AND enough positive years"}


# ---------------------------------------------------------------------------------------------------------- report

def _pct(x):
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _md(rep: Dict[str, Any]) -> str:
    L = [f"# Intraday v1.1 ({rep['mode']}, run {rep['run_id']})", "",
         f"Test years {rep['test_years']}; rounds 10:00/12:00/15:00 ET, 60-minute holds, K<={rep['k']} per side, "
         "per-stock costs (half estimated spread + 1 bp, floor 1.5 bps per side).", "",
         f"## VERDICT: {'PASS' if rep['verdict']['pass'] else 'FAIL'} "
         f"(positive years {rep['verdict']['positive_years']}/{len(rep['test_years'])}, "
         f"t {rep['results']['model']['main'].get('tstat_daily', 0):.2f})", ""]
    if rep["mode"] == "confirm":
        L += [f"Confirm runs with different configs so far: {rep['confirm_configs_seen']} (1 = clean).", ""]
    L += ["| strategy | ann net | daily mean bps | t (daily) | Sharpe | max DD | trades/day | positive days |",
          "|---|---|---|---|---|---|---|---|"]
    for name, r in rep["results"].items():
        for var, s in r.items():
            if not s:
                continue
            L.append(f"| {name} [{var}] | {_pct(s['ann_return'])} | {s['daily_mean_bps']:.2f} | {s['tstat_daily']:.2f} | "
                     f"{s['sharpe']:.2f} | {_pct(s['max_drawdown'])} | {s['trades_per_day']:.1f} | "
                     f"{s['positive_days'] * 100:.0f}% |")
    L += ["", "## Model by year (net)", "", "| year | per-stock cost | cost x1.5 | no cost |", "|---|---|---|---|"]
    r = rep["results"]["model"]
    for y in rep["test_years"]:
        L.append(f"| {y} | " + " | ".join(_pct(r[v].get("by_year", {}).get(y)) for v in ("main", "cost_x1.5", "no_cost"))
                 + " |")
    L += ["", "## Thresholds per fold (chosen on the year before)", ""]
    L += [f"- {f['test_year']}: long >= {f['th_long']}, short >= {f['th_short']} "
          f"(validation {f['validation_year']}: {f['val_daily_mean_bps']} bps/day)" for f in rep["folds"]]
    L += ["", "## Caveats", ""] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, k: int, max_train_rows: int, seed: int, mlflow_uri: Optional[str],
        out: TextIO) -> Dict[str, Any]:
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    t0 = time.time()
    df = load_samples(root)
    log(f"[v1.1] {len(df):,} samples; median cost per side {np.nanmedian(df['cost_side']) * 1e4:.2f} bps "
        f"({time.time() - t0:.0f}s)")
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    pred, folds = walk_forward(df, years, k=k, max_train_rows=max_train_rows, seed=seed, log=log)
    if pred.empty:
        raise SystemExit("no out-of-sample predictions")
    res: Dict[str, Dict[str, Any]] = {"model": {}}
    for var, kw in (("main", {}), ("cost_x1.5", {"cost_mult": 1.5}), ("no_cost", {"cost_mult": 0.0}),
                    ("flat_3bps", {"flat_cost": 3e-4})):
        res["model"][var] = summarize(*simulate_folds(pred, k, **kw), k=k)
    rng = np.random.default_rng(seed)
    pred["score_random"] = rng.random(len(pred))
    pred["neg_ret_30m"] = -pred["ret_30m"]
    pred["neg_dist_vwap"] = -pred["dist_vwap"]
    for name, col in (("random", "score_random"), ("reversal_30m", "neg_ret_30m"), ("vwap_reversion", "neg_dist_vwap")):
        res[name] = {"main": summarize(*baseline_daily(pred, col, k), k=k)}
    cfg = {"version": VERSION, "features": FEATURES, "k": k, "max_train_rows": max_train_rows, "seed": seed,
           "thresholds": THRESHOLDS, "rounds": ROUND_TIMES, "clf": repr(default_clf(seed).get_params())}
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = root / "derived" / "models" / "us_intraday_v1_1"
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "run_id": run_id, "test_years": list(years), "k": k,
                           "config_hash": config_hash(cfg), "folds": folds, "results": res,
                           "verdict": verdict(res["model"]["main"], years)}
    if mode == "confirm":
        base.mkdir(parents=True, exist_ok=True)
        logp = base / "confirm_log.jsonl"
        with open(logp, "a", encoding="utf-8") as f:
            f.write(json.dumps({"run_id": run_id, "config_hash": rep["config_hash"]}) + "\n")
        rep["confirm_configs_seen"] = len({json.loads(x)["config_hash"] for x in
                                           logp.read_text(encoding="utf-8").splitlines() if x})
    rep["caveats"] = [
        "The Abdi-Ranaldo spread on 5m bars tends to overstate the quoted spread of large caps, so costs lean "
        "conservative; the open/close auction and fast markets can still be worse than modelled.",
        "Short positions assume locate/borrow at no fee; the long side alone is in the per-side legs of the report.",
        "Universe: prior-year top-500 by dollar volume from Alpaca's asset list (partial survivorship bias).",
        "Thresholds are picked on the year before each test year; a run that is re-tuned after seeing these test "
        "numbers is no longer out-of-sample for them.",
    ]
    od = base / run_id
    od.mkdir(parents=True, exist_ok=True)
    (od / "report.json").write_text(json.dumps(rep, indent=2, default=str) + "\n", encoding="utf-8")
    (od / "report.md").write_text(_md(rep), encoding="utf-8")
    pred[["symbol", "date", "tod_min", "fwd", "cost_side", "p_long", "p_short", "th_long", "th_short"]].to_parquet(
        od / "oos_predictions.parquet", compression="zstd")
    if mlflow_uri:
        try:
            from ..experiments.research_mlflow import get_mlflow
            mlflow = get_mlflow()
            mlflow.set_tracking_uri(mlflow_uri)
            mlflow.set_experiment("us_intraday_v1_1")
            with mlflow.start_run(run_name=f"{mode}_{run_id}"):
                mlflow.log_params({"mode": mode, "k": k, "config_hash": rep["config_hash"],
                                   "verdict": "PASS" if rep["verdict"]["pass"] else "FAIL"})
                for name, r in res.items():
                    for var, s in r.items():
                        for key in ("ann_return", "tstat_daily", "sharpe", "daily_mean_bps", "trades_per_day",
                                    "max_drawdown"):
                            if s.get(key) is not None:
                                mlflow.log_metric(f"{name}_{var}_{key}".replace(".", "_"), float(s[key]))
                        for y, v in (s.get("by_year") or {}).items():
                            mlflow.log_metric(f"{name}_{var}_ann_by_year".replace(".", "_"), float(v), step=int(y))
                mlflow.log_artifact(str(od / "report.md"))
            log(f"[v1.1] logged to MLflow {mlflow_uri} (experiment us_intraday_v1_1)")
        except Exception as exc:
            log(f"[v1.1] MLflow logging skipped: {type(exc).__name__}: {exc}")
    log(f"[v1.1] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.us_intraday_v1_1", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--max-train-rows", type=int, default=3_000_000)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--mlflow-uri", default=None)
    a = ap.parse_args(argv)
    rep = run(Path(a.root), mode=a.mode, k=a.k, max_train_rows=a.max_train_rows, seed=a.seed,
              mlflow_uri=a.mlflow_uri, out=out)
    out.write(_md(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
