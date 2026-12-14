"""Phase 3.2 CLI (run from the repository root, foreground only):

  freeze                      Stage A-D: verify sources, record the freeze timestamp, write the hashed pre-registration
  status                      counts only (no association statistic)
  collect --through DATE      OWNER-RUN, NETWORK: fetch SIP bars + corporate actions, then process partitions
  process                     offline: process every COMPLETE downloaded batch whose partitions are pending
  analyze                     opens only when the pre-registered gate opens (target reached or horizon expired)
  audit                       independent verification (readiness now; final after analysis)
  finalize --junit L=path ... test evidence, report, artifact hash inventory
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from . import spec as S
from .collect import PartitionStore, pretty, sha256_file, write_once

UTC = timezone.utc
OUT = S.REPO / S.OUT_DIR
PRE = OUT / "preregistration"
PREREG_JSON = PRE / "prospective_preregistration.json"
CODE_FILES = S.FROZEN_CODE + ("ml_data/phase3_prospective/__init__.py", "ml_data/phase3_research/analysis.py")


def code_fingerprints() -> Dict[str, str]:
    return {rel: hashlib.sha256((S.REPO / rel).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            for rel in sorted(set(CODE_FILES))}


def load_prereg() -> Dict[str, Any]:
    body = json.loads(PREREG_JSON.read_text("utf-8"))
    sha = S.prereg_sha256(body)
    if (PRE / "prospective_preregistration.sha256").read_text("utf-8").split()[0] != sha:
        raise RuntimeError("pre-registration content does not match its recorded hash")
    return {**body, "_sha256": sha}


def verify_frozen(prereg: Mapping[str, Any]) -> None:
    now = code_fingerprints()
    drift = [k for k, v in prereg["frozen_code_sha256"].items() if now.get(k) != v]
    if drift:
        raise RuntimeError(f"frozen code changed after the freeze: {drift}; formulas / scanner / simulator are locked")


# ============================================================================================== stage A
def stage_a_sources() -> Dict[str, Any]:
    from ..phase2.scanner_replay import scanner_code_fingerprint
    from ..phase2.spec import ExecutionSpec
    from ..phase3_research import run as R31

    a = R31.verify_sources()                     # Phase 1 release + Phase 2 outputs + Cohort 1 + Phase 3 V1
    inv_p = S.REPO / S.P31_DIR / "artifact_hash_inventory.json"
    if sha256_file(inv_p) != S.P31_INVENTORY_SHA256:
        raise RuntimeError("Phase 3.1 artifact inventory changed")
    inv = json.loads(inv_p.read_text("utf-8"))
    bad = [k for k, v in inv["files"].items() if sha256_file(S.REPO / S.P31_DIR / k) != v]
    if bad:
        raise RuntimeError(f"Phase 3.1 artifacts changed: {bad}")
    pman = json.loads((S.REPO / S.P31_DIR / "preregistration/preregistration_manifest.v1.json").read_text("utf-8"))
    if pman["content_sha256"] != S.P31_PREREG_CONTENT_SHA256:
        raise RuntimeError("Phase 3.1 pre-registration hash mismatch")
    fz = json.loads((S.REPO / S.P31_DIR / "features_v1/feature_hash_inventory.json").read_text("utf-8"))
    if fz["feature_snapshot_sha256"] != S.P31_SNAPSHOT_SHA256:
        raise RuntimeError("Phase 3.1 frozen snapshot hash mismatch")
    if R31.code_fingerprint() != fz["provenance"]["code_fingerprint"]:
        raise RuntimeError("Phase 3.1 feature code changed since the Phase 3.1 freeze")
    aud = json.loads((S.REPO / S.P31_DIR / "independent_audit_v1/independent_feature_audit.json").read_text("utf-8"))
    if aud["verdict"] != "PASS":
        raise RuntimeError("Phase 3.1 independent audit not PASS")
    rel = S.REPO / "local_market_data/phase1_final_release_v1"
    rel_aud = json.loads((rel / "INDEPENDENT_FINAL_RELEASE_AUDIT.json").read_text("utf-8"))
    spec = ExecutionSpec()
    return {"phase1_2_3": a, "phase31_inventory_sha256": S.P31_INVENTORY_SHA256,
            "phase31_files_verified": len(inv["files"]), "phase31_status": inv["status"],
            "phase31_prereg_content_sha256": pman["content_sha256"], "phase31_snapshot_sha256": S.P31_SNAPSHOT_SHA256,
            "phase31_code_fingerprint": fz["provenance"]["code_fingerprint"], "phase31_independent_audit": "PASS",
            "phase1_release_manifest_sha256": sha256_file(rel / "release_manifest.json"),
            "phase1_release_audit": {k: rel_aud.get(k) for k in ("verdict", "status", "checks_passed", "checks_total")
                                     if k in rel_aud},
            "scanner_code_fingerprint": scanner_code_fingerprint(S.REPO), "execution_spec_sha256": spec.sha256(),
            "cost_profile_sha256": spec.cost_profile_sha256, "simulator_version": "phase2-candidate-sim-1.0.0"}


def git_state() -> Dict[str, Any]:
    def g(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=S.REPO, capture_output=True, text=True, check=False).stdout
    return {"branch": g("rev-parse", "--abbrev-ref", "HEAD").strip(), "head": g("rev-parse", "HEAD").strip(),
            "status_porcelain": g("status", "--porcelain").splitlines()}


def universe() -> Dict[str, Dict[str, Any]]:
    p2 = S.REPO / "local_market_data/phase2_simulation_v1/full_universe/input_release_v1/full_universe_input_manifest.json"
    inp = json.loads(p2.read_text("utf-8"))["content"]["symbols"]
    el = json.loads((S.REPO / "local_market_data/phase1_closure_v1/universe_eligibility_v3/"
                     "instrument_eligibility_v3.json").read_text("utf-8"))
    tu = set(el["training_universe"])
    return {s: {"instrument_id": v["instrument_ids"][0], "exchange": v["exchanges"][0], "eligible": s in tu}
            for s, v in sorted(inp.items())}


def phase1_data_end() -> str:
    p2 = S.REPO / "local_market_data/phase2_simulation_v1/full_universe/input_release_v1/full_universe_input_manifest.json"
    inp = json.loads(p2.read_text("utf-8"))["content"]["symbols"]
    return max(v["coverage"]["end_utc"] for v in inp.values())


def power_inputs() -> Dict[str, Any]:
    import pandas as pd

    assoc = json.loads((S.REPO / S.P31_DIR / "signal_research_v1/feature_signal_association.json")
                       .read_text("utf-8"))["features"]
    yrs = pd.read_parquet(S.REPO / "local_market_data/phase3_offline_v1/dataset_v1/meta_label_dataset.parquet",
                          columns=["year"])["year"]                       # identity column only (no outcome)
    if (yrs >= 2026).any():
        raise RuntimeError("holdout year in the development dataset")
    return {"assoc": assoc, "rows_per_year": {str(k): int(v) for k, v in yrs.value_counts().sort_index().items()}}


def formula_freeze() -> Dict[str, Any]:
    body = json.loads((S.REPO / S.P31_DIR / "preregistration/preregistration_body.v1.json").read_text("utf-8"))
    reg = {f["name"]: f for f in body["new_features"]}
    out = {}
    for f in S.PRIMARY_FEATURES:
        r = reg[f["name"]]
        out[f["name"]] = {"phase31_id": r["id"], "formula": r["formula"], "units": r["units"],
                          "min_history": r["min_bars"], "phase31_expected": r["expected"],
                          "registered_direction": f["direction"], "direction_source": f["direction_source"],
                          "implementation": "ml_data/phase3_research/features.py compute_features (Phase 3.1, "
                                            "unchanged: code fingerprint verified)"}
        if r["id"] != f["phase31_id"]:
            raise RuntimeError(f"{f['name']}: Phase 3.1 id mismatch")
    return out


def stage_freeze(log=print) -> Dict[str, Any]:
    from ..phase2.bars import SessionBook
    from . import collect as C
    from . import power as P

    if PREREG_JSON.exists():
        raise FileExistsError("pre-registration already frozen (write-once); amendments need a new numbered version")
    freeze_ts = datetime.now(UTC).replace(microsecond=0)
    src = stage_a_sources()
    data_end = phase1_data_end()
    if not freeze_ts > datetime.fromisoformat(data_end):
        raise RuntimeError("freeze must be after the Phase 1 data end")
    start = C.first_complete_session_after(SessionBook(), freeze_ts)
    limit = date.fromordinal(date.fromisoformat(start["trading_date"]).toordinal() + S.MAX_HORIZON_DAYS)
    pi = power_inputs()
    pa = P.analyse(pi["assoc"], pi["rows_per_year"], ["2021", "2022", "2023", "2024", "2025"])
    uni = universe()
    if len(uni) != 93 or not all(v["eligible"] for v in uni.values()):
        raise RuntimeError("universe is not the 93 eligibility v3 training equities")
    formulas = formula_freeze()
    feats = [{**f, "formula": formulas[f["name"]]["formula"]} for f in S.PRIMARY_FEATURES]
    git = git_state()
    body = {**S.static_protocol(), "primary_features": feats,
            "prospective_freeze_timestamp_utc": freeze_ts.isoformat(), "collection_start": start,
            "collection_end_limit_date": limit.isoformat(),
            "boundaries": {"phase1_data_end_utc": data_end, "holdout_start_utc": "2026-01-01T00:00:00+00:00",
                           "holdout_policy": S.HOLDOUT_LABEL,
                           "pre_freeze_unassigned": f"decisions after {data_end} and at/before {freeze_ts.isoformat()}"
                                                    " are never eligible"},
            "universe": uni, "power_analysis": pa, "sources": src, "frozen_code_sha256": code_fingerprints(),
            "formula_freeze": formulas, "git_at_freeze": {"branch": git["branch"], "head": git["head"],
                                                          "modified_or_untracked_entries": len(git["status_porcelain"])}}
    sha = S.prereg_sha256(body)
    files = {}
    files["preregistration/prospective_preregistration.json"] = write_once(PREREG_JSON, pretty(body))
    if S.prereg_sha256(json.loads(PREREG_JSON.read_text("utf-8"))) != sha:
        raise RuntimeError("pre-registration did not round-trip through JSON")
    files["preregistration/prospective_preregistration.sha256"] = write_once(
        PRE / "prospective_preregistration.sha256", f"{sha}  prospective_preregistration.json (canonical JSON)\n".encode())
    files["preregistration/PROSPECTIVE_FEATURE_CONFIRMATION_PREREGISTRATION.v1.md"] = write_once(
        PRE / "PROSPECTIVE_FEATURE_CONFIRMATION_PREREGISTRATION.v1.md", S.render_md(body, sha).encode("utf-8"))
    files["preregistration/sample_size_power_analysis.json"] = write_once(
        PRE / "sample_size_power_analysis.json", pretty({"prereg_sha256": sha, **pa}))
    files["quality_audit_v1/source_verification.json"] = write_once(
        OUT / "quality_audit_v1/source_verification.json",
        pretty({"recorded_utc": freeze_ts.isoformat(), **src, "git": git}))
    files["quality_audit_v1/scanner_visibility_contract.json"] = write_once(
        OUT / "quality_audit_v1/scanner_visibility_contract.json", pretty(visibility_contract()))
    files["collection_v1/prospective_collection_manifest.json"] = write_once(
        OUT / "collection_v1/prospective_collection_manifest.json", pretty(collection_manifest(body, sha)))
    man = {"prereg_id": S.PREREG_ID, "prereg_sha256": sha, "freeze_timestamp_utc": freeze_ts.isoformat(),
           "files_sha256": dict(files), "amendments": [],
           "written_before": ["any prospective observation", "any prospective outcome", "any association statistic"]}
    write_once(PRE / "prospective_protocol_manifest.json", pretty(man))
    log(f"frozen {S.PREREG_ID} sha {sha} at {freeze_ts.isoformat()}; collection starts {start['trading_date']}")
    return {"prereg_sha256": sha, "freeze_timestamp_utc": freeze_ts.isoformat(), "collection_start": start,
            "collection_end_limit_date": limit.isoformat(), "frozen_target_n": pa["frozen_target_n"],
            "feasibility": pa["feasibility"], "files": files}


def visibility_contract() -> Dict[str, Any]:
    c31 = json.loads((S.REPO / S.P31_DIR / "quality_audit_v1/scanner_visibility_contract_audit.json").read_text("utf-8"))
    drift = {k: v for k, v in c31["source_file_sha256"].items() if sha256_file(S.REPO / k) != v}
    if drift:
        raise RuntimeError(f"scanner contract source files changed since Phase 3.1: {list(drift)}")
    return {"verdict": c31["verdict"], "governing_contract": c31["governing_contract_for_scanner_decisions"],
            "intraday_v1_200bar": c31["intraday_v1_200bar"], "phase31_evidence": c31["evidence"],
            "source_file_sha256_reverified": c31["source_file_sha256"], "tests": c31["tests"],
            "prospective_rule": "every prospective feature reads only the reconstructed scanner window (row count + "
                                "rows_sha256 == input_snapshot_sha256, <= 5 sessions, <= 390 bars); the window is "
                                "never expanded; 1h buckets used only when all their 5m bars ended at or before the "
                                "decision; per-record provenance stores window bounds, sessions, hash and the last "
                                "completed 1h bucket end"}


def collection_manifest(body: Mapping[str, Any], sha: str) -> Dict[str, Any]:
    return {"collector_version": S.COLLECTOR_VERSION, "prereg_sha256": sha, "cohort": S.COHORT_LABEL,
            "provider": "Alpaca market data v2 stock bars, feed=sip, adjustment=raw (Phase 1 ingestion stack: "
                        "AlpacaHistoricalIngestor -> RawProviderArchive (gzip pages + SHA-256) -> quality -> canonical "
                        "manifests); corporate actions via CorporateActionsRawCollector (raw pages + SHA-256)",
            "credentials": ".env / environment only; never printed or persisted by this package",
            "universe_symbols": len(body["universe"]),
            "layout": {"sip": "collection_v1/sip/<batch_id>/{raw,canonical,research,checkpoints,corporate_actions}",
                       "batches": "collection_v1/batches/<batch_id>.json (COMPLETE, write-once)",
                       "partitions": "collection_v1/partitions/<SYMBOL>/<YYYY-MM-DD>.json (write-once)",
                       "ledger": "collection_v1/partition_ledger.jsonl (append-only; partition sha256)"},
            "partitioning": "(symbol, trading_date); a completed partition is never processed again",
            "batch_rule": "a batch = all pending target sessions up to --through plus the 4 prior sessions as "
                          "scanner context; context sessions are input only and never produce candidates",
            "outcome_rule": "a session is processed only after its close + 30 min (same-session flat 15:55 ET), so "
                            "every executed outcome is fully observable when the partition is written",
            "runbook": {
                "start_or_resume": "& .venv\\Scripts\\python.exe -m ml_data.phase3_prospective.run collect --through "
                                   "YYYY-MM-DD   (foreground; rerun the same command after an interruption)",
                "health_and_last_timestamp": "& .venv\\Scripts\\python.exe -m ml_data.phase3_prospective.run status",
                "counts": "status prints candidates, dispositions, primary-eligible count vs the frozen target",
                "finalize_period": "& .venv\\Scripts\\python.exe -m ml_data.phase3_prospective.run analyze  (refuses "
                                   "until the pre-registered gate opens)"},
            "trading": "read-only: no broker, no order, no portfolio action, no prediction"}


# ============================================================================================== status / collect / analyze
def records_summary() -> Dict[str, Any]:
    store = PartitionStore(OUT / "collection_v1")
    rows, dates, n_take, n_skip, final = [], set(), 0, 0, True
    for rec in store.iter_records():
        if rec.get("synthetic"):
            raise RuntimeError("synthetic partition in the genuine store")
        dates.add(rec["trading_date"])
        for c in rec["candidates"]:
            if c["disposition"] == "PRIMARY_ELIGIBLE_CANDIDATE":
                rows.append(c)
    return {"rows": rows, "sessions": len(dates), "first_date": min(dates) if dates else None,
            "last_date": max(dates) if dates else None, "all_partitions_final": final}


def stage_analyze(today: Optional[date] = None) -> Dict[str, Any]:
    from ..phase3 import data as P3D
    from . import confirm as CF

    prereg = load_prereg()
    verify_frozen(prereg)
    sm = records_summary()
    labels = [P3D.binary_label(c["outcome"]["net_r"]) for c in sm["rows"]]
    summary = {"n_primary": len(sm["rows"]), "n_take": sum(labels), "n_skip": len(labels) - sum(labels),
               "sessions": sm["sessions"], "first_date": sm["first_date"], "last_date": sm["last_date"],
               "all_partitions_final": sm["all_partitions_final"]}
    gate = CF.analysis_gate(summary, prereg, today or datetime.now(UTC).date())
    if not gate["open"]:
        return {"gate": gate, "counts": {k: v for k, v in summary.items() if k in ("n_primary", "sessions")},
                "status": "COLLECTION READY — PROSPECTIVE EVIDENCE PENDING"}
    return write_analysis(gate, prereg)


def write_analysis(gate: Mapping[str, Any], prereg: Mapping[str, Any]) -> Dict[str, Any]:
    """Runs once when the gate opens: assemble tables, then (CONFIRMATORY mode only) the confirmatory statistics."""
    from . import confirm as CF
    from . import dataset as D

    store = PartitionStore(OUT / "collection_v1")
    snaps, ledger, acc = D.tables(store.iter_records())
    lab = D.label_summary(ledger)
    prov = {"prereg_sha256": prereg["_sha256"], "gate": dict(gate), "cohort": S.COHORT_LABEL}
    files: Dict[str, str] = {}

    def put(rel: str, data: bytes) -> None:
        files[rel] = write_once(OUT / rel, data)

    put("feature_snapshots_v1/prospective_feature_snapshots.parquet", D.to_parquet(snaps))
    put("quality_audit_v1/prospective_candidate_accounting.json", pretty({**prov, **acc}))
    put("quality_audit_v1/feature_quality_report.json", pretty({**prov, **D.quality_report(snaps)}))
    put("outcomes_v1/prospective_outcome_ledger.parquet", D.to_parquet(ledger))
    put("outcomes_v1/prospective_label_summary.json", pretty({**prov, **lab}))
    if gate["mode"] != "CONFIRMATORY":
        status = "INCOMPLETE — INSUFFICIENT PROSPECTIVE SAMPLE"
        put("analysis_v1/feature_association_results.json",
            pretty({**prov, "status": status, "note": "no association statistic computed (pre-registered policy)"}))
        return {"status": status, "files": files}
    by_id = {r["prospective_candidate_id"]: r for r in ledger}
    rows = []
    for rec in store.iter_records():
        for c in rec["candidates"]:
            if c["disposition"] == "PRIMARY_ELIGIBLE_CANDIDATE":
                lr = by_id[c["prospective_candidate_id"]]
                rows.append({**c, "label": lr["label"], "net_r": lr["net_r"], "outcome_state": lr["outcome_state"]})
    rows.sort(key=lambda r: (r["decision_timestamp_utc"], r["prospective_candidate_id"]))
    res = CF.confirm(rows, integrity_ok=True)
    dec = res["decisions"]
    status = ("COMPLETE — PROSPECTIVE FEATURE CONFIRMATION AVAILABLE"
              if any(v["decision"] == "CONFIRMED_RESEARCH_CANDIDATE" for v in dec.values())
              else "COMPLETE — NO ROBUST PROSPECTIVE PREDICTIVE FEATURE CONFIRMED")
    put("analysis_v1/feature_association_results.json", pretty({**prov, "status": status, "n_primary": res["n_primary"],
        "primary": res["primary"], "decisions": dec, "comparator": res["comparator"],
        "max_symbol_share": res["max_symbol_share"], "max_session_share": res["max_session_share"]}))
    put("analysis_v1/multiple_testing_report.json", pretty({**prov, **res["multiple_testing"]}))
    put("analysis_v1/cluster_bootstrap_report.json", pretty({**prov, "method": S.STATISTICS["ci"], "features": {
        f: {k: res["primary"][f][k] for k in ("auc_ci95_session_cluster", "auc_ci95_two_way_sensitivity",
                                               "spearman_ci95_session_cluster")} for f in S.PRIMARY_NAMES}}))
    put("analysis_v1/temporal_stability_report.json", pretty({**prov, **res["stability"]}))
    put("analysis_v1/feature_redundancy_report.json", pretty({**prov, **res["redundancy"]}))
    return {"status": status, "files": files}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.phase3_prospective.run")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("freeze")
    sub.add_parser("status")
    c = sub.add_parser("collect")
    c.add_argument("--through", required=True)
    c.add_argument("--dotenv", default=".env")
    sub.add_parser("process")
    sub.add_parser("analyze")
    sub.add_parser("audit")
    fz = sub.add_parser("finalize")
    fz.add_argument("--junit", action="append", default=[])
    fz.add_argument("--evidence-file", action="append", default=[])
    a = ap.parse_args(argv)
    if Path.cwd().resolve() != S.REPO.resolve():
        raise SystemExit(f"run from {S.REPO}")
    if a.cmd == "freeze":
        r = stage_freeze()
        print(json.dumps({k: v for k, v in r.items() if k != "files"}, indent=2, default=str))
    elif a.cmd == "status":
        from . import collect as C

        print(json.dumps(C.status(OUT / "collection_v1", load_prereg()), indent=2))
    elif a.cmd == "collect":
        from . import collect as C

        prereg = load_prereg()
        verify_frozen(prereg)
        man = C.fetch_batch(prereg=prereg, through=date.fromisoformat(a.through), root=OUT / "collection_v1",
                            dotenv=a.dotenv)
        if man.get("status") == "COMPLETE":
            print(json.dumps(C.process_batch(man, prereg=prereg, root=OUT / "collection_v1"), indent=2))
        print(json.dumps(C.status(OUT / "collection_v1", prereg), indent=2))
    elif a.cmd == "process":
        from . import collect as C

        prereg = load_prereg()
        verify_frozen(prereg)
        for p in sorted((OUT / "collection_v1/batches").glob("batch_*_????-??-??.json")):
            print(json.dumps(C.process_batch(json.loads(p.read_text("utf-8")), prereg=prereg,
                                             root=OUT / "collection_v1"), indent=2))
    elif a.cmd == "analyze":
        print(json.dumps(stage_analyze(), indent=2, default=str))
    elif a.cmd == "audit":
        from . import independent_check as IC

        r = IC.audit()
        write_once(OUT / "independent_audit_v1/independent_confirmation_audit.json", pretty(r))
        print(json.dumps({"verdict": r["verdict"], "passed": r["checks_passed"], "total": r["checks_total"],
                          "problems": r["problems"]}, indent=2))
        return 0 if r["verdict"] == "PASS" else 1
    else:
        from . import report as RP

        r = RP.finalize(dict(x.split("=", 1) for x in a.junit), dict(x.split("=", 1) for x in a.evidence_file))
        print(json.dumps(r, indent=2))
        return 0 if r["ok"] else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
