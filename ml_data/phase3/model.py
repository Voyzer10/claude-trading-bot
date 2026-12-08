"""Walk-forward Logistic Regression meta-label model (train-only preprocessing, validation-only selection).

Folds are the accepted Phase 2 Full Universe windows (re-derived with ``phase2.folds.fold_windows`` and compared to the
recorded ones). Fold roles come from ``phase2.folds.assign`` on the labelled rows: a row is a training / validation
example only when its label was available before the next partition starts (purge), with the Phase 2 embargo gaps.
"""
from __future__ import annotations

import math
import warnings
from collections import Counter
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from sklearn.exceptions import ConvergenceWarning
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (accuracy_score, average_precision_score, balanced_accuracy_score, brier_score_loss,
                             confusion_matrix, f1_score, log_loss, precision_score, recall_score, roc_auc_score)
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from ..phase2 import folds as F
from ..phase2 import metrics as M
from ..phase2.spec import FoldProtocol
from . import spec as S


class ModelFitError(RuntimeError):
    """A fitted model is invalid (non-convergence, non-finite coefficients, out-of-range probability)."""


# ============================================================================================== folds
def verify_windows(recorded: Sequence[Mapping[str, Any]], anchor_utc: str) -> List[Dict[str, str]]:
    """Re-derive the Phase 2 windows from the recorded anchor and protocol; they must be identical."""
    derived = [w.to_dict() for w in F.fold_windows(datetime.fromisoformat(anchor_utc), FoldProtocol())]
    rec = [{k: w[k] for k in ("fold_index", "train_start", "train_end", "val_start", "val_end", "test_start", "test_end")}
           for w in recorded]
    if derived != rec:
        raise ValueError(f"fold windows differ from the accepted Phase 2 windows: {derived} != {rec}")
    return rec


