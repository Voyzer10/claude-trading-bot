"""Intraday v1, stage 2: cross-sectional intraday model, walk-forward, out-of-sample report (paper research only).

    python -m ml_data.research.us_intraday_v1 --root E:\\trading-bot\\us_equity_store --mode dev
    python -m ml_data.research.us_intraday_v1 --root ... --mode confirm      # once, after development is frozen

Input: ``<root>/derived/intraday_samples_v1/*.parquet`` (``us_intraday_samples``) and the point-in-time membership
``<root>/universe/intraday_top500_v1.membership.json`` (year Y trades only names that were top-500 in Y-1).

Protocol (to keep the numbers honest):
* ``dev``: walk-forward test years 2019..2023, each trained only on earlier years. Iterate on this.
* ``confirm``: test years 2024 and 2025, trained on everything before each. Every confirm run is appended to
  ``confirm_log.jsonl`` with its config hash, and the report says how many different configs were confirmed
  (more than one means the 2024-25 numbers are no longer clean out-of-sample).
* 2026+ is never read (samples stop at 2025-12-31).

Strategy measured: at 10:00, 11:00, ..., 15:00 ET (non-overlapping 60-minute rounds), rank the universe by score,
go long the top K and short the bottom K at the next bar's open, exit after the horizon or at the session's last bar.
Long-short return per round = (mean top - mean bottom) / 2 minus round-trip cost; long-only = mean top minus cost,
compared with the equal-weight universe. No overnight positions.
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
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO

import numpy as np

from ..pipeline.us_intraday_samples import FEATURES_SYMBOL

VERSION = "us-intraday-v1-1.0.0"
CS_FEATURES = ["mkt_ret_open", "rel_ret_open", "cs_ret_open", "cs_ret_30m", "cs_dist_vwap", "cs_rel_vol", "cs_gap"]
FEATURES = FEATURES_SYMBOL + CS_FEATURES
ROUND_TIMES = (30, 90, 150, 210, 270, 330)          # 10:00, 11:00, ... 15:00 -> non-overlapping 60-minute holds
BASELINES = {"random": None, "intraday_momentum": "ret_open", "reversal_30m": "neg_ret_30m",
             "vwap_reversion": "neg_dist_vwap", "opening_range_breakout": "or_pos"}
DEV_YEARS = (2019, 2020, 2021, 2022, 2023)
CONFIRM_YEARS = (2024, 2025)


# ------------------------------------------------------------------------------------------------------------ data

def load_samples(root: Path, membership_path: Optional[Path] = None):
    import pandas as pd
    d = root / "derived" / "intraday_samples_v1"
    files = sorted(d.glob("????-??-??.parquet"))
    if not files:
        raise SystemExit(f"no samples in {d} (run ml_data.pipeline.us_intraday_samples first)")
    mp = membership_path or (root / "universe" / "intraday_top500_v1.membership.json")
    allowed = None
    if mp.exists():
        mem = json.loads(mp.read_text(encoding="utf-8"))["membership"]
        allowed = pd.DataFrame([(int(y), s) for y, v in mem.items() for s in v["symbols"]], columns=["_y", "symbol"])
    parts = []
    for f in files:                                    # filter per quarter so the full 20M+ rows never sit in memory
        q = pd.read_parquet(f, columns=["symbol", "date", "fwd"] + FEATURES_SYMBOL)
        q["date"] = pd.to_datetime(q["date"])
        if allowed is not None:
            q = q.assign(_y=q["date"].dt.year).merge(allowed, on=["_y", "symbol"], how="inner").drop(columns="_y")
        q["symbol"] = q["symbol"].astype("category")
        parts.append(q)
    df = pd.concat(parts, ignore_index=True)
    df["symbol"] = df["symbol"].astype(str)
    if df["date"].max() >= pd.Timestamp("2026-01-01"):
        raise SystemExit("samples contain 2026+ rows: the holdout must stay sealed")
    return df.reset_index(drop=True)


def add_cross_sectional(df):
    key = [df["date"], df["tod_min"]]
    g = df.groupby(key)
    df["mkt_ret_open"] = g["ret_open"].transform("mean").astype("float32")
    df["rel_ret_open"] = (df["ret_open"] - df["mkt_ret_open"]).astype("float32")
    for src, dst in (("ret_open", "cs_ret_open"), ("ret_30m", "cs_ret_30m"), ("dist_vwap", "cs_dist_vwap"),
                     ("rel_vol", "cs_rel_vol"), ("gap", "cs_gap")):
        df[dst] = g[src].rank(pct=True).astype("float32")
    df["neg_ret_30m"] = -df["ret_30m"]
    df["neg_dist_vwap"] = -df["dist_vwap"]
    df["fwd_excess"] = df["fwd"] - g["fwd"].transform("mean")
    df["target"] = df.groupby(key)["fwd_excess"].rank(pct=True).astype("float32")
    return df


# ------------------------------------------------------------------------------------------------------ walk-forward

def default_model(seed: int):
    from sklearn.ensemble import HistGradientBoostingRegressor
    return HistGradientBoostingRegressor(max_iter=300, learning_rate=0.05, max_leaf_nodes=63, min_samples_leaf=2000,
                                         l2_regularization=1.0, early_stopping=False, random_state=seed)


def walk_forward(df, years: Sequence[int], *, max_train_rows: int, seed: int,
                 model_factory: Callable[[int], Any] = default_model, log: Callable[[str], None] = print):
    import pandas as pd
    rng = np.random.default_rng(seed)
    preds, folds = [], []
    for y in years:
        start = pd.Timestamp(year=y, month=1, day=1)
        tr = df[df["date"] < start]
        te_mask = (df["date"] >= start) & (df["date"] < pd.Timestamp(year=y + 1, month=1, day=1))
        if tr.empty or not te_mask.any():
            continue
        if len(tr) > max_train_rows:
            tr = tr.iloc[np.sort(rng.choice(len(tr), max_train_rows, replace=False))]
        t0 = time.time()
        # a feature with no usable values in this training window (e.g. the daily-rank score, which only exists
        # from 2019 on) is left out of this fold instead of crashing the binning step
        feats = [f for f in FEATURES if tr[f].nunique(dropna=True) > 1]
        dropped = [f for f in FEATURES if f not in feats]
        m = model_factory(seed)
        m.fit(tr[feats].to_numpy(np.float32), tr["target"].to_numpy(np.float32))
        te = df.loc[te_mask].copy()
        te["score_model"] = m.predict(te[feats].to_numpy(np.float32))
        te["score_random"] = rng.random(len(te))
        preds.append(te)
        folds.append({"test_year": y, "train_rows": int(len(tr)), "train_end": str(tr["date"].max().date()),
                      "test_rows": int(te_mask.sum()), "fit_seconds": round(time.time() - t0, 1),
                      "features_dropped": dropped})
        log(f"[intraday] fold {y}: train {len(tr):,} rows (<= {tr['date'].max().date()}), test {int(te_mask.sum()):,}, "
            f"{time.time() - t0:.0f}s" + (f", features left out: {dropped}" if dropped else ""))
    return (pd.concat(preds, ignore_index=True) if preds else df.iloc[0:0]), folds


# --------------------------------------------------------------------------------------------------------- metrics

def evaluate(pred, score: str, *, k: int = 10, cost_bps: float = 3.0, cost_grid=(0.0, 3.0, 6.0)) -> Dict[str, Any]:
    import pandas as pd
    d = pred[pred[score].notna() & pred["fwd"].notna()]
    key = ["date", "tod_min"]
    rs = d.groupby(key)[score].rank()
    rt = d.groupby(key)["fwd_excess"].rank()
    tmp = d[key].assign(a=rs, b=rt)
    ic = tmp.groupby(key).apply(lambda x: x["a"].corr(x["b"]) if len(x) >= 30 else np.nan,
                                include_groups=False).dropna()
    res: Dict[str, Any] = {"score": score, "rank_ic_mean": float(ic.mean()) if len(ic) else None}
    if len(ic):
        daily_ic = ic.groupby(level="date").mean()
        res["rank_ic_tstat_daily"] = float(daily_ic.mean() / (daily_ic.std(ddof=1) / math.sqrt(len(daily_ic))))
        res["rank_ic_by_year"] = {int(y): round(float(v), 4) for y, v in daily_ic.groupby(daily_ic.index.year).mean().items()}
        res["rank_ic_by_time"] = {int(t): round(float(v), 4) for t, v in ic.groupby(level="tod_min").mean().items()}

    r = d[d["tod_min"].isin(ROUND_TIMES)]
    rows = []
    for (dt, tm), grp in r.groupby(key):
        if len(grp) < 4 * k:
            continue
        top = grp.nlargest(k, score)["fwd"].mean()
        bot = grp.nsmallest(k, score)["fwd"].mean()
        rows.append({"date": dt, "tod": tm, "top": top, "bot": bot, "uni": grp["fwd"].mean()})
    p = pd.DataFrame(rows)
    if p.empty:
        return res
    res["k"] = k
    res["rounds"] = int(len(p))
    res["gross_bps_per_round"] = {"long_short": float(((p["top"] - p["bot"]) / 2).mean() * 1e4),
                                  "long_only_minus_universe": float((p["top"] - p["uni"]).mean() * 1e4)}

    def stats(per_round, label):
        daily = per_round.groupby(p["date"]).sum()
        ann = float(np.exp(np.log1p(daily.clip(lower=-0.99)).sum() * 252 / len(daily)) - 1)
        sh = float(daily.mean() / daily.std(ddof=1) * math.sqrt(252)) if daily.std(ddof=1) > 0 else None
        eq = np.exp(np.log1p(daily.clip(lower=-0.99)).cumsum())
        dd = float((eq / eq.cummax() - 1).min())
        by_year = {int(y): round(float(np.exp(np.log1p(v.clip(lower=-0.99)).sum() * 252 / len(v)) - 1), 4)
                   for y, v in daily.groupby(daily.index.year)}
        return {"ann_return": ann, "sharpe": sh, "max_drawdown": dd, "hit_rate_days": float((daily > 0).mean()),
                "by_year": by_year}

    res["strategies"] = {}
    for c in cost_grid:
        cost = 2 * c / 1e4                                         # entry + exit, per unit of gross exposure
        ls = (p["top"] - p["bot"]) / 2 - cost
        lo = p["top"] - cost
        res["strategies"][f"cost_{c:g}bps"] = {"long_short": stats(ls, "ls"), "long_only": stats(lo, "lo")}
    res["benchmark_universe_long"] = stats(p["uni"], "uni")
    res["cost_bps_per_side_main"] = cost_bps
    return res


# ---------------------------------------------------------------------------------------------------------- report

def _pct(x):
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _md(rep: Dict[str, Any]) -> str:
    c = f"cost_{rep['cost_bps']:g}bps"
    L = [f"# Intraday v1 ({rep['mode']}, run {rep['run_id']})", "",
         f"Out-of-sample test years {rep['test_years']}; 60-minute rounds at 10:00-15:00 ET; K={rep['k']} per side; "
         f"main cost {rep['cost_bps']} bps per side; no overnight positions.", ""]
    if rep["mode"] == "confirm":
        L += [f"**Confirm runs with different configs so far: {rep['confirm_configs_seen']}** "
              "(1 = clean out-of-sample).", ""]
    L += ["| score | rank IC | IC t (daily) | gross L/S bps/round | L/S ann (net) | L/S Sharpe | L/S max DD | "
          "long-only ann (net) | universe ann |", "|---|---|---|---|---|---|---|---|---|"]
    for name, m in rep["results"].items():
        s = (m.get("strategies") or {}).get(c, {})
        ls, lo = s.get("long_short", {}), s.get("long_only", {})
        g = (m.get("gross_bps_per_round") or {}).get("long_short")
        L.append(f"| {name} | {m.get('rank_ic_mean', 0) or 0:.4f} | {m.get('rank_ic_tstat_daily') or 0:.2f} | "
                 f"{'n/a' if g is None else f'{g:.2f}'} | {_pct(ls.get('ann_return'))} | "
                 f"{'n/a' if ls.get('sharpe') is None else round(ls['sharpe'], 2)} | {_pct(ls.get('max_drawdown'))} | "
                 f"{_pct(lo.get('ann_return'))} | {_pct((m.get('benchmark_universe_long') or {}).get('ann_return'))} |")
    L += ["", "## Model long-short (net) by year and cost", "", "| year | 0 bps | 3 bps | 6 bps |", "|---|---|---|---|"]
    mm = rep["results"].get("model_hgb", {}).get("strategies", {})
    for y in rep["test_years"]:
        vals = [mm.get(f"cost_{x:g}bps", {}).get("long_short", {}).get("by_year", {}).get(y) for x in (0, 3, 6)]
        L.append(f"| {y} | " + " | ".join(_pct(v) for v in vals) + " |")
    L += ["", "## Rank IC by decision time (model)", "",
          ", ".join(f"{9 + (30 + int(t)) // 60}:{(30 + int(t)) % 60:02d} -> {v}"
                    for t, v in (rep["results"].get("model_hgb", {}).get("rank_ic_by_time") or {}).items()),
          "", "## Caveats", ""] + [f"- {x}" for x in rep["caveats"]]
    return "\n".join(L) + "\n"


def config_hash(cfg: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def run(root: Path, *, mode: str, k: int, cost_bps: float, max_train_rows: int, seed: int,
        mlflow_uri: Optional[str], out: TextIO) -> Dict[str, Any]:
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    t0 = time.time()
    df = add_cross_sectional(load_samples(root))
    log(f"[intraday] {len(df):,} samples in the point-in-time universe ({time.time() - t0:.0f}s)")
    years = DEV_YEARS if mode == "dev" else CONFIRM_YEARS
    cfg = {"version": VERSION, "features": FEATURES, "k": k, "cost_bps": cost_bps, "max_train_rows": max_train_rows,
           "seed": seed, "model": repr(default_model(seed).get_params())}
    pred, folds = walk_forward(df, years, max_train_rows=max_train_rows, seed=seed, log=log)
    if pred.empty:
        raise SystemExit("no out-of-sample predictions (are the 5m samples for these years built?)")
    results = {"model_hgb": evaluate(pred, "score_model", k=k, cost_bps=cost_bps)}
    for name, col in BASELINES.items():
        results[name] = evaluate(pred, "score_random" if col is None else col, k=k, cost_bps=cost_bps)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = root / "derived" / "models" / "us_intraday_v1"
    rep: Dict[str, Any] = {"version": VERSION, "mode": mode, "run_id": run_id, "test_years": list(years), "k": k,
                           "cost_bps": cost_bps, "config_hash": config_hash(cfg), "features": FEATURES,
                           "folds": folds, "results": results}
    if mode == "confirm":
        logp = base / "confirm_log.jsonl"
        base.mkdir(parents=True, exist_ok=True)
        with open(logp, "a", encoding="utf-8") as f:
            f.write(json.dumps({"run_id": run_id, "config_hash": rep["config_hash"]}) + "\n")
        seen = {json.loads(line)["config_hash"] for line in logp.read_text(encoding="utf-8").splitlines() if line}
        rep["confirm_configs_seen"] = len(seen)
    rep["caveats"] = [
        "Fills at the next 5m bar open with a flat per-side cost; real spreads widen at the open/close and for "
        "less liquid names. 3 bps per side is a moderate assumption for top-500 liquid US stocks.",
        "Short side assumes borrow is available at no fee; long-only numbers avoid that assumption.",
        "Universe: yearly top-500 by prior-year dollar volume from Alpaca's asset list (partial survivorship bias).",
        "Overlapping signals at 30-minute decision points are only used for IC; the P&L uses 60-minute "
        "non-overlapping rounds.",
    ]
    od = base / run_id
    od.mkdir(parents=True, exist_ok=True)
    (od / "report.json").write_text(json.dumps(rep, indent=2, default=str) + "\n", encoding="utf-8")
    (od / "report.md").write_text(_md(rep), encoding="utf-8")
    pred[["symbol", "date", "tod_min", "fwd", "fwd_excess", "score_model"]].to_parquet(
        od / "oos_predictions.parquet", compression="zstd")
    if mlflow_uri:
        _log_mlflow(rep, od, mlflow_uri, log)
    log(f"[intraday] report: {od / 'report.md'} ({time.time() - t0:.0f}s)")
    return rep


def _log_mlflow(rep: Dict[str, Any], od: Path, uri: str, log: Callable[[str], None]) -> None:
    try:
        from ..experiments.research_mlflow import get_mlflow
        mlflow = get_mlflow()
        mlflow.set_tracking_uri(uri)
        mlflow.set_experiment("us_intraday_v1")
        with mlflow.start_run(run_name=f"{rep['mode']}_{rep['run_id']}"):
            mlflow.log_params({"mode": rep["mode"], "k": rep["k"], "cost_bps": rep["cost_bps"],
                               "config_hash": rep["config_hash"], "test_years": ",".join(map(str, rep["test_years"]))})
            for name, m in rep["results"].items():
                if m.get("rank_ic_mean") is not None:
                    mlflow.log_metric(f"{name}_rank_ic", m["rank_ic_mean"])
                for y, v in (m.get("rank_ic_by_year") or {}).items():
                    mlflow.log_metric(f"{name}_rank_ic_by_year", v, step=int(y))
                for ck, s in (m.get("strategies") or {}).items():
                    for side in ("long_short", "long_only"):
                        st = s[side]
                        if st.get("ann_return") is not None:
                            mlflow.log_metric(f"{name}_{side}_{ck}_ann", st["ann_return"])
                        if st.get("sharpe") is not None:
                            mlflow.log_metric(f"{name}_{side}_{ck}_sharpe", st["sharpe"])
            mlflow.log_artifact(str(od / "report.md"))
        log(f"[intraday] logged to MLflow {uri} (experiment us_intraday_v1)")
    except Exception as exc:
        log(f"[intraday] MLflow logging skipped: {type(exc).__name__}: {exc}")


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.us_intraday_v1", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--mode", choices=("dev", "confirm"), default="dev")
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--cost-bps", type=float, default=3.0)
    ap.add_argument("--max-train-rows", type=int, default=3_000_000)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--mlflow-uri", default=None)
    a = ap.parse_args(argv)
    rep = run(Path(a.root), mode=a.mode, k=a.k, cost_bps=a.cost_bps, max_train_rows=a.max_train_rows, seed=a.seed,
              mlflow_uri=a.mlflow_uri, out=out)
    out.write(_md(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
