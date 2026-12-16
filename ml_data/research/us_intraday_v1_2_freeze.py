"""Freeze intraday v1.2 h60 for forward paper trading on the VPS (run once, on the machine that has the data).

    python -m ml_data.research.us_intraday_v1_2_freeze --root E:\\trading-bot\\us_equity_store

What it does (nothing here is tuned on 2024-2025, which stay sealed for a later confirm run):
1. margin: model trained on 2016-2022 event samples, margin picked on 2023 exactly as in the v1.2 dev walk-forward;
2. final model: trained on 2016-2023 event samples with the live feature set (``d_rank_prev`` is dropped because the
   VPS does not run the daily-rank model);
3. trading universe for the forward test: the top-500 names by 2025 median dollar volume (the point-in-time rule
   "trade in year Y what was top-500 in Y-1", applied to Y = 2026);
4. exports everything as plain JSON (trees, thresholds, feature order, cost and event rules) to
   ``ml_shadow/registry/event_h60_v1/model.json``, which the pure-Python scorer on the VPS reads (no sklearn there).

The export is checked before writing: the JSON scorer must reproduce sklearn's predictions on 20,000 rows.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO

import numpy as np

from ..pipeline.us_intraday_universe import select_universe
from . import us_intraday_v1_2 as V

MODEL_ID = "event_h60_v1"
LIVE_FEATURES = [f for f in V.FEATURES if f != "d_rank_prev"]
REGISTRY_DIR = Path(__file__).resolve().parents[2] / "ml_shadow" / "registry"


def export_hgb(model, features: Sequence[str]) -> Dict[str, Any]:
    trees = []
    for it in model._predictors:
        nodes = it[0].nodes
        if np.any(nodes["is_categorical"]):
            raise ValueError("categorical splits are not supported by the JSON scorer")
        trees.append({
            "feature": nodes["feature_idx"].astype(int).tolist(),
            "threshold": [float(x) for x in nodes["num_threshold"]],
            "missing_left": nodes["missing_go_to_left"].astype(int).tolist(),
            "left": nodes["left"].astype(int).tolist(),
            "right": nodes["right"].astype(int).tolist(),
            "leaf": nodes["is_leaf"].astype(int).tolist(),
            "value": [float(x) for x in nodes["value"]],
        })
    return {"type": "hgb_regressor_trees", "baseline": float(np.ravel(model._baseline_prediction)[0]),
            "features": list(features), "trees": trees}


def score_json(doc: Dict[str, Any], row: Sequence[float]) -> float:
    """Reference implementation (mirrors ml_shadow.event_h60.TreeEnsemble)."""
    out = doc["baseline"]
    for t in doc["trees"]:
        i = 0
        while not t["leaf"][i]:
            x = row[t["feature"][i]]
            if x is None or x != x:
                i = t["left"][i] if t["missing_left"][i] else t["right"][i]
            elif x <= t["threshold"][i]:
                i = t["left"][i]
            else:
                i = t["right"][i]
        out += t["value"][i]
    return out


def freeze(root: Path, *, out: TextIO, k: int = 10, seed: int = 7, max_train_rows: int = 2_000_000) -> Path:
    import pandas as pd
    log = lambda s: (out.write(s + "\n"), out.flush())  # noqa: E731
    V.FEATURES[:] = LIVE_FEATURES                                  # same pipeline, live feature set
    df = V.load_events(root)
    spec = V.STRATEGIES["h60"]
    d = df[df["tod_min"].isin(spec["rounds"])]
    rng = np.random.default_rng(seed)

    def sample(x):
        return x.iloc[np.sort(rng.choice(len(x), max_train_rows, replace=False))] if len(x) > max_train_rows else x
    inner, val = d[d["date"] < "2023-01-01"], d[(d["date"] >= "2023-01-01") & (d["date"] < "2024-01-01")]
    vp, _ = V._fit_predict(sample(inner), val, spec["label"], seed, V.default_reg)
    ndays = vp["date"].nunique()
    best_m, best = None, 0.0
    grid = []
    for mg in V.MARGINS:
        daily, n = V.simulate(vp, label=spec["label"], rounds=spec["rounds"], margin=mg, k=k)
        grid.append({"margin": mg, "val_daily_bps": round(float(daily.mean()) * 1e4, 3), "trades_per_day": round(n / ndays, 2)})
        if n / ndays >= 0.2 and float(daily.mean()) > best:
            best_m, best = mg, float(daily.mean())
    log(f"[freeze] margin grid on 2023: {grid}")
    if best_m is None:
        raise SystemExit("no margin is profitable on 2023: nothing to freeze (the forward test would never trade)")
    train = d[d["date"] < "2024-01-01"]
    tr = sample(train[train[spec["label"]].notna()])
    feats = [f for f in LIVE_FEATURES if tr[f].nunique(dropna=True) > 1]
    if feats != LIVE_FEATURES:
        raise SystemExit(f"unexpected constant features: {sorted(set(LIVE_FEATURES) - set(feats))}")
    m = V.default_reg(seed)
    m.fit(tr[feats].to_numpy(np.float32), tr[spec["label"]].clip(-V.LABEL_CLIP, V.LABEL_CLIP).to_numpy(np.float32))
    ens = export_hgb(m, feats)
    chk = train.sample(min(20_000, len(train)), random_state=seed)
    Xc = chk[feats].to_numpy(np.float32)
    ref = m.predict(Xc)
    mine = np.array([score_json(ens, [None if np.isnan(v) else float(v) for v in row]) for row in Xc])
    err = float(np.max(np.abs(ref - mine)))
    log(f"[freeze] JSON scorer vs sklearn max abs diff on {len(Xc):,} rows: {err:.2e}")
    if err > 1e-6:
        raise SystemExit("JSON export does not reproduce sklearn predictions; refusing to write")

    panel = pd.read_parquet(root / "derived" / "us_daily_panel_v1.parquet",
                            columns=["symbol", "date", "close", "volume", "instrument_hint", "etf_hint"])
    uni = select_universe(panel, 500)["by_year"][2025]
    doc = {
        "model_id": MODEL_ID, "display_name": "Intraday v1.2 event days h60 (frozen)", "schema_version": "1.0.0",
        "registered_as_production_model": False, "paper_only": True,
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "training": {"train_window": "2016-01-01..2023-12-31", "margin_validation_year": 2023,
                     "margin_grid": grid, "rows": int(len(tr)), "sealed": "2024-2025 not used; 2026+ never read",
                     "dev_report": "v1.2 dev walk-forward 2019-2023: FAIL (t 1.76 < 2.3); forward paper test only"},
        "strategy": {"rounds_min_after_open": list(spec["rounds"]), "horizon_min": 60, "k_per_side": k,
                     "margin": best_m, "label_clip": V.LABEL_CLIP,
                     "event": {"gap_abs_min": V.GAP_EVENT, "relvol_x_median_min": V.RELVOL_EVENT_MULT,
                               "decided_at_min_after_open": 30},
                     "cost": {"floor_bps": 1.5, "default_bps": 3.0, "slippage_bps": 1.0, "half_spread": True,
                              "spread_cap": 0.005}},
        "universe": {"rule": "top-500 common stocks by 2025 median daily dollar volume (close >= $5)",
                     "symbols": sorted(uni)},
        "model": ens,
    }
    body = json.dumps(doc, separators=(",", ":"), sort_keys=True)
    doc["sha256"] = hashlib.sha256(body.encode()).hexdigest()
    od = REGISTRY_DIR / MODEL_ID
    od.mkdir(parents=True, exist_ok=True)
    p = od / "model.json"
    p.write_text(json.dumps(doc, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    log(f"[freeze] wrote {p} ({p.stat().st_size / 1e6:.2f} MB), margin {best_m}, {len(uni)} symbols, "
        f"{len(ens['trees'])} trees")
    return p


def main(argv: Optional[Sequence[str]] = None, *, stdout: Optional[TextIO] = None) -> int:
    out = stdout or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m ml_data.research.us_intraday_v1_2_freeze", description=__doc__.split("\n")[0])
    ap.add_argument("--root", required=True)
    a = ap.parse_args(argv)
    freeze(Path(a.root), out=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