def assign_roles(rows: Sequence[Mapping[str, Any]], windows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    recs = [{"candidate_id": r["candidate_id"], "decision_ts_utc": r["decision_timestamp"],
             "label_available_ts_utc": r["label_available_timestamp"]} for r in rows]
    fw = [F.FoldWindow(int(w["fold_index"]), *(datetime.fromisoformat(w[k]) for k in
                                               ("train_start", "train_end", "val_start", "val_end", "test_start", "test_end")))
          for w in windows]
    p = FoldProtocol()
    out = F.assign(recs, fw, p)["folds"]
    by_id = {r["candidate_id"]: r for r in recs}
    for f in out:
        f["leakage_problems"] = F.check_no_leakage(f, by_id, p.embargo)
        tr, va, te = (set(f["roles"][k]) for k in ("train", "val", "test"))
        if tr & va or tr & te or va & te:
            f["leakage_problems"].append("role overlap")
    return out


# ============================================================================================== sample gate
def class_counts(y: Sequence[int]) -> Dict[str, int]:
    c = Counter(int(v) for v in y)
    return {"rows": len(y), "take": c.get(1, 0), "skip": c.get(0, 0), "minority": min(c.get(1, 0), c.get(0, 0))}


def fold_sample_gate(tr: Dict[str, int], va: Dict[str, int], te: Dict[str, int], n_features: int) -> Dict[str, Any]:
    p = S.SAMPLE_POLICY
    fails = []
    if tr["rows"] < p["train_min_rows"]:
        fails.append(f"train rows {tr['rows']} < {p['train_min_rows']}")
    if tr["minority"] < p["train_min_per_class"]:
        fails.append(f"train minority {tr['minority']} < {p['train_min_per_class']}")
    if tr["minority"] < p["train_min_minority_per_feature"] * n_features:
        fails.append(f"train minority {tr['minority']} < {p['train_min_minority_per_feature']} x {n_features} features")
    if va["rows"] < p["val_min_rows"]:
        fails.append(f"validation rows {va['rows']} < {p['val_min_rows']}")
    if va["minority"] < p["val_min_per_class"]:
        fails.append(f"validation minority {va['minority']} < {p['val_min_per_class']}")
    test_cls_ok = te["minority"] >= p["test_min_per_class_for_classification_metrics"]
    return {"status": "SUFFICIENT" if not fails else "INSUFFICIENT_SAMPLE", "failures": fails,
            "test_rows_meaningful": te["rows"] >= p["test_min_rows"], "test_classification_metrics_applicable": test_cls_ok}


def dataset_sample_gate(y_all: Sequence[int], fold_gates: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    p = S.SAMPLE_POLICY
    cc = class_counts(y_all)
    passing = sum(1 for g in fold_gates if g["status"] == "SUFFICIENT")
    fails = []
    if cc["rows"] < p["dataset_min_rows"]:
        fails.append(f"dataset rows {cc['rows']} < {p['dataset_min_rows']}")
    if cc["minority"] < p["dataset_min_minority"]:
        fails.append(f"dataset minority {cc['minority']} < {p['dataset_min_minority']}")
    if passing < p["min_folds_passing"]:
        fails.append(f"only {passing} folds pass (< {p['min_folds_passing']})")
    return {"verdict": "PASS" if not fails else "BLOCKED — INSUFFICIENT RESOLVED TRAINING DATA", "failures": fails,
            "dataset": cc, "folds_passing": passing}


# ============================================================================================== model
def make_pipeline(C: float, class_weight: Optional[str]) -> Pipeline:
    return Pipeline([
        ("impute", SimpleImputer(strategy="median", keep_empty_features=True)),
        ("scale", StandardScaler()),
        ("lr", LogisticRegression(C=C, class_weight=class_weight, solver=S.SOLVER, max_iter=S.MAX_ITER,
                                  random_state=S.RANDOM_SEED)),
    ])


def fit(X: np.ndarray, y: np.ndarray, C: float, class_weight: Optional[str]) -> Pipeline:
    if len(set(int(v) for v in y)) < 2:
        raise ModelFitError("training data has one class")
    pipe = make_pipeline(C, class_weight)
    with warnings.catch_warnings():
        warnings.simplefilter("error", ConvergenceWarning)
        try:
            pipe.fit(X, y)
        except ConvergenceWarning as exc:
            raise ModelFitError(f"did not converge (C={C}, class_weight={class_weight}): {exc}") from exc
    lr = pipe.named_steps["lr"]
    if int(np.max(lr.n_iter_)) >= S.MAX_ITER:
        raise ModelFitError("iteration limit reached")
    if not (np.all(np.isfinite(lr.coef_)) and np.all(np.isfinite(lr.intercept_))):
        raise ModelFitError("non-finite coefficients")
    return pipe


def predict_proba(pipe: Pipeline, X: np.ndarray) -> np.ndarray:
    p = pipe.predict_proba(X)[:, list(pipe.named_steps["lr"].classes_).index(1)]
    if not (np.all(np.isfinite(p)) and np.all((p >= 0) & (p <= 1))):
        raise ModelFitError("probability outside [0, 1]")
    return p


def coefficients(pipe: Pipeline, names: Sequence[str]) -> Dict[str, Any]:
    lr, sc, im = pipe.named_steps["lr"], pipe.named_steps["scale"], pipe.named_steps["impute"]
    return {"feature_names": list(names), "coef_standardized": [float(v) for v in lr.coef_[0]],
            "intercept": float(lr.intercept_[0]), "scaler_mean": [float(v) for v in sc.mean_],
            "scaler_scale": [float(v) for v in sc.scale_], "imputer_median": [float(v) for v in im.statistics_],
            "n_iter": int(np.max(lr.n_iter_)), "C": float(lr.C), "class_weight": lr.class_weight}


# ============================================================================================== economics
def economics(trades: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Phase 2 metric definitions over a set of primary trade-ledger records (event-ordered drawdown)."""
    m = M.compute(trades)
    keep = ("executed_trades", "gross_r", "total_cost_r", "spread_cost_r", "slippage_cost_r", "net_r",
            "net_expectancy_r", "win_rate", "profit_factor", "max_drawdown_r", "profitable_trades", "losing_trades")
    return {k: m[k] for k in keep}


def _dec(x: Any) -> Decimal:
    return Decimal(str(x))


# ============================================================================================== selection
def select_model(Xtr, ytr, Xva, yva) -> Dict[str, Any]:
    """Step 1 of the pre-registered policy: lowest validation log loss among converged configurations."""
    grid = []
    for C in S.C_GRID:
        for cw in S.CLASS_WEIGHTS:
            rec: Dict[str, Any] = {"C": C, "class_weight": cw}
            try:
                pipe = fit(Xtr, ytr, C, cw)
                pva = predict_proba(pipe, Xva)
                rec.update(converged=True, val_log_loss=float(log_loss(yva, pva, labels=[0, 1])),
                           val_brier=float(brier_score_loss(yva, pva)), n_iter=int(np.max(pipe.named_steps["lr"].n_iter_)))
                rec["_pipe"], rec["_pva"] = pipe, pva
            except ModelFitError as exc:
                rec.update(converged=False, error=str(exc))
            grid.append(rec)
    ok = [g for g in grid if g["converged"]]
    if not ok:
        raise ModelFitError("no configuration converged")
    best = min(ok, key=lambda g: (g["val_log_loss"], g["C"], g["class_weight"] is not None))
    return {"grid": [{k: v for k, v in g.items() if not k.startswith("_")} for g in grid], "best": best}


def select_threshold(pva: np.ndarray, val_trades: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Step 2: validation-only threshold over the pre-registered grid."""
    n = len(val_trades)
    min_sel = max(S.SELECTION_POLICY["min_selected_abs"], math.ceil(S.SELECTION_POLICY["min_selected_frac"] * n))
    take_all = economics(val_trades)
    rows = []
    for t in S.THRESHOLD_GRID:
        sel = [tr for tr, p in zip(val_trades, pva) if p >= t]
        e = economics(sel)
        rows.append({"threshold": t, "selected": len(sel), "eligible": len(sel) >= min_sel, "val_net_r": e["net_r"],
                     "val_net_expectancy_r": e["net_expectancy_r"], "val_profit_factor": e["profit_factor"],
                     "val_max_drawdown_r": e["max_drawdown_r"], "coverage": (len(sel) / n) if n else None})
    elig = [r for r in rows if r["eligible"]]
    chosen, basis = S.BASELINE_THRESHOLD, "THRESHOLD_FALLBACK_0_50"
    if elig:
        best = max(elig, key=lambda r: (r["val_net_r"], r["threshold"]))
        ta_exp = take_all["net_expectancy_r"]
        if best["val_net_expectancy_r"] is not None and ta_exp is not None and best["val_net_expectancy_r"] > ta_exp:
            chosen, basis = best["threshold"], "VALIDATION_SELECTED"
    return {"min_selected": min_sel, "grid": rows, "validation_take_all": take_all, "chosen_threshold": chosen,
            "basis": basis}


# ============================================================================================== evaluation
def ece(y: np.ndarray, p: np.ndarray, bins: int = 10) -> Tuple[float, List[Dict[str, Any]]]:
    edges = np.linspace(0, 1, bins + 1)
    table, tot = [], 0.0
    for i in range(bins):
        m = (p >= edges[i]) & ((p < edges[i + 1]) if i < bins - 1 else (p <= edges[i + 1]))
        if m.sum():
            gap = abs(float(p[m].mean()) - float(y[m].mean()))
            tot += m.sum() / len(p) * gap
            table.append({"bin": [float(edges[i]), float(edges[i + 1])], "n": int(m.sum()),
                          "mean_p": float(p[m].mean()), "frac_take": float(y[m].mean())})
    return float(tot), table


def classification_metrics(y: np.ndarray, p: np.ndarray, thr: float) -> Dict[str, Any]:
    yhat = (p >= thr).astype(int)
    out: Dict[str, Any] = {"n": int(len(y)), "threshold": thr}
    tn, fp, fn, tp = confusion_matrix(y, yhat, labels=[0, 1]).ravel()
    out["confusion"] = {"tp": int(tp), "fp": int(fp), "tn": int(tn), "fn": int(fn)}
    out["accuracy"] = float(accuracy_score(y, yhat))
    two = len(set(int(v) for v in y)) == 2
    na = "NOT_APPLICABLE: one-class partition"
    out["precision"] = float(precision_score(y, yhat, zero_division=0)) if yhat.sum() else "NOT_APPLICABLE: no TAKE predictions"
    out["recall"] = float(recall_score(y, yhat, zero_division=0)) if y.sum() else na
    out["f1"] = float(f1_score(y, yhat, zero_division=0)) if (yhat.sum() and y.sum()) else "NOT_APPLICABLE: no TAKE predictions or labels"
    out["balanced_accuracy"] = float(balanced_accuracy_score(y, yhat)) if two else na
    out["roc_auc"] = float(roc_auc_score(y, p)) if two else na
    out["pr_auc"] = float(average_precision_score(y, p)) if two else na
    out["brier"] = float(brier_score_loss(y, p))
    out["log_loss"] = float(log_loss(y, p, labels=[0, 1]))
    out["ece_10_bins"], out["calibration_table"] = ece(y, p)
    out["mean_p"] = float(p.mean())
    out["base_rate"] = float(y.mean())
    return out
