"""Stage A: Build and verify the Phase 2 Full Universe (93 US equities) input release.

References the accepted Phase 1 Final Release V1 manifests in-place without copying historical Parquet bytes
or modifying Phase 1 / Phase 2 Cohort 1 frozen artifacts. Writes atomically under:
``local_market_data/phase2_simulation_v1/full_universe/input_release_v1/``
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
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .bars import sha256_file, split_ex_dates, unsupported_ca_dates
from .scanner_replay import scanner_code_fingerprint
from .spec import (CANDIDATE_GENERATION_VERSION, COHORT1, ExecutionSpec, sha256_json,
                   verify_against_owner_record)

UTC = timezone.utc
REPO = Path(__file__).resolve().parents[2]
LMD = Path("local_market_data")

PHASE1_RELEASE_DIR = LMD / "phase1_final_release_v1"
PHASE1_TRACKER_R8 = LMD / "phase1_closure_v1" / "PHASE1_CLOSURE_TRACKER.r8.json"
ELIGIBILITY_V3 = LMD / "phase1_closure_v1" / "universe_eligibility_v3" / "instrument_eligibility_v3.json"
ELIGIBILITY_V3_MANIFEST = LMD / "phase1_closure_v1" / "universe_eligibility_v3" / "eligibility_v3_manifest.json"
SECURITY_MASTER_V4_2 = LMD / "phase1_closure_v1" / "security_master_v4_2" / "security_master_v4_manifest.json"
CALENDAR_SOURCE = Path("ml_data") / "calendars" / "verified_schedules.py"
OWNER_RECORD = LMD / "phase2_simulation_v1" / "cohort1" / "manifests" / "PHASE2_OWNER_DECISIONS.v1.json"
COHORT1_INPUT_MANIFEST = LMD / "phase2_simulation_v1" / "cohort1" / "manifests" / "simulation_input_manifest.json"
PHASE2_JNJ_RESTRICTIONS = LMD / "phase2_simulation_v1" / "cohort1" / "final_audit_v1" / "candidate_quality_restrictions.v1.json"

CLS_PATHS = {
    "cohort1": LMD / "phase1_cohorts_v2" / "cohort1_classification_d1d4_v1" / "gap_classification_detailed.b2_2.json",
    "cohort2": LMD / "phase1_stageB_v1" / "cohort2_classification_final_v1" / "gap_classification_detailed.b2_2.json",
    "final55": LMD / "phase1_final55_gaps_v1" / "classification_v1" / "gap_classification_detailed.json",
}
DCG_PATHS = {
    "cohort1": LMD / "phase1_cohorts_v2" / "cohort1_dcg_v2_d1d4" / "dcg_v2_summary.json",
    "cohort2": LMD / "phase1_cohorts_v2" / "cohort2_dcg_v2" / "dcg_v2_summary.json",
    "final55": LMD / "phase1_final55_gaps_v1" / "final55_dcg_v2" / "dcg_v2_summary.json",
}
CA_DIRS = {
    "cohort1": LMD / "phase1_ca_v2" / "cohort1_ca_v2",
    "cohort2": LMD / "phase1_ca_v2" / "cohort2_ca_v2",
    "final55": LMD / "phase1_ca_v2" / "final55_ca_v2",
    "meta": LMD / "phase1_ca_v2" / "meta_ca_v2",
}

FULL_UNIVERSE_OUT = LMD / "phase2_simulation_v1" / "full_universe"
INPUT_RELEASE_DIR = FULL_UNIVERSE_OUT / "input_release_v1"
INPUT_MANIFEST_VERSION = "phase2-sim-input-manifest-full-universe-v1"
RTX_CUTOFF_DATE = "2020-04-03"


def _pretty(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


def _write_once(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    if path.exists():
        if sha256_file(path) != digest:
            raise FileExistsError(f"{path} exists with different content; versioned artifacts are never overwritten")
        return digest
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return digest


def verify_phase1_preflight() -> Dict[str, Any]:
    """Re-verify Phase 1 Final Release V1 hashes, Eligibility V3, and Independent Audit PASS before building."""
    rel_man_p = PHASE1_RELEASE_DIR / "release_manifest.json"
    rel_man = json.loads(rel_man_p.read_text(encoding="utf-8"))
    for fname, expected_sha in (rel_man.get("files_sha256") or {}).items():
        got = sha256_file(PHASE1_RELEASE_DIR / fname)
        if got != expected_sha:
            raise RuntimeError(f"Phase 1 release file {fname} sha256 {got} != {expected_sha}")
    audit_p = PHASE1_RELEASE_DIR / "INDEPENDENT_FINAL_RELEASE_AUDIT.json"
    audit = json.loads(audit_p.read_text(encoding="utf-8"))
    if audit.get("verdict") != "PASS" or audit.get("failed_checks", 1) != 0:
        raise RuntimeError(f"Phase 1 independent audit did not pass: {audit}")
    tracker = json.loads(PHASE1_TRACKER_R8.read_text(encoding="utf-8"))
    if not tracker.get("phase1_complete"):
        raise RuntimeError("PHASE1_CLOSURE_TRACKER.r8.json does not report phase1_complete=True")
    elig_man = json.loads(ELIGIBILITY_V3_MANIFEST.read_text(encoding="utf-8"))
    if sha256_file(ELIGIBILITY_V3) != elig_man["files_sha256"]["instrument_eligibility_v3.json"]:
        raise RuntimeError("Eligibility V3 file hash mismatches its manifest")
    return {
        "release_manifest_sha256": sha256_file(rel_man_p),
        "independent_audit_sha256": sha256_file(audit_p),
        "tracker_r8_sha256": sha256_file(PHASE1_TRACKER_R8),
        "eligibility_v3_sha256": sha256_file(ELIGIBILITY_V3),
    }


def build_full_universe_inputs(spec: ExecutionSpec) -> Dict[str, Any]:
    """Assemble full-universe (93 equities) simulation input definition + coverage & restriction tables."""
    verify_against_owner_record(spec, OWNER_RECORD)
    preflight = verify_phase1_preflight()

    elig_doc = json.loads(ELIGIBILITY_V3.read_text(encoding="utf-8"))
    elig_by = {x["symbol"]: x for x in elig_doc["instruments"]}
    train_syms = sorted(elig_doc["training_universe"])
    if len(train_syms) != 93 or set(train_syms) & {"QQQ", "SPY", "SQ"}:
        raise RuntimeError(f"Unexpected Eligibility V3 training universe: len={len(train_syms)}")

    rel_datasets = json.loads((PHASE1_RELEASE_DIR / "datasets.json").read_text(encoding="utf-8"))["datasets"]
    rel_counts = json.loads((PHASE1_RELEASE_DIR / "counts.json").read_text(encoding="utf-8"))
    rel_insts = {x["symbol"]: x for x in json.loads((PHASE1_RELEASE_DIR / "instruments.json").read_text(encoding="utf-8"))["instruments"]}

    # Load Cohort 1 baseline manifest for input equivalence verification
    c1_in = json.loads(COHORT1_INPUT_MANIFEST.read_text(encoding="utf-8"))
    c1_syms = c1_in["content"]["symbols"]

    # Group canonical 5m manifests by symbol from Phase 1 Final Release V1
    can_by_sym: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for d in rel_datasets:
        if d["kind"] == "canonical_5m":
            mp = Path(d["manifest_path"])
            if sha256_file(mp) != d["manifest_sha256"]:
                raise RuntimeError(f"Canonical manifest {mp} sha256 differs from Phase 1 Release V1")
            can_by_sym[d["symbol"]].append(d)

    # Gap classification summaries and SHA-256s
    cls_meta: Dict[str, Dict[str, Any]] = {}
    cls_counts_by_sym: Dict[str, Dict[str, int]] = defaultdict(lambda: Counter())  # type: ignore[arg-type]
    for grp, cp in CLS_PATHS.items():
        c_sha = sha256_file(cp)
        recs = json.loads(cp.read_text(encoding="utf-8"))["records"]
        cls_meta[grp] = {"path": cp.as_posix(), "sha256": c_sha, "records": len(recs)}
        for r in recs:
            cls_counts_by_sym[r["symbol"]][r["classification"]] += 1

    # CA normalized events & metadata
    ca_events_by_cohort: Dict[str, List[Dict[str, Any]]] = {}
    ca_meta: Dict[str, Dict[str, Any]] = {}
    for cname, cd in CA_DIRS.items():
        ev_p = cd / "normalized" / "corporate_actions_normalized.json"
        br_p = cd / "reports" / "adjustment_build_report.json"
        sm_p = cd / "reports" / "cohort_corporate_actions_summary.json"
        evs = json.loads(ev_p.read_text(encoding="utf-8"))
        ca_events_by_cohort[cname] = evs
        ca_meta[cname] = {
            "dir": cd.as_posix(),
            "normalized_sha256": sha256_file(ev_p),
            "build_report_sha256": sha256_file(br_p),
            "summary_sha256": sha256_file(sm_p),
            "events": len(evs),
        }

    # DCG summaries
    dcg_meta: Dict[str, Dict[str, Any]] = {}
    dcg_by_sym: Dict[str, Dict[str, Any]] = {}
    for grp, dp in DCG_PATHS.items():
        d_doc = json.loads(dp.read_text(encoding="utf-8"))
        dcg_meta[grp] = {"path": dp.as_posix(), "sha256": sha256_file(dp), "totals": d_doc["totals"],
                         "bridge_ok": d_doc["bridge_ok"], "duplicate_samples": d_doc["duplicate_samples"]}
        dcg_by_sym.update(d_doc["per_symbol"])

    # Verify JNJ restriction source
    jnj_cqr = json.loads(PHASE2_JNJ_RESTRICTIONS.read_text(encoding="utf-8"))
    jnj_cqr_sha = sha256_file(PHASE2_JNJ_RESTRICTIONS)

    sym_out: Dict[str, Any] = {}
    sym_year_cov: Dict[str, Dict[str, int]] = {}
    cov_csv_rows: List[Dict[str, Any]] = []
    cohort1_equiv_diffs: List[str] = []
    cal_versions = set()
    total_rows = 0
    total_files = 0
    raw_mode_restrictions: Dict[str, Any] = {}

    for sym in train_syms:
        e = elig_by[sym]
        if e["training_state"] != "TRAINING_ELIGIBLE" or e["identity_state"] != "VERIFIED_IDENTITY" or not e["raw_series_training_eligible"]:
            raise RuntimeError(f"{sym}: invalid Eligibility V3 state for training universe")
        cohort = e["cohort"]
        ca_key = "meta" if sym == "META" else cohort
        ca_evs = ca_events_by_cohort[ca_key]

        segs_raw = sorted(can_by_sym[sym], key=lambda x: (x.get("actual_start_utc") or "", x["segment"]))
        if not segs_raw:
            raise RuntimeError(f"{sym}: zero canonical_5m segments found in Final Release V1")

        segs: List[Dict[str, Any]] = []
        iids = set()
        yr_rows: Dict[str, int] = defaultdict(int)
        for d in segs_raw:
            mp = Path(d["manifest_path"])
            m = json.loads(mp.read_text(encoding="utf-8"))
            iids.update(m["instrument_ids"])
            cal_versions.update(m["calendar_versions"])
            rc = int(m["row_count"])
            total_rows += rc
            total_files += len(m["file_paths"])
            # Extract year from segment name e.g. v2_aapl_2020 or v2_gm_2026_s1
            parts = d["segment"].split("_")
            yr = next((p for p in parts if len(p) == 4 and p.isdigit()), "UNKNOWN")
            yr_rows[yr] += rc
            segs.append({
                "manifest": d["manifest_path"],
                "manifest_sha256": d["manifest_sha256"],
                "dataset_id": m["dataset_id"],
                "segment": d["segment"],
                "exchange_mic": d["exchange_mic"],
                "row_count": rc,
                "file_count": len(m["file_paths"]),
                "actual_start_utc": m["actual_start_utc"],
                "actual_end_utc": m["actual_end_utc"],
                "calendar_versions": m["calendar_versions"],
                "missing_timestamps_count": m["missing_timestamps_count"],
                "corporate_action_version": (m.get("quality_summary") or {}).get("corporate_action_version"),
                "content_digest": (m.get("quality_summary") or {}).get("content_digest"),
            })

        ids = sorted(iids)
        splits = [x.isoformat() for x in split_ex_dates(ca_evs, ids)]
        unsup = [x.isoformat() for x in unsupported_ca_dates(ca_evs, ids)]
        min_window_start: Optional[str] = None
        if sym == "RTX":
            # CA_V2_INDEPENDENT_AUDIT_REPORT + Eligibility V3: UTX-period Feb 2020 div and 2020-04-03 CARR/OTIS spin-off absent from provider feed.
            if RTX_CUTOFF_DATE not in unsup:
                unsup = sorted(set(unsup) | {RTX_CUTOFF_DATE})
            min_window_start = RTX_CUTOFF_DATE
            raw_mode_restrictions[sym] = {
                "code": "PRE_2020_04_03_UTX_CA_MISSING",
                "effective_clean_window_start_date": RTX_CUTOFF_DATE,
                "reason": "Provider CA feed omits Feb 2020 UTX dividend and 2020-04-03 CARR/OTIS spin-offs (-40.52% overnight discontinuity); "
                          "2020-04-03 added to unsupported_ca_dates and dev scanner windows starting before 2020-04-03 are EXCLUDED.",
            }
        if sym in elig_doc["fully_adjusted_blocked_symbols"] and sym not in raw_mode_restrictions:
            if sym == "META":
                raw_mode_restrictions[sym] = {
                    "code": "ALPACA_BENCHMARK_NOT_RUN",
                    "raw_intraday_eligible": True,
                    "reason": "meta_ca_v2 offline audit PASS (0 splits, 11 cash divs, FB->META 2022-06-09); RAW intraday mode unaffected.",
                }
            else:
                raw_mode_restrictions[sym] = {
                    "code": "FULLY_ADJUSTED_BLOCKED_UNVALUED_SPINOFF_OR_MERGER",
                    "unsupported_ca_dates": unsup,
                    "raw_intraday_eligible": True,
                    "reason": "Windows overlapping unvalued spin-off / stock-merger ex-dates are excluded via UNSUPPORTED_CA_PERIOD.",
                }

        blocked_modes = {k: v["status"] for k, v in (e.get("adjusted_modes") or {}).items() if not v.get("eligible")}
        sym_entry = {
            "cohort": cohort,
            "classification_source": CLS_PATHS[cohort].as_posix(),
            "classification_sha256": cls_meta[cohort]["sha256"],
            "ca_source_dir": CA_DIRS[ca_key].as_posix(),
            "ca_normalized_sha256": ca_meta[ca_key]["normalized_sha256"],
            "instrument_ids": ids,
            "exchanges": sorted({s["exchange_mic"] for s in segs}),
            "segments": segs,
            "coverage": {
                "start_utc": min(s["actual_start_utc"] for s in segs),
                "end_utc": max(s["actual_end_utc"] for s in segs),
            },
            "manifest_rows": sum(int(s["row_count"]) for s in segs),
            "split_ex_dates": splits,
            "unsupported_ca_dates": unsup,
            "min_clean_window_start_date": min_window_start,
            "ca_modes_restricted_in_v3": blocked_modes,
            "eligibility": {
                k: e[k] for k in ("training_state", "identity_state", "data_state",
                                  "adjustment_state", "raw_series_training_eligible",
                                  "adjusted_series_training_eligible")
            },
            "listing": e["listing"],
            "dcg_samples": (dcg_by_sym.get(sym) or {}).get("samples") or {},
            "gap_classification_counts": dict(sorted(cls_counts_by_sym[sym].items())),
        }
        sym_out[sym] = sym_entry
        sym_year_cov[sym] = dict(sorted(yr_rows.items()))

        # Reconcile Cohort 1 segments against cohort1/manifests/simulation_input_manifest.json
        if sym in COHORT1:
            c1s = c1_syms[sym]
            if [(x["manifest"], x["manifest_sha256"]) for x in segs] != [(x["manifest"], x["manifest_sha256"]) for x in c1s["segments"]]:
                cohort1_equiv_diffs.append(f"{sym}: segment manifests differ")
            if splits != c1s["split_ex_dates"]:
                cohort1_equiv_diffs.append(f"{sym}: split_ex_dates differ ({splits} vs {c1s['split_ex_dates']})")
            if dict(cls_counts_by_sym[sym]) != c1s["gap_classification_counts"]:
                cohort1_equiv_diffs.append(f"{sym}: gap counts differ")

        cov_csv_rows.append({
            "symbol": sym,
            "cohort": cohort,
            "policy_role": "TRAINING_EQUITY",
            "exchanges": "|".join(sym_entry["exchanges"]),
            "segments": len(segs),
            "manifest_rows_all_sessions": sym_entry["manifest_rows"],
            "dcg_eligible_samples": sym_entry["dcg_samples"].get("eligible", 0),
            "dcg_blocked_samples": sym_entry["dcg_samples"].get("blocked", 0),
            "adjustment_state": e["adjustment_state"],
            "listing_basis": (e.get("listing") or {}).get("basis", "ACTIVE_AT_BOUNDARY"),
            "first_trading_session": (e.get("listing") or {}).get("first_trading_session") or sym_entry["coverage"]["start_utc"],
            "split_ex_dates": "|".join(splits),
            "unsupported_ca_dates": "|".join(unsup),
            "min_clean_window_start_date": min_window_start or "",
            "notes": raw_mode_restrictions.get(sym, {}).get("code", "CLEAN"),
        })

    # Add non-training / excluded instruments explicitly to instrument_coverage.csv
    for non_sym, role, why in (
        ("QQQ", "BENCHMARK_ONLY_ETF", "Benchmark ETF only (7/7 canonical replay verified); excluded from trading equities"),
        ("SPY", "RAW_ONLY_EXCLUDED", "RAW_ONLY (7 segments archived; no archived ARCX calendar provenance)"),
        ("SQ", "CONTRACT_EXCLUDED", "Excluded from intended 95-name contract (TICKER_CHANGE_CONTINUITY SQ->XYZ)"),
    ):
        cov_csv_rows.append({
            "symbol": non_sym,
            "cohort": "excluded_or_benchmark",
            "policy_role": role,
            "exchanges": (elig_by.get(non_sym, {}).get("listing") or {}).get("listing_mic", ""),
            "segments": rel_insts.get(non_sym, {}).get("segments", 0),
            "manifest_rows_all_sessions": (rel_insts.get(non_sym, {}).get("rows") or {}).get("canonical_5m", 0),
            "dcg_eligible_samples": 0,
            "dcg_blocked_samples": 0,
            "adjustment_state": elig_by.get(non_sym, {}).get("adjustment_state", "EXCLUDED"),
            "listing_basis": "ACTIVE_AT_BOUNDARY",
            "first_trading_session": "",
            "split_ex_dates": "",
            "unsupported_ca_dates": "",
            "min_clean_window_start_date": "",
            "notes": why,
        })

    if cohort1_equiv_diffs:
        raise RuntimeError(f"Cohort 1 equivalence check failed: {cohort1_equiv_diffs}")

    content = {
        "manifest_version": INPUT_MANIFEST_VERSION,
        "dataset": {
            "release_id": "phase2-sim-input-full-universe-v1",
            "phase1_release_id": rel_counts["release_id"],
            "phase1_release_manifest_sha256": preflight["release_manifest_sha256"],
            "phase1_independent_audit_sha256": preflight["independent_audit_sha256"],
            "phase1_tracker_r8_sha256": preflight["tracker_r8_sha256"],
            "timeframe": "5m",
            "adjustment_mode": "RAW",
            "session_filter": "REGULAR",
            "scanner_profile": "intraday_v1_200bar_equiv_4_prior_sessions_plus_current",
        },
        "symbols": sym_out,
        "non_training_instruments": {
            "QQQ": "BENCHMARK_ONLY (excluded from trading equities)",
            "SPY": "RAW_ONLY (no ARCX calendar provenance)",
            "SQ": "EXCLUDED (SQ->XYZ ticker continuity)",
        },
        "totals": {
            "training_equities": len(sym_out),
            "segments": sum(len(v["segments"]) for v in sym_out.values()),
            "parquet_files": total_files,
            "manifest_rows_all_sessions": total_rows,
            "dcg_eligible_samples_training_universe": rel_counts["dcg_eligible_samples_training_universe"],
        },
        "calendar": {
            "source": CALENDAR_SOURCE.as_posix(),
            "sha256": sha256_file(CALENDAR_SOURCE),
            "versions": sorted(cal_versions),
            "exchanges": ["XNAS", "XNYS"],
        },
        "corporate_actions": ca_meta,
        "gap_classification": cls_meta,
        "dcg_summaries": dcg_meta,
        "identity": {
            "eligibility_path": ELIGIBILITY_V3.as_posix(),
            "eligibility_sha256": preflight["eligibility_v3_sha256"],
            "eligibility_version": elig_doc["eligibility_version"],
            "security_master_manifest": SECURITY_MASTER_V4_2.as_posix(),
            "security_master_manifest_sha256": sha256_file(SECURITY_MASTER_V4_2),
        },
        "scanner": {
            "strategy": "scanner_v6",
            "code_fingerprint": scanner_code_fingerprint(REPO),
            "config": spec.to_dict()["scanner_window"] | {
                "sl_buffer_ticks": spec.sl_buffer_ticks,
                "tp_offset_ticks": spec.tp_offset_ticks,
                "tick": str(spec.tick),
                "setups": ["v6_smc_long", "v6_smc_short"],
            },
        },
        "execution": spec.to_dict(),
        "execution_spec_sha256": spec.sha256(),
        "cost_profile_sha256": spec.cost_profile_sha256,
        "owner_decisions": {"path": OWNER_RECORD.as_posix(), "sha256": sha256_file(OWNER_RECORD)},
        "cohort1_input_reconciliation": {
            "cohort1_manifest": COHORT1_INPUT_MANIFEST.as_posix(),
            "cohort1_manifest_sha256": sha256_file(COHORT1_INPUT_MANIFEST),
            "symbols_checked": len(COHORT1),
            "diffs": cohort1_equiv_diffs,
            "status": "EXACT_INPUT_MATCH",
        },
    }
    doc = {"content": content, "content_sha256": sha256_json(content), "frozen_at_utc": datetime.now(UTC).isoformat()}

    restrictions_doc = {
        "version": "phase2-full-universe-input-restrictions-v1",
        "generated_at_utc": doc["frozen_at_utc"],
        "input_content_sha256": doc["content_sha256"],
        "instrument_and_interval_restrictions": raw_mode_restrictions,
        "non_training_exclusions": content["non_training_instruments"],
        "pre_listing_zero_trade_verified": {
            sym: sym_out[sym]["listing"]
            for sym in sorted(sym_out)
            if (sym_out[sym]["listing"] or {}).get("basis") == "LISTED_AFTER_BOUNDARY"
        },
        "phase2_cohort1_candidate_quarantine_baseline": {
            "path": PHASE2_JNJ_RESTRICTIONS.as_posix(),
            "sha256": jnj_cqr_sha,
            "quarantined_candidate_ids": jnj_cqr["registry"]["quarantined_candidate_ids"],
            "note": "Full-universe simulation generates an expanded candidate_quality_restrictions registry preserving "
                    "3c9b2ffcd080df6658e74b320545e027 and flagging all unrecovered missing-bar scanner windows.",
        },
    }

    hash_inv = {
        "version": "phase2-full-universe-input-hashes-v1",
        "phase1_preflight": preflight,
        "classification_files": cls_meta,
        "corporate_actions_dirs": ca_meta,
        "dcg_summaries": dcg_meta,
        "canonical_manifests_count": sum(len(v["segments"]) for v in sym_out.values()),
        "canonical_manifests_sha256": {
            s["manifest"]: s["manifest_sha256"]
            for v in sym_out.values()
            for s in v["segments"]
        },
    }

    return {
        "doc": doc,
        "sym_year_cov": {"version": "phase2-symbol-year-coverage-v1", "by_symbol": sym_year_cov},
        "cov_csv_rows": cov_csv_rows,
        "restrictions_doc": restrictions_doc,
        "hash_inv": hash_inv,
    }


def write_input_release(bundle: Mapping[str, Any], out_dir: Path = INPUT_RELEASE_DIR) -> Dict[str, str]:
    manifest_p = out_dir / "full_universe_input_manifest.json"
    if manifest_p.exists():
        old = json.loads(manifest_p.read_text(encoding="utf-8"))
        if old["content_sha256"] != bundle["doc"]["content_sha256"]:
            raise RuntimeError("Existing full_universe_input_manifest.json content_sha256 mismatches!")
        return {
            "full_universe_input_manifest.json": sha256_file(manifest_p),
            "symbol_year_coverage.json": sha256_file(out_dir / "symbol_year_coverage.json"),
            "data_quality_restrictions.json": sha256_file(out_dir / "data_quality_restrictions.json"),
            "input_hash_inventory.json": sha256_file(out_dir / "input_hash_inventory.json"),
            "instrument_coverage.csv": sha256_file(out_dir / "instrument_coverage.csv"),
        }

    hashes: Dict[str, str] = {}
    man_bytes = _pretty(bundle["doc"])
    hashes["full_universe_input_manifest.json"] = _write_once(manifest_p, man_bytes)
    _write_once(manifest_p.with_name(manifest_p.name + ".sha256"), (hashes["full_universe_input_manifest.json"] + "\n").encode())
    hashes["symbol_year_coverage.json"] = _write_once(out_dir / "symbol_year_coverage.json", _pretty(bundle["sym_year_cov"]))
    hashes["data_quality_restrictions.json"] = _write_once(out_dir / "data_quality_restrictions.json", _pretty(bundle["restrictions_doc"]))
    hashes["input_hash_inventory.json"] = _write_once(out_dir / "input_hash_inventory.json", _pretty(bundle["hash_inv"]))

    buf = io.StringIO()
    cols = ["symbol", "cohort", "policy_role", "exchanges", "segments", "manifest_rows_all_sessions",
            "dcg_eligible_samples", "dcg_blocked_samples", "adjustment_state", "listing_basis",
            "first_trading_session", "split_ex_dates", "unsupported_ca_dates", "min_clean_window_start_date", "notes"]
    writer = csv.DictWriter(buf, fieldnames=cols, lineterminator="\n")
    writer.writeheader()
    for row in bundle["cov_csv_rows"]:
        writer.writerow(row)
    hashes["instrument_coverage.csv"] = _write_once(out_dir / "instrument_coverage.csv", buf.getvalue().encode("utf-8"))
    return hashes


def load_frozen_input(out_dir: Path = INPUT_RELEASE_DIR) -> Dict[str, Any]:
    manifest_p = out_dir / "full_universe_input_manifest.json"
    if not manifest_p.exists():
        raise FileNotFoundError(f"Missing {manifest_p}; run build_full_universe_inputs first")
    side = manifest_p.with_name(manifest_p.name + ".sha256").read_text(encoding="utf-8").strip()
    if sha256_file(manifest_p) != side:
        raise RuntimeError(f"{manifest_p} does not match its .sha256 sidecar")
    doc = json.loads(manifest_p.read_text(encoding="utf-8"))
    if sha256_json(doc["content"]) != doc["content_sha256"]:
        raise RuntimeError("full_universe_input_manifest.json content hash mismatch")
    return doc


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Build Phase 2 Full Universe (93 equities) simulation input release")
    ap.add_argument("--output-dir", default=str(INPUT_RELEASE_DIR))
    a = ap.parse_args(argv)
    if Path.cwd().resolve() != REPO.resolve():
        print(f"Run from {REPO}", file=sys.stderr)
        return 2
    bundle = build_full_universe_inputs(ExecutionSpec())
    hashes = write_input_release(bundle, Path(a.output_dir))
    print(json.dumps({"content_sha256": bundle["doc"]["content_sha256"],
                      "totals": bundle["doc"]["content"]["totals"],
                      "files": hashes}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
