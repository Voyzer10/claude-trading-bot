"""Daily cross-sectional ranking model for US equities (research, paper only), walk-forward, out-of-sample report.

    python -m ml_data.research.us_daily_rank --root E:\\trading-bot\\us_equity_store [--mlflow-uri http://127.0.0.1:5001]

Input: ``<root>/derived/us_daily_panel_v1.parquet`` (``us_daily_panel``). Output: ``<root>/derived/models/us_daily_rank_v1/
<run_id>/`` with ``report.json``, ``report.md`` and the out-of-sample predictions.

Timing (no look-ahead):
* features use data up to and including the close of day t; ``tradable_v1`` already uses only day t-1 information;
* the trade is entered at the open of t+1 and exited at the close of t+H (H = 5 by default), total return via the
  split/dividend factor: ``fwd = (close_{t+H} * f_{t+H}) / (open_{t+1} * f_{t+1}) - 1`` inside one gap-free segment;
* walk-forward: for test year Y the model trains only on rows whose label window ends before the first session of Y
  (purge of H+1 sessions), test years 2019..2025; 2026+ is never read (the panel stops at 2025-12-31).

Target: cross-sectional percentile rank of ``fwd`` minus the day's median (robust to extreme moves).
Everything is compared against baselines on the same rows: random, 12-1 momentum, 5-day reversal.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

import numpy as np

MODEL_VERSION = "us-daily-rank-1.0.0"
HORIZON = 5
FEATURES = [
    "mom_5", "mom_20", "mom_60", "mom_120", "mom_252_skip21", "rev_1",
    "rel_mom_20", "rel_mom_60",
    "vol_20", "vol_60", "vol_ratio_20_60",
    "dist_high_252", "dist_low_252",
    "log_dv_20", "dv_ratio_5_60", "gap_open_1",
    "ret_skew_proxy_20",
]
BASELINES = {"random": None, "momentum_12_1": "mom_252_skip21", "reversal_5": "neg_mom_5"}


# ------------------------------------------------------------------------------------------------------------ data

def load_panel(path: Path):
    import pandas as pd
    cols = ["symbol", "date", "segment", "open", "close", "volume", "adj_factor", "ret_1d", "instrument_hint",
            "etf_hint", "tradable_v1"]
    df = pd.read_parquet(path, columns=cols)
    df = df[(df["instrument_hint"] == "common_or_fund") & ~df["etf_hint"]].drop(columns=["instrument_hint", "etf_hint"])
    ever = df.groupby("symbol")["tradable_v1"].transform("any")      # names never tradable never get a label
    df = df[ever]
    df["date"] = pd.to_datetime(df["date"])
    for c in ("open", "close", "adj_factor", "ret_1d"):
        df[c] = df[c].astype("float64")
    return df.sort_values(["symbol", "segment", "date"]).reset_index(drop=True)


def dedupe_symbols(df, *, min_shared_days: int = 20) -> Tuple[Any, List[Dict[str, Any]]]:
    """Two symbols with identical close AND volume on >= min_shared_days dates are one entity: keep the longer one."""
    t = df[df["volume"] > 0]
    d = t[t.duplicated(["date", "close", "volume"], keep=False)]
    if d.empty:
        return df, []
    pairs: Counter = Counter()
    for _, syms in d.groupby(["date", "close", "volume"])["symbol"]:
        s = sorted(set(syms))
        for i in range(len(s)):
            for j in range(i + 1, len(s)):
                pairs[(s[i], s[j])] += 1
    rows = df["symbol"].value_counts()
    drop, info = set(), []
    for (a, b), n in pairs.most_common():
        if n < min_shared_days or a in drop or b in drop:
            continue
        loser = a if rows.get(a, 0) < rows.get(b, 0) else b
        drop.add(loser)
        info.append({"pair": [a, b], "shared_days": int(n), "dropped": loser})
    return df[~df["symbol"].isin(drop)].reset_index(drop=True), info


# -------------------------------------------------------------------------------------------------------- features

def build_features(df, horizon: int = HORIZON):
    """Point-in-time features (data up to close t) and the forward label (open t+1 -> close t+horizon)."""
    import pandas as pd
    key = [df["symbol"], df["segment"]]
    g = df.groupby(key, sort=False)
    lr = np.log1p(df["ret_1d"].clip(lower=-0.99)).fillna(0.0)
    valid = df["ret_1d"].notna().astype(np.int32)
    cum = lr.groupby(key).cumsum()
    cnt = valid.groupby(key).cumsum()
    sq = (lr * lr).groupby(key).cumsum()

    def lagged(s, k):
        return s.groupby(key).shift(k)

    def window_sum(s, k, skip=0):
        end = lagged(s, skip) if skip else s
        return end - lagged(s, k)

    def complete(k, skip=0):
        return window_sum(cnt, k, skip) >= int(0.9 * (k - skip))

    out = pd.DataFrame(index=df.index)
    for k in (5, 20, 60, 120):
        out[f"mom_{k}"] = np.where(complete(k), window_sum(cum, k), np.nan)
    out["mom_252_skip21"] = np.where(complete(252, 21), window_sum(cum, 252, 21), np.nan)
    out["rev_1"] = -lr.where(df["ret_1d"].notna())
    for k in (20, 60):
        s1, s2 = window_sum(cum, k), window_sum(sq, k)
        var = (s2 - s1 * s1 / k) / (k - 1)
        out[f"vol_{k}"] = np.where(complete(k), np.sqrt(var.clip(lower=0)), np.nan)
    out["vol_ratio_20_60"] = out["vol_20"] / out["vol_60"]

    # equal-weight market (tradable names) log return per day -> relative momentum
    mkt = lr.where(df["tradable_v1"] & df["ret_1d"].notna()).groupby(df["date"]).mean().fillna(0.0)
    mcum = mkt.cumsum()
    mser = df["date"].map(mcum)
    for k in (20, 60):
        out[f"rel_mom_{k}"] = out[f"mom_{k}"] - (mser - lagged(mser, k))

    tri = cum   # log total-return index within the segment
    roll_max = tri.groupby(key).transform(lambda s: s.rolling(252, min_periods=60).max())
    roll_min = tri.groupby(key).transform(lambda s: s.rolling(252, min_periods=60).min())
    out["dist_high_252"] = tri - roll_max
    out["dist_low_252"] = tri - roll_min

    dv = (df["close"] * df["volume"]).astype("float64")
    dvc = dv.groupby(key).cumsum()
    dv20 = window_sum(dvc, 20) / 20
    dv5, dv60 = window_sum(dvc, 5) / 5, window_sum(dvc, 60) / 60
    out["log_dv_20"] = np.log1p(dv20)
    out["dv_ratio_5_60"] = np.log((dv5 + 1) / (dv60 + 1))
    prev_close = g["close"].shift()
    out["gap_open_1"] = np.log(df["open"] / prev_close)
    up = (lr > 0).astype(np.int32).groupby(key).cumsum()
    out["ret_skew_proxy_20"] = np.where(complete(20), window_sum(up, 20) / 20.0, np.nan)
    out["neg_mom_5"] = -out["mom_5"]

    f = df["adj_factor"].where(df["adj_factor"] > 0).fillna(1.0)
    entry = (df["open"] * f).groupby(key).shift(-1)
    exit_ = (df["close"] * f).groupby(key).shift(-horizon)
    out["fwd"] = exit_ / entry - 1
    out["fwd"] = out["fwd"].replace([np.inf, -np.inf], np.nan)
    for c in out.columns:
        if c != "fwd":
            out[c] = out[c].astype("float32")
    res = pd.concat([df[["symbol", "date", "tradable_v1"]], out], axis=1)
    res = res[res["tradable_v1"] & res["fwd"].notna()].drop(columns=["tradable_v1"])
    med = res.groupby("date")["fwd"].transform("median")
    res["fwd_excess"] = res["fwd"] - med
    res["target"] = res.groupby("date")["fwd_excess"].rank(pct=True).astype("float32")
    return res.reset_index(drop=True)


# ------------------------------------------------------------------------------------------------------ walk-forward

def default_model(seed: int):
    from sklearn.ensemble import HistGradientBoostingRegressor
    return HistGradientBoostingRegressor(max_iter=250, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=1000,
                                         l2_regularization=1.0, early_stopping=False, random_state=seed)


def walk_forward(feat, test_years: Sequence[int], *, horizon: int = HORIZON, max_train_rows: int = 2_000_000,
                 seed: int = 7, model_factory: Callable[[int], Any] = default_model,
                 log: Callable[[str], None] = print):
    import pandas as pd
    dates = np.sort(feat["date"].unique())
    preds = []
    fold_info = []
    rng = np.random.default_rng(seed)
    for y in test_years:
        test_start = pd.Timestamp(year=y, month=1, day=1)
        test_mask = (feat["date"] >= test_start) & (feat["date"] < pd.Timestamp(year=y + 1, month=1, day=1))
        before = dates[dates < np.datetime64(test_start)]
        if len(before) <= horizon + 1 or not test_mask.any():
            continue
        cutoff = before[-(horizon + 1)]           # label of the last training day ends before the test year
        tr = feat[feat["date"] < cutoff]
        if len(tr) > max_train_rows:
            tr = tr.iloc[np.sort(rng.choice(len(tr), max_train_rows, replace=False))]
        t0 = time.time()
        m = model_factory(seed)
        m.fit(tr[FEATURES].to_numpy(np.float32), tr["target"].to_numpy(np.float32))
        te = feat.loc[test_mask, ["symbol", "date", "fwd", "fwd_excess", "target"] + FEATURES + ["neg_mom_5"]].copy()
        te["score_model"] = m.predict(te[FEATURES].to_numpy(np.float32))
        te["score_random"] = rng.random(len(te))
        preds.append(te)
        fold_info.append({"test_year": y, "train_rows": int(len(tr)), "train_end": str(pd.Timestamp(cutoff).date()),
                          "test_rows": int(len(te)), "fit_seconds": round(time.time() - t0, 1)})
        log(f"[rank] fold {y}: train {len(tr):,} rows (< {pd.Timestamp(cutoff).date()}), test {len(te):,} rows, "
            f"{time.time() - t0:.0f}s")
    return (pd.concat(preds, ignore_index=True) if preds else feat.iloc[0:0]), fold_info


# --------------------------------------------------------------------------------------------------------- metrics

def _spearman_by_date(df, score: str, target: str = "fwd_excess"):
    r = df[["date", score, target]].dropna()
    rs = r.groupby("date")[score].rank()
    rt = r.groupby("date")[target].rank()
    tmp = r[["date"]].assign(a=rs, b=rt)
    return tmp.groupby("date").apply(lambda x: x["a"].corr(x["b"]) if len(x) >= 30 else np.nan,
                                     include_groups=False).dropna()


def evaluate(pred, score: str, *, horizon: int = HORIZON, top_n: int = 20, cost_bps: float = 10.0) -> Dict[str, Any]:
    import pandas as pd
    d = pred[pred[score].notna()]
    ic = _spearman_by_date(d, score)
    res: Dict[str, Any] = {"score": score}
    res["rank_ic_mean"] = float(ic.mean()) if len(ic) else None
    res["rank_ic_tstat_nonoverlap"] = None
    if len(ic) >= horizon * 4:
        sub = ic.iloc[::horizon]
        res["rank_ic_tstat_nonoverlap"] = float(sub.mean() / (sub.std(ddof=1) / math.sqrt(len(sub))))
    res["rank_ic_by_year"] = {int(y): round(float(v), 4) for y, v in ic.groupby(ic.index.year).mean().items()}

    # non-overlapping rebalances every `horizon` sessions
    all_dates = np.sort(d["date"].unique())
    reb = set(all_dates[::horizon])
    r = d[d["date"].isin(reb)]
    dec = r.groupby("date")[score].rank(pct=True)
    top = r[dec > 0.9].groupby("date")["fwd"].mean()
    bot = r[dec <= 0.1].groupby("date")["fwd"].mean()
    res["decile_spread_mean_5d"] = float((top - bot).mean()) if len(top) else None

    periods = []
    prev: set = set()
    for dt, grp in r.groupby("date"):
        pick = grp.nlargest(top_n, score)
        names = set(pick["symbol"])
        turnover = 1.0 if not prev else len(names - prev) / max(len(names), 1)
        gross = float(pick["fwd"].mean())
        bench = float(grp["fwd"].mean())
        cost = 2 * turnover * cost_bps / 1e4
        periods.append({"date": dt, "gross": gross, "net": gross - cost, "bench": bench, "turnover": turnover})
        prev = names
    p = pd.DataFrame(periods)
    ppy = 252 / horizon
    if len(p):
        def ann(x):
            return float(np.exp(np.log1p(x.clip(lower=-0.99)).sum() * ppy / len(x)) - 1)

        def sharpe(x):
            return float(x.mean() / x.std(ddof=1) * math.sqrt(ppy)) if x.std(ddof=1) > 0 else None
        res["top_n"] = top_n
        res["cost_bps_per_side"] = cost_bps
        res["portfolio"] = {
            "periods": int(len(p)), "ann_return_net": ann(p["net"]), "ann_return_gross": ann(p["gross"]),
            "ann_return_benchmark_eqw": ann(p["bench"]), "sharpe_net": sharpe(p["net"]),
            "sharpe_benchmark": sharpe(p["bench"]), "ann_excess_net_vs_bench": ann(p["net"]) - ann(p["bench"]),
            "avg_turnover": float(p["turnover"].mean()), "hit_rate_vs_bench": float((p["net"] > p["bench"]).mean()),
            "worst_period_net": float(p["net"].min()),
        }
        p["year"] = pd.to_datetime(p["date"]).dt.year
        res["portfolio_by_year"] = {int(y): {"net": round(ann(g["net"]), 4), "bench": round(ann(g["bench"]), 4)}
                                    for y, g in p.groupby("year")}
    return res


# ---------------------------------------------------------------------------------------------------------- report

def _md(report: Dict[str, Any]) -> str:
    L = [f"# US daily rank model {report['model_version']} (run {report['run_id']})", "",
         f"Out-of-sample only, walk-forward test years {report['test_years']}; horizon {report['horizon']} sessions; "
         f"entry next open; top-{report['top_n']} long-only, {report['cost_bps']} bps per side.", "",
         "| score | rank IC | IC t (non-overlap) | decile spread 5d | ann net | ann bench | Sharpe net | excess vs bench | turnover |",
         "|---|---|---|---|---|---|---|---|---|"]
    for name, m in report["results"].items():
        pf = m.get("portfolio", {})

        def f(x, pct=False):
            return "n/a" if x is None else (f"{x * 100:.2f}%" if pct else f"{x:.4f}")
        L.append(f"| {name} | {f(m['rank_ic_mean'])} | {f(m['rank_ic_tstat_nonoverlap'])} | "
                 f"{f(m['decile_spread_mean_5d'], True)} | {f(pf.get('ann_return_net'), True)} | "
                 f"{f(pf.get('ann_return_benchmark_eqw'), True)} | {f(pf.get('sharpe_net'))} | "
                 f"{f(pf.get('ann_excess_net_vs_bench'), True)} | {f(pf.get('avg_turnover'))} |")
    L += ["", "## Rank IC by year", "", "| year | " + " | ".join(report["results"]) + " |",
          "|---|" + "---|" * len(report["results"])]
    for y in report["test_years"]:
        L.append(f"| {y} | " + " | ".join(str(m["rank_ic_by_year"].get(y, m["rank_ic_by_year"].get(str(y), "n/a")))
                                          for m in report["results"].values()) + " |")
    L += ["", "## Caveats", ""] + [f"- {c}" for c in report["caveats"]]
    return "\n".join(L) + "\n"


def log_to_mlflow(report: Dict[str, Any], out_dir: Path, mlflow_uri: str, log: Callable[[str], None]) -> bool:
    """Log one finished report (params, OOS metrics per score, per-year IC, report files) as an MLflow run."""
    try:
        from ..experiments.research_mlflow import get_mlflow
        mlflow = get_mlflow()
        mlflow.set_tracking_uri(mlflow_uri)
        mlflow.set_experiment("us_daily_rank_v1")
        with mlflow.start_run(run_name=report["run_id"]):
            mlflow.log_params({"horizon": report["horizon"], "top_n": report["top_n"], "cost_bps": report["cost_bps"],
                               "model_version": report["model_version"],
                               "test_years": ",".join(map(str, report["test_years"])),
                               "n_features": len(report["features"]),
                               "duplicates_dropped": len(report.get("duplicates_dropped", []))})
            for name, m in report["results"].items():
                if m.get("rank_ic_mean") is not None:
                    mlflow.log_metric(f"{name}_rank_ic", m["rank_ic_mean"])
                if m.get("rank_ic_tstat_nonoverlap") is not None:
                    mlflow.log_metric(f"{name}_rank_ic_t", m["rank_ic_tstat_nonoverlap"])
                if m.get("decile_spread_mean_5d") is not None:
                    mlflow.log_metric(f"{name}_decile_spread_5d", m["decile_spread_mean_5d"])
                for k, v in (m.get("portfolio") or {}).items():
                    if isinstance(v, (int, float)) and v is not None:
                        mlflow.log_metric(f"{name}_{k}", float(v))
                for y, v in (m.get("rank_ic_by_year") or {}).items():
                    mlflow.log_metric(f"{name}_rank_ic_by_year", float(v), step=int(y))
                for y, v in (m.get("portfolio_by_year") or {}).items():
                    mlflow.log_metric(f"{name}_ann_net_by_year", float(v["net"]), step=int(y))
                    mlflow.log_metric(f"benchmark_ann_by_year", float(v["bench"]), step=int(y))
            for f in ("report.md", "report.json"):
                if (out_dir / f).exists():
                    mlflow.log_artifact(str(out_dir / f))
        log(f"[rank] logged to MLflow {mlflow_uri} (experiment us_daily_rank_v1, run {report['run_id']})")
        return True
    except Exception as exc:  # MLflow is optional; the report on disk is the record
        log(f"[rank] MLflow logging skipped: {type(exc).__name__}: {exc}")
        return False


def run(root: Path, *, test_years: Sequence[int], horizon: int, top_n: int, cost_bps: float, max_train_rows: int,
        seed: int, mlflow_uri: Optional[str], out: TextIO) -> Dict[str, Any]:
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    panel = root / "derived" / "us_daily_panel_v1.parquet"
    if not panel.is_file():
        raise SystemExit(f"panel not found: {panel} (run ml_data.pipeline.us_daily_panel first)")
    t0 = time.time()
    df = load_panel(panel)
    if df["date"].max() >= np.datetime64("2026-01-01"):
        raise SystemExit("panel contains 2026+ rows: the holdout must stay sealed")
    log(f"[rank] loaded {len(df):,} rows ({time.time() - t0:.0f}s)")
    df, dups = dedupe_symbols(df)
    log(f"[rank] duplicate entities dropped: {[d['dropped'] for d in dups]}")
    feat = build_features(df, horizon)
    del df
    log(f"[rank] features: {len(feat):,} tradable rows with labels ({time.time() - t0:.0f}s)")
    pred, folds = walk_forward(feat, test_years, horizon=horizon, max_train_rows=max_train_rows, seed=seed, log=log)
    if pred.empty:
        raise SystemExit("no out-of-sample predictions (check test years)")
    results = {"model_hgb": evaluate(pred, "score_model", horizon=horizon, top_n=top_n, cost_bps=cost_bps)}
    for name, col in BASELINES.items():
        results[name] = evaluate(pred, "score_random" if col is None else col, horizon=horizon, top_n=top_n,
                                 cost_bps=cost_bps)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = {
        "model_version": MODEL_VERSION, "run_id": run_id, "horizon": horizon, "top_n": top_n, "cost_bps": cost_bps,
        "test_years": list(test_years), "features": FEATURES, "folds": folds, "duplicates_dropped": dups,
        "results": results,
        "caveats": [
            "Survivorship: the universe misses many names delisted before Alpaca's inactive list; early years are "
            "optimistic. Treat 2019-2025 as the evaluation window and still discount it.",
            "Portfolio returns use raw forward returns (no clipping) and equal-weight entries at the next open; no "
            "slippage beyond the flat per-side cost, no borrow, no capacity limits.",
            "Overlapping 5-day labels: only the non-overlapping IC t-stat and every-5th-session portfolio are honest "
            "significance measures.",
            "Sector / fundamentals are not used (not in the data).",
        ],
    }
    out_dir = root / "derived" / "models" / "us_daily_rank_v1" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    (out_dir / "report.md").write_text(_md(report), encoding="utf-8")
    pred[["symbol", "date", "fwd", "fwd_excess", "score_model", "score_random"]].to_parquet(
        out_dir / "oos_predictions.parquet", compression="zstd")
    if mlflow_uri:
        log_to_mlflow(report, out_dir, mlflow_uri, log)
    log(f"[rank] report: {out_dir / 'report.md'} ({time.time() - t0:.0f}s total)")
    return report


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.us_daily_rank", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--test-years", default="2019-2025")
    ap.add_argument("--horizon", type=int, default=HORIZON)
    ap.add_argument("--top-n", type=int, default=20)
    ap.add_argument("--cost-bps", type=float, default=10.0)
    ap.add_argument("--max-train-rows", type=int, default=2_000_000)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--mlflow-uri", default=None)
    ap.add_argument("--log-report", default=None,
                    help="only log an existing run folder (with report.json) to --mlflow-uri; no training")
    a = ap.parse_args(argv)
    if a.log_report:
        d = Path(a.log_report)
        if not a.mlflow_uri:
            raise SystemExit("--log-report needs --mlflow-uri")
        report = json.loads((d / "report.json").read_text(encoding="utf-8"))
        ok = log_to_mlflow(report, d, a.mlflow_uri, lambda s: (out.write(s + "\n"), out.flush()))
        out.write(_md(report))
        return 0 if ok else 1
    lo, _, hi = a.test_years.partition("-")
    years = list(range(int(lo), int(hi or lo) + 1))
    if max(years) > 2025:
        raise SystemExit("test years must be <= 2025 (2026+ holdout is sealed)")
    report = run(Path(a.root), test_years=years, horizon=a.horizon, top_n=a.top_n, cost_bps=a.cost_bps,
                 max_train_rows=a.max_train_rows, seed=a.seed, mlflow_uri=a.mlflow_uri, out=out)
    out.write(_md(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
