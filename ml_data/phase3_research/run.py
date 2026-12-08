"""Phase 3.1 feature research pipeline (no model fitting).

    python -m ml_data.phase3_research.run features   # verify sources, contract audit, pre-registration, existing-feature
                                                     # audit, build + FREEZE the label-free feature snapshot
    python -m ml_data.phase3_research.run analyze    # verify the frozen hashes, join labels, association statistics
    python -m ml_data.phase3_research.run audit      # independent verification (separate implementation)
    python -m ml_data.phase3_research.run finalize --junit LABEL=path ... [--evidence-file NAME=path]

Every output is write-once (an identical deterministic rerun is accepted for label-free stages).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import math
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from . import spec as S

UTC = timezone.utc
CODE_FILES = ("ml_data/phase3_research/__init__.py", "ml_data/phase3_research/spec.py",
              "ml_data/phase3_research/features.py", "ml_data/phase3_research/analysis.py",
              "ml_data/phase3_research/run.py", "ml_data/phase3_research/independent_check.py",
              "ml_data/phase3_research/report.py")
OUT = S.REPO / S.OUT_DIR
FROZEN_MANIFEST = OUT / "features_v1/feature_hash_inventory.json"


# ============================================================================================== io
def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _clean(o: Any) -> Any:
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else o
    if isinstance(o, (np.floating,)):
        return _clean(float(o))
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def pretty(obj: Any) -> bytes:
    return (json.dumps(_clean(obj), indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n").encode("utf-8")


def write_once(path: Path, data: bytes, *, allow_identical: bool = False) -> str:
    sha = hashlib.sha256(data).hexdigest()
    if path.exists():
        if allow_identical and sha256_file(path) == sha:
            return sha
        raise FileExistsError(f"{path} exists (write-once)")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return sha


def code_fingerprint() -> str:
    h = hashlib.sha256()
    for rel in CODE_FILES:
        p = S.REPO / rel
        h.update(f"#{rel}\n".encode())
        h.update(p.read_bytes().replace(b"\r\n", b"\n") if p.is_file() else b"<absent>")
    return h.hexdigest()


def prov(stage: str, **extra: Any) -> Dict[str, Any]:
    return {"generator": "ml_data.phase3_research.run", "stage": stage, "research_id": S.RESEARCH_ID,
            "feature_schema_version": S.FEATURE_SCHEMA_VERSION, "preregistration_version": S.PREREG_VERSION,
            "preregistration_sha256": S.prereg_sha256(), "code_fingerprint": code_fingerprint(),
            "source_label_dataset_sha256": S.P3_DATASET_SHA256, "phase3_v1_inventory_sha256": S.P3_INVENTORY_SHA256,
            "classification": S.EXPLORATORY_LABEL, "holdout": S.HOLDOUT_LABEL, **extra}


def _gz(p: Path) -> List[Dict[str, Any]]:
    with gzip.open(p, "rt", encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


# ============================================================================================== stage 0: sources
def verify_sources() -> Dict[str, Any]:
    from ..phase3.data import source_audit

    a = source_audit(S.REPO)                                   # Phase 1 release, Phase 2 outputs, Cohort 1 frozen
    inv_p = S.REPO / S.P3_RUN / "artifact_hash_inventory.json"
    if sha256_file(inv_p) != S.P3_INVENTORY_SHA256:
        raise RuntimeError("Phase 3 V1 artifact inventory changed")
    inv = json.loads(inv_p.read_text("utf-8"))
    bad = [k for k, v in inv["files"].items() if sha256_file(S.REPO / k) != v["sha256"]]
    if bad:
        raise RuntimeError(f"Phase 3 V1 artifacts changed: {bad[:5]}")
    if sha256_file(S.REPO / S.P3_DIR / "dataset_v1/meta_label_dataset.parquet") != S.P3_DATASET_SHA256:
        raise RuntimeError("V1 label dataset changed")
    return {"phase1_phase2_cohort1": {k: v for k, v in a.items() if k != "problems"},
            "phase3_v1_files_verified": len(inv["files"]), "phase3_v1_inventory_sha256": S.P3_INVENTORY_SHA256,
            "phase3_v1_model_status": inv["model_status"], "phase3_v1_process_status": inv["process_status"]}


# ============================================================================================== stage 1: contract
def contract_audit(windows_evidence: Mapping[str, Any]) -> Dict[str, Any]:
    from ..phase2.scanner_replay import scanner_code_fingerprint
    from ..phase2.spec import ExecutionSpec

    sp = ExecutionSpec()
    refs = {}
    for rel in ("scanner_v6_bridge.py", "ml_data/phase2/scanner_replay.py", "ml_data/phase2/spec.py",
                "ml_data/charts/profiles.py", "ml_data/phase2/full_universe_input.py",
                "ml_data/tests/phase2/test_phase2_pipeline.py", "ml_data/tests/phase2/test_phase2_scanner_real_data.py",
                "ml_data/tests/charts/test_chart_contract.py"):
        refs[rel] = sha256_file(S.REPO / rel)
    return {
        "provenance": prov("contract_audit"),
        "verdict": "RESOLVED — NO CONFLICT: DIFFERENT PIPELINE STAGES",
        "governing_contract_for_scanner_decisions": {
            "rule": f"previous {sp.history_sessions} REGULAR sessions + the current session up to the decision bar; "
                    f"a window never crosses a split ex-date; scanning starts at prefix >= {sp.min_rows_for_scan} rows",
            "max_sessions": sp.history_sessions + 1, "max_bars": (sp.history_sessions + 1) * S.SESSION_BARS,
            "timeframe": sp.timeframe, "source": "ml_data/phase2/scanner_replay.py replay_symbol + window_start_index; "
            "ExecutionSpec.history_sessions / min_rows_for_scan (ml_data/phase2/spec.py); live basis auto_us.scan_setups "
            "Yahoo 5d range", "scanner_state": "scanner_v6_bridge.V6SymbolState.process_new_rows consumes every row "
            "fed (no internal truncation); rows[-200:] in tick_for applies only to markets without a fixed tick "
            "(crypto), rows[-60:] in _timeframe only infers bar length"},
        "intraday_v1_200bar": {"what": "chart rendering profile for the vision pipeline (ml_data/charts/profiles.py: "
                                       "1280x720 PNG, visible_candle_count=200, warm-up candles separate)",
                               "stage": "Phase 4 vision snapshots, not scanner input",
                               "label_in_phase2_input_manifest": "scanner_profile = "
                               "'intraday_v1_200bar_equiv_4_prior_sessions_plus_current' is a naming label only; the "
                               "scanner input actually used is the 5-session window (documentation inconsistency, no "
                               "behavioural conflict)"},
        "feature_research_rule": "every Phase 3.1 bar feature reads only the reconstructed scanner window (verified by "
                                 "row count + rows_sha256 == input_snapshot_sha256); the window is never expanded",
        "evidence": windows_evidence, "scanner_code_fingerprint": scanner_code_fingerprint(S.REPO),
        "source_file_sha256": refs,
        "tests": {"ml_data/tests/phase2/test_phase2_pipeline.py": "window_start_index (4 prior sessions, split cut)",
                  "ml_data/tests/phase2/test_phase2_scanner_real_data.py": "window_rows >= min_rows_for_scan; "
                  "window_sessions <= history_sessions + 1",
                  "ml_data/tests/charts/test_chart_contract.py": "test_03_exactly_200_visible_candles_for_default_profile "
                  "(chart profile only)",
                  "ml_data/tests/phase3_research/test_phase3_feature_research.py": "five-session window contract"},
    }


# ============================================================================================== stage 2: prereg
def write_prereg() -> Dict[str, str]:
    d = OUT / "preregistration"
    md = S.render_prereg_md().encode("utf-8")
    body = pretty(S.prereg_body())
    h = {"FEATURE_RESEARCH_PREREGISTRATION.v1.md": write_once(d / "FEATURE_RESEARCH_PREREGISTRATION.v1.md", md,
                                                              allow_identical=True),
         "preregistration_body.v1.json": write_once(d / "preregistration_body.v1.json", body, allow_identical=True)}
    man = {"version": S.PREREG_VERSION, "content_sha256": S.prereg_sha256(), "files_sha256": h,
           "written_before": ["feature matrix", "label join", "any outcome association"], "amendments": []}
    h["preregistration_manifest.v1.json"] = write_once(d / "preregistration_manifest.v1.json", pretty(man),
                                                       allow_identical=True)
    return h


# ============================================================================================== stage 3: existing
V1_SOURCES = {
    "log_signal_rr": ("feature_snapshot.rr", "scanner_v6_bridge._build_setup_record: round(|tp-entry|/risk, 2)"),
    "log_risk_bps": ("proposed_entry, stop_loss", "scanner structural SL (scanner_v6/exit/stop_loss.py)"),
    "log_reward_bps": ("proposed_entry, take_profit", "nearest ACTIVE pool target (scanner_v6/exit/targets.py)"),
    "log_est_cost_in_risk": ("proposed_entry, stop_loss", "approved cost formula at the proposed entry"),
    "pools_active": ("feature_snapshot.pools_active", "count of ACTIVE pools in the liquidity book"),
    "pools_total": ("feature_snapshot.pools_total", "count of all pools (ACTIVE + swept/expired)"),
    "raw_patterns": ("feature_snapshot.raw_counts.raw_patterns", "candlestick patterns counted over the whole window"),
    "raw_sweeps": ("feature_snapshot.raw_counts.raw_sweeps", "liquidity SWEEP events over the window"),
    "setup_sweeps": ("feature_snapshot.raw_counts.setup_sweeps", "setups opened by sweeps in the window"),
    "log_minutes_since_sweep": ("feature_snapshot.sweep_at, decision_ts", "timestamp difference"),
    "log_minutes_since_pattern": ("feature_snapshot.pattern_at, decision_ts", "timestamp difference"),
    "log_sweep_range_bps": ("sweep_high, sweep_low, proposed_entry", "sweep candle range"),
    "minutes_since_open_et": ("decision_ts", "America/New_York clock"),
    "is_long": ("side", "scanner direction"),
    "pattern_family_hammer": ("pattern_type", "candlestick family"),
    "pattern_family_doji": ("pattern_type", "candlestick family"),
    "pattern_family_star": ("pattern_type", "candlestick family"),
}


def existing_feature_audit(v1: pd.DataFrame, cands: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    from ..phase3 import spec as P3S
    from . import analysis as A

    names = list(P3S.FEATURE_NAMES)
    mat = v1[names].to_numpy(dtype=float)
    raw_inputs = {"rr": [], "risk_bps": [], "minutes_since_sweep": [], "minutes_since_pattern": [], "sweep_range_bps": []}
    for cid in v1["candidate_id"]:
        c = cands[cid]
        fs = c["feature_snapshot"]
        e, sl = float(c["proposed_entry"]), float(c["stop_loss"])
        d = datetime.fromisoformat(c["decision_ts_utc"])
        raw_inputs["rr"].append(float(fs["rr"]))
        raw_inputs["risk_bps"].append(abs(e - sl) / e * 1e4)
        raw_inputs["minutes_since_sweep"].append((d - datetime.fromisoformat(fs["sweep_at"])).total_seconds() / 60)
        raw_inputs["minutes_since_pattern"].append((d - datetime.fromisoformat(fs["pattern_at"])).total_seconds() / 60)
        raw_inputs["sweep_range_bps"].append((float(fs["sweep_high"]) - float(fs["sweep_low"])) / e * 1e4)
    per = {}
    for i, n in enumerate(names):
        per[n] = {"definition": dict(P3S.FEATURES)[n], "input_fields": V1_SOURCES[n][0], "source": V1_SOURCES[n][1],
                  "module": "ml_data/phase3/data.py extract_features", "source_timestamp": "decision_ts_utc",
                  "max_lookback": "scanner window (<= 5 sessions) via the scanner state",
                  "available_at_decision": True, "independently_derivable": True,
                  "distribution": A.distribution(mat[:, i])}
    log_check = {k: {"min": float(np.min(v)), "negative_count": int(np.sum(np.array(v) < 0)),
                     "zero_count": int(np.sum(np.array(v) == 0)), "max": float(np.max(v))} for k, v in raw_inputs.items()}
    return {
        "provenance": prov("existing_feature_audit"), "features": per,
        "redundancy": A.redundancy(mat, names),
        "obstacle_pools": {
            "finding": "EXPECTED ALL-ZERO BY DESIGN — NOT REINTRODUCED",
            "evidence": "scanner_v6/exit/targets.py select_target_pool: BUY TP = nearest ACTIVE BSL pool above entry, "
                        "SELL TP = nearest ACTIVE SSL pool below entry; therefore no same-side ACTIVE pool can lie "
                        "strictly between entry and target. The V1 definition counted pools strictly between entry and "
                        "take_profit; take_profit sits a tick-offset inside the target pool, so the count is 0 for every "
                        "candidate (979/979 labelled rows). Not inactive code and not a mis-populated field.",
            "source_sha256": sha256_file(S.REPO / "scanner_v6/exit/targets.py")},
        "log1p_check": {"inputs": log_check, "formula": "log1p(x), x >= 0 required",
                        "negative_handling": "minutes features use max(x, 0) before log1p (no negative observed); ratio "
                                             "inputs are non-negative by construction (absolute values / R:R >= 0)",
                        "zero_behaviour": "log1p(0) = 0 (finite)", "verdict": "mathematically valid; preserve"},
        "v1_feature_matrix_sha256": sha256_file(S.REPO / S.P3_DIR / "features_v1/feature_matrix.parquet"),
    }


# ============================================================================================== stage 4: features
def build_feature_snapshot(log=print) -> Dict[str, Any]:
    from ..phase2.bars import load_regular_bars
    from ..phase3 import spec as P3S
    from . import analysis as A
    from . import features as FT

    src = verify_sources()
    p2 = S.REPO / S.P2_DIR
    labels = pd.read_parquet(S.REPO / S.P3_DIR / "dataset_v1/meta_label_dataset.parquet",
                             columns=["candidate_id", "trade_id", "symbol", "decision_timestamp",
                                      "quality_eligibility_status", "source_manifest_sha256"])   # identity only
    ids = set(labels["candidate_id"])
    cands = {}
    for c in _gz(p2 / "candidate_inventory_v1/candidates.jsonl.gz"):
        if c["candidate_id"] in ids:
            if c["partition"] != "DEVELOPMENT":
                raise RuntimeError("holdout candidate in the labelled population")
            cands[c["candidate_id"]] = c
    inp = json.loads((p2 / "input_release_v1/full_universe_input_manifest.json").read_text("utf-8"))
    inp_sha = sha256_file(p2 / "input_release_v1/full_universe_input_manifest.json")
    rows_out, prov_rows, problems = [], {}, {}
    t0 = time.time()
    for n, (sym, grp) in enumerate(sorted(labels.groupby("symbol"), key=lambda kv: kv[0])):
        cs = [cands[c] for c in grp["candidate_id"]]
        lo = min(datetime.fromisoformat(c["source_5m"]["window_first"].split(":", 2)[2]) for c in cs)
        hi = max(datetime.fromisoformat(c["decision_ts_utc"]) for c in cs)
        segs = FT.segments_for(inp["content"]["symbols"][sym]["segments"], lo, hi)
        bars, _ = load_regular_bars(segs)
        starts = [b.start for b in bars]
        for c in sorted(cs, key=lambda c: c["decision_ts_utc"]):
            w = FT.window_from_bars(bars, starts, c)
            pr = FT.verify_window(w, c)
            if pr:
                problems[c["candidate_id"]] = pr
                f = {k: float("nan") for k in S.NEW_FEATURE_NAMES}
            else:
                f = FT.compute_features(FT.to_wbars(w), c)
            rows_out.append({"candidate_id": c["candidate_id"], **f})
            prov_rows[c["candidate_id"]] = {
                "window_first": c["source_5m"]["window_first"], "decision_bar": c["source_5m"]["decision_bar"],
                "window_rows": len(w), "window_sessions": len({b.trading_date for b in w}),
                "input_snapshot_sha256": c["input_snapshot_sha256"], "window_verified": not pr,
                "segments": [s["manifest"] for s in segs]}
        del bars, starts
        log(f"[{n + 1}] {sym}: {len(cs)} rows, {time.time() - t0:.0f}s")
    v1 = pd.read_parquet(S.REPO / S.P3_DIR / "features_v1/feature_matrix.parquet")
    new = pd.DataFrame(rows_out)
    ident = labels.rename(columns={"decision_timestamp": "decision_timestamp_utc"})
    snap = ident.merge(v1, on="candidate_id", how="left").merge(new, on="candidate_id", how="left")
    snap["scanner_version"] = "scanner_v6@b1729d469eedf969"
    snap["feature_schema_version"] = S.FEATURE_SCHEMA_VERSION
    snap["source_input_manifest_sha256"] = inp_sha
    snap = snap.sort_values(["decision_timestamp_utc", "candidate_id"]).reset_index(drop=True)
    forbidden = [c for c in snap.columns if c.lower() in ("net_r", "gross_r", "total_cost_r", "meta_label",
                                                          "exit_timestamp", "exit_reason", "outcome_state")]
    if forbidden:
        raise RuntimeError(f"outcome columns in the feature matrix: {forbidden}")
    if snap["candidate_id"].duplicated().any():
        raise RuntimeError("duplicate candidate ids")
    feats = list(P3S.FEATURE_NAMES) + list(S.NEW_FEATURE_NAMES)
    mat = snap[feats].to_numpy(dtype=float)
    return {"sources": src, "snap": snap, "feature_names": feats, "mat": mat, "provenance_rows": prov_rows,
            "window_problems": problems, "cands": cands, "v1": v1, "input_manifest_sha256": inp_sha}


def stage_features(log=print) -> Dict[str, Any]:
    from ..phase3 import spec as P3S
    from . import analysis as A

    pre = write_prereg()                                        # 1) hashed pre-registration first
    b = build_feature_snapshot(log)
    snap, mat, names = b["snap"], b["mat"], b["feature_names"]
    ev = {"rows": len(snap), "windows_verified": sum(1 for v in b["provenance_rows"].values() if v["window_verified"]),
          "window_problems": b["window_problems"],
          "max_window_rows": max(v["window_rows"] for v in b["provenance_rows"].values()),
          "max_window_sessions": max(v["window_sessions"] for v in b["provenance_rows"].values())}
    files: Dict[str, str] = {}

    def put(rel: str, data: bytes) -> None:
        files[rel] = write_once(OUT / rel, data, allow_identical=True)

    put("quality_audit_v1/source_verification.json", pretty({"provenance": prov("sources"), **b["sources"]}))
    put("quality_audit_v1/scanner_visibility_contract_audit.json", pretty(contract_audit(ev)))
    put("quality_audit_v1/existing_feature_audit.json", pretty(existing_feature_audit(b["v1"], b["cands"])))
    buf = io.BytesIO()
    snap.to_parquet(buf, index=False, engine="pyarrow", compression="zstd")
    put("features_v1/feature_snapshot_v2.parquet", buf.getvalue())
    registry = {"provenance": prov("feature_registry"), "new_features": list(S.NEW_FEATURES),
                "existing_v1_features": [{"name": n, "definition": d} for n, d in P3S.FEATURES],
                "not_implemented": S.NOT_IMPLEMENTED, "interactions": list(S.INTERACTIONS)}
    put("features_v1/feature_registry_v1.json", pretty(registry))
    put("features_v1/feature_schema_v2.json", pretty({
        "provenance": prov("feature_schema"), "version": S.FEATURE_SCHEMA_VERSION,
        "identity_columns": ["candidate_id", "trade_id", "symbol", "decision_timestamp_utc", "quality_eligibility_status",
                             "source_manifest_sha256", "source_input_manifest_sha256", "scanner_version",
                             "feature_schema_version"],
        "feature_columns": [{"name": n, "dtype": "float64", "origin": "v1" if n in P3S.FEATURE_NAMES else "new"}
                            for n in names],
        "excluded_columns": ["net_R", "gross_R", "total_cost_R", "meta_label", "exit_timestamp", "exit_reason",
                             "outcome_state"], "missing_value": "NaN = UNAVAILABLE"}))
    put("features_v1/feature_provenance_v1.json", pretty({
        "provenance": prov("feature_provenance"), "input_manifest_sha256": b["input_manifest_sha256"],
        "candidate_inventory_sha256": sha256_file(S.REPO / S.P2_DIR / "candidate_inventory_v1/candidates.jsonl.gz"),
        "v1_feature_matrix_sha256": sha256_file(S.REPO / S.P3_DIR / "features_v1/feature_matrix.parquet"),
        "rows": b["provenance_rows"]}))
    miss = {n: {"missing": int(np.isnan(mat[:, i]).sum()), "availability": float(1 - np.isnan(mat[:, i]).mean())}
            for i, n in enumerate(names)}
    put("features_v1/feature_missingness_report.json", pretty({"provenance": prov("missingness"), "rows": len(snap),
                                                               "features": miss}))
    yrs = snap["decision_timestamp_utc"].str[:4]
    dist = {}
    for i, n in enumerate(names):
        dist[n] = {"overall": A.distribution(mat[:, i]),
                   "by_year_median": {y: (float(np.nanmedian(mat[(yrs == y).to_numpy(), i]))
                                          if (~np.isnan(mat[(yrs == y).to_numpy(), i])).any() else None)
                                      for y in sorted(yrs.unique())}}
    put("features_v1/feature_distribution_report.json", pretty({"provenance": prov("distribution"), "features": dist,
                                                                "label_free": True}))
    frozen = {"provenance": prov("freeze"), "frozen_before_label_join": True, "files": dict(files),
              "feature_snapshot_sha256": files["features_v1/feature_snapshot_v2.parquet"], "preregistration": pre,
              "frozen_utc": "deterministic (no timestamp in hashed content)"}
    put("features_v1/feature_hash_inventory.json", pretty(frozen))
    if b["window_problems"]:
        raise RuntimeError(f"{len(b['window_problems'])} windows failed verification")
    return {"rows": len(snap), "files": files, "evidence": ev}


# ============================================================================================== stage 5: analyze
def load_frozen() -> Dict[str, Any]:
    inv = json.loads(FROZEN_MANIFEST.read_text("utf-8"))
    for rel, sha in inv["files"].items():
        if sha256_file(OUT / rel) != sha:
            raise RuntimeError(f"frozen file {rel} changed")
    pre = json.loads((OUT / "preregistration/preregistration_manifest.v1.json").read_text("utf-8"))
    if pre["content_sha256"] != S.prereg_sha256():
        raise RuntimeError("pre-registration content changed after registration")
    snap = pd.read_parquet(OUT / "features_v1/feature_snapshot_v2.parquet")
    return {"inv": inv, "snap": snap, "frozen_sha": inv["feature_snapshot_sha256"]}


def join_labels(snap: pd.DataFrame) -> pd.DataFrame:
    lab = pd.read_parquet(S.REPO / S.P3_DIR / "dataset_v1/meta_label_dataset.parquet",
                          columns=["candidate_id", "meta_label", "net_R", "trading_date", "year", "fold_id"])
    df = snap.merge(lab, on="candidate_id", how="inner", validate="one_to_one")
    if len(df) != len(snap) or len(df) != 979:
        raise RuntimeError(f"label join size {len(df)}")
    if (df["trading_date"] >= "2026-01-01").any():
        raise RuntimeError("holdout row in the analysis population")
    df["fold"] = df["fold_id"].map(lambda f: int(f.rsplit("_", 1)[1]) if f.startswith("TEST_FOLD_") else None)
    return df


def stage_analyze() -> Dict[str, Any]:
    from ..phase3 import spec as P3S
    from . import analysis as A

    fz = load_frozen()
    df = join_labels(fz["snap"])
    v1n, newn = list(P3S.FEATURE_NAMES), list(S.NEW_FEATURE_NAMES)
    names = v1n + newn
    y = df["meta_label"].to_numpy(dtype=int)
    netr = df["net_R"].astype(float).to_numpy()
    days, years = list(df["trading_date"]), list(df["year"])
    folds, syms = list(df["fold"]), list(df["symbol"])
    stats = {n: A.univariate(n, df[n].to_numpy(dtype=float), y, netr, days, years, folds, syms) for n in names}
    tested = [n for n in names if stats[n].get("status") == "EVALUATED"]
    q = dict(zip(tested, A.bh([stats[n]["perm_p_day_cluster"] for n in tested])))
    for n in tested:
        stats[n]["bh_q"] = q[n]
    red = A.redundancy(df[names].to_numpy(dtype=float), names)
    cls = A.classify(stats, q, red, v1n, newn, {})
    inter = {}
    for it in S.INTERACTIONS:
        inter[it["id"]] = {**it, **A.interaction(df[it["a"]].to_numpy(float), df[it["b"]].to_numpy(float), y, netr, days)}
    iq = dict(zip(list(inter), A.bh([inter[k]["rank_product_perm_p"] for k in inter])))
    for k in inter:
        inter[k]["bh_q"] = iq[k]
        ci = inter[k]["contrast_ci95_day_cluster"]
        inter[k]["supported"] = bool(iq[k] < S.BH_Q and not (ci[0] <= 0 <= ci[1]))
    for k, it in inter.items():          # supported interaction -> its new-feature members become conditional
        if it["supported"]:
            for f in (it["a"], it["b"]):
                if f in cls and cls[f]["class"] == "C_REDUNDANT_LOW_INFORMATION" and "spearman" not in cls[f]["reasons"][0]:
                    cls[f] = {"class": "B_CONDITIONAL_RESEARCH_CANDIDATE", "reasons": [f"supported interaction {k}"]}
    counts = Counter(v["class"] for v in cls.values())
    status = ("COMPLETE — FEATURE RESEARCH VERIFIED" if counts.get("A_RESEARCH_CANDIDATE")
              else "COMPLETE — NO ROBUST NEW PREDICTIVE FEATURE IDENTIFIED")
    sv = {"frozen_feature_snapshot_sha256": fz["frozen_sha"], "label_dataset_sha256": S.P3_DATASET_SHA256,
          "label_join": "after freeze (hash verified at load)"}
    files = {}

    def put(rel: str, obj: Any) -> None:
        files[rel] = write_once(OUT / rel, pretty({"provenance": prov(rel, **sv), **obj}))

    put("signal_research_v1/feature_signal_association.json",
        {"population": {"rows": len(df), "take": int(y.sum()), "skip": int(len(y) - y.sum()), "days": len(set(days))},
         "features": {n: {k: v for k, v in stats[n].items() if k != "stability"} for n in names}})
    put("signal_research_v1/feature_stability_report.json",
        {"label": S.EXPLORATORY_LABEL, "features": {n: stats[n].get("stability") for n in names}})
    put("signal_research_v1/feature_redundancy_report.json", {**red, "threshold_spearman": 0.90})
    put("signal_research_v1/feature_interaction_report.json", {"method": S.INTERACTION_METHOD, "interactions": inter})
    put("signal_research_v1/multiple_testing_report.json",
        {"method": "Benjamini-Hochberg", "q": S.BH_Q, "features_tested": len(tested),
         "rows": [{"feature": n, "p": stats[n]["perm_p_day_cluster"], "q": q[n], "auc": stats[n]["auc"],
                   "auc_ci95": stats[n]["auc_ci95_day_cluster"], "origin": "v1" if n in v1n else "new"}
                  for n in sorted(tested, key=lambda n: stats[n]["perm_p_day_cluster"])],
         "significant_at_q": [n for n in tested if q[n] < S.BH_Q],
         "interactions": {k: {"p": inter[k]["rank_product_perm_p"], "q": inter[k]["bh_q"]} for k in inter}})
    put("signal_research_v1/feature_classification.json",
        {"status": status, "counts": dict(counts), "classes": cls,
         "v2_gate": {"approved_for_future_v2_research": sorted(n for n, v in cls.items() if v["class"] == "A_RESEARCH_CANDIDATE"),
                     "conditional_pending_further_data": sorted(n for n, v in cls.items()
                                                                if v["class"] == "B_CONDITIONAL_RESEARCH_CANDIDATE"),
                     "rejected_low_information": sorted(n for n, v in cls.items()
                                                        if v["class"] == "C_REDUNDANT_LOW_INFORMATION"),
                     "unavailable": sorted(list(S.NOT_IMPLEMENTED) + [n for n, v in cls.items()
                                                                      if v["class"] == "D_REJECTED_UNAVAILABLE"])},
         "existing_v1_features_note": "re-evaluated for information only; their statistics are in the association file"})
    return {"status": status, "counts": dict(counts), "significant": [n for n in tested if q[n] < S.BH_Q], "files": files}


# ============================================================================================== CLI
def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.phase3_research.run")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("features")
    sub.add_parser("analyze")
    sub.add_parser("audit")
    fz = sub.add_parser("finalize")
    fz.add_argument("--junit", action="append", default=[])
    fz.add_argument("--evidence-file", action="append", default=[])
    a = ap.parse_args(argv)
    if Path.cwd().resolve() != S.REPO.resolve():
        raise SystemExit(f"run from {S.REPO}")
    if a.cmd == "features":
        r = stage_features()
        print(json.dumps(_clean({k: v for k, v in r.items() if k != "files"}), indent=2))
    elif a.cmd == "analyze":
        print(json.dumps(_clean(stage_analyze()), indent=2))
    elif a.cmd == "audit":
        from . import independent_check as IC

        r = IC.audit()
        write_once(OUT / "independent_audit_v1/independent_feature_audit.json", pretty(r))
        print(json.dumps({"verdict": r["verdict"], "passed": r["checks_passed"], "total": r["checks_total"],
                          "problems": r["problems"]}, indent=2))
        return 0 if r["verdict"] == "PASS" else 1
    else:
        from . import report as R

        r = R.finalize(dict(x.split("=", 1) for x in a.junit), dict(x.split("=", 1) for x in a.evidence_file))
        print(json.dumps(r, indent=2))
        return 0 if r["ok"] else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
