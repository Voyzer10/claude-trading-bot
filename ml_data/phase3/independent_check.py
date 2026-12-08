"""Independent verification of the Phase 3 offline meta-label run.

Separate implementation: it does NOT use ``phase3.data`` / ``phase3.model`` / ``phase3.run`` functions. Labels, R
arithmetic and economics are recomputed with exact ``fractions.Fraction``; features with its own formulas; fold roles
with its own window logic; probabilities with a hand-written logistic function from the stored coefficients and
preprocessing statistics; selected folds are refitted from scratch for a deterministic-rerun check. MLflow is read
through its REST API on the loopback server.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

import joblib
import numpy as np
import pandas as pd

from . import spec as S

VERSION = "phase3-independent-model-audit-v1"
TOL_R = Fraction(1, 10 ** 24)
NY = ZoneInfo("America/New_York")
RERUN_FOLDS = (0, 5)
FAMILY = {"HAMMER_HANGING_MAN": "H", "INVERTED_HAMMER": "H", "SHOOTING_STAR": "H", "CLASSIC_DOJI": "D",
          "GRAVESTONE_DOJI": "D", "LONG_LEGGED_DOJI": "D", "DRAGONFLY_DOJI": "D", "MORNING_STAR": "S",
          "EVENING_STAR": "S", "ENGULFING": "E"}


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _gz(p: Path) -> List[Dict[str, Any]]:
    with gzip.open(p, "rt", encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def _t(x: str) -> datetime:
    return datetime.fromisoformat(x)


def _F(x: Any) -> Fraction:
    return Fraction(str(x))


# ============================================================================================== economics (Fraction)
def econ(trades: Sequence[Mapping[str, Any]]) -> Dict[str, Fraction]:
    ev = sorted(trades, key=lambda t: (t["label_available_ts_utc"], t["decision_ts_utc"], t["candidate_id"]))
    net = [_F(t["net_r"]) for t in ev]
    wins = sum((r for r in net if r > 0), Fraction(0))
    loss = sum((r for r in net if r < 0), Fraction(0))
    cum = peak = dd = Fraction(0)
    for r in net:
        cum += r
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    n = len(net)
    return {"executed_trades": n, "net_r": sum(net, Fraction(0)), "gross_r": sum((_F(t["gross_r"]) for t in ev), Fraction(0)),
            "total_cost_r": sum((_F(t["cost_r"]) for t in ev), Fraction(0)), "max_drawdown_r": dd,
            "net_expectancy_r": (sum(net, Fraction(0)) / n) if n else None, "profit_factor": (wins / -loss) if loss else None}


def _cmp_econ(name: str, local: Mapping[str, Any], mine: Mapping[str, Any], probs: List[str]) -> None:
    for k, v in mine.items():
        lv = local.get(k)
        if v is None or lv is None:
            if (v is None) != (lv is None):
                probs.append(f"{name}.{k}: local {lv} vs independent {v}")
            continue
        if k == "executed_trades":
            if int(lv) != v:
                probs.append(f"{name}.{k}: {lv} != {v}")
        elif abs(_F(lv) - v) > Fraction(1, 10 ** 20):
            probs.append(f"{name}.{k}: {lv} != {float(v)}")


# ============================================================================================== features (own formulas)
def feats(c: Mapping[str, Any]) -> List[float]:
    fs = c["feature_snapshot"]
    e, sl, tp = float(c["proposed_entry"]), float(c["stop_loss"]), float(c["take_profit"])
    rk = abs(e - sl)
    d = _t(c["decision_ts_utc"])
    mins = lambda k: (d - _t(fs[k])).total_seconds() / 60.0 if fs.get(k) else float("nan")  # noqa: E731
    ny = d.astimezone(NY)
    fam = FAMILY.get(fs.get("pattern_type"), "?")
    rc = fs.get("raw_counts") or {}
    return [math.log1p(float(fs["rr"])), math.log1p(rk / e * 10000), math.log1p(abs(tp - e) / e * 10000),
            math.log1p(e * 0.0004 / rk), float(fs["pools_active"]), float(fs["pools_total"]), float(rc["raw_patterns"]),
            float(rc["raw_sweeps"]), float(rc["setup_sweeps"]), math.log1p(max(mins("sweep_at"), 0.0)),
            math.log1p(max(mins("pattern_at"), 0.0)),
            math.log1p(max((float(fs["sweep_high"]) - float(fs["sweep_low"])) / e * 10000, 0.0)),
            float(ny.hour * 60 + ny.minute - 570), 1.0 if c["side"] == "long" else 0.0,
            1.0 if fam == "H" else 0.0, 1.0 if fam == "D" else 0.0, 1.0 if fam == "S" else 0.0]


def _sigmoid_probs(model: Any, X: np.ndarray) -> np.ndarray:
    med = model.named_steps["impute"].statistics_
    mu, sd = model.named_steps["scale"].mean_, model.named_steps["scale"].scale_
    w, b = model.named_steps["lr"].coef_[0], model.named_steps["lr"].intercept_[0]
    Xi = np.where(np.isnan(X), med, X)
    z = ((Xi - mu) / sd) @ w + b
    return 1.0 / (1.0 + np.exp(-z))


# ============================================================================================== MLflow REST
def _rest(endpoint: str, **params: str) -> Dict[str, Any]:
    url = f"http://127.0.0.1:5001/api/2.0/mlflow/{endpoint}?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=30) as r:  # noqa: S310 - loopback only
        return json.loads(r.read().decode())


def _run(run_id: str) -> Dict[str, Any]:
    r = _rest("runs/get", run_id=run_id)["run"]
    return {"status": r["info"]["status"], "metrics": {m["key"]: m["value"] for m in r["data"].get("metrics", [])},
            "params": {p["key"]: p["value"] for p in r["data"].get("params", [])},
            "tags": {t["key"]: t["value"] for t in r["data"].get("tags", [])}}


# ============================================================================================== audit
def audit(rdir: Path, *, parent_run_id: Optional[str], child_run_ids: Sequence[str], parent_open: bool,
          repo: Path = S.REPO, out_dir: Optional[Path] = None) -> Dict[str, Any]:
    out = out_dir or (repo / S.OUT_DIR)
    p2 = repo / S.P2_DIR
    checks: Dict[str, Any] = {}
    probs: List[str] = []

    def chk(name: str, ok: bool, detail: Any = None) -> None:
        checks[name] = {"pass": bool(ok), **({"detail": detail} if detail is not None else {})}
        if not ok:
            probs.append(f"{name}: {detail}")

    # 1 sources unchanged
    man_p = p2 / "manifests_v1/full_universe_simulation_manifest.json"
    man = json.loads(man_p.read_text(encoding="utf-8"))
    changed = [k for k, m in man["outputs"].items() if _sha(repo / m["path"]) != m["sha256"]]
    chk("01_phase2_sources_unchanged", _sha(man_p) == S.P2_SIM_MANIFEST_SHA256 and not changed, changed or None)
    chk("01b_cohort1_frozen_unchanged",
        all(_sha(repo / S.P2C1_FINAL_AUDIT / n) == h for n, h in S.COHORT1_FROZEN.items()))
    rel = json.loads((repo / "local_market_data/phase1_final_release_v1/release_manifest.json").read_text("utf-8"))
    chk("01c_phase1_release_unchanged", all(_sha(repo / "local_market_data/phase1_final_release_v1" / n) == h
                                            for n, h in rel["files_sha256"].items()))

    # load raw sources
    cand_dev, holdout_ids = {}, set()
    for c in _gz(p2 / "candidate_inventory_v1/candidates.jsonl.gz"):
        if c["partition"] == "DEVELOPMENT":
            cand_dev[c["candidate_id"]] = c
        else:
            holdout_ids.add(c["candidate_id"])
    ledger = _gz(p2 / "primary_simulation_v1/trade_ledger.jsonl.gz")
    led = {t["candidate_id"]: t for t in ledger}
    cf = {r["candidate_id"] for r in _gz(p2 / "counterfactual_v1/counterfactual_outcomes.jsonl.gz")}
    reg = json.loads((p2 / "primary_simulation_v1/candidate_quality_restrictions.json").read_text("utf-8"))
    quarantined = set(reg["quarantined_candidate_ids"])

    # 2-3 dataset rows and targets
    ds = pd.read_parquet(out / "dataset_v1/meta_label_dataset.parquet")
    dman = json.loads((out / "dataset_v1/meta_label_dataset_manifest.json").read_text("utf-8"))
    chk("02_dataset_hash_matches_manifest",
        _sha(out / "dataset_v1/meta_label_dataset.parquet") == dman["files"]["dataset_v1/meta_label_dataset.parquet"])
    expected: Dict[str, int] = {}
    arith_bad = []
    for t in ledger:
        cid = t["candidate_id"]
        sign = 1 if t["side"] == "long" else -1
        e, x, rk = _F(t["entry_price"]), _F(t["exit_price"]), _F(t["risk_per_share"])
        net = ((x - e) * sign - (e + x) * Fraction(2, 10000)) / rk
        if abs(net - _F(t["net_r"])) > TOL_R:
            arith_bad.append(cid)
        ok = (t["source"] == "SIMULATED_HISTORICAL_SCANNER_CANDIDATE" and cid in cand_dev and cid not in quarantined
              and cid not in cf and t["outcome_state"] in ("POSITIVE", "NEGATIVE", "TIMEOUT")
              and _t(t["decision_ts_utc"]) < _t(S.HOLDOUT_START_UTC) and not cand_dev[cid].get("unsupported_ca_in_window")
              and _t(t["decision_ts_utc"]) <= _t(t["entry_ts_utc"]) < _t(t["exit_ts_utc"]) <= _t(t["label_available_ts_utc"]))
        if ok:
            expected[cid] = 1 if _F(t["net_r"]) > 0 else 0
    got = dict(zip(ds["candidate_id"], ds["meta_label"].astype(int)))
    chk("03_net_r_reproduces_from_prices", not arith_bad, arith_bad[:5] or None)
    chk("03b_dataset_rows_and_targets", got == expected,
        {"dataset": len(got), "independent": len(expected),
         "label_diffs": sum(1 for k in expected if got.get(k) != expected[k])})
    chk("03c_net_r_copied_exactly", all(str(r.net_R) == led[r.candidate_id]["net_r"] for r in ds.itertuples()))
    ex = json.loads((out / "dataset_v1/label_exclusion_report.json").read_text("utf-8"))["excluded_primary_trades"]
    chk("04_exclusions_reconcile", len(ex) + len(got) == len(ledger) and not ({e["candidate_id"] for e in ex} & set(got)),
        {"excluded": len(ex), "rows": len(got), "ledger": len(ledger)})
    chk("05_no_counterfactual_in_dataset", not (set(got) & cf))
    chk("06_no_restricted_in_dataset", not (set(got) & quarantined) and S.JNJ_QUARANTINED_ID not in got)
    chk("07_no_holdout_in_dataset", not (set(got) & holdout_ids)
        and all(_t(x) < _t(S.HOLDOUT_START_UTC) for x in ds["label_available_timestamp"]))

    # 8 features + future data
    fm = pd.read_parquet(out / "features_v1/feature_matrix.parquet").set_index("candidate_id")
    names = list(S.FEATURE_NAMES)
    bad_f, fut = [], []
    for cid in got:
        mine = feats(cand_dev[cid])
        theirs = fm.loc[cid, names].to_numpy(dtype=float)
        if not np.allclose(mine, theirs, rtol=1e-12, atol=1e-12, equal_nan=True):
            bad_f.append(cid)
        c = cand_dev[cid]
        d = _t(c["decision_ts_utc"])
        rows_vis = int(c["source_5m"]["window_rows"])
        if any(c["feature_snapshot"].get(k) and _t(c["feature_snapshot"][k]) > d for k in ("sweep_at", "pattern_at")) \
                or any(int(p["formed_index"]) >= rows_vis for p in c["pools_snapshot_active"]) \
                or not c["source_5m"]["decision_bar"].endswith(c["decision_bar_start_utc"]) \
                or _t(c["decision_bar_start_utc"]) >= d:
            fut.append(cid)
    chk("08_features_independently_reproduced", not bad_f, bad_f[:5] or None)
    chk("08b_no_future_information_in_features", not fut, fut[:5] or None)
    chk("08c_no_prohibited_columns", not any(n in fm.columns for n in ("net_R", "gross_R", "meta_label", "exit_reason",
                                                                       "outcome_state", "symbol")))

    # 9-11 folds, purge, embargo, label availability
    fmem = json.loads((out / "sample_gate_v1/fold_membership.json").read_text("utf-8"))
    by = {r.candidate_id: r for r in ds.itertuples()}
    role_bad = []
    for w, f in zip(fmem["windows"], fmem["folds"]):
        mine = {"train": [], "val": [], "test": []}
        for cid, r in by.items():
            d, a = _t(r.decision_timestamp), _t(r.label_available_timestamp)
            if _t(w["train_start"]) <= d < _t(w["train_end"]) and a < _t(w["val_start"]):
                mine["train"].append(cid)
            elif _t(w["val_start"]) <= d < _t(w["val_end"]) and a < _t(w["test_start"]):
                mine["val"].append(cid)
            elif _t(w["test_start"]) <= d < _t(w["test_end"]):
                mine["test"].append(cid)
        for k in mine:
            if sorted(mine[k]) != sorted(f["roles"][k]):
                role_bad.append(f"fold {w['fold_index']} {k}")
        tr = [by[c] for c in f["roles"]["train"]]
        va = [by[c] for c in f["roles"]["val"]]
        te = [by[c] for c in f["roles"]["test"]]
        if tr and va and max(_t(r.decision_timestamp) for r in tr) + pd.Timedelta(days=1) > min(_t(r.decision_timestamp) for r in va):
            role_bad.append(f"fold {w['fold_index']} train/val embargo")
        if va and te and max(_t(r.decision_timestamp) for r in va) + pd.Timedelta(days=1) > min(_t(r.decision_timestamp) for r in te):
            role_bad.append(f"fold {w['fold_index']} val/test embargo")
        if set(f["roles"]["train"]) & set(f["roles"]["test"]) or set(f["roles"]["val"]) & set(f["roles"]["test"]):
            role_bad.append(f"fold {w['fold_index']} overlap")
    wf = json.loads((p2 / "walk_forward_v1/walk_forward_results.json").read_text("utf-8"))
    same_windows = [f["window"] for f in wf["folds"]] == fmem["windows"]
    chk("09_fold_windows_equal_phase2", same_windows)
    chk("10_chronology_purge_embargo_label_availability", not role_bad, role_bad or None)

    # 12-17 model artifacts, preprocessing, probabilities, thresholds, economics
    res = json.loads((rdir / "walk_forward_model_results.json").read_text("utf-8"))
    preds = pd.read_parquet(rdir / "model_predictions.parquet")
    X_of = lambda ids: fm.loc[list(ids), names].to_numpy(dtype=float)  # noqa: E731
    pp_bad, prob_bad, thr_bad, eco_probs, art_bad, rerun = [], [], [], [], [], {}
    trained = [f for f in res["folds"] if f["status"] == "TRAINED"]
    all_sel: List[Mapping[str, Any]] = []
    for f in res["folds"]:
        i = f["fold_index"]
        roles = fmem["folds"][i]["roles"]
        _cmp_econ(f"fold{i}.take_all_matched", f["test_take_all_matched"], econ([led[c] for c in roles["test"]]), eco_probs)
        if f["status"] != "TRAINED":
            continue
        fdir = rdir / "folds" / f"fold_{i}"
        vsel = json.loads((fdir / "validation_selection.json").read_text("utf-8"))
        if _sha(fdir / "model_artifact.joblib") != f["model_artifact_sha256"] or \
                _sha(fdir / "validation_selection.json") != f["validation_selection_sha256"]:
            art_bad.append(i)
        mdl = joblib.load(fdir / "model_artifact.joblib")
        Xtr = X_of(sorted(roles["train"]))
        med = np.nanmedian(Xtr, axis=0)
        Xi = np.where(np.isnan(Xtr), med, Xtr)
        if not (np.allclose(mdl.named_steps["impute"].statistics_, med) and
                np.allclose(mdl.named_steps["scale"].mean_, Xi.mean(axis=0)) and
                np.allclose(mdl.named_steps["scale"].scale_, np.where(Xi.std(axis=0) == 0, 1, Xi.std(axis=0)))):
            pp_bad.append(i)
        if int(mdl.named_steps["lr"].n_iter_.max()) >= S.MAX_ITER:
            pp_bad.append(f"{i} iteration limit")
        fp = preds[preds.fold_index == i]
        for role, ids in (("validation", roles["val"]), ("test", roles["test"])):
            sub = fp[fp.role == role].set_index("candidate_id")
            if sorted(sub.index) != sorted(ids):
                prob_bad.append(f"fold {i} {role} prediction ids")
                continue
            mine = _sigmoid_probs(mdl, X_of(list(sub.index)))
            if not np.allclose(mine, sub["p_take"].to_numpy(), rtol=0, atol=1e-10) or \
                    not ((sub["p_take"] >= 0) & (sub["p_take"] <= 1)).all():
                prob_bad.append(f"fold {i} {role} probabilities")
            if not ((sub["p_take"] >= f["threshold"]) == sub["model_take"]).all():
                prob_bad.append(f"fold {i} {role} take flags")
        # threshold chosen from validation only
        val = fp[fp.role == "validation"]
        val_tr = [led[c] for c in val.candidate_id]
        n = len(val_tr)
        min_sel = max(S.SELECTION_POLICY["min_selected_abs"], math.ceil(S.SELECTION_POLICY["min_selected_frac"] * n))
        ta = econ(val_tr)["net_expectancy_r"]
        best = None
        for t in S.THRESHOLD_GRID:
            s = [led[c] for c, p in zip(val.candidate_id, val.p_take) if p >= t]
            if len(s) >= min_sel:
                e = econ(s)
                if best is None or (e["net_r"], t) > (best[1], best[0]):
                    best = (t, e["net_r"], e["net_expectancy_r"])
        chosen = best[0] if (best and best[2] is not None and ta is not None and best[2] > ta) else S.BASELINE_THRESHOLD
        if chosen != f["threshold"] or vsel.get("test_rows_seen") != 0:
            thr_bad.append(f"fold {i}: independent {chosen} vs run {f['threshold']}")
        sel = [led[c] for c, k in zip(fp[fp.role == "test"].candidate_id, fp[fp.role == "test"].model_take) if k]
        all_sel += sel
        _cmp_econ(f"fold{i}.model_selected", f["test_model_selected"], econ(sel), eco_probs)
        if i in RERUN_FOLDS:
            o_tr = sorted(roles["train"], key=lambda c: (by[c].decision_timestamp, c))   # the run's row order
            o_va = sorted(roles["val"], key=lambda c: (by[c].decision_timestamp, c))
            rerun[str(i)] = _rerun(X_of(o_tr), np.array([by[c].meta_label for c in o_tr]), X_of(o_va),
                                   np.array([by[c].meta_label for c in o_va]), f["chosen"], mdl)
    agg = res["aggregate"]
    _cmp_econ("oos.model_selected", agg["oos_model_selected"], econ(all_sel), eco_probs)
    test_ids = list(preds[preds.role == "test"].candidate_id)
    _cmp_econ("oos.take_all_matched_trained", agg["oos_take_all_matched_trained_folds"], econ([led[c] for c in test_ids]),
              eco_probs)
    chk("12_model_artifact_hashes", not art_bad, art_bad or None)
    chk("13_preprocessing_fitted_on_train_only", not pp_bad, pp_bad or None)
    chk("14_prediction_alignment_and_probabilities", not prob_bad, prob_bad or None)
    chk("15_threshold_validation_only", not thr_bad, thr_bad or None)
    chk("16_economics_reproduce", not eco_probs, eco_probs[:8] or None)
    chk("17_deterministic_rerun", all(v["match"] for v in rerun.values()) and len(rerun) == len(
        [i for i in RERUN_FOLDS if any(f["fold_index"] == i for f in trained)]), rerun)
    chk("18_no_holdout_predictions", all(_t(x) < _t(S.HOLDOUT_START_UTC) for x in preds["decision_timestamp"])
        and not (set(preds.candidate_id) & holdout_ids))

    # 19 MLflow
    if parent_run_id:
        mf: List[str] = []
        try:
            par = _run(parent_run_id)
            if parent_open and par["status"] != "RUNNING":
                mf.append(f"parent status {par['status']}")
            pm = par["metrics"]
            for k, v in (("oos.model.net_r", agg["oos_model_selected"]["net_r"]),
                         ("oos.take_all_matched.net_r", agg["oos_take_all_matched_trained_folds"]["net_r"]),
                         ("dataset.rows", len(got)), ("folds_trained", len(trained))):
                if k not in pm or abs(pm[k] - float(v)) > 1e-9 * max(1.0, abs(float(v))):
                    mf.append(f"parent metric {k}={pm.get(k)} vs {v}")
            if len(child_run_ids) != 6:
                mf.append(f"{len(child_run_ids)} child runs")
            for cid_run, f in zip(child_run_ids, res["folds"]):
                ch = _run(cid_run)
                if ch["status"] != "FINISHED" or ch["tags"].get("tracking_status") != "COMPLETE" or \
                        ch["tags"].get("mlflow.parentRunId") != parent_run_id:
                    mf.append(f"child {cid_run} status/lineage")
                if abs(ch["metrics"].get("test.take_all.net_r", 1e9) - float(f["test_take_all_matched"]["net_r"])) > 1e-9:
                    mf.append(f"child {cid_run} take_all metric")
                if f["status"] == "TRAINED" and abs(ch["metrics"].get("test.model.net_r", 1e9)
                                                    - float(f["test_model_selected"]["net_r"])) > 1e-9:
                    mf.append(f"child {cid_run} model metric")
        except Exception as exc:  # noqa: BLE001
            mf.append(f"MLflow read failed: {exc}")
        chk("19_mlflow_lineage_and_metrics", not mf, mf or None)
    else:
        chk("19_mlflow_lineage_and_metrics", False, "no parent run id")
    return {"version": VERSION, "verdict": "PASS" if not probs else "FAIL", "checks": checks, "problems": probs,
            "checks_total": len(checks), "checks_passed": sum(1 for c in checks.values() if c["pass"]),
            "generated_utc": datetime.now().astimezone().isoformat(), "run_dir": rdir.as_posix()}


def _rerun(Xtr: np.ndarray, ytr: np.ndarray, Xva: np.ndarray, yva: np.ndarray, chosen: Mapping[str, Any],
           mdl: Any) -> Dict[str, Any]:
    """Refit the full configuration grid from scratch; the chosen configuration and its predictions must match."""
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import log_loss
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    scores = []
    for C in S.C_GRID:
        for cw in S.CLASS_WEIGHTS:
            p = make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler(),
                              LogisticRegression(C=C, class_weight=cw, solver="lbfgs", max_iter=S.MAX_ITER, random_state=0))
            p.fit(Xtr, ytr)
            pv = p.predict_proba(Xva)[:, 1]
            scores.append((log_loss(yva, pv, labels=[0, 1]), C, cw is not None, cw, p))
    best = min(scores, key=lambda s: s[:3])
    same_cfg = best[1] == chosen["C"] and best[3] == chosen["class_weight"]
    same_p = bool(np.allclose(best[4].predict_proba(Xva)[:, 1], mdl.predict_proba(Xva)[:, 1], rtol=0, atol=1e-9))
    return {"match": same_cfg and same_p, "independent_choice": {"C": best[1], "class_weight": best[3]},
            "predictions_identical": same_p}
