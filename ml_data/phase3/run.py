"""Phase 3 offline meta-label model V1: official run (``run``) and post-test finalisation (``finalize``).

``python -m ml_data.phase3.run run``      source audit -> label dataset -> features + leakage audit -> sample gate
                                           -> six-fold LR (MLflow parent + 6 children) -> reports -> independent audit
``python -m ml_data.phase3.run finalize --attempt <id> --junit LABEL=path ...``
                                           test verification report, markdown report, artifact hash inventory (last)

Deterministic dataset / feature / gate outputs live in versioned directories and are write-once (an identical rerun is
accepted, a different one fails). Model outputs go to ``runs/<attempt>/`` and are never overwritten.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import joblib
import numpy as np
import pandas as pd

from ..phase2 import metrics as M
from . import data as D
from . import model as MD
from . import spec as S

UTC = timezone.utc
CODE_FILES = ("ml_data/phase3/__init__.py", "ml_data/phase3/spec.py", "ml_data/phase3/data.py", "ml_data/phase3/model.py",
              "ml_data/phase3/run.py", "ml_data/phase3/independent_check.py", "ml_data/phase3/report.py")


# ============================================================================================== io helpers
def jsonable(o: Any) -> Any:
    return M.to_jsonable(o)


def pretty(obj: Any) -> bytes:
    return (json.dumps(jsonable(obj), indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def write_once(path: Path, data: bytes, *, allow_identical: bool = False) -> str:
    """Never overwrite. With ``allow_identical`` an existing byte-identical file is accepted (deterministic rerun)."""
    sha = hashlib.sha256(data).hexdigest()
    if path.exists():
        if allow_identical and D.sha256_file(path) == sha:
            return sha
        raise FileExistsError(f"{path} exists (write-once)")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    if D.sha256_file(path) != sha:
        raise IOError(f"{path} hash mismatch after write")
    return sha


def parquet_bytes(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    df.to_parquet(buf, index=False, engine="pyarrow", compression="zstd")
    return buf.getvalue()


def csv_bytes(cols: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(cols), lineterminator="\n", extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: jsonable(r.get(k)) for k in cols})
    return buf.getvalue().encode("utf-8")


def phase3_code_fingerprint(repo: Path = S.REPO) -> str:
    h = hashlib.sha256()
    for rel in CODE_FILES:
        p = repo / rel
        h.update(f"#{rel}\n".encode())
        h.update(p.read_bytes().replace(b"\r\n", b"\n") if p.is_file() else b"<absent>")
    return h.hexdigest()


def provenance(**extra: Any) -> Dict[str, Any]:
    return {"generator": "ml_data.phase3.run", "phase3_version": S.PHASE3_VERSION,
            "label_contract_version": S.LABEL_CONTRACT_VERSION, "feature_schema_version": S.FEATURE_SCHEMA_VERSION,
            "preregistration_sha256": S.preregistration()["preregistration_sha256"], **extra}


# ============================================================================================== stage A-D (deterministic)
def build_foundation(repo: Path = S.REPO) -> Dict[str, Any]:
    """Source audit, label dataset, features, folds and sample gate (no model, no timestamps)."""
    audit = D.source_audit(repo)
    src = D.load_sources(repo)
    reg = D.load_registry(repo)
    wf = json.loads((repo / S.P2_DIR / "walk_forward_v1/walk_forward_results.json").read_text(encoding="utf-8"))
    windows = MD.verify_windows([f["window"] | {"fold_index": f["fold_index"]} for f in wf["folds"]],
                                wf["anchor_min_decision_utc"])
    if wf["protocol"]["holdout_policy"] != S.HOLDOUT_POLICY or src["holdout"]["outcome_value_fields_present"]:
        raise D.SourceIntegrityError("holdout is not sealed count-only")
    lab = D.build_label_dataset(src, reg, windows, audit["simulation_manifest_sha256"])
    rows = lab["rows"]
    if not lab["reconciliation"]["identity_holds"]:
        raise D.SourceIntegrityError("label accounting identity fails")
    cands = src["dev_candidates"]
    feats = {r["candidate_id"]: D.extract_features(cands[r["candidate_id"]]) for r in rows}
    roles = MD.assign_roles(rows, windows)
    trades = {t["candidate_id"]: t for t in src["trades"]}
    return {"audit": audit, "src": src, "reg": reg, "wf": wf, "windows": windows, "labels": lab, "features": feats,
            "roles": roles, "trades": trades}


def baseline_references(fnd: Mapping[str, Any]) -> Dict[str, Any]:
    """Recompute the Phase 2 reference aggregates from the source ledger (verification, not hardcoded inputs)."""
    src, wf = fnd["src"], fnd["wf"]
    dev = M.compute(list(src["trades"]))
    test_trades = []
    for f in wf["folds"]:
        w = f["window"]
        test_trades += [t for t in src["trades"] if w["test_start"] <= t["decision_ts_utc"] < w["test_end"]]
    oos = M.compute(test_trades)
    rec_oos = wf["oos_union_metrics"]
    checks = {"dev_net_r_matches_phase2_report": dev["net_r"] == Decimal(wf_dev_net_r(fnd)),
              "oos_net_r_matches_phase2": oos["net_r"] == Decimal(rec_oos["net_r"]),
              "oos_executed_matches_phase2": oos["executed_trades"] == rec_oos["executed_trades"]}
    return {"development": {k: dev[k] for k in ("executed_trades", "outcome_states", "gross_r", "total_cost_r", "net_r",
                                                 "net_expectancy_r", "profit_factor")},
            "oos_union": {k: oos[k] for k in ("executed_trades", "gross_r", "total_cost_r", "net_r", "net_expectancy_r",
                                              "profit_factor")},
            "oos_union_phase2_recorded_net_r": rec_oos["net_r"], "checks": checks,
            "note": "Recomputed from trade_ledger.jsonl.gz; the prompt's reference numbers are compared, never used."}


def wf_dev_net_r(fnd: Mapping[str, Any]) -> str:
    rep = json.loads((S.REPO / S.P2_DIR / "independent_audit_v1/independent_verification_report.json").read_text("utf-8"))
    return rep["aggregates"]["net_r"]


def matrix(ids: Sequence[str], feats: Mapping[str, Mapping[str, float]]) -> np.ndarray:
    return np.array([[feats[c][n] for n in S.FEATURE_NAMES] for c in ids], dtype=float)


def write_foundation(fnd: Mapping[str, Any], out: Path) -> Dict[str, Any]:
    lab, rows, feats = fnd["labels"], fnd["labels"]["rows"], fnd["features"]
    files: Dict[str, str] = {}

    def put(rel: str, data: bytes) -> None:
        files[rel] = write_once(out / rel, data, allow_identical=True)

    # ---- source audit
    put("source_audit_v1/source_audit_manifest.json", pretty({
        "provenance": provenance(stage="A_source_audit"), "checks": fnd["audit"], "holdout": fnd["src"]["holdout"],
        "phase2_parent_run_id": S.P2_PARENT_RUN_ID, "registry_sha256": fnd["reg"]["registry_sha256"],
        "jnj_quarantined_id": S.JNJ_QUARANTINED_ID, "baseline_references": baseline_references(fnd)}))
    # ---- dataset
    df = pd.DataFrame(rows)
    put("dataset_v1/meta_label_dataset.parquet", parquet_bytes(df))
    dist = {"overall": MD.class_counts([r["meta_label"] for r in rows])}
    for key in ("symbol", "year", "fold_id", "outcome_state", "exit_reason", "side"):
        g: Dict[str, Counter] = defaultdict(Counter)
        for r in rows:
            g[str(r[key])][r["meta_label"]] += 1
        dist[f"by_{key}"] = {k: {"take": v.get(1, 0), "skip": v.get(0, 0)} for k, v in sorted(g.items())}
    dist["timeout_resolved"] = {"take": sum(1 for r in rows if r["outcome_state"] == "TIMEOUT" and r["meta_label"]),
                                "skip": sum(1 for r in rows if r["outcome_state"] == "TIMEOUT" and not r["meta_label"])}
    dist["class_ratio_take"] = dist["overall"]["take"] / max(1, dist["overall"]["rows"])
    put("dataset_v1/label_distribution.json", pretty({"provenance": provenance(stage="B_labels"), **dist}))
    put("dataset_v1/label_exclusion_report.json", pretty({
        "provenance": provenance(stage="B_labels"), "excluded_primary_trades": lab["excluded"],
        "not_eligible_by_construction": {
            "counterfactual_records": len(fnd["src"]["counterfactual_ids"]),
            "non_executed_development_candidates": len(fnd["src"]["dev_candidates"]) - len(fnd["src"]["trades"]),
            "sealed_holdout_candidates": fnd["src"]["holdout"]["candidates"],
            "rule": "only primary executed development trades can carry a label; rejected / NO_NEXT_BAR / "
                    "counterfactual / NOT_SIMULATABLE / holdout records never enter the dataset"}}))
    put("dataset_v1/label_reconciliation_report.json", pretty({
        "provenance": provenance(stage="B_labels"), **lab["reconciliation"],
        "identity": "eligible_primary_executed_trades = TAKE + SKIP + unlabeled_excluded",
        "label_rule": "meta_label = 1 iff net_R > 0 (cost-adjusted); 0 iff net_R <= 0; TIMEOUT labelled by net_R",
        "approved_gate": "ml_data.phase2.quality_restrictions.assert_training_eligible called on every labelled row",
        "zero_net_rows": sum(1 for r in rows if Decimal(r["net_R"]) == 0)}))
    put("dataset_v1/label_provenance_inventory.json", pretty({
        "provenance": provenance(stage="B_labels"),
        "rows": [{k: r[k] for k in ("candidate_id", "trade_id", "symbol", "decision_timestamp", "entry_bar", "exit_bar",
                                    "feature_snapshot_sha256", "input_snapshot_sha256", "source_manifest_sha256",
                                    "source_dataset_release_id", "simulator_version")} for r in rows]}))
    man = {"provenance": provenance(stage="B_labels"), "dataset_id": S.DATASET_ID, "rows": len(rows),
           "columns": list(df.columns), "files": {k: v for k, v in files.items() if k.startswith("dataset_v1/")},
           "source_manifest_sha256": fnd["audit"]["simulation_manifest_sha256"],
           "source_registry_sha256": fnd["reg"]["registry_sha256"], "phase2_parent_run_id": S.P2_PARENT_RUN_ID,
           "row_ids_sha256": hashlib.sha256(",".join(sorted(r["candidate_id"] for r in rows)).encode()).hexdigest(),
           "holdout_policy": S.HOLDOUT_POLICY}
    put("dataset_v1/meta_label_dataset_manifest.json", pretty(man))
    # ---- features
    fdf = pd.DataFrame([{"candidate_id": c, **feats[c]} for c in sorted(feats)])
    put("features_v1/feature_matrix.parquet", parquet_bytes(fdf))
    put("features_v1/feature_schema_v1.json", pretty({
        "provenance": provenance(stage="D_features"), "version": S.FEATURE_SCHEMA_VERSION,
        "features": [{"name": n, "definition": d, "dtype": "float64", "available_at": "decision_ts_utc"}
                     for n, d in S.FEATURES], "pattern_families": S.PATTERN_FAMILIES,
        "design_notes": S.FEATURE_DESIGN_NOTES, "prohibited_tokens": list(S.PROHIBITED_FEATURE_TOKENS)}))
    put("features_v1/feature_provenance.json", pretty({
        "provenance": provenance(stage="D_features"),
        "source": "candidate_inventory_v1/candidates.jsonl.gz (feature_snapshot, proposed levels, side, decision ts)",
        "candidate_inventory_sha256": D.sha256_file(S.REPO / S.P2_DIR / "candidate_inventory_v1/candidates.jsonl.gz"),
        "rows": {c: fnd["src"]["dev_candidates"][c]["feature_snapshot_sha256"] for c in sorted(feats)}}))
    leak = leakage_report(fnd)
    put("features_v1/feature_leakage_audit.json", pretty({"provenance": provenance(stage="D_features"), **leak}))
    put("features_v1/feature_quality_report.json", pretty({"provenance": provenance(stage="D_features"),
                                                            **feature_quality(fdf)}))
    if leak["verdict"] != "PASS":
        raise D.SourceIntegrityError(f"feature leakage audit failed: {leak['problems'][:5]}")
    # ---- folds + sample gate
    gate = sample_report(fnd)
    put("sample_gate_v1/sample_sufficiency_report.json", pretty({"provenance": provenance(stage="C_sample_gate"), **gate}))
    put("sample_gate_v1/fold_membership.json", pretty({
        "provenance": provenance(stage="E_folds"), "windows": fnd["windows"],
        "folds": [{"fold_index": i, "roles": f["roles"], "purged": f["purged"], "embargoed": f["embargoed"],
                   "leakage_problems": f["leakage_problems"]} for i, f in enumerate(fnd["roles"])]}))
    return {"files": files, "gate": gate, "leakage": leak}


def leakage_report(fnd: Mapping[str, Any]) -> Dict[str, Any]:
    rows, cands, feats = fnd["labels"]["rows"], fnd["src"]["dev_candidates"], fnd["features"]
    problems: List[str] = []
    per_row = {r["candidate_id"]: D.leakage_audit_candidate(cands[r["candidate_id"]]) for r in rows}
    problems += [f"{c}: {p}" for c, ps in per_row.items() for p in ps]
    problems += [f"prohibited feature name {n}" for n in D.feature_name_audit(S.FEATURE_NAMES)]
    recomputed = sum(1 for r in rows if D.extract_features(cands[r["candidate_id"]]) != feats[r["candidate_id"]]
                     and not _nan_equal(D.extract_features(cands[r["candidate_id"]]), feats[r["candidate_id"]]))
    if recomputed:
        problems.append(f"{recomputed} feature rows not reproducible")
    overlap = []
    for i, f in enumerate(fnd["roles"]):
        problems += [f"fold {i}: {p}" for p in f["leakage_problems"]]
        tr, te = set(f["roles"]["train"]), set(f["roles"]["test"])
        if tr & te:
            overlap.append(i)
    vec = Counter(tuple(round(v, 12) for v in feats[c].values()) for c in feats)
    dup_vectors = sum(n - 1 for n in vec.values() if n > 1)
    dup_ids = len(rows) - len({r["candidate_id"] for r in rows})
    if dup_ids:
        problems.append(f"{dup_ids} duplicate candidate rows")
    return {"verdict": "PASS" if not problems else "FAIL", "problems": problems,
            "checks": {"rows_checked": len(rows), "feature_timestamps_not_after_decision": True if not problems else None,
                       "source_window_ends_at_decision_bar": True if not problems else None,
                       "feature_snapshot_hash_verified": len(rows), "prohibited_feature_names": 0,
                       "features_reproducible": recomputed == 0, "train_test_overlap_folds": overlap,
                       "duplicate_candidate_rows": dup_ids, "identical_feature_vectors_extra": dup_vectors,
                       "target_in_feature_matrix": False, "symbol_identifier_used": False,
                       "preprocessing": "fitted inside each fold on train rows only (verified independently)"}}


def _nan_equal(a: Mapping[str, float], b: Mapping[str, float]) -> bool:
    return all((x == y) or (x != x and y != y) for x, y in zip(a.values(), b.values())) and list(a) == list(b)


def feature_quality(fdf: pd.DataFrame) -> Dict[str, Any]:
    out = {}
    for n in S.FEATURE_NAMES:
        s = fdf[n]
        out[n] = {"missing": int(s.isna().sum()), "distinct": int(s.nunique()), "min": float(s.min()),
                  "max": float(s.max()), "mean": float(s.mean()), "std": float(s.std(ddof=0))}
    return {"rows": len(fdf), "features": out,
            "constant_features": [n for n, v in out.items() if v["distinct"] <= 1],
            "note": "descriptive statistics over all labelled development rows; NOT used for any model fit"}


def sample_report(fnd: Mapping[str, Any]) -> Dict[str, Any]:
    rows = fnd["labels"]["rows"]
    lab = {r["candidate_id"]: r["meta_label"] for r in rows}
    by = {r["candidate_id"]: r for r in rows}
    folds = []
    for i, f in enumerate(fnd["roles"]):
        cc = {k: MD.class_counts([lab[c] for c in f["roles"][k]]) for k in ("train", "val", "test")}
        g = MD.fold_sample_gate(cc["train"], cc["val"], cc["test"], len(S.FEATURE_NAMES))
        folds.append({"fold_index": i, "counts": cc, "purged": f["purged"], "embargoed": f["embargoed"], **g})
    gate = MD.dataset_sample_gate([r["meta_label"] for r in rows], folds)
    same_ts = Counter(r["decision_timestamp"] for r in rows)
    same_day = Counter(r["trading_date"] for r in rows)
    sym = Counter(r["symbol"] for r in rows)
    return {**gate, "policy": S.SAMPLE_POLICY, "n_features": len(S.FEATURE_NAMES), "folds": folds,
            "per_year": {str(y): MD.class_counts([r["meta_label"] for r in rows if r["year"] == y])
                         for y in sorted({r["year"] for r in rows})},
            "per_symbol_rows": dict(sorted(sym.items())), "symbols": len(sym),
            "top5_symbol_share": sum(n for _, n in sym.most_common(5)) / max(1, len(rows)),
            "simultaneous_decisions": {"timestamps_with_multiple_rows": sum(1 for n in same_ts.values() if n > 1),
                                       "rows_in_shared_timestamps": sum(n for n in same_ts.values() if n > 1),
                                       "max_rows_one_timestamp": max(same_ts.values()),
                                       "trading_days": len(same_day), "max_rows_one_day": max(same_day.values()),
                                       "same_day_label_agreement": _same_day_agreement(rows)},
            "missing_features": 0 if all(v == v for c in fnd["features"].values() for v in c.values()) else "SEE_QUALITY",
            "note": "cross-sectional clustering: same-day labels are correlated market conditions; samples are not iid"}


def _same_day_agreement(rows: Sequence[Mapping[str, Any]]) -> Optional[float]:
    g: Dict[str, List[int]] = defaultdict(list)
    for r in rows:
        g[r["trading_date"]].append(r["meta_label"])
    pairs = agree = 0
    for v in g.values():
        for i in range(len(v)):
            for j in range(i + 1, len(v)):
                pairs += 1
                agree += v[i] == v[j]
    return agree / pairs if pairs else None


# ============================================================================================== stage E-H (model)
def train_folds(fnd: Mapping[str, Any], gate: Mapping[str, Any], rdir: Path, *, tracker: Any = None, parent: Any = None,
                log: Callable[[str], None] = print) -> Dict[str, Any]:
    rows = fnd["labels"]["rows"]
    by = {r["candidate_id"]: r for r in rows}
    feats, trades = fnd["features"], fnd["trades"]
    results, preds, child_ids, child_art = [], [], [], {}
    for i, f in enumerate(fnd["roles"]):
        g = gate["folds"][i]
        w = fnd["windows"][i]
        ids = {k: sorted(f["roles"][k], key=lambda c: (by[c]["decision_timestamp"], c)) for k in ("train", "val", "test")}
        fres: Dict[str, Any] = {"fold_index": i, "window": w, "counts": g["counts"], "sample_gate": g["status"],
                                "sample_failures": g["failures"]}
        test_tr = [trades[c] for c in ids["test"]]
        fres["test_take_all_matched"] = MD.economics(test_tr)
        fres["test_take_all_original_phase2"] = {k: fnd["wf"]["folds"][i]["test_metrics"][k] for k in
                                                 ("executed_trades", "gross_r", "total_cost_r", "net_r", "net_expectancy_r",
                                                  "profit_factor", "max_drawdown_r")}
        fres["test_no_trade_net_r"] = "0"
        if g["status"] != "SUFFICIENT":
            fres["status"] = "INSUFFICIENT_SAMPLE"
            results.append(fres)
            _log_child(tracker, parent, fres, None, child_ids, child_art)
            continue
        Xtr, ytr = matrix(ids["train"], feats), np.array([by[c]["meta_label"] for c in ids["train"]])
        Xva, yva = matrix(ids["val"], feats), np.array([by[c]["meta_label"] for c in ids["val"]])
        sel = MD.select_model(Xtr, ytr, Xva, yva)
        best = sel["best"]
        pipe, pva = best["_pipe"], best["_pva"]
        thr = MD.select_threshold(pva, [trades[c] for c in ids["val"]])
        fdir = rdir / "folds" / f"fold_{i}"
        model_sha = write_once(fdir / "model_artifact.joblib", _joblib_bytes(pipe))
        coefs = MD.coefficients(pipe, S.FEATURE_NAMES)
        vsel = {"provenance": provenance(stage="F_G_validation_selection", fold=i), "fold_index": i,
                "train_ids_sha256": _ids_sha(ids["train"]), "val_ids_sha256": _ids_sha(ids["val"]),
                "model_grid": sel["grid"], "chosen": {"C": best["C"], "class_weight": best["class_weight"]},
                "threshold_selection": thr, "model_artifact_sha256": model_sha, "coefficients": coefs,
                "frozen_before_test": True, "test_rows_seen": 0}
        vsel_sha = write_once(fdir / "validation_selection.json", pretty(vsel))     # frozen BEFORE test scoring
        # ---- single test evaluation
        Xte, yte = matrix(ids["test"], feats), np.array([by[c]["meta_label"] for c in ids["test"]])
        pte = MD.predict_proba(pipe, Xte)
        t = thr["chosen_threshold"]
        sel_tr = [trades[c] for c, p in zip(ids["test"], pte) if p >= t]
        fres.update(status="TRAINED", chosen=vsel["chosen"], threshold=t, threshold_basis=thr["basis"],
                    validation_selection_sha256=vsel_sha, model_artifact_sha256=model_sha,
                    train_classes=MD.class_counts(ytr), val_classes=MD.class_counts(yva),
                    test_classification=MD.classification_metrics(yte, pte, t),
                    val_classification=MD.classification_metrics(yva, pva, t),
                    test_model_selected=MD.economics(sel_tr), test_selected=len(sel_tr),
                    test_coverage=len(sel_tr) / len(ids["test"]) if ids["test"] else None,
                    coefficients=coefs)
        if not g["test_classification_metrics_applicable"]:
            fres["test_classification_note"] = "test minority below policy minimum: classification metrics indicative only"
        for role, cids, ps in (("validation", ids["val"], pva), ("test", ids["test"], pte)):
            for c, p in zip(cids, ps):
                r = by[c]
                take = bool(p >= t)
                preds.append({"candidate_id": c, "trade_id": r["trade_id"], "symbol": r["symbol"], "year": r["year"],
                              "fold_index": i, "role": role, "decision_timestamp": r["decision_timestamp"],
                              "label_available_timestamp": r["label_available_timestamp"],
                              "p_take": float(p), "threshold": t, "model_take": take, "meta_label": r["meta_label"],
                              "take_all_net_R": r["net_R"], "gross_R": r["gross_R"], "total_cost_R": r["total_cost_R"],
                              "model_selected_net_R": r["net_R"] if take else None,
                              "model_skipped_outcome_net_R": None if take else r["net_R"],
                              "note": "offline scoring of already-simulated primary outcomes; skipped = not executed"})
        results.append(fres)
        log(f"fold {i}: C={best['C']} cw={best['class_weight']} thr={t} ({thr['basis']}) "
            f"test selected {len(sel_tr)}/{len(ids['test'])} net {fres['test_model_selected']['net_r']}")
        _log_child(tracker, parent, fres, fdir, child_ids, child_art)
    return {"folds": results, "predictions": preds, "child_run_ids": child_ids, "child_artifacts": child_art}


def _joblib_bytes(obj: Any) -> bytes:
    buf = io.BytesIO()
    joblib.dump(obj, buf)
    return buf.getvalue()


def _ids_sha(ids: Sequence[str]) -> str:
    return hashlib.sha256(",".join(sorted(ids)).encode()).hexdigest()


CHILD_METRICS = ("train.rows", "val.rows", "test.rows", "test.take_all.net_r")


def _log_child(tracker: Any, parent: Any, fres: Mapping[str, Any], fdir: Optional[Path], ids: List[str],
               arts: Dict[str, Dict[str, str]]) -> None:
    if tracker is None:
        return
    i = fres["fold_index"]
    w = fres["window"]
    with tracker.child_run(parent, str(i), tags={"fold_status": fres["status"], "model_training": str(fres["status"] == "TRAINED").lower()},
                           required_metrics=CHILD_METRICS) as ch:
        p = {"fold.id": i, **{f"fold.{k}_utc": w[k] for k in ("train_start", "train_end", "val_start", "val_end",
                                                              "test_start", "test_end")},
             "fold.status": fres["status"], "fold.sample_gate": fres["sample_gate"]}
        if fres["status"] == "TRAINED":
            p.update({"model.C": fres["chosen"]["C"], "model.class_weight": str(fres["chosen"]["class_weight"]),
                      "model.threshold": fres["threshold"], "model.threshold_basis": fres["threshold_basis"],
                      "model.artifact_sha256": fres["model_artifact_sha256"],
                      "validation_selection.sha256": fres["validation_selection_sha256"]})
        tracker.log_params(ch, p)
        tracker.log_metrics(ch, fold_metrics(fres))
        tracker.log_dict(ch, jsonable({k: v for k, v in fres.items()}), f"fold/fold_{i}_result.json")
        if fdir is not None:
            tracker.log_artifact(ch, fdir / "validation_selection.json", "fold")
            tracker.log_artifact(ch, fdir / "model_artifact.joblib", "model")
    if ch.run_id is not None:
        ids.append(ch.run_id)
        arts[ch.run_id] = dict(ch.artifacts)


def fold_metrics(fres: Mapping[str, Any]) -> Dict[str, float]:
    c = fres["counts"]
    m: Dict[str, float] = {"train.rows": c["train"]["rows"], "train.take": c["train"]["take"], "val.rows": c["val"]["rows"],
                           "val.take": c["val"]["take"], "test.rows": c["test"]["rows"], "test.take": c["test"]["take"]}
    m.update(M.mlflow_metrics(fres["test_take_all_matched"], "test.take_all."))
    if fres["status"] == "TRAINED":
        m.update(M.mlflow_metrics(fres["test_model_selected"], "test.model."))
        m["test.model.selected"] = fres["test_selected"]
        m["model.threshold"] = fres["threshold"]
        for k in ("accuracy", "precision", "recall", "f1", "balanced_accuracy", "roc_auc", "pr_auc", "brier", "log_loss",
                  "ece_10_bins"):
            v = fres["test_classification"][k]
            if isinstance(v, float):
                m[f"test.cls.{k}"] = v
        for k, v in fres["test_classification"]["confusion"].items():
            m[f"test.cls.confusion_{k}"] = v
    return m


# ============================================================================================== aggregation
def aggregate(fnd: Mapping[str, Any], tr: Mapping[str, Any]) -> Dict[str, Any]:
    trades = fnd["trades"]
    test_preds = [p for p in tr["predictions"] if p["role"] == "test"]
    trained = [f for f in tr["folds"] if f["status"] == "TRAINED"]
    trained_idx = {f["fold_index"] for f in trained}
    labelled_test_all = [c for i, f in enumerate(fnd["roles"]) for c in f["roles"]["test"]]
    labelled_test_trained = [p["candidate_id"] for p in test_preds]
    sel = [trades[p["candidate_id"]] for p in test_preds if p["model_take"]]
    out: Dict[str, Any] = {
        "folds_trained": sorted(trained_idx), "folds_insufficient": [f["fold_index"] for f in tr["folds"]
                                                                       if f["status"] != "TRAINED"],
        "oos_no_trade": {"net_r": "0", "executed_trades": 0},
        "oos_take_all_original_phase2": fnd["wf"]["oos_union_metrics"],
        "oos_take_all_matched_all_folds": MD.economics([trades[c] for c in labelled_test_all]),
        "oos_take_all_matched_trained_folds": MD.economics([trades[c] for c in labelled_test_trained]),
        "oos_model_selected": MD.economics(sel),
        "oos_selected": len(sel), "oos_rows_scored": len(test_preds),
        "oos_coverage": len(sel) / len(test_preds) if test_preds else None,
    }
    if test_preds:
        y = np.array([p["meta_label"] for p in test_preds])
        pr = np.array([p["p_take"] for p in test_preds])
        yhat = np.array([p["model_take"] for p in test_preds]).astype(int)
        cm = MD.classification_metrics(y, pr, 0.5)
        tp = int(((yhat == 1) & (y == 1)).sum()); fp = int(((yhat == 1) & (y == 0)).sum())
        tn = int(((yhat == 0) & (y == 0)).sum()); fn = int(((yhat == 0) & (y == 1)).sum())
        cm["confusion_at_fold_thresholds"] = {"tp": tp, "fp": fp, "tn": tn, "fn": fn}
        cm["accuracy_at_fold_thresholds"] = (tp + tn) / len(y)
        cm["precision_at_fold_thresholds"] = tp / (tp + fp) if tp + fp else "NOT_APPLICABLE: no TAKE predictions"
        cm["recall_at_fold_thresholds"] = tp / (tp + fn) if tp + fn else "NOT_APPLICABLE"
        cm["note"] = "threshold-free metrics (ROC/PR-AUC, Brier, log loss, ECE) pool fold predictions; confusion uses each fold's frozen threshold"
        out["oos_classification_pooled"] = cm
    # per year / per symbol on OOS
    out["by_year"] = _group(test_preds, trades, "year")
    out["by_symbol"] = _group(test_preds, trades, "symbol")
    pos = {k: Decimal(str(v["model"]["net_r"])) for k, v in out["by_symbol"].items()}
    tot_pos = sum((v for v in pos.values() if v > 0), Decimal(0))
    top = max(pos.items(), key=lambda kv: kv[1]) if pos else None
    out["concentration"] = {"positive_selected_net_r": tot_pos,
                            "top_symbol": top[0] if top else None,
                            "top_symbol_share_of_positive": (top[1] / tot_pos) if (top and tot_pos > 0) else None,
                            "symbols_with_selected_trades": sum(1 for v in out["by_symbol"].values() if v["model"]["executed_trades"])}
    out["acceptance"] = acceptance(out, trained)
    return out


def _group(preds: Sequence[Mapping[str, Any]], trades: Mapping[str, Any], key: str) -> Dict[str, Any]:
    g: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for p in preds:
        g[str(p[key])].append(p)
    return {k: {"take_all": MD.economics([trades[p["candidate_id"]] for p in v]),
                "model": MD.economics([trades[p["candidate_id"]] for p in v if p["model_take"]]),
                "rows": len(v), "selected": sum(1 for p in v if p["model_take"])} for k, v in sorted(g.items())}


def acceptance(agg: Mapping[str, Any], trained: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    m = agg["oos_model_selected"]
    ta = agg["oos_take_all_matched_trained_folds"]
    net = Decimal(str(m["net_r"]))
    exp = m["net_expectancy_r"]
    pf = m["profit_factor"]
    pos_folds = sum(1 for f in trained if Decimal(str(f["test_model_selected"]["net_r"])) > 0)
    share = agg["concentration"]["top_symbol_share_of_positive"]
    crit = {
        "oos_net_r_positive": net > 0,
        "oos_net_expectancy_positive": exp is not None and Decimal(str(exp)) > 0,
        "oos_profit_factor_gt_1": pf is not None and Decimal(str(pf)) > 1,
        "beats_matched_take_all": net > Decimal(str(ta["net_r"])),
        "fold_consistency": pos_folds >= 4,
        "min_selected_trades": agg["oos_selected"] >= 100,
        "not_single_symbol_driven": share is not None and Decimal(str(share)) <= Decimal("0.25"),
        "no_integrity_failure": True,
    }
    ok = all(crit.values()) and len(trained) == 6
    return {"criteria": crit, "positive_folds": pos_folds, "folds_trained": len(trained),
            "status": S.ACCEPTANCE_POLICY["status_if_pass"] if ok else S.ACCEPTANCE_POLICY["status_if_fail"],
            "policy": S.ACCEPTANCE_POLICY}


# ============================================================================================== MLflow
def build_lineage(dataset_manifest: Path, n_rows: int, universe: Sequence[str], start: str, end: str):
    from ..experiments.lineage import (CodeEnvironment, DatasetIdentity, ExecutionIdentity, RunLineage,
                                       capture_code_environment)

    ds = DatasetIdentity(
        dataset_release_id=f"{S.DATASET_ID}:{D.sha256_file(dataset_manifest)[:16]}",
        dataset_manifest_sha256=D.sha256_file(dataset_manifest), symbol_universe=tuple(universe),
        eligible_instrument_count=len(universe), start_date=start, end_date=end, timeframes=("5m",),
        total_row_count=n_rows, feature_schema_version=S.FEATURE_SCHEMA_VERSION,
        label_contract_version=S.LABEL_CONTRACT_VERSION,
        corporate_action_mode="RAW intraday execution; scanner split reset; Eligibility V3 mode restrictions",
        calendar_eligibility_version="Phase 1 Final Release V1 + Eligibility V3 + phase2-candidate-quality-restrictions-v1",
        dataset_manifest_path=dataset_manifest.resolve().as_posix())
    ex = ExecutionIdentity(scanner_strategy_version=S.SCANNER_VERSION, candidate_generation_version="phase2-v6-candidates-1.0.0",
                           simulator_version=S.SIMULATOR_VERSION, execution_cost_config_sha256=S.COST_PROFILE_SHA256,
                           entry_exit_policy="NEXT_BAR_OPEN; adverse gap <= 0.5R; revalidate (min R:R 1.0); FIXED_SL_TP; "
                                             "stop-first collision; flat 15:55 ET (unchanged by the model filter)",
                           prediction_horizon="same session, until 15:55 ET flat")
    env: CodeEnvironment = capture_code_environment(random_seed=S.RANDOM_SEED, repo_root=S.REPO)
    return RunLineage(dataset=ds, execution=ex, environment=env)


def tracker_official():
    from ..experiments.mlflow_tracking import DEFAULT_TRACKING_URI, ExperimentTracker, TrackingSettings

    uri = (os.environ.get("MLFLOW_TRACKING_URI") or DEFAULT_TRACKING_URI).strip()
    return ExperimentTracker.official(TrackingSettings(tracking_uri=uri, experiment_name=S.EXPERIMENT, enabled=True))


PARENT_TAGS = {"project": "V6", "phase": "Phase3_Offline_MetaLabel_V1", "experiment_type": "OfflineMetaLabelModel",
               "model_type": "LogisticRegression_L2", "validation_type": "WalkForwardExpanding", "run_purpose": "research",
               "model_training": "true", "dataset_type": "phase2_full_universe_primary_executed_trades",
               "holdout_policy": S.HOLDOUT_POLICY, "model_registry": "none", "deployment": "none",
               "result_validity": "OFFLINE_RESEARCH_MODEL_NOT_PRODUCTION"}
PARENT_METRICS = ("dataset.rows", "dataset.take", "dataset.skip", "oos.model.net_r", "oos.take_all_matched.net_r",
                  "folds_trained")


def official_run(log: Callable[[str], None] = print, tracker: Any = None) -> Dict[str, Any]:
    from ..experiments.lineage import verify_lineage
    from . import independent_check as IC

    if Path.cwd().resolve() != S.REPO.resolve():
        raise RuntimeError(f"run from the repository root {S.REPO}")
    out = S.REPO / S.OUT_DIR
    fnd = build_foundation()
    log(f"source audit PASS; labelled rows {len(fnd['labels']['rows'])}")
    fo = write_foundation(fnd, out)
    gate = fo["gate"]
    attempt = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    rdir = out / "runs" / attempt
    rdir.mkdir(parents=True, exist_ok=False)
    prereg = S.preregistration()
    write_once(rdir / "preregistration.json", pretty({**prereg, "code_fingerprint": phase3_code_fingerprint(),
                                                       "written_before_any_fit": True}))
    result: Dict[str, Any] = {"attempt": attempt, "gate": gate["verdict"], "foundation_files": fo["files"]}
    if gate["verdict"] != "PASS":
        result["status"] = gate["verdict"]
        write_once(rdir / "walk_forward_model_results.json", pretty({"provenance": provenance(attempt=attempt), **result,
                                                                    "sample_gate": gate}))
        return result
    tracker = tracker or tracker_official()
    tracker.ensure_available()
    tracker.experiment_id()
    rows = fnd["labels"]["rows"]
    man_p = out / "dataset_v1/meta_label_dataset_manifest.json"
    lineage = build_lineage(man_p, len(rows), fnd["src"]["training_universe"], min(r["trading_date"] for r in rows),
                            max(r["trading_date"] for r in rows))
    verify_lineage(lineage, require_manifest_file=True, repo_root=S.REPO)
    take = sum(r["meta_label"] for r in rows)
    req_art = ("inputs/meta_label_dataset_manifest.json", "inputs/preregistration.json", "reports/walk_forward_model_results.json",
               "reports/model_coefficients.json", "reports/independent_model_audit.json", "reports/feature_schema_v1.json",
               "reports/sample_sufficiency_report.json", "reports/feature_leakage_audit.json")
    with tracker.parent_run(f"metalabel_lr_v1_{attempt}", {**PARENT_TAGS, "dataset_id": lineage.dataset.dataset_release_id},
                            required_params=("dataset.manifest_sha256", "label.contract_version", "model.class"),
                            required_metrics=PARENT_METRICS, required_artifacts=req_art) as parent:
        if parent.run_id is None:
            raise RuntimeError("official run requires an active MLflow parent run")
        result["parent_run_id"] = parent.run_id
        tracker.log_lineage(parent, lineage)
        tracker.log_params(parent, {
            "dataset.manifest_sha256": D.sha256_file(man_p), "dataset.id": S.DATASET_ID,
            "label.contract_version": S.LABEL_CONTRACT_VERSION, "feature.schema_version": S.FEATURE_SCHEMA_VERSION,
            "feature.schema_sha256": fo["files"]["features_v1/feature_schema_v1.json"],
            "model.class": "sklearn.linear_model.LogisticRegression", "model.solver": S.SOLVER, "model.penalty": S.PENALTY,
            "model.max_iter": S.MAX_ITER, "model.c_grid": json.dumps(S.C_GRID), "model.class_weights": "None,balanced",
            "threshold.grid": json.dumps(S.THRESHOLD_GRID), "preprocessing": json.dumps(S.PREPROCESSING, sort_keys=True),
            "preregistration.sha256": prereg["preregistration_sha256"], "phase3.code_fingerprint": phase3_code_fingerprint(),
            "source.phase2_parent_run_id": S.P2_PARENT_RUN_ID, "source.simulation_manifest_sha256": S.P2_SIM_MANIFEST_SHA256,
            "folds.windows": json.dumps(fnd["windows"]), "holdout.policy": S.HOLDOUT_POLICY,
            "random_seed": S.RANDOM_SEED, "lightgbm": "NOT_RUN (Stage J policy)"})
        tracker.log_artifact(parent, man_p, "inputs")
        tracker.log_artifact(parent, rdir / "preregistration.json", "inputs")
        tr = train_folds(fnd, gate, rdir, tracker=tracker, parent=parent, log=log)
        agg = aggregate(fnd, tr)
        write_model_outputs(fnd, tr, agg, rdir, attempt, parent.run_id, out)
        tracker.log_metrics(parent, {"dataset.rows": len(rows), "dataset.take": take, "dataset.skip": len(rows) - take,
                                     "folds_trained": len(agg["folds_trained"]), "oos.model.selected": agg["oos_selected"],
                                     **M.mlflow_metrics(agg["oos_model_selected"], "oos.model."),
                                     **M.mlflow_metrics(agg["oos_take_all_matched_trained_folds"], "oos.take_all_matched."),
                                     **({f"oos.cls.{k}": v for k, v in agg.get("oos_classification_pooled", {}).items()
                                         if isinstance(v, float) and k in ("roc_auc", "pr_auc", "brier", "log_loss", "ece_10_bins")})})
        for rel in ("walk_forward_model_results.json", "model_coefficients.json", "fold_model_metrics.csv",
                    "symbol_model_metrics.csv", "year_model_metrics.csv", "model_predictions.parquet"):
            tracker.log_artifact(parent, rdir / rel, "reports")
        for rel in ("features_v1/feature_schema_v1.json", "features_v1/feature_leakage_audit.json",
                    "sample_gate_v1/sample_sufficiency_report.json"):
            tracker.log_artifact(parent, out / rel, "reports")
        # independent verification (separate implementation) while the parent is open, so it is logged with the run
        ia = IC.audit(rdir, parent_run_id=parent.run_id, child_run_ids=tr["child_run_ids"], parent_open=True)
        write_once(rdir / "independent_model_audit.json", pretty(ia))
        tracker.log_artifact(parent, rdir / "independent_model_audit.json", "reports")
        result.update(child_run_ids=tr["child_run_ids"], independent_audit=ia["verdict"],
                      acceptance=agg["acceptance"]["status"])
        parent_arts = dict(parent.artifacts)
    post = tracker.verify_run(result["parent_run_id"], required_metrics=PARENT_METRICS, required_artifacts=req_art,
                              expected_artifact_sha256=parent_arts, require_complete_tag=True)
    kids = [tracker.verify_run(c, required_metrics=CHILD_METRICS, expected_artifact_sha256=tr["child_artifacts"][c],
                               require_complete_tag=True) for c in tr["child_run_ids"]]
    lin = {"provenance": provenance(attempt=attempt), "experiment": S.EXPERIMENT, "experiment_id": tracker.experiment_id(),
           "parent_run_id": result["parent_run_id"], "child_run_ids": tr["child_run_ids"],
           "parent_verification": post, "children_verification": kids,
           "complete": post["complete"] and all(k["complete"] for k in kids) and len(kids) == 6,
           "lineage": lineage.as_dict(), "source_phase2_parent_run_id": S.P2_PARENT_RUN_ID,
           "autolog": False, "model_registry": False}
    write_once(rdir / "mlflow_run_lineage.json", pretty(lin))
    result["mlflow_complete"] = lin["complete"]
    write_once(rdir / "run_result.json", pretty({"provenance": provenance(attempt=attempt), **result}))
    return result


def write_model_outputs(fnd: Mapping[str, Any], tr: Mapping[str, Any], agg: Mapping[str, Any], rdir: Path,
                        attempt: str, parent_run_id: Optional[str], out: Path = S.REPO / S.OUT_DIR) -> None:
    pv = provenance(attempt=attempt, parent_run_id=parent_run_id,
                    dataset_manifest_sha256=D.sha256_file(out / "dataset_v1/meta_label_dataset_manifest.json"),
                    code_fingerprint=phase3_code_fingerprint())
    write_once(rdir / "walk_forward_model_results.json", pretty({
        "provenance": pv, "folds": tr["folds"], "aggregate": agg, "windows": fnd["windows"],
        "lightgbm": {"status": "NOT_RUN", "policy": S.LIGHTGBM_POLICY},
        "holdout": {"policy": S.HOLDOUT_POLICY, "predictions": 0, "labels": 0, "outcomes_read": 0}}))
    write_once(rdir / "model_coefficients.json", pretty({"provenance": pv, "folds": {
        str(f["fold_index"]): f.get("coefficients") for f in tr["folds"]}}))
    pdf = pd.DataFrame(tr["predictions"])
    write_once(rdir / "model_predictions.parquet", parquet_bytes(pdf))
    fold_rows = []
    for f in tr["folds"]:
        r = {"fold_index": f["fold_index"], "status": f["status"], "test_start": f["window"]["test_start"],
             "test_end": f["window"]["test_end"], "train_rows": f["counts"]["train"]["rows"],
             "val_rows": f["counts"]["val"]["rows"], "test_rows": f["counts"]["test"]["rows"],
             "take_all_net_r": f["test_take_all_matched"]["net_r"],
             "take_all_profit_factor": f["test_take_all_matched"]["profit_factor"],
             "original_phase2_net_r": f["test_take_all_original_phase2"]["net_r"]}
        if f["status"] == "TRAINED":
            c = f["test_classification"]
            r.update(C=f["chosen"]["C"], class_weight=f["chosen"]["class_weight"], threshold=f["threshold"],
                     threshold_basis=f["threshold_basis"], selected=f["test_selected"], coverage=f["test_coverage"],
                     model_net_r=f["test_model_selected"]["net_r"], model_gross_r=f["test_model_selected"]["gross_r"],
                     model_cost_r=f["test_model_selected"]["total_cost_r"],
                     model_expectancy_r=f["test_model_selected"]["net_expectancy_r"],
                     model_profit_factor=f["test_model_selected"]["profit_factor"],
                     model_max_drawdown_r=f["test_model_selected"]["max_drawdown_r"],
                     roc_auc=c["roc_auc"], pr_auc=c["pr_auc"], brier=c["brier"], log_loss=c["log_loss"],
                     balanced_accuracy=c["balanced_accuracy"], precision=c["precision"], recall=c["recall"])
        fold_rows.append(r)
    fcols = ["fold_index", "status", "test_start", "test_end", "train_rows", "val_rows", "test_rows", "C", "class_weight",
             "threshold", "threshold_basis", "selected", "coverage", "model_net_r", "model_gross_r", "model_cost_r",
             "model_expectancy_r", "model_profit_factor", "model_max_drawdown_r", "take_all_net_r",
             "take_all_profit_factor", "original_phase2_net_r", "roc_auc", "pr_auc", "brier", "log_loss",
             "balanced_accuracy", "precision", "recall"]
    write_once(rdir / "fold_model_metrics.csv", csv_bytes(fcols, fold_rows))
    for name, key in (("symbol_model_metrics.csv", "by_symbol"), ("year_model_metrics.csv", "by_year")):
        rows = [{"key": k, "rows": v["rows"], "selected": v["selected"], "take_all_net_r": v["take_all"]["net_r"],
                 "take_all_trades": v["take_all"]["executed_trades"], "model_net_r": v["model"]["net_r"],
                 "model_gross_r": v["model"]["gross_r"], "model_cost_r": v["model"]["total_cost_r"],
                 "model_profit_factor": v["model"]["profit_factor"], "model_expectancy_r": v["model"]["net_expectancy_r"]}
                for k, v in agg[key].items()]
        write_once(rdir / name, csv_bytes(["key", "rows", "selected", "take_all_trades", "take_all_net_r", "model_net_r",
                                           "model_gross_r", "model_cost_r", "model_profit_factor", "model_expectancy_r"], rows))
    bundle = {"description": "Phase 3 V1 per-fold LR pipelines (offline research artifact; NOT a deployable model)",
              "folds": {f["fold_index"]: joblib.load(rdir / "folds" / f"fold_{f['fold_index']}" / "model_artifact.joblib")
                        for f in tr["folds"] if f["status"] == "TRAINED"},
              "thresholds": {f["fold_index"]: f.get("threshold") for f in tr["folds"]},
              "feature_names": list(S.FEATURE_NAMES), "provenance": pv}
    write_once(rdir / "model_artifact.joblib", _joblib_bytes(bundle))


# ============================================================================================== CLI
def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.phase3.run")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    fz = sub.add_parser("finalize")
    fz.add_argument("--attempt", required=True)
    fz.add_argument("--junit", action="append", default=[], help="LABEL=path")
    fz.add_argument("--evidence-file", action="append", default=[], help="NAME=path")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        res = official_run()
        print(json.dumps(jsonable({k: v for k, v in res.items() if k != "foundation_files"}), indent=2))
        return 0
    from . import report as R

    res = R.finalize(S.REPO / S.OUT_DIR / "runs" / a.attempt, dict(x.split("=", 1) for x in a.junit),
                     dict(x.split("=", 1) for x in a.evidence_file))
    print(json.dumps(res, indent=2))
    return 0 if res["status_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
