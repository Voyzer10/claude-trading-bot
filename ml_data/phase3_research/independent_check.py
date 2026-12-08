"""Independent verification of Phase 3.1 feature research.

Separate implementation: raw canonical Parquet day files are read with pandas (not ``phase2.bars`` / ``features``),
representative features are recomputed with vectorised pandas/numpy code, AUC with sklearn's ``roc_auc_score``,
Benjamini-Hochberg with ``scipy.stats.false_discovery_control``, and the day-cluster bootstrap / permutation with
loop implementations of the documented algorithms. MLflow is read via REST only (to prove no run was created).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from scipy.stats import false_discovery_control
from sklearn.metrics import roc_auc_score

from . import spec as S

VERSION = "phase3.1-independent-feature-audit-v1"
NY = ZoneInfo("America/New_York")
CHECK_FEATURES = ("atr14_bps", "efficiency_ratio_24", "htf1h_ret_atr_signed", "decision_body_frac",
                  "session_range_pos_signed", "stop_atr", "rel_volume_decision_bar", "directional_volume_12_signed")
STAT_FEATURES = ("stop_atr", "log_risk_bps", "htf1h_ret_atr_signed")


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _canon(o: Any) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), default=str).encode()


def _j(p: Path) -> Any:
    return json.loads(p.read_text("utf-8"))


# ============================================================================================== raw bars (pandas path)
def raw_window(manifests: List[str], first: datetime, last_start: datetime) -> pd.DataFrame:
    days = set()
    d = first.astimezone(NY).date() - timedelta(days=1)
    while d <= last_start.astimezone(NY).date() + timedelta(days=1):
        days.add(d.isoformat())
        d += timedelta(days=1)
    frames = []
    for mp in manifests:
        man = _j(S.REPO / mp)
        for fp in man["file_paths"]:
            td = fp.replace("\\", "/").split("trading_date=")[1][:10]
            if td in days:
                frames.append(pd.read_parquet(S.REPO / fp.replace("\\", "/"),
                                              columns=["timestamp_start_utc", "timestamp_end_utc", "trading_date",
                                                       "trading_session", "open", "high", "low", "close", "volume",
                                                       "source_record_id"]))
    df = pd.concat(frames, ignore_index=True)
    df = df[df.trading_session == "REGULAR"].copy()
    df = df[(df.timestamp_start_utc >= pd.Timestamp(first)) & (df.timestamp_start_utc <= pd.Timestamp(last_start))]
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(str).astype(float)
    return df.sort_values("timestamp_start_utc").reset_index(drop=True)


def recompute(df: pd.DataFrame, cand: Mapping[str, Any]) -> Dict[str, float]:
    s = 1.0 if cand["side"] == "long" else -1.0
    td = df["trading_date"].astype(str).to_numpy()
    h, l, c, o, v = (df[k].to_numpy() for k in ("high", "low", "close", "open", "volume"))
    prev_c = np.r_[np.nan, c[:-1]]
    same = np.r_[False, td[1:] == td[:-1]]
    tr = np.where(same, np.maximum(h, prev_c) - np.minimum(l, prev_c), h - l)
    n = len(df)
    atr = tr[-14:].mean() if n >= 15 else np.nan
    et = df["timestamp_start_utc"].dt.tz_convert(NY)
    slot = ((et.dt.hour * 60 + et.dt.minute - 570) // 5).to_numpy()
    out: Dict[str, float] = {}
    out["atr14_bps"] = atr / c[-1] * 1e4
    out["efficiency_ratio_24"] = (abs(c[-1] - c[-25]) / np.abs(np.diff(c[-25:])).sum()) if n >= 25 else np.nan
    # 1h buckets (plain arrays): complete when every expected 5m slot of the bucket is present
    buckets: Dict[Any, Dict[int, float]] = defaultdict(dict)
    for d_, sl_, c_ in zip(td, slot.tolist(), c.tolist()):
        buckets[(d_, sl_ // 12)][sl_] = c_
    closes: List[float] = []
    for key in sorted(buckets):
        q = key[1]
        need = list(range(q * 12, min(q * 12 + 12, 78)))
        if all(x in buckets[key] for x in need):
            closes.append(buckets[key][need[-1]])
    out["htf1h_ret_atr_signed"] = s * (closes[-1] - closes[-4]) / atr if len(closes) >= 4 else np.nan
    out["decision_body_frac"] = abs(c[-1] - o[-1]) / (h[-1] - l[-1]) if h[-1] != l[-1] else np.nan
    cur = td == td[-1]
    rng = h[cur].max() - l[cur].min()
    p = (c[-1] - l[cur].min()) / rng if (cur.sum() >= 2 and rng != 0) else np.nan
    out["session_range_pos_signed"] = p if s > 0 else 1 - p
    out["stop_atr"] = abs(float(cand["proposed_entry"]) - float(cand["stop_loss"])) / atr
    prior = (~cur) & (slot == slot[-1])
    out["rel_volume_decision_bar"] = v[-1] / np.median(v[prior]) if prior.sum() >= 2 and np.median(v[prior]) else np.nan
    sv = v[-12:].sum()
    out["directional_volume_12_signed"] = s * (v[-12:] * np.sign(c[-12:] - o[-12:])).sum() / sv if n >= 12 and sv else np.nan
    return out


# ============================================================================================== statistics (second path)
def _groups(days):
    g = defaultdict(list)
    for i, d in enumerate(days):
        g[d].append(i)
    return [np.array(v) for _, v in sorted(g.items())]


def boot_ci_loop(x, y, days):
    groups = _groups(days)
    draws = np.random.default_rng(S.SEED).integers(0, len(groups), size=(S.N_BOOT, len(groups)))
    vals = []
    for row in draws:
        idx = np.concatenate([groups[j] for j in row])
        if 0 < y[idx].sum() < len(idx):
            vals.append(roc_auc_score(y[idx], x[idx]))
    return [float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))]


def perm_p_loop(x, y, days):
    groups = _groups(days)
    obs = abs(roc_auc_score(y, x) - 0.5)
    rng = np.random.default_rng(S.SEED)
    strata = defaultdict(list)
    for gi, g in enumerate(groups):
        strata[len(g)].append(gi)
    ext = 0
    for _ in range(S.N_PERM):
        yp = np.empty_like(y)
        for size in sorted(strata):
            gis = strata[size]
            perm = rng.permutation(len(gis))
            for a, b in zip(gis, perm):
                yp[groups[a]] = y[groups[gis[b]]]
        ext += abs(roc_auc_score(yp, x) - 0.5) >= obs - 1e-15
    return (1 + ext) / (1 + S.N_PERM)


def _mlflow_runs_since(ms: int) -> List[str]:
    def post(ep, body):
        req = urllib.request.Request(f"http://127.0.0.1:5001/api/2.0/mlflow/{ep}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - loopback
            return json.loads(r.read().decode())
    exps = [e["experiment_id"] for e in post("experiments/search", {"max_results": 1000}).get("experiments", [])]
    runs = post("runs/search", {"experiment_ids": exps, "filter": f"attributes.start_time >= {ms}",
                                "max_results": 1000}).get("runs", [])
    return [r["info"]["run_id"] for r in runs]


# ============================================================================================== audit
def audit() -> Dict[str, Any]:
    out = S.REPO / S.OUT_DIR
    p2 = S.REPO / S.P2_DIR
    checks: Dict[str, Any] = {}
    probs: List[str] = []

    def chk(name, ok, detail=None):
        checks[name] = {"pass": bool(ok), **({"detail": detail} if detail is not None else {})}
        if not ok:
            probs.append(f"{name}: {detail}")

    # 1 originals unchanged
    man = _j(p2 / "manifests_v1/full_universe_simulation_manifest.json")
    chk("01_phase2_outputs_unchanged", all(_sha(S.REPO / m["path"]) == m["sha256"] for m in man["outputs"].values()))
    inv = _j(S.REPO / S.P3_RUN / "artifact_hash_inventory.json")
    chk("02_phase3_v1_artifacts_unchanged", _sha(S.REPO / S.P3_RUN / "artifact_hash_inventory.json") == S.P3_INVENTORY_SHA256
        and all(_sha(S.REPO / k) == v["sha256"] for k, v in inv["files"].items()))
    rel = _j(S.REPO / "local_market_data/phase1_final_release_v1/release_manifest.json")
    chk("03_phase1_release_unchanged", all(_sha(S.REPO / "local_market_data/phase1_final_release_v1" / k) == v
                                           for k, v in rel["files_sha256"].items()))
    # 4 pre-registration + freeze
    body = _j(out / "preregistration/preregistration_body.v1.json")
    pman = _j(out / "preregistration/preregistration_manifest.v1.json")
    fz = _j(out / "features_v1/feature_hash_inventory.json")
    chk("04_preregistration_hash", hashlib.sha256(_canon(body)).hexdigest() == pman["content_sha256"] == S.prereg_sha256()
        and all(_sha(out / "preregistration" / k) == v for k, v in pman["files_sha256"].items()))
    chk("05_frozen_files_unchanged", all(_sha(out / k) == v for k, v in fz["files"].items())
        and fz["preregistration"] == pman["files_sha256"] | {"preregistration_manifest.v1.json":
                                                             _sha(out / "preregistration/preregistration_manifest.v1.json")})
    assoc = _j(out / "signal_research_v1/feature_signal_association.json")
    chk("06_label_join_after_freeze", assoc["provenance"]["frozen_feature_snapshot_sha256"] == fz["feature_snapshot_sha256"])
    # 7 matrix / schema / population
    snap = pd.read_parquet(out / "features_v1/feature_snapshot_v2.parquet")
    schema = _j(out / "features_v1/feature_schema_v2.json")
    cols = schema["identity_columns"] + [c["name"] for c in schema["feature_columns"]]
    chk("07_schema_matches_matrix", sorted(cols) == sorted(snap.columns) and len(snap) == 979
        and not snap.candidate_id.duplicated().any())
    chk("08_no_outcome_columns", not set(schema["excluded_columns"]) & set(snap.columns))
    ds = pd.read_parquet(S.REPO / S.P3_DIR / "dataset_v1/meta_label_dataset.parquet")
    reg = _j(p2 / "primary_simulation_v1/candidate_quality_restrictions.json")
    cf, ho = set(), set()
    for r in gzip.open(p2 / "counterfactual_v1/counterfactual_outcomes.jsonl.gz", "rt"):
        cf.add(json.loads(r)["candidate_id"])
    cands = {}
    for r in gzip.open(p2 / "candidate_inventory_v1/candidates.jsonl.gz", "rt"):
        c = json.loads(r)
        if c["partition"] != "DEVELOPMENT":
            ho.add(c["candidate_id"])
        else:
            cands[c["candidate_id"]] = c
    ids = set(snap.candidate_id)
    chk("09_population_equals_v1_labelled_rows", ids == set(ds.candidate_id))
    chk("10_quality_counterfactual_holdout_excluded", not (ids & set(reg["quarantined_candidate_ids"])) and not (ids & cf)
        and not (ids & ho) and "3c9b2ffcd080df6658e74b320545e027" not in ids)
    chk("11_holdout_isolated", (snap.decision_timestamp_utc < "2026-01-01").all()
        and (ds.trading_date < "2026-01-01").all())
    # 12 independent feature recomputation from raw parquet
    fprov = _j(out / "features_v1/feature_provenance_v1.json")["rows"]
    syms = sorted(snap.symbol.unique())[::9]
    bad, n_checked = [], 0
    for sym in syms:
        for _, r in snap[snap.symbol == sym].iterrows():
            c = cands[r.candidate_id]
            pv = fprov[r.candidate_id]
            first = datetime.fromisoformat(c["source_5m"]["window_first"].split(":", 2)[2])
            df = raw_window(pv["segments"], first, datetime.fromisoformat(c["decision_bar_start_utc"]))
            if len(df) != c["source_5m"]["window_rows"] or df.source_record_id.iloc[-1] != c["source_5m"]["decision_bar"]:
                bad.append(f"{r.candidate_id} window")
                continue
            if (df.timestamp_end_utc > pd.Timestamp(c["decision_ts_utc"])).any():
                bad.append(f"{r.candidate_id} future bar")
            mine = recompute(df, c)
            for f in CHECK_FEATURES:
                a, b = mine[f], r[f]
                if not ((a != a and b != b) or (abs(a - b) <= 1e-9 * max(1.0, abs(b)))):
                    bad.append(f"{r.candidate_id} {f}: {a} vs {b}")
            n_checked += 1
    chk("12_features_recomputed_from_raw_parquet", not bad and n_checked > 50,
        {"rows_checked": n_checked, "symbols": syms, "features": list(CHECK_FEATURES), "mismatches": bad[:10]})
    # 13 missingness / constants
    missr = _j(out / "features_v1/feature_missingness_report.json")["features"]
    chk("13_missingness_counts", all(int(snap[f].isna().sum()) == v["missing"] for f, v in missr.items()))
    dist = _j(out / "features_v1/feature_distribution_report.json")["features"]
    const = [f for f in missr if snap[f].nunique(dropna=True) <= 1]
    chk("14_constant_features_identified", all(dist[f]["overall"].get("distinct", 0) <= 1 for f in const),
        {"constant": const})
    # 15-19 statistics second path
    df = snap.merge(ds[["candidate_id", "meta_label", "net_R", "trading_date", "year", "fold_id"]], on="candidate_id")
    y = df.meta_label.to_numpy(int)
    feats = assoc["features"]
    auc_bad = []
    for f, st in feats.items():
        if st.get("status") != "EVALUATED":
            continue
        m = df[f].notna().to_numpy()
        a = roc_auc_score(y[m], df[f].to_numpy(float)[m])
        if abs(a - st["auc"]) > 1e-12:
            auc_bad.append(f)
    chk("15_auc_second_path", not auc_bad, auc_bad or None)
    mt = _j(out / "signal_research_v1/multiple_testing_report.json")
    rows = mt["rows"]
    qs = false_discovery_control([r["p"] for r in rows], method="bh")
    chk("16_bh_second_path", all(abs(q - r["q"]) < 1e-12 for q, r in zip(qs, rows)))
    bs_bad = []
    for f in STAT_FEATURES:
        m = df[f].notna().to_numpy()
        x, yy, dd = df[f].to_numpy(float)[m], y[m], list(df.trading_date[m])
        ci = boot_ci_loop(x, yy, dd)
        if not np.allclose(ci, feats[f]["auc_ci95_day_cluster"], atol=1e-12):
            bs_bad.append(f"{f} ci {ci} vs {feats[f]['auc_ci95_day_cluster']}")
        p = perm_p_loop(x, yy, dd)
        if abs(p - feats[f]["perm_p_day_cluster"]) > 1e-12:
            bs_bad.append(f"{f} p {p} vs {feats[f]['perm_p_day_cluster']}")
    chk("17_bootstrap_and_permutation_reproduced", not bs_bad, bs_bad or None)
    stab = _j(out / "signal_research_v1/feature_stability_report.json")["features"]
    st_bad = []
    for f in feats:
        if not stab.get(f):
            continue
        for yv, v in stab[f]["by_year"].items():
            m = (df.year.astype(str) == yv).to_numpy() & df[f].notna().to_numpy()
            if v is not None and abs(roc_auc_score(y[m], df[f].to_numpy(float)[m]) - v) > 1e-12:
                st_bad.append(f"{f} {yv}")
        for fk, v in stab[f]["by_fold_exploratory"].items():
            m = (df.fold_id == f"TEST_FOLD_{fk}").to_numpy() & df[f].notna().to_numpy()
            if v is not None and abs(roc_auc_score(y[m], df[f].to_numpy(float)[m]) - v) > 1e-12:
                st_bad.append(f"{f} fold {fk}")
    chk("18_year_fold_aggregation", not st_bad, st_bad[:10] or None)
    inter = _j(out / "signal_research_v1/feature_interaction_report.json")["interactions"]
    ib = []
    for k, it in inter.items():
        m = df[it["a"]].notna() & df[it["b"]].notna()
        sub = df[m]
        ha, hb = sub[it["a"]] > sub[it["a"]].median(), sub[it["b"]] > sub[it["b"]].median()
        for cell, mask in (("HH", ha & hb), ("HL", ha & ~hb), ("LH", ~ha & hb), ("LL", ~ha & ~hb)):
            if int(mask.sum()) != it["cells"][cell]["n"] or (mask.sum() and abs(sub.meta_label[mask].mean()
                                                                              - it["cells"][cell]["take_rate"]) > 1e-12):
                ib.append(f"{k} {cell}")
    chk("19_interaction_cells", not ib, ib or None)
    # 20 no model artifacts / runs
    model_files = [p.name for p in out.rglob("*") if p.suffix in (".joblib", ".pkl", ".pickle", ".onnx", ".txt")
                   and "evidence" not in p.parts]
    since = int((out / "preregistration/preregistration_manifest.v1.json").stat().st_mtime * 1000)
    try:
        runs = _mlflow_runs_since(since)
    except Exception as exc:  # noqa: BLE001
        runs = [f"MLflow read failed: {exc}"]
    chk("20_no_model_artifacts_or_runs", not model_files and not runs, {"files": model_files, "runs": runs})
    return {"version": VERSION, "verdict": "PASS" if not probs else "FAIL", "checks": checks, "problems": probs,
            "checks_total": len(checks), "checks_passed": sum(1 for v in checks.values() if v["pass"]),
            "generated_utc": datetime.now().astimezone().isoformat()}
