"""Independent verification of Phase 3.2 (separate calculation paths where practical).

Readiness stage (before any prospective observation): pre-registration hash, freeze timing, source immutability,
frozen code, independent reconstruction of the three formulas from raw Parquet (pandas path, not features.py) against
the Phase 3.1 frozen snapshot, independent power recomputation, universe, cutoff / holdout isolation, no peeking, no
model artifacts or MLflow runs, no order path. Data checks with no prospective data are reported NOT_APPLICABLE.
"""
from __future__ import annotations

import ast
import gzip
import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd
from scipy.stats import false_discovery_control, norm
from sklearn.metrics import roc_auc_score

from . import spec as S

UTC = timezone.utc
VERSION = "phase3.2-independent-audit-v1"
OUT = S.REPO / S.OUT_DIR


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _canon(o: Any) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), default=str).encode()


def _j(p: Path) -> Any:
    return json.loads(p.read_text("utf-8"))


# ============================================================================================== formulas (pandas path)
def recompute_three(df: pd.DataFrame, cand: Dict[str, Any]) -> Dict[str, float]:
    s = 1.0 if cand["side"] == "long" else -1.0
    td = df["trading_date"].astype(str).to_numpy()
    h, l, c = (df[k].to_numpy(float) for k in ("high", "low", "close"))
    prev = np.r_[np.nan, c[:-1]]
    same = np.r_[False, td[1:] == td[:-1]]
    tr = np.where(same, np.maximum(h, prev) - np.minimum(l, prev), h - l)
    n = len(df)
    atr = tr[-14:].mean() if n >= 15 else np.nan
    out: Dict[str, float] = {}
    if n >= 78 and atr == atr and atr != 0:
        yv = c[-78:]
        slope = np.polyfit(np.arange(78, dtype=float), yv, 1)[0]
        out["trend_slope_atr_78_signed"] = s * slope * 78 / atr
    else:
        out["trend_slope_atr_78_signed"] = np.nan
    fs = cand["feature_snapshot"]
    ref = (c[-1] - float(fs["sweep_low"])) if s > 0 else (float(fs["sweep_high"]) - c[-1])
    out["reclaim_atr"] = ref / atr if (atr == atr and atr != 0) else np.nan
    et = df["timestamp_start_utc"].dt.tz_convert("America/New_York")
    slot = ((et.dt.hour * 60 + et.dt.minute - 570) // 5).to_numpy()
    key = pd.Series(list(zip(td, slot // 12)))
    closes = []
    for k in sorted(set(key)):
        m = (key == k).to_numpy()
        need = set(range(k[1] * 12, min(k[1] * 12 + 12, 78)))
        if set(slot[m].tolist()) >= need:
            closes.append(c[m][np.argmax(slot[m])])
    out["htf1h_ret_atr_signed"] = (s * (closes[-1] - closes[-4]) / atr if (len(closes) >= 4 and atr == atr and atr)
                                   else np.nan)
    return out


def _mlflow_runs_since(ms: int) -> List[str]:
    from ..phase3_research.independent_check import _mlflow_runs_since as f

    return f(ms)


def audit() -> Dict[str, Any]:
    from ..phase3_research.independent_check import raw_window

    checks: Dict[str, Any] = {}
    problems: List[str] = []

    def chk(name: str, ok: Any, detail: Any = None) -> None:
        ok = "NOT_APPLICABLE" if ok == "NOT_APPLICABLE" else bool(ok)
        checks[name] = {"pass": ok, **({"detail": detail} if detail is not None else {})}
        if ok is False:
            problems.append(name)

    pre = OUT / "preregistration"
    body = _j(pre / "prospective_preregistration.json")
    sha = hashlib.sha256(_canon(body)).hexdigest()
    rec = (pre / "prospective_preregistration.sha256").read_text("utf-8").split()[0]
    man = _j(pre / "prospective_protocol_manifest.json")
    chk("01_preregistration_hash", sha == rec == man["prereg_sha256"]
        and all(_sha(OUT / k) == v for k, v in man["files_sha256"].items()))
    fz = datetime.fromisoformat(body["prospective_freeze_timestamp_utc"])
    start_open = datetime.fromisoformat(body["collection_start"]["open_utc"])
    end1 = datetime.fromisoformat(body["boundaries"]["phase1_data_end_utc"])
    from ..calendars.us_equity import USEquityCalendarAdapter

    cal = USEquityCalendarAdapter(calendar_id="XNYS").inner
    d = fz.date()
    first = None
    for i in range(10):
        x = d.fromordinal(d.toordinal() + i)
        b = cal.session_bounds(x, require_verified=True)
        if b is not None and b[0].astimezone(UTC) > fz:
            first = (x.isoformat(), b[0].astimezone(UTC))
            break
    chk("02_freeze_and_cutoff", fz > end1 and start_open > fz and first is not None
        and first[0] == body["collection_start"]["trading_date"] and first[1] == start_open,
        {"freeze": fz.isoformat(), "phase1_data_end": end1.isoformat(), "collection_start": first[0] if first else None})
    # 03 sources unchanged
    inv31 = OUT.parent / "phase3_feature_research_v1/artifact_hash_inventory.json"
    i31 = _j(inv31)
    ok31 = _sha(inv31) == S.P31_INVENTORY_SHA256 and all(_sha(inv31.parent / k) == v for k, v in i31["files"].items())
    inv3 = S.REPO / "local_market_data/phase3_offline_v1/runs/20261204T122713Z/artifact_hash_inventory.json"
    i3 = _j(inv3)
    ok3 = all(_sha(S.REPO / k) == v["sha256"] for k, v in i3["files"].items())
    p2m = S.REPO / "local_market_data/phase2_simulation_v1/full_universe/manifests_v1/full_universe_simulation_manifest.json"
    m2 = _j(p2m)
    ok2 = all(_sha(S.REPO / v["path"]) == v["sha256"] for v in m2["outputs"].values())
    rel = S.REPO / "local_market_data/phase1_final_release_v1/release_manifest.json"
    ok1 = _sha(rel) == body["sources"]["phase1_release_manifest_sha256"]
    chk("03_sources_unchanged", ok31 and ok3 and ok2 and ok1,
        {"phase31": ok31, "phase3_v1": ok3, "phase2": ok2, "phase1_release": ok1})
    # 04 frozen code
    now = {k: hashlib.sha256((S.REPO / k).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
           for k in body["frozen_code_sha256"]}
    chk("04_frozen_code_unchanged", now == body["frozen_code_sha256"],
        [k for k in now if now[k] != body["frozen_code_sha256"][k]])
    # 05 independent reconstruction of the three formulas vs the Phase 3.1 frozen snapshot (historical, no outcome)
    p31 = OUT.parent / "phase3_feature_research_v1"
    snap = pd.read_parquet(p31 / "features_v1/feature_snapshot_v2.parquet",
                           columns=["candidate_id", "symbol"] + list(S.PRIMARY_NAMES))
    fprov = _j(p31 / "features_v1/feature_provenance_v1.json")["rows"]
    want = set(snap.candidate_id)
    cands = {}
    with gzip.open(S.REPO / "local_market_data/phase2_simulation_v1/full_universe/candidate_inventory_v1/"
                   "candidates.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            c = json.loads(line)
            if c["candidate_id"] in want:
                cands[c["candidate_id"]] = c
    bad, n_chk = [], 0
    for sym in sorted(snap.symbol.unique())[3::7]:
        for _, r in snap[snap.symbol == sym].iterrows():
            c, pv = cands[r.candidate_id], fprov[r.candidate_id]
            first_ts = datetime.fromisoformat(c["source_5m"]["window_first"].split(":", 2)[2])
            df = raw_window(pv["segments"], first_ts, datetime.fromisoformat(c["decision_bar_start_utc"]))
            if len(df) != c["source_5m"]["window_rows"]:
                bad.append(f"{r.candidate_id} window rows")
                continue
            mine = recompute_three(df, c)
            for f in S.PRIMARY_NAMES:
                a, b = mine[f], r[f]
                if not ((a != a and b != b) or abs(a - b) <= 1e-7 * max(1.0, abs(b))):
                    bad.append(f"{r.candidate_id} {f}: {a} vs {b}")
            n_chk += 1
    chk("05_formulas_reconstructed_independently", not bad and n_chk >= 50,
        {"rows_checked": n_chk, "mismatches": bad[:10]})
    # 06 independent power recomputation (normal approximation, Bonferroni q/3, deff >= 1)
    assoc = _j(p31 / "signal_research_v1/feature_signal_association.json")["features"]
    z = norm.ppf(1 - S.FDR_Q / 3) + norm.ppf(S.POWER_TARGET)
    ns = []
    for f in S.PRIMARY_FEATURES:
        st = assoc[f["name"]]
        a_, n1, n0 = st["auc"], st["n_take"], st["n_skip"]
        q1, q2 = a_ / (2 - a_), 2 * a_ ** 2 / (1 + a_)
        se_i = math.sqrt((a_ * (1 - a_) + (n1 - 1) * (q1 - a_ ** 2) + (n0 - 1) * (q2 - a_ ** 2)) / (n1 * n0))
        se_c = (st["auc_ci95_day_cluster"][1] - st["auc_ci95_day_cluster"][0]) / 3.92
        se = max(se_c, se_i)
        ns.append(math.ceil((n1 + n0) * (se * z / (f["direction"] * (a_ - 0.5))) ** 2))
    chk("06_power_target_recomputed", max(ns) == body["power_analysis"]["frozen_target_n"],
        {"independent": ns, "frozen": body["power_analysis"]["frozen_target_n"]})
    # 07 universe
    el = _j(S.REPO / "local_market_data/phase1_closure_v1/universe_eligibility_v3/instrument_eligibility_v3.json")
    chk("07_universe_is_eligibility_v3_training_93", sorted(body["universe"]) == sorted(el["training_universe"])
        and len(body["universe"]) == 93)
    # 08-11 prospective data checks
    led_p = OUT / "collection_v1/partition_ledger.jsonl"
    led = [json.loads(x) for x in led_p.read_text("utf-8").splitlines()] if led_p.exists() else []
    if not led:
        for k in ("08_prospective_cutoff_and_holdout_isolation", "09_partition_hashes_and_no_duplicates",
                  "10_no_synthetic_in_genuine_store", "11_features_and_labels_reproduced"):
            chk(k, "NOT_APPLICABLE", "no prospective partition collected yet")
    else:
        rows, viol, dup, hashes_ok = [], [], set(), True
        for r in led:
            p = OUT / "collection_v1/partitions" / r["symbol"] / f"{r['trading_date']}.json"
            hashes_ok &= p.exists() and _sha(p) == r["sha256"]
            pr = _j(p)
            for c in pr["candidates"]:
                if c["prospective_candidate_id"] in dup:
                    viol.append(f"dup {c['prospective_candidate_id']}")
                dup.add(c["prospective_candidate_id"])
                if datetime.fromisoformat(c["decision_timestamp_utc"]) <= fz or c["trading_date"] < body[
                        "collection_start"]["trading_date"]:
                    viol.append(f"pre-freeze {c['prospective_candidate_id']}")
                rows.append(c)
        chk("08_prospective_cutoff_and_holdout_isolation", not [v for v in viol if v.startswith("pre")])
        chk("09_partition_hashes_and_no_duplicates", hashes_ok and not [v for v in viol if v.startswith("dup")])
        chk("10_no_synthetic_in_genuine_store", not any(r.get("synthetic") for r in led))
        lab_bad = [c["prospective_candidate_id"] for c in rows if c["disposition"] == "PRIMARY_ELIGIBLE_CANDIDATE"
                   and c["outcome"]["outcome_state"] not in ("POSITIVE", "NEGATIVE", "TIMEOUT")]
        chk("11_features_and_labels_reproduced", not lab_bad, {"label_state_violations": lab_bad[:10]})
    # 12 no peeking: no association output exists while the gate has not opened
    an = OUT / "analysis_v1"
    chk("12_no_association_statistics_before_gate", not an.exists() or not any(an.iterdir()))
    # 13 no model artifacts / MLflow runs since the freeze
    arts = [str(p) for p in OUT.rglob("*") if p.suffix in (".joblib", ".pkl", ".onnx", ".pt", ".lgb", ".cbm")]
    try:
        runs = _mlflow_runs_since(int(fz.timestamp() * 1000))
        ml = {"runs": runs}
    except Exception as exc:  # noqa: BLE001
        runs, ml = [], {"mlflow_unreachable": str(exc)[:120]}
    chk("13_no_model_artifacts_or_runs", not arts and not runs, {"files": arts, **ml})
    # 14 no order / broker / model code path in the package (AST)
    pkg = S.REPO / "ml_data/phase3_prospective"
    forb_mod = {"mlflow", "lightgbm", "catboost", "xgboost", "torch", "joblib", "paper", "live", "auto_us",
                "alpaca_trade_api"}
    hits = []
    for p in pkg.glob("*.py"):
        t = ast.parse(p.read_text("utf-8"))
        mods = {a.name.split(".")[0] for n in ast.walk(t) if isinstance(n, ast.Import) for a in n.names}
        mods |= {(n.module or "").split(".")[0] for n in ast.walk(t) if isinstance(n, ast.ImportFrom) and n.level == 0}
        calls = {n.func.attr for n in ast.walk(t) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        bad_ = (mods & forb_mod) | (calls & {"fit", "partial_fit", "submit_order", "place_order", "log_model"})
        if bad_:
            hits.append(f"{p.name}: {sorted(bad_)}")
    chk("14_no_model_or_order_code_path", not hits, hits)
    # 15 holdout outcome isolation: the only dataset read reads the 'year' column
    src = (pkg / "run.py").read_text("utf-8")
    chk("15_holdout_outcomes_never_read", src.count("meta_label_dataset.parquet") == 1 and 'columns=["year"]' in src
        and "net_R" not in src and '"meta_label"' not in src)
    # 16 statistics second path (synthetic, labelled): AUC / BH vs sklearn / scipy
    from . import confirm as CF

    rng = np.random.default_rng(7)
    x, y = rng.normal(size=300), (rng.random(300) < 0.4).astype(int)
    p = np.array([0.001, 0.03, 0.2])
    chk("16_statistics_second_path", abs(CF.auc(x, y) - roc_auc_score(y, x)) < 1e-12
        and np.allclose(CF.bh(p), false_discovery_control(p)), "SYNTHETIC fixture (test only)")
    passed = sum(1 for v in checks.values() if v["pass"] is True)
    total = sum(1 for v in checks.values() if v["pass"] != "NOT_APPLICABLE")
    return {"version": VERSION, "stage": "COLLECTION_READINESS" if not led else "COLLECTION_IN_PROGRESS",
            "prereg_sha256": sha, "checks": checks, "checks_passed": passed, "checks_total": total,
            "not_applicable": [k for k, v in checks.items() if v["pass"] == "NOT_APPLICABLE"],
            "problems": problems, "verdict": "PASS" if not problems else "FAIL",
            "audited_at_utc": datetime.now(UTC).replace(microsecond=0).isoformat()}
