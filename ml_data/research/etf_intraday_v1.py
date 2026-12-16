"""ETF intraday timing v1 (paper research): can liquid ETFs be timed intraday after costs?

    python -m ml_data.research.etf_intraday_v1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.etf_intraday_v1 --root ... --mode confirm     # once, only after a dev PASS

Why ETFs: the stock models had real but tiny edges (3-6 bps an hour) that ~6 bps round-trip cost ate. SPY/QQQ/IWM
trade at a fraction of a basis point of spread, so the same size of edge could survive. Inputs: the 25 ETFs in
``<root>/etf`` (5m bars) plus market breadth from the stock samples (``intraday_samples_v1_1``): share of stocks
above their open and above VWAP, average relative volume, cross-sectional dispersion, at the latest decision time
<= T, so it is known at T.

Two strategies, fixed in advance (pass bar t > 2.3 because two are tested):
* ``last30``: index ETFs (SPY, QQQ, IWM, DIA) at 15:30 ET, hold to the close (the documented "market intraday
  momentum" window); classic baseline = sign of overnight + first-30-minute return;
* ``h60``: all 25 ETFs at 10:00, 11:00, ..., 15:00 ET, 60-minute holds, at most K per side.
Entry at the next bar's open on closed bars only; cost per side = max(1 bp, half the estimated spread + 0.5 bp);
margin x round-trip cost chosen on the year before each test year. Same pass rule as v1.2: net daily mean > 0,
t > 2.3, >= 4/5 dev years (or both confirm years) positive.

Note: ETF previous closes come from the 5m bars (raw), so ex-dividend days show a small artificial gap.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO

import numpy as np

from ..pipeline import us_intraday_samples as S
from ..pipeline.bulk_us_cli import NY
from . import us_intraday_v1_2 as V
from .us_intraday_v1 import config_hash

VERSION = "etf-intraday-v1-1.0.0"
INDEX_ETFS = ("SPY", "QQQ", "IWM", "DIA")
DECISIONS = tuple(range(30, 361, 30))               # 10:00 .. 15:30
STRATEGIES = {
    "last30": {"label": "fwd_close", "rounds": (360,), "symbols": INDEX_ETFS, "k": 4},
    "h60": {"label": "fwd", "rounds": (30, 90, 150, 210, 270, 330), "symbols": None, "k": 3},
}
BREADTH = ["b_frac_up", "b_frac_above_vwap", "b_mean_relvol", "b_dispersion", "b_mean_ret_open", "b_mean_ret_30m"]
ETF_FEATS = [f for f in S.FEATURES_SYMBOL_V11 if f not in ("d_rank_prev",)] + ["r_first30", "etf_code"]
FEATURES = ETF_FEATS + BREADTH
COST_FLOOR, SLIP = 1e-4, 0.5e-4
DEV_YEARS = (2019, 2020, 2021, 2022, 2023)
CONFIRM_YEARS = (2024, 2025)


def etf_cost(spread):
    c = 0.5 * spread + SLIP
    return np.where(np.isfinite(c), np.maximum(c, COST_FLOOR), 2e-4)


# ------------------------------------------------------------------------------------------------------------ data

def _etf_chunks(etf_root: Path):
    plans = sorted((etf_root / "plans").glob("5m_*.json"), key=lambda p: p.stat().st_mtime)
    if not plans:
        raise SystemExit(f"no 5m plan under {etf_root} (download the ETF bars first)")
    plan = json.loads(plans[-1].read_text(encoding="utf-8"))
    out = []
    for c in plan["chunks"]:
        mp = etf_root / "manifests" / "5m" / f"{c['chunk_id']}.json"
        if mp.exists():
            m = json.loads(mp.read_text(encoding="utf-8"))
            out.append(etf_root / m["files"]["parquet"]["path"])
    return plan, out


def daily_from_bars(files) -> Dict:
    """Per (symbol, day): regular-session close and volume -> context known before the open."""
    import pandas as pd
    rows = []
    for f in files:
        b = pd.read_parquet(f, columns=["symbol", "ts_utc", "close", "volume", "session"])
        b = b[b["session"] == "regular"]
        b = b.assign(day=b["ts_utc"].dt.tz_convert(NY).dt.date)
        g = b.sort_values("ts_utc").groupby(["symbol", "day"])
        rows.append(pd.DataFrame({"close": g["close"].last(), "volume": g["volume"].sum()}).reset_index())
    d = pd.concat(rows).drop_duplicates(["symbol", "day"]).sort_values(["symbol", "day"]).reset_index(drop=True)
    gs = d.groupby("symbol", sort=False)
    d["prev_close_adj"] = gs["close"].shift()
    lr = np.log(d["close"] / gs["close"].shift())
    d["adv20"] = gs["volume"].transform(lambda s: s.shift().rolling(20, min_periods=10).mean())
    d["d_vol20"] = lr.groupby(d["symbol"]).transform(lambda s: s.shift().rolling(20, min_periods=10).std())
    d["d_mom20"] = lr.groupby(d["symbol"]).transform(lambda s: s.shift().rolling(20, min_periods=10).sum())
    cols = ["prev_close_adj", "adv20", "d_vol20", "d_mom20"]
    return {(s, day): dict(zip(cols, v)) for s, day, *v in d[["symbol", "day"] + cols].itertuples(index=False, name=None)}


def breadth(root: Path):
    import pandas as pd
    d = root / "derived" / S.SAMPLES_DIR
    parts = []
    for f in sorted(d.glob("????-??-??.parquet")):
        q = pd.read_parquet(f, columns=["date", "tod_min", "ret_open", "dist_vwap", "rel_vol", "ret_30m"])
        g = q.groupby(["date", "tod_min"])
        parts.append(pd.DataFrame({
            "b_frac_up": g["ret_open"].apply(lambda s: float((s > 0).mean())),
            "b_frac_above_vwap": g["dist_vwap"].apply(lambda s: float((s > 0).mean())),
            "b_mean_relvol": g["rel_vol"].median(), "b_dispersion": g["ret_open"].std(),
            "b_mean_ret_open": g["ret_open"].mean(), "b_mean_ret_30m": g["ret_30m"].mean()}).reset_index())
    if not parts:
        raise SystemExit(f"no stock samples in {d} for breadth (run ml_data.pipeline.us_intraday_samples first)")
    b = pd.concat(parts, ignore_index=True)
    b["date"] = pd.to_datetime(b["date"])
    return b


def build_samples(root: Path, log: Callable[[str], None]):
    import pandas as pd
    etf_root = root / "etf"
    plan, files = _etf_chunks(etf_root)
    ctx = daily_from_bars(files)
    frames = []
    for f in files:
        bars = pd.read_parquet(f)
        s = S.samples_from_bars(bars, ctx, horizon_min=60, decisions=DECISIONS)
        if len(s):
            frames.append(s)
    df = pd.concat(frames, ignore_index=True)
    df["date"] = pd.to_datetime(df["date"])
    if df["date"].max() >= pd.Timestamp("2026-01-01"):
        raise SystemExit("ETF samples contain 2026+ rows: the holdout must stay sealed")
    first = df[df["tod_min"] == 30][["symbol", "date", "gap", "ret_open"]]
    first = first.assign(r_first30=((1 + first["gap"]) * (1 + first["ret_open"]) - 1).astype("float32"))
    df = df.merge(first[["symbol", "date", "r_first30"]], on=["symbol", "date"], how="left")
    codes = {s: i for i, s in enumerate(sorted(df["symbol"].unique()))}
    df["etf_code"] = df["symbol"].map(codes).astype("float32")
    b = breadth(root).sort_values("tod_min")
    df = df.sort_values("tod_min")
    df = pd.merge_asof(df, b, on="tod_min", by="date", direction="backward")
    df["cost_side"] = etf_cost(df["spread_est"].to_numpy(dtype=float)).astype("float32")
    log(f"[etf] {len(df):,} ETF samples, {df['symbol'].nunique()} ETFs, median cost/side "
        f"{np.nanmedian(df['cost_side']) * 1e4:.2f} bps (plan {plan['plan_sha256'][:12]})")
    return df.sort_values(["date", "tod_min", "symbol"]).reset_index(drop=True), codes


# ------------------------------------------------------------------------------------------------------ walk-forward

def default_reg(seed: int):
    from sklearn.ensemble import HistGradientBoostingRegressor
    return HistGradientBoostingRegressor(max_iter=200, learning_rate=0.05, max_leaf_nodes=15, min_samples_leaf=200,
                                         l2_regularization=1.0, early_stopping=False, random_state=seed)


def walk_forward(df, years, strategy: str, *, seed: int, factory=default_reg, log=print):
    import pandas as pd
    spec = STRATEGIES[strategy]
    d = df[df["tod_min"].isin(spec["rounds"])]
    if spec["symbols"]:
        d = d[d["symbol"].isin(spec["symbols"])]
    label, k = spec["label"], spec["k"]

    def fit_pred(tr, te):
        feats = [f for f in FEATURES if tr[f].nunique(dropna=True) > 1]
        tr = tr[tr[label].notna()]
        m = factory(seed)
        m.fit(tr[feats].to_numpy(np.float32), tr[label].clip(-0.05, 0.05).to_numpy(np.float32))
        te = te.copy()
        te["pred"] = m.predict(te[feats].to_numpy(np.float32))
        return te
    preds, folds = [], []
    for y in years:
        ys, ye, vs = (pd.Timestamp(year=v, month=1, day=1) for v in (y, y + 1, y - 1))
        inner, val, te = d[d["date"] < vs], d[(d["date"] >= vs) & (d["date"] < ys)], d[(d["date"] >= ys) & (d["date"] < ye)]
        if inner.empty or val.empty or te.empty:
            continue
        vp = fit_pred(inner, val)
        best_m, best = None, 0.0
        nd = max(vp["date"].nunique(), 1)
        for mg in V.MARGINS:
            daily, n = V.simulate(vp, label=label, rounds=spec["rounds"], margin=mg, k=k)
            if n / nd >= 0.2 and float(daily.mean()) > best:
                best_m, best = mg, float(daily.mean())
        tp = fit_pred(d[d["date"] < ys], te)
        tp["margin"] = np.inf if best_m is None else best_m
        preds.append(tp)
        folds.append({"test_year": y, "margin": best_m, "val_daily_bps": round(best * 1e4, 3)})
        log(f"[etf {strategy}] fold {y}: margin {best_m} (chosen on {y - 1})")
    return (pd.concat(preds, ignore_index=True) if preds else d.iloc[0:0]), folds


def score(pred, strategy: str, **kw):
    import pandas as pd
    spec = STRATEGIES[strategy]
    dl, n = [], 0
    for _, g in pred.groupby(pred["date"].dt.year):
        daily, m = V.simulate(g, label=spec["label"], rounds=spec["rounds"], margin=float(g["margin"].iloc[0]),
                              k=spec["k"], **kw)
        dl.append(daily)
        n += m
    return (pd.concat(dl).sort_index() if dl else pd.Series(dtype=float)), n


def baselines(pred, strategy: str, seed: int):
    spec = STRATEGIES[strategy]
    rng = np.random.default_rng(seed)
    cols = {"always_long": np.ones(len(pred)), "random": rng.choice([-1.0, 1.0], len(pred))}
    if strategy == "last30":
        cols["classic_first30_momentum"] = np.sign(pred["r_first30"].fillna(0)).to_numpy()
    else:
        cols["reversal_30m"] = -pred["ret_30m"].fillna(0).to_numpy()
        cols["momentum_since_open"] = pred["ret_open"].fillna(0).to_numpy()
    out = {}
    for name, v in cols.items():
        p = pred.assign(_b=v)
        out[name] = V.summarize(*V.simulate(p, label=spec["label"], rounds=spec["rounds"], margin=0.0, k=spec["k"],
                                            pred="_b"), k=spec["k"])
    return out


# ---------------------------------------------------------------------------------------------------------- report

def _pct(x):
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _md(rep: Dict[str, Any]) -> str:
    L = [f"# ETF intraday v1 ({rep['mode']}, run {rep['run_id']})", "",
         f"Test years {rep['test_years']}; entry next bar open on closed bars; cost/side max(1 bp, half spread + 0.5 bp); "
         f"pass bar t > {V.T_PASS}.", ""]
    if rep["mode"] == "confirm":
        L += [f"Confirm runs with different configs so far: {rep['confirm_configs_seen']} (1 = clean).", ""]
    for st, r in rep["strategies"].items():
        v = r["verdict"]
        L += [f"## {st}: {'PASS' if v['pass'] else 'FAIL'} (positive years {v['positive_years']}/{len(rep['test_years'])}, "
              f"t {r['model']['main'].get('tstat_daily', 0):.2f})", "",
              "| strategy | ann net | daily bps | t | Sharpe | max DD | trades/day | net bps/trade |", "|---|---|---|---|---|---|---|---|"]
        rows = [(f"model [{k}]", s) for k, s in r["model"].items()] + list(r["baselines"].items())
        for name, s in rows:
            if s:
                L.append(f"| {name} | {_pct(s['ann_return'])} | {s['daily_mean_bps']:.2f} | {s['tstat_daily']:.2f} | "
                         f"{s['sharpe']:.2f} | {_pct(s['max_drawdown'])} | {s['trades_per_day']:.2f} | {s['net_bps_per_trade']:.1f} |")
        L += ["", "| year | model net | no cost |", "|---|---|---|"]
        for y in rep["test_years"]:
            L.append(f"| {y} | {_pct(r['model']['main'].get('by_year', {}).get(y))} | "
                     f"{_pct(r['model']['no_cost'].get('by_year', {}).get(y))} |")
        L += ["", "Margins per fold: " + ", ".join(f"{f['test_year']}: {f['margin']}" for f in r["folds"]), ""]
    L += ["## Caveats", ""] + [f"- {c}" for c in rep["caveats"]]
    return "\n".join(L) + "\n"


def run(root: Path, *, mode: str, seed: int, mlflow_uri: Optional[str], out: TextIO) -> Dict[str, Any]:
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    t0 = time.time()
    df, codes = build_samples(root, log)
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "test_years": list(years), "strategies": {},
                           "etf_codes": codes}
    for st in STRATEGIES:
        pred, folds = walk_forward(df, years, st, seed=seed, log=log)
        if pred.empty:
            continue
        model = {var: V.summarize(*score(pred, st, **kw), k=STRATEGIES[st]["k"]) for var, kw in
                 (("main", {}), ("cost_x1.5", {"cost_mult": 1.5}), ("no_cost", {"cost_mult": 0.0}))}
        rep["strategies"][st] = {"model": model, "baselines": baselines(pred, st, seed), "folds": folds,
                                 "verdict": V.verdict(model["main"], years)}
    rep["config_hash"] = config_hash({"version": VERSION, "features": FEATURES, "strategies": STRATEGIES,
                                      "margins": V.MARGINS, "seed": seed, "reg": repr(default_reg(seed).get_params())})
    rep["run_id"] = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = root / "derived" / "models" / "etf_intraday_v1"
    if mode == "confirm":
        base.mkdir(parents=True, exist_ok=True)
        lp = base / "confirm_log.jsonl"
        with open(lp, "a", encoding="utf-8") as f:
            f.write(json.dumps({"run_id": rep["run_id"], "config_hash": rep["config_hash"]}) + "\n")
        rep["confirm_configs_seen"] = len({json.loads(x)["config_hash"] for x in lp.read_text(encoding="utf-8").splitlines() if x})
    rep["caveats"] = [
        "ETF previous closes are raw (from 5m bars): ex-dividend days carry a small artificial gap.",
        "Breadth comes from the prior-year top-500 stock universe (partial survivorship bias).",
        "Shorts assume ETF borrow at no fee (normally easy for these ETFs).",
        "Two strategies are tested, so the pass bar is t > 2.3.",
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
            mlflow.set_experiment("etf_intraday_v1")
            with mlflow.start_run(run_name=f"{mode}_{rep['run_id']}"):
                mlflow.log_params({"mode": mode, "config_hash": rep["config_hash"]})
                for st, r in rep["strategies"].items():
                    mlflow.log_param(f"{st}_verdict", "PASS" if r["verdict"]["pass"] else "FAIL")
                    for var, s in r["model"].items():
                        for key in ("ann_return", "tstat_daily", "daily_mean_bps", "trades_per_day"):
                            if s.get(key) is not None:
                                mlflow.log_metric(f"{st}_{var}_{key}".replace(".", "_"), float(s[key]))
                mlflow.log_artifact(str(od / "report.md"))
            log(f"[etf] logged to MLflow {mlflow_uri} (experiment etf_intraday_v1)")
        except Exception as exc:
            log(f"[etf] MLflow logging skipped: {type(exc).__name__}: {exc}")
    log(f"[etf] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.etf_intraday_v1", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--mlflow-uri", default=None)
    a = ap.parse_args(argv)
    rep = run(Path(a.root), mode=a.mode, seed=a.seed, mlflow_uri=a.mlflow_uri, out=out)
    out.write(_md(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
