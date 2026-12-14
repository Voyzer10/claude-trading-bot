"""Phase 2 Cohort 1 execution simulation: freeze inputs, replay the V6 scanner, simulate, partition, track in MLflow.

    python -m ml_data.phase2.run freeze               # write/verify manifests/simulation_input_manifest.json
    python -m ml_data.phase2.run run --workers 3      # official run (MLflow required, fails closed)

Run from the repository root (the canonical manifests hold repo-relative paths). Outputs go to
local_market_data/phase2_simulation_v1/cohort1/ only. Per-symbol checkpoints make the run resumable: a checkpoint
whose file hash and input fingerprint verify is reused, never recomputed; a stale one is moved to
checkpoints/superseded/ (never deleted). Deterministic outputs are write-once: an existing file must be byte-identical.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import shutil
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import folds as F
from . import metrics as M
from .bars import (GapIndex, InputIntegrityError, SessionBook, date_index, load_regular_bars, sha256_file,
                   split_ex_dates, unsupported_ca_dates)
from .execution import EXECUTED_STATES, simulate
from .scanner_replay import replay_symbol, scanner_code_fingerprint
from .spec import (CANDIDATE_GENERATION_VERSION, COHORT1, LABEL_CONTRACT_VERSION, SIMULATOR_VERSION, ExecutionSpec,
                   canonical_json, sha256_json, verify_against_owner_record)

UTC = timezone.utc
REPO = Path(__file__).resolve().parents[2]
LMD = Path("local_market_data")
COHORT_ROOT = LMD / "phase1_cohorts_v2" / "cohort1_v2"
CLASSIFICATION = LMD / "phase1_cohorts_v2" / "cohort1_classification_d1d4_v1" / "gap_classification_detailed.b2_2.json"
CLASSIFICATION_SHA256 = "87df1914309f48c6dd9da641b87b483c91339ab1a6b9d37bb9246679342d3f58"   # DCG d1d4 PASS input
DCG_SUMMARY = LMD / "phase1_cohorts_v2" / "cohort1_dcg_v2_d1d4" / "dcg_v2_summary.json"
CA_DIR = LMD / "phase1_ca_v2" / "cohort1_ca_v2"
CA_AUDIT = LMD / "phase1_closure_v1" / "CA_V2_INDEPENDENT_AUDIT_REPORT.json"
ELIGIBILITY = LMD / "phase1_closure_v1" / "universe_eligibility_v2" / "instrument_eligibility.json"
MASTER_MANIFEST = LMD / "phase1_closure_v1" / "security_master_v4_1" / "security_master_v4_manifest.json"
CALENDAR_SOURCE = Path("ml_data") / "calendars" / "verified_schedules.py"
OUT = LMD / "phase2_simulation_v1" / "cohort1"
OWNER_RECORD = OUT / "manifests" / "PHASE2_OWNER_DECISIONS.v1.json"
INPUT_MANIFEST = OUT / "manifests" / "simulation_input_manifest.json"
EXPERIMENT = "V6_Phase2_Cohort1_ExecutionSimulation"
INPUT_MANIFEST_VERSION = "phase2-sim-input-manifest-v1"
PARENT_TAGS = {"project": "V6", "phase": "Phase2_ExecutionSimulation", "experiment_type": "HistoricalScannerSimulation",
               "model_type": "NONE_UNFILTERED_SCANNER_BASELINE", "validation_type": "WalkForwardExpanding",
               "run_purpose": "cohort1_execution_simulation", "model_training": "false",
               "dataset_type": "historical_cohort1", "result_validity": "SIMULATION_RESULT_NOT_MODEL_RESULT"}


class ReconciliationError(RuntimeError):
    """Counts or totals do not reconcile; the run must not be marked COMPLETE."""


# ============================================================================================== small file helpers
def rel(p: Path) -> str:
    return Path(p).as_posix()


def gz_bytes(data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=6) as fh:
        fh.write(data)
    return buf.getvalue()


def jsonl(rows: Iterable[Mapping[str, Any]]) -> bytes:
    return b"".join(canonical_json(r) + b"\n" for r in rows)


def write_once(path: Path, data: bytes) -> str:
    """Atomic write; an existing file must already hold exactly these bytes (never overwritten)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    if path.exists():
        if sha256_file(path) != digest:
            raise FileExistsError(f"{path} exists with different content; earlier outputs are never overwritten")
        return digest
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return digest


def pretty(obj: Any) -> bytes:
    return (json.dumps(M.to_jsonable(obj), indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


SIMULATION_MODULES = ("bars.py", "execution.py", "scanner_replay.py", "spec.py")


def phase2_code_fingerprint() -> str:
    """SHA-256 of the modules that determine candidates and outcomes (reporting/verification code excluded, so a
    report fix never invalidates a verified per-symbol checkpoint)."""
    h = hashlib.sha256()
    for name in SIMULATION_MODULES:
        h.update(name.encode() + b"\0" + (REPO / "ml_data" / "phase2" / name).read_bytes())
    return h.hexdigest()


# ============================================================================================== frozen input manifest
def build_input_content(spec: ExecutionSpec, symbols: Sequence[str] = COHORT1) -> Dict[str, Any]:
    regen_p = COHORT_ROOT / "reports" / "regeneration_summary.json"
    regen = json.loads(regen_p.read_text(encoding="utf-8"))
    cls_sha = sha256_file(CLASSIFICATION)
    if cls_sha != CLASSIFICATION_SHA256:
        raise InputIntegrityError(f"gap classification sha256 {cls_sha} != DCG-verified {CLASSIFICATION_SHA256}")
    cls = json.loads(CLASSIFICATION.read_text(encoding="utf-8"))
    ca_events = json.loads((CA_DIR / "normalized" / "corporate_actions_normalized.json").read_text(encoding="utf-8"))
    ca_build = json.loads((CA_DIR / "reports" / "adjustment_build_report.json").read_text(encoding="utf-8"))
    audit = json.loads(CA_AUDIT.read_text(encoding="utf-8"))
    if audit.get("verdict") != "PASS" or not any((x.get("name") or x.get("dir")) == "cohort1" and x.get("verdict") == "PASS"
                                                 for x in audit.get("dirs", [])):
        raise InputIntegrityError("CA v2 independent audit does not report Cohort 1 PASS")
    elig = json.loads(ELIGIBILITY.read_text(encoding="utf-8"))
    elig_by = {r["symbol"]: r for r in elig["instruments"]}
    dcg = json.loads(DCG_SUMMARY.read_text(encoding="utf-8"))
    segs_by: Dict[str, List[Dict[str, Any]]] = {}
    for r in regen["chunk_records"]:
        for s in r["segments"]:
            segs_by.setdefault(r["chunk_id"].rsplit("_", 1)[0], []).append(s)
    sym_out: Dict[str, Any] = {}
    cal_versions = set()
    total_rows: int = 0
    files: int = 0
    for sym in symbols:
        e = elig_by[sym]
        if e["training_state"] != "TRAINING_ELIGIBLE" or e["identity_state"] != "VERIFIED_IDENTITY" \
                or not e["raw_series_training_eligible"]:
            raise InputIntegrityError(f"{sym}: not eligible in eligibility v2 ({e['training_state']}, {e['identity_state']})")
        segs = []
        iids = set()
        for s in sorted(segs_by[sym], key=lambda x: (x["window"][0], x["index"])):
            mp = Path(s["canonical_manifest"])
            msha = sha256_file(mp)
            if msha != s["canonical_manifest_sha256"]:
                raise InputIntegrityError(f"{mp}: sha256 {msha} != regeneration summary {s['canonical_manifest_sha256']}")
            m = json.loads(mp.read_text(encoding="utf-8"))
            iids.update(m["instrument_ids"])
            cal_versions.update(m["calendar_versions"])
            total_rows += int(m["row_count"])
            files += len(m["file_paths"])
            segs.append({"manifest": rel(mp), "manifest_sha256": msha, "dataset_id": m["dataset_id"],
                         "exchange_mic": s["exchange_mic"], "row_count": m["row_count"], "file_count": len(m["file_paths"]),
                         "actual_start_utc": m["actual_start_utc"], "actual_end_utc": m["actual_end_utc"],
                         "calendar_versions": m["calendar_versions"], "missing_timestamps_count": m["missing_timestamps_count"],
                         "corporate_action_version": m["quality_summary"].get("corporate_action_version"),
                         "content_digest": m["quality_summary"].get("content_digest")})
        ids = sorted(iids)
        blocked = {mode: v["status"] for mode, v in ca_build["per_symbol"][sym]["modes"].items()
                   if v["status"] != "BUILT_AND_VERIFIED"}
        sym_out[sym] = {"instrument_ids": ids, "segments": segs,
                        "coverage": {"start_utc": min(s["actual_start_utc"] for s in segs),
                                     "end_utc": max(s["actual_end_utc"] for s in segs)},
                        "manifest_rows": sum(int(s["row_count"]) for s in segs),
                        "split_ex_dates": [d.isoformat() for d in split_ex_dates(ca_events, ids)],
                        "unsupported_ca_dates": [d.isoformat() for d in unsupported_ca_dates(ca_events, ids)],
                        "ca_modes_not_built": blocked,
                        "eligibility": {k: e[k] for k in ("training_state", "identity_state", "data_state",
                                                          "raw_series_training_eligible")},
                        "gap_classification_counts": dict(Counter(r["classification"] for r in cls["records"]
                                                                  if r["symbol"] == sym))}
    return {
        "manifest_version": INPUT_MANIFEST_VERSION,
        "dataset": {"cohort": "cohort1", "dataset_version": "cohort-canonical-v2", "cohort_root": rel(COHORT_ROOT),
                    "cohort_v2_json_sha256": sha256_file(COHORT_ROOT / "cohort_v2.json"),
                    "regeneration_summary": rel(regen_p), "regeneration_summary_sha256": sha256_file(regen_p),
                    "phase1_release": "NONE: Phase 1 is not complete (tracker r7: T8 release BLOCKED). Inputs are the "
                                      "independently verified Cohort 1 canonical v2 data (replay 140/140, DCG d1d4 PASS, "
                                      "CA v2 audit PASS).",
                    "dcg_summary": rel(DCG_SUMMARY), "dcg_summary_sha256": sha256_file(DCG_SUMMARY),
                    "dcg_bridge_ok": dcg.get("bridge_ok"), "timeframe": "5m", "adjustment_mode": "RAW",
                    "session_filter": "REGULAR"},
        "symbols": sym_out,
        "totals": {"symbols": len(sym_out), "segments": sum(len(v["segments"]) for v in sym_out.values()),
                   "parquet_files": files, "manifest_rows_all_sessions": total_rows},
        "calendar": {"source": rel(CALENDAR_SOURCE), "sha256": sha256_file(CALENDAR_SOURCE),
                     "versions": sorted(cal_versions), "exchanges": ["XNAS", "XNYS"]},
        "corporate_actions": {"version": "phase1-ca-v2 cohort1", "dir": rel(CA_DIR),
                              "normalized_sha256": sha256_file(CA_DIR / "normalized" / "corporate_actions_normalized.json"),
                              "build_report_sha256": sha256_file(CA_DIR / "reports" / "adjustment_build_report.json"),
                              "summary_sha256": sha256_file(CA_DIR / "reports" / "cohort_corporate_actions_summary.json"),
                              "independent_audit": {"path": rel(CA_AUDIT), "sha256": sha256_file(CA_AUDIT),
                                                    "overall_verdict": audit.get("verdict"),
                                                    "cohort1_verdict": next((x.get("verdict") for x in audit.get("dirs", [])
                                                                             if (x.get("name") or x.get("dir")) == "cohort1"), None)},
                              "use": "execution on RAW intraday prices (no event can fall inside a session); scanner "
                                     "state resets at split ex-dates"},
        "gap_classification": {"path": rel(CLASSIFICATION), "sha256": cls_sha, "version": "cohort1 d1d4 b2_2",
                               "counts": dict(Counter(r["classification"] for r in cls["records"]))},
        "identity": {"eligibility": rel(ELIGIBILITY), "eligibility_sha256": sha256_file(ELIGIBILITY),
                     "eligibility_version": elig.get("eligibility_version"),
                     "security_master_manifest": rel(MASTER_MANIFEST), "security_master_manifest_sha256": sha256_file(MASTER_MANIFEST)},
        "scanner": {"strategy": "scanner_v6", "code_fingerprint": scanner_code_fingerprint(REPO),
                    "config": spec.to_dict()["scanner_window"] | {"sl_buffer_ticks": spec.sl_buffer_ticks,
                                                                  "tp_offset_ticks": spec.tp_offset_ticks,
                                                                  "tick": str(spec.tick), "setups": ["v6_smc_long", "v6_smc_short"]}},
        "execution": spec.to_dict(), "execution_spec_sha256": spec.sha256(), "cost_profile_sha256": spec.cost_profile_sha256,
        "owner_decisions": {"path": rel(OWNER_RECORD), "sha256": sha256_file(OWNER_RECORD)},
    }


def freeze_inputs(spec: ExecutionSpec) -> Dict[str, Any]:
    verify_against_owner_record(spec, OWNER_RECORD)
    content = build_input_content(spec)
    doc = {"content": content, "content_sha256": sha256_json(content)}
    if INPUT_MANIFEST.exists():
        old = json.loads(INPUT_MANIFEST.read_text(encoding="utf-8"))
        if old["content_sha256"] != doc["content_sha256"]:
            raise InputIntegrityError("frozen simulation input manifest exists with different content; inputs changed "
                                      "since freezing (never overwritten)")
        return old
    doc["frozen_at_utc"] = datetime.now(UTC).isoformat()
    data = pretty(doc)
    write_once(INPUT_MANIFEST, data)
    write_once(INPUT_MANIFEST.with_name(INPUT_MANIFEST.name + ".sha256"), (hashlib.sha256(data).hexdigest() + "\n").encode())
    return doc


def load_frozen(spec: ExecutionSpec) -> Dict[str, Any]:
    """The frozen manifest, after re-deriving its content from the current files (any change fails closed)."""
    if not INPUT_MANIFEST.exists():
        raise InputIntegrityError("no frozen simulation input manifest; run `freeze` first")
    side = INPUT_MANIFEST.with_name(INPUT_MANIFEST.name + ".sha256").read_text(encoding="utf-8").strip()
    if sha256_file(INPUT_MANIFEST) != side:
        raise InputIntegrityError("simulation input manifest does not match its .sha256 sidecar")
    doc = json.loads(INPUT_MANIFEST.read_text(encoding="utf-8"))
    verify_against_owner_record(spec, OWNER_RECORD)
    now = build_input_content(spec)
    if sha256_json(now) != doc["content_sha256"] or sha256_json(doc["content"]) != doc["content_sha256"]:
        raise InputIntegrityError("current inputs/code differ from the frozen simulation input manifest")
    return doc


# ============================================================================================== per-symbol unit
def symbol_fingerprint(sym: str, content: Mapping[str, Any]) -> str:
    return sha256_json({"symbol": sym, "symbol_inputs": content["symbols"][sym],
                        "execution_spec_sha256": content["execution_spec_sha256"],
                        "scanner": content["scanner"]["code_fingerprint"],
                        "classification": content["gap_classification"]["sha256"],
                        "ca": content["corporate_actions"]["normalized_sha256"],
                        "phase2_code": phase2_code_fingerprint()})


def simulate_symbol(sym: str, sym_inputs: Mapping[str, Any], spec: ExecutionSpec) -> Dict[str, Any]:
    """Scanner replay + execution for one symbol (loads and hash-verifies its inputs)."""
    bars, counts = load_regular_bars(sym_inputs["segments"])
    cls = json.loads(CLASSIFICATION.read_text(encoding="utf-8"))["records"]
    gaps = GapIndex.from_classification(cls, sym)
    sessions = SessionBook()
    splits = [datetime.fromisoformat(d).date() for d in sym_inputs["split_ex_dates"]]
    unsup = [datetime.fromisoformat(d).date() for d in sym_inputs["unsupported_ca_dates"]]
    cands, stats = replay_symbol(sym, bars, split_dates=splits, unsupported_ca_dates=unsup, spec=spec,
                                 sessions=sessions, gaps=gaps)
    dates, rng = date_index(bars)
    data_end = bars[-1].end
    outcomes: List[Dict[str, Any]] = []
    cfs: List[Dict[str, Any]] = []
    for c in cands:
        if c["partition"] == "FINAL_HOLDOUT_SEALED":
            outcomes.append({"candidate_id": c["candidate_id"], "symbol": sym, "side": c["side"], "setup": c["setup"],
                             "decision_ts_utc": c["decision_ts_utc"], "trading_date": c["trading_date"],
                             "outcome_state": "SEALED_HOLDOUT", "outcome_reason": "FINAL_HOLDOUT_NOT_SIMULATED",
                             "simulator_version": SIMULATOR_VERSION})
            continue
        lo, hi = rng[datetime.fromisoformat(c["trading_date"]).date()]
        day = bars[lo:hi]
        idx = next(i for i, b in enumerate(day) if b.end.isoformat() == c["decision_ts_utc"])
        o, cf = simulate(c, day, idx, spec=spec, sessions=sessions, gaps=gaps, data_end=data_end)
        outcomes.append(o)
        if cf is not None:
            cfs.append(cf)
    return {"symbol": sym, "stats": stats, "regular_bars": len(bars), "manifest_rows_read": counts,
            "data_start_utc": bars[0].start.isoformat(), "data_end_utc": data_end.isoformat(),
            "trading_dates": len(dates), "candidates": cands, "outcomes": outcomes, "counterfactuals": cfs}


def _worker(args: Tuple[str, Dict[str, Any], str, str]) -> str:
    sym, sym_inputs, fp, out_dir = args
    res = simulate_symbol(sym, sym_inputs, ExecutionSpec())
    res["input_fingerprint"] = fp
    write_checkpoint(Path(out_dir), sym, res)
    return sym


def ckpt_paths(out_dir: Path, sym: str) -> Tuple[Path, Path]:
    p = out_dir / "checkpoints" / f"{sym}.json.gz"
    return p, p.with_name(p.name + ".sha256")


def write_checkpoint(out_dir: Path, sym: str, res: Mapping[str, Any]) -> None:
    p, side = ckpt_paths(out_dir, sym)
    data = gz_bytes(canonical_json(res))
    if p.exists():
        raise FileExistsError(f"{p} exists; a checkpoint is never overwritten")
    write_once(p, data)
    write_once(side, (json.dumps({"sha256": hashlib.sha256(data).hexdigest(),
                                  "input_fingerprint": res["input_fingerprint"]}) + "\n").encode())


def load_checkpoint(out_dir: Path, sym: str, fp: str) -> Optional[Dict[str, Any]]:
    """A verified checkpoint for this exact input fingerprint, or None (a stale one is moved aside, never deleted)."""
    p, side = ckpt_paths(out_dir, sym)
    if not p.exists():
        return None
    if not side.exists():
        raise InputIntegrityError(f"{p} has no .sha256 sidecar (incomplete write?); inspect it, it is not reused")
    meta = json.loads(side.read_text(encoding="utf-8"))
    if sha256_file(p) != meta["sha256"]:
        raise InputIntegrityError(f"{p}: checkpoint bytes do not match its sidecar hash")
    if meta["input_fingerprint"] != fp:
        dst = out_dir / "checkpoints" / "superseded" / meta["input_fingerprint"][:16]
        dst.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), str(dst / p.name))
        shutil.move(str(side), str(dst / side.name))
        return None
    res = json.loads(gzip.decompress(p.read_bytes()))
    if res.get("input_fingerprint") != fp or res.get("symbol") != sym:
        raise InputIntegrityError(f"{p}: checkpoint content does not match symbol/fingerprint")
    return res


def run_symbols(content: Mapping[str, Any], out_dir: Path, workers: int, log: Callable[[str], None]) -> Dict[str, Any]:
    fps = {s: symbol_fingerprint(s, content) for s in content["symbols"]}
    done: Dict[str, Any] = {}
    todo = []
    for s in content["symbols"]:
        ck = load_checkpoint(out_dir, s, fps[s])
        if ck is not None:
            done[s] = ck
            log(f"{s}: verified checkpoint reused")
        else:
            todo.append(s)
    if todo:
        log(f"simulating {len(todo)} symbols with {workers} worker(s): {todo}")
        args = [(s, content["symbols"][s], fps[s], str(out_dir)) for s in todo]
        if workers <= 1:
            for a in args:
                _worker(a)
                log(f"{a[0]}: done")
        else:
            with ProcessPoolExecutor(max_workers=workers) as ex:
                for s in ex.map(_worker, args):
                    log(f"{s}: done")
        for s in todo:
            ck = load_checkpoint(out_dir, s, fps[s])
            if ck is None:
                raise InputIntegrityError(f"{s}: checkpoint missing after simulation")
            done[s] = ck
    return {s: done[s] for s in content["symbols"]}


# ============================================================================================== aggregation
def aggregate(ckpts: Mapping[str, Mapping[str, Any]], spec: ExecutionSpec) -> Dict[str, Any]:
    cands = sorted((c for ck in ckpts.values() for c in ck["candidates"]),
                   key=lambda c: (c["decision_ts_utc"], c["symbol"], c["candidate_id"]))
    outs = sorted((o for ck in ckpts.values() for o in ck["outcomes"]),
                  key=lambda o: (o["decision_ts_utc"], o["symbol"], o["candidate_id"]))
    cfs = sorted((o for ck in ckpts.values() for o in ck["counterfactuals"]),
                 key=lambda o: (o["decision_ts_utc"], o["symbol"], o["candidate_id"]))
    ids = [c["candidate_id"] for c in cands]
    if len(set(ids)) != len(ids):
        raise ReconciliationError("duplicate candidate ids across symbols")
    if sorted(ids) != sorted(o["candidate_id"] for o in outs):
        raise ReconciliationError("every candidate must have exactly one outcome record")
    cf_ids = {o["candidate_id"] for o in cfs}
    if cf_ids & {o["candidate_id"] for o in outs if o["outcome_state"] in EXECUTED_STATES}:
        raise ReconciliationError("a counterfactual record shadows an executed trade")
    dev = [o for o in outs if o["outcome_state"] != "SEALED_HOLDOUT"]
    hold = [o for o in outs if o["outcome_state"] == "SEALED_HOLDOUT"]
    by_c = {c["candidate_id"]: c for c in cands}
    for o in hold:
        if by_c[o["candidate_id"]]["partition"] != "FINAL_HOLDOUT_SEALED":
            raise ReconciliationError("holdout state on a development candidate")
    for o in dev:
        if datetime.fromisoformat(o["decision_ts_utc"]) >= spec.folds.final_holdout_start_utc:
            raise ReconciliationError("a holdout-period candidate was simulated")
    return {"candidates": cands, "outcomes": outs, "dev": dev, "holdout": hold, "counterfactuals": cfs}


def lookahead_checks(agg: Mapping[str, Any], spec: ExecutionSpec) -> List[str]:
    """Every executed trade: decision < entry bar start <= exit <= flat; label availability = exit bar end > decision;
    holdout decisions are never executed."""
    by_c = {c["candidate_id"]: c for c in agg["candidates"]}
    probs = []
    for o in agg["dev"]:
        c = by_c[o["candidate_id"]]
        if c["decision_ts_utc"] != o["decision_ts_utc"] or c["source_5m"]["window_rows"] < spec.min_rows_for_scan:
            probs.append(f"{o['candidate_id']}: decision/window mismatch")
        if o["outcome_state"] not in EXECUTED_STATES:
            continue
        d = datetime.fromisoformat(o["decision_ts_utc"])
        e = datetime.fromisoformat(o["entry_ts_utc"])
        x = datetime.fromisoformat(o["exit_ts_utc"])
        la = datetime.fromisoformat(o["label_available_ts_utc"])
        if not (e == d and d < x and la == x and e.date() == x.date()):
            probs.append(f"{o['candidate_id']}: time ordering violated ({d} {e} {x} {la})")
    return probs


def folds_and_reconcile(agg: Mapping[str, Any], spec: ExecutionSpec) -> Dict[str, Any]:
    dev = agg["dev"]
    ex = [o for o in dev if o["outcome_state"] in EXECUTED_STATES]
    if not ex:
        raise ReconciliationError("no executed development trades; folds cannot be anchored")
    min_ts = min(datetime.fromisoformat(o["decision_ts_utc"]) for o in ex)
    wins = F.fold_windows(min_ts, spec.folds)
    if not wins:
        raise ReconciliationError("approved fold protocol yields no fold before the holdout")
    asg = F.assign(dev, wins, spec.folds)
    by_id = {o["candidate_id"]: o for o in dev}
    folds: List[Dict[str, Any]] = []
    for f in asg["folds"]:
        leak = F.check_no_leakage(f, by_id, spec.folds.embargo)
        test = [by_id[c] for c in f["roles"]["test"]]
        folds.append({"fold_index": f["window"]["fold_index"], "window": f["window"],
                      "counts": {r: len(v) for r, v in f["roles"].items()}, "purged": f["purged"],
                      "embargoed": f["embargoed"], "leakage_problems": leak,
                      "test_metrics": M.compute(test), "test_candidate_ids_sha256": sha256_json(sorted(f["roles"]["test"])),
                      "status": "COMPLETE" if not leak else "FAILED"})
    t0 = datetime.fromisoformat(folds[0]["window"]["test_start"])
    t1 = datetime.fromisoformat(folds[-1]["window"]["test_end"])
    union = [o for o in dev if t0 <= datetime.fromisoformat(o["decision_ts_utc"]) < t1]
    pre = [o for o in dev if datetime.fromisoformat(o["decision_ts_utc"]) < t0]
    post = [o for o in dev if datetime.fromisoformat(o["decision_ts_utc"]) >= t1]
    rec = {
        "tests_contiguous": all(folds[i]["window"]["test_end"] == folds[i + 1]["window"]["test_start"]
                                for i in range(len(folds) - 1)),
        "fold_test_candidates_sum": sum(f["counts"]["test"] for f in folds),
        "fold_test_purged_sum": sum(f["purged"]["test"] for f in folds),
        "oos_union_candidates": len(union),
        "fold_test_executed_sum": sum(f["test_metrics"]["executed_trades"] for f in folds),
        "oos_union_executed": sum(1 for o in union if o["outcome_state"] in EXECUTED_STATES),
        "fold_test_net_r_sum": str(F.dsum(f["test_metrics"]["net_r"] for f in folds)),
        "oos_union_net_r": str(F.dsum(o["net_r"] for o in union if o["outcome_state"] in EXECUTED_STATES)),
        "fold_test_gross_r_sum": str(F.dsum(f["test_metrics"]["gross_r"] for f in folds)),
        "oos_union_gross_r": str(F.dsum(o["gross_r"] for o in union if o["outcome_state"] in EXECUTED_STATES)),
        "dev_partition": {"pre_first_test": len(pre), "oos_union": len(union), "after_last_test": len(post),
                          "dev_total": len(dev)},
    }
    problems = []
    if not rec["tests_contiguous"]:
        problems.append("fold test windows are not contiguous")
    if rec["fold_test_candidates_sum"] + rec["fold_test_purged_sum"] != rec["oos_union_candidates"]:
        problems.append("fold test candidate counts do not sum to the OOS union")
    if rec["fold_test_executed_sum"] != rec["oos_union_executed"]:
        problems.append("fold executed counts do not sum to the OOS union")
    if Decimal(rec["fold_test_net_r_sum"]) != Decimal(rec["oos_union_net_r"]):
        problems.append("fold net R does not sum to the OOS union")
    if Decimal(rec["fold_test_gross_r_sum"]) != Decimal(rec["oos_union_gross_r"]):
        problems.append("fold gross R does not sum to the OOS union")
    if len(pre) + len(union) + len(post) != len(dev):
        problems.append("development partition does not cover every candidate exactly once")
    problems += [f"fold {f['fold_index']}: {p}" for f in folds for p in f["leakage_problems"]]
    rec["problems"] = problems
    return {"folds": folds, "reconciliation": rec, "oos_union_metrics": M.compute(union), "min_ts": min_ts.isoformat()}


def exclusion_report(agg: Mapping[str, Any]) -> Dict[str, Any]:
    rows = [{"candidate_id": o["candidate_id"], "symbol": o["symbol"], "decision_ts_utc": o["decision_ts_utc"],
             "outcome_state": o["outcome_state"], "reason": o.get("outcome_reason"), "detail": o.get("detail")}
            for o in agg["dev"] if o["outcome_state"] in ("EXCLUDED", "INVALID_DATA", "RIGHT_CENSORED")]
    by = Counter((r["outcome_state"], r["reason"]) for r in rows)
    gap_cls = Counter(c for r in rows for c in ((r.get("detail") or {}).get("gap_classes") or []))
    return {"count": len(rows), "by_state_and_reason": {f"{s}:{r}": n for (s, r), n in sorted(by.items())},
            "missing_bar_gap_classes": dict(sorted(gap_cls.items())), "records": rows}


def candidate_summary(agg: Mapping[str, Any], ckpts: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    c = agg["candidates"]
    stats = Counter()
    for ck in ckpts.values():
        stats.update({k: v for k, v in ck["stats"].items() if isinstance(v, int)})
    multi = Counter((x["symbol"], x["decision_ts_utc"]) for x in c)
    return {
        "total": len(c),
        "by_symbol": dict(sorted(Counter(x["symbol"] for x in c).items())),
        "by_direction": dict(sorted(Counter(x["direction"] for x in c).items())),
        "by_year": dict(sorted(Counter(x["trading_date"][:4] for x in c).items())),
        "by_setup": dict(sorted(Counter(x["setup"] for x in c).items())),
        "by_pattern_type": dict(sorted(Counter(x["feature_snapshot"]["pattern_type"] or "NONE" for x in c).items())),
        "by_partition": dict(sorted(Counter(x["partition"] for x in c).items())),
        "duplicate_candidate_ids": len(c) - len({x["candidate_id"] for x in c}),
        "same_bar_multi_candidates": sum(n for n in multi.values() if n > 1),
        "invalid_candidates": sum(1 for x in c if x["generation_status"] != "GENERATED"),
        "with_input_window_missing_bars": sum(1 for x in c if x["input_window_missing_bars"]),
        "split_reset_windows": sum(1 for x in c if x["source_5m"]["split_reset"]),
        "scanner_replay_stats": dict(sorted(stats.items())),
        "regular_bars_by_symbol": {s: ck["regular_bars"] for s, ck in sorted(ckpts.items())},
        "coverage_by_symbol": {s: [ck["data_start_utc"], ck["data_end_utc"]] for s, ck in sorted(ckpts.items())},
    }


def breakdowns(dev: Sequence[Mapping[str, Any]], by_c: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    return {
        "by_symbol": M.breakdown(dev, lambda o: o["symbol"]),
        "by_year": M.breakdown(dev, lambda o: o["trading_date"][:4]),
        "by_side": M.breakdown(dev, lambda o: o["side"]),
        "by_setup": M.breakdown(dev, lambda o: o["setup"]),
        "by_pattern_type": M.breakdown(dev, lambda o: by_c[o["candidate_id"]]["feature_snapshot"]["pattern_type"] or "NONE"),
        "by_session_bucket": M.breakdown(dev, lambda o: M.session_bucket(o["decision_ts_utc"])),
        "by_market_regime": "NOT_AVAILABLE: no approved regime model or regime labels exist for Cohort 1 at Phase 2",
    }


# ============================================================================================== outputs
def write_deterministic_outputs(out_dir: Path, agg: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    trades = [o for o in agg["dev"] if o["outcome_state"] in EXECUTED_STATES]
    files = {
        "candidate_inventory/candidates.jsonl.gz": (agg["candidates"], "all scanner candidates (development + sealed holdout)"),
        "outcome_labels/outcomes.jsonl.gz": (agg["outcomes"], "one outcome record per candidate (holdout: SEALED_HOLDOUT)"),
        "outcome_labels/counterfactual_outcomes.jsonl.gz": (agg["counterfactuals"],
                                                            "hypothetical outcomes of candidates rejected by an execution rule"),
        "execution_ledger/trade_ledger.jsonl.gz": (trades, "executed simulated trades (development partition)"),
    }
    out = {}
    for relp, (rows, what) in files.items():
        data = gz_bytes(jsonl(rows))
        digest = write_once(out_dir / relp, data)
        out[relp] = {"path": rel(out_dir / relp), "sha256": digest, "rows": len(rows), "bytes": len(data),
                     "format": "gzip(JSON Lines, canonical sort_keys), gzip mtime=0", "content": what}
    return out


def cumulative_plot(path: Path, ex: Sequence[Mapping[str, Any]], folds: Sequence[Mapping[str, Any]]) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    ordered = M.event_order(ex)
    xs = mdates.date2num([datetime.fromisoformat(o["label_available_ts_utc"]) for o in ordered])
    cum, ys, gs, g = Decimal("0"), [], [], Decimal("0")
    for o in ordered:
        cum += Decimal(o["net_r"])
        g += Decimal(o["gross_r"])
        ys.append(float(cum))
        gs.append(float(g))
    fig, ax = plt.subplots(figsize=(11, 4.5), dpi=110)
    ax.plot(xs, gs, color="#9aa5b1", linewidth=1.0, label="cumulative gross R")
    ax.plot(xs, ys, color="#1f4e79", linewidth=1.4, label="cumulative net R (approved costs)")
    for f in folds:
        ax.axvline(float(mdates.date2num(datetime.fromisoformat(f["window"]["test_start"]))), color="#d0d0d0", linewidth=0.7)
    ax.xaxis_date()
    ax.axhline(0, color="black", linewidth=0.6)
    ax.set_title("V6 scanner, Cohort 1, take-all baseline (development 2020-2025; holdout sealed)")
    ax.set_ylabel("R")
    ax.legend(loc="best", frameon=False)
    fig.tight_layout()
    fig.savefig(path, metadata={"Software": None})
    plt.close(fig)


# ============================================================================================== MLflow
def build_lineage(doc: Mapping[str, Any]):
    from ..experiments.lineage import (CodeEnvironment, DatasetIdentity, ExecutionIdentity, RunLineage,
                                       capture_code_environment)

    c = doc["content"]
    starts = [v["coverage"]["start_utc"][:10] for v in c["symbols"].values()]
    ends = [v["coverage"]["end_utc"][:10] for v in c["symbols"].values()]
    ds = DatasetIdentity(
        dataset_release_id=f"phase2-sim-input-cohort1-v1:{doc['content_sha256'][:16]}",
        dataset_manifest_sha256=sha256_file(INPUT_MANIFEST), symbol_universe=tuple(c["symbols"]),
        eligible_instrument_count=len(c["symbols"]), start_date=min(starts), end_date=max(ends), timeframes=("5m",),
        total_row_count=int(c["totals"]["manifest_rows_all_sessions"]),
        feature_schema_version="v6-decision-snapshot-1 (scanner state; no ML features)",
        label_contract_version=LABEL_CONTRACT_VERSION,
        corporate_action_mode="RAW intraday execution; scanner split reset (CA v2 cohort1, audit PASS)",
        calendar_eligibility_version="XNAS/XNYS verified calendars; gap classification cohort1 d1d4 b2_2; eligibility v2",
        dataset_manifest_path=INPUT_MANIFEST.resolve().as_posix())
    ex = ExecutionIdentity(
        scanner_strategy_version=f"scanner_v6@{c['scanner']['code_fingerprint'][:16]}",
        candidate_generation_version=CANDIDATE_GENERATION_VERSION, simulator_version=SIMULATOR_VERSION,
        execution_cost_config_sha256=c["cost_profile_sha256"],
        entry_exit_policy="NEXT_BAR_OPEN; adverse gap <= 0.5R; revalidate (min R:R 1.0); FIXED_SL_TP; stop-first "
                          "collision; flat 15:55 ET",
        prediction_horizon="same session, until 15:55 ET flat")
    env: CodeEnvironment = capture_code_environment(random_seed=0, repo_root=REPO)
    return RunLineage(dataset=ds, execution=ex, environment=env)


def tracker_official():
    from ..experiments.mlflow_tracking import DEFAULT_TRACKING_URI, ExperimentTracker, TrackingSettings

    uri = (os.environ.get("MLFLOW_TRACKING_URI") or DEFAULT_TRACKING_URI).strip()
    return ExperimentTracker.official(TrackingSettings(tracking_uri=uri, experiment_name=EXPERIMENT, enabled=True))


CHILD_REQUIRED_METRICS = ("test.candidates", "test.executed_trades", "test.net_r", "test.gross_r", "train.candidates",
                          "val.candidates")


def log_child_folds(tracker: Any, parent: Any, fr: Mapping[str, Any]) -> Tuple[List[str], Dict[str, Dict[str, str]]]:
    ids: List[str] = []
    arts: Dict[str, Dict[str, str]] = {}
    for f in fr["folds"]:
        w = f["window"]
        tm = f["test_metrics"]
        with tracker.child_run(parent, str(f["fold_index"]),
                               tags={"fold_status": f["status"], "model_training": "false",
                                     "result_validity": "SIMULATION_RESULT_NOT_MODEL_RESULT",
                                     "fold_role": "OOS_TEST_WINDOW_IS_THE_FOLD_RESULT"},
                               required_metrics=CHILD_REQUIRED_METRICS) as ch:
            tracker.log_params(ch, {"fold.id": f["fold_index"], "fold.train_start_utc": w["train_start"],
                                    "fold.train_end_utc": w["train_end"], "fold.val_start_utc": w["val_start"],
                                    "fold.val_end_utc": w["val_end"], "fold.test_start_utc": w["test_start"],
                                    "fold.test_end_utc": w["test_end"], "fold.status": f["status"],
                                    "fold.test_candidate_ids_sha256": f["test_candidate_ids_sha256"]})
            if f["status"] != "COMPLETE":
                raise ReconciliationError(f"fold {f['fold_index']} failed: {f['leakage_problems']}")
            mets = M.mlflow_metrics(tm, "test.")
            mets.update({"train.candidates": f["counts"]["train"], "val.candidates": f["counts"]["val"],
                         "test.eligible": tm["candidates"] - tm["excluded"],
                         "train.purged": f["purged"]["train"], "val.purged": f["purged"]["val"],
                         "test.purged": f["purged"]["test"], "embargoed": f["embargoed"]})
            tracker.log_metrics(ch, mets)
            tracker.log_dict(ch, M.to_jsonable(f), f"fold/fold_{f['fold_index']}.json")
        if ch.run_id is not None:
            ids.append(ch.run_id)
            arts[ch.run_id] = dict(ch.artifacts)
    return ids, arts


# ============================================================================================== official run
def official_run(*, workers: int, log: Callable[[str], None] = print, tracker: Any = None,
                 out_dir: Path = OUT) -> Dict[str, Any]:
    from ..experiments.lineage import verify_lineage

    spec = ExecutionSpec()
    if Path.cwd().resolve() != REPO.resolve():
        raise RuntimeError(f"run from the repository root {REPO} (manifests hold repo-relative paths)")
    doc = load_frozen(spec)
    content = doc["content"]
    tracker = tracker or tracker_official()
    health = tracker.ensure_available()                      # fails closed before any simulation
    exp_id = tracker.experiment_id()
    lineage = build_lineage(doc)
    verify_lineage(lineage, require_manifest_file=True, repo_root=REPO)
    attempt = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    rdir = out_dir / "reports" / attempt
    rdir.mkdir(parents=True, exist_ok=False)
    run_name = f"cohort1_v6_take_all_{attempt}"
    req_metrics = ("dev.candidates", "dev.executed_trades", "dev.net_r", "dev.gross_r", "oos.net_r", "oos.executed_trades",
                   "candidates_total", "holdout_sealed_candidates", "baseline_no_trade.net_r", "folds")
    req_artifacts = ("inputs/simulation_input_manifest.json", "inputs/PHASE2_OWNER_DECISIONS.v1.json",
                     "config/cost_config.json", "config/execution_assumptions.json", "config/label_contract_reference.json",
                     "reports/candidate_inventory_summary.json", "reports/fold_summary.json",
                     "reports/aggregate_report.json", "reports/outcome_counts.json", "reports/exclusion_report.json",
                     "reports/dataset_manifest_reference.json", "reports/cumulative_net_r.png",
                     "ledger/trade_ledger.jsonl.gz", "reports/PHASE2_COHORT1_SIMULATION_REPORT.md")
    result: Dict[str, Any] = {"attempt": attempt, "experiment": EXPERIMENT, "experiment_id": exp_id, "health": health}
    with tracker.parent_run(run_name, {**PARENT_TAGS, "dataset_id": f"phase2-sim-input-cohort1-v1:{doc['content_sha256'][:16]}"},
                            required_params=("spec.sha256", "input_manifest.content_sha256", "scanner.code_fingerprint"),
                            required_metrics=req_metrics, required_artifacts=req_artifacts) as parent:
        if parent.run_id is None:
            raise RuntimeError("official run requires an active MLflow parent run")
        parent_id: str = parent.run_id
        result["parent_run_id"] = parent_id
        tracker.log_lineage(parent, lineage)
        tracker.log_params(parent, {"spec.sha256": content["execution_spec_sha256"],
                                    "spec.cost_profile_sha256": content["cost_profile_sha256"],
                                    "input_manifest.content_sha256": doc["content_sha256"],
                                    "input_manifest.file_sha256": sha256_file(INPUT_MANIFEST),
                                    "scanner.code_fingerprint": content["scanner"]["code_fingerprint"],
                                    "phase2.code_fingerprint": phase2_code_fingerprint(),
                                    "folds.spec": json.dumps(content["execution"]["folds"], sort_keys=True),
                                    "execution.contract": "Phase 0 label/execution 1.0.0 + owner decisions 2026-12-03",
                                    "label.binary_meta_label": "NOT_DEFINED (owner decision required before Phase 3)",
                                    "workers": workers})
        # artifact storage check before simulation: upload, download and re-hash the frozen input manifest
        tracker.log_artifact(parent, INPUT_MANIFEST, "inputs")
        tracker.log_artifact(parent, OWNER_RECORD, "inputs")
        with __import__("tempfile").TemporaryDirectory(prefix="p2_store_check_") as td:
            got = sha256_file(tracker.download_artifact(parent_id, "inputs/simulation_input_manifest.json", Path(td)))
            if got != sha256_file(INPUT_MANIFEST):
                raise RuntimeError("MLflow artifact store returned different bytes for the input manifest")
        log(f"MLflow parent run {parent.run_id} ({EXPERIMENT}); artifact store verified; simulating")
        ckpts = run_symbols(content, out_dir, workers, log)
        result.update(finalize(ckpts, spec=spec, doc=doc, out_dir=out_dir, rdir=rdir, tracker=tracker, parent=parent,
                               lineage=lineage))
    post = tracker.verify_run(parent_id, required_metrics=req_metrics, required_artifacts=req_artifacts,
                              expected_artifact_sha256=result["mlflow_artifacts"], require_complete_tag=True)
    child_checks = [tracker.verify_run(cid, required_metrics=CHILD_REQUIRED_METRICS,
                                       expected_artifact_sha256=result["child_artifacts"][cid], require_complete_tag=True)
                    for cid in result["child_run_ids"]]
    result["mlflow_verification"] = {"parent": post, "children": child_checks,
                                     "complete": post["complete"] and all(c["complete"] for c in child_checks)}
    write_final(result, rdir)
    return result


def finalize(ckpts: Mapping[str, Mapping[str, Any]], *, spec: ExecutionSpec, doc: Mapping[str, Any], out_dir: Path,
             rdir: Path, tracker: Any, parent: Any, lineage: Any) -> Dict[str, Any]:
    agg = aggregate(ckpts, spec)
    look = lookahead_checks(agg, spec)
    if look:
        raise ReconciliationError(f"lookahead/time-order checks failed: {look[:5]}")
    fr = folds_and_reconcile(agg, spec)
    if fr["reconciliation"]["problems"]:
        raise ReconciliationError(f"fold reconciliation failed: {fr['reconciliation']['problems']}")
    by_c = {c["candidate_id"]: c for c in agg["candidates"]}
    dev_m = M.compute(agg["dev"])
    trades = [o for o in agg["dev"] if o["outcome_state"] in EXECUTED_STATES]
    ledger_net = F.dsum(o["net_r"] for o in trades)
    ledger_gross = F.dsum(o["gross_r"] for o in trades)
    if ledger_net != dev_m["net_r"] or ledger_gross != dev_m["gross_r"] or len(trades) != dev_m["executed_trades"]:
        raise ReconciliationError("trade ledger does not reconcile with the aggregate")
    states = Counter(o["outcome_state"] for o in agg["outcomes"])
    if sum(states.values()) != len(agg["candidates"]):
        raise ReconciliationError("outcome states do not cover every candidate")
    excl = exclusion_report(agg)
    if excl["count"] != dev_m["excluded"] + dev_m["invalid_data"] + dev_m["right_censored"]:
        raise ReconciliationError("exclusion report does not reconcile")
    files = write_deterministic_outputs(out_dir, agg)
    csum = candidate_summary(agg, ckpts)
    bd = breakdowns(agg["dev"], by_c)
    cf_m = M.compute([o for o in agg["counterfactuals"] if o["outcome_state"] != "NOT_SIMULATABLE"])
    aggregate_report = {
        "scope": "Cohort 1 development partition (decisions before 2026-01-01); holdout sealed",
        "baselines": {"NO_TRADE": {"net_r": "0", "gross_r": "0", "trades": 0, "exposure": "none"},
                      "TAKE_ALL_SCANNER_CANDIDATES": dev_m},
        "oos_union_of_fold_tests": fr["oos_union_metrics"],
        "breakdowns": bd,
        "counterfactual_rejected_by_execution_rule": {"records": len(agg["counterfactuals"]), "metrics": cf_m,
                                                      "note": "never mixed into the baseline"},
        "holdout": {"sealed_candidates": len(agg["holdout"]),
                    "by_symbol": dict(sorted(Counter(o["symbol"] for o in agg["holdout"]).items()))},
        "gross_vs_net_expectancy": {"gross": dev_m["gross_expectancy_r"], "net": dev_m["net_expectancy_r"]},
        "lookahead_checks": "PASS (0 problems)",
        "reconciliation": fr["reconciliation"],
    }
    fold_summary = {"protocol": spec.folds.to_dict(), "anchor_min_decision_utc": fr["min_ts"],
                    "folds": [{k: v for k, v in f.items()} for f in fr["folds"]], "reconciliation": fr["reconciliation"]}
    outcome_counts = {"all_candidates": dict(sorted(states.items())),
                      "development": dev_m["outcome_states"], "exit_reasons": dev_m["exit_reasons"],
                      "counterfactual": dict(sorted(Counter(o["outcome_state"] for o in agg["counterfactuals"]).items()))}
    cost_cfg = {"cost_profile": doc["content"]["execution"]["cost_profile"],
                "cost_profile_sha256": doc["content"]["cost_profile_sha256"],
                "model": "ml_data.simulator.costs.TransactionCostModel, quantity 1, both fills"}
    exec_cfg = {k: v for k, v in doc["content"]["execution"].items() if k not in ("cost_profile",)}
    label_ref = {"label_contract_version": LABEL_CONTRACT_VERSION,
                 "phase0_contract": "docs/ml_data/PHASE0_STEP4_RESEARCH_VALIDATION_FRAMEWORK.md section 2; "
                                    "docs/ml_data/PHASE0_DECISION_REGISTER.md section 2",
                 "outcome_states": ["POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT", "AMBIGUOUS", "INVALID_DATA",
                                    "RIGHT_CENSORED", "EXCLUDED", "SEALED_HOLDOUT"],
                 "continuous_label": "net_r (cost-adjusted R per trade); label_available_ts_utc = exit bar end",
                 "binary_meta_label": "NOT DEFINED: no approved TAKE/SKIP rule; owner decision required before Phase 3",
                 "counterfactual_policy": "separate file, source flag COUNTERFACTUAL_REJECTED_BY_EXECUTION_RULE"}
    dataset_ref = {"input_manifest": rel(INPUT_MANIFEST), "input_manifest_sha256": sha256_file(INPUT_MANIFEST),
                   "content_sha256": doc["content_sha256"], "outputs": files,
                   "note": "historical Parquet data stays in the immutable data lake; not uploaded"}
    for name, obj in (("candidate_inventory_summary.json", csum), ("fold_summary.json", fold_summary),
                      ("aggregate_report.json", aggregate_report), ("outcome_counts.json", outcome_counts),
                      ("exclusion_report.json", excl), ("dataset_manifest_reference.json", dataset_ref)):
        write_once(rdir / name, pretty(obj))
    for name, obj in (("cost_config.json", cost_cfg), ("execution_assumptions.json", exec_cfg),
                      ("label_contract_reference.json", label_ref)):
        write_once(rdir / name, pretty(obj))
    cumulative_plot(rdir / "cumulative_net_r.png", trades, fr["folds"])
    child_ids, child_arts = log_child_folds(tracker, parent, fr)
    res = {"child_run_ids": child_ids, "child_artifacts": child_arts, "files": files, "candidate_summary": csum, "dev_metrics": dev_m,
           "oos_metrics": fr["oos_union_metrics"], "folds": fr["folds"], "reconciliation": fr["reconciliation"],
           "breakdowns": bd, "exclusions": {k: v for k, v in excl.items() if k != "records"},
           "outcome_counts": outcome_counts, "counterfactual": aggregate_report["counterfactual_rejected_by_execution_rule"],
           "holdout": aggregate_report["holdout"], "doc": doc, "lineage": lineage.as_dict(), "report_dir": rel(rdir),
           "parent_run_id": parent.run_id}
    mets = M.mlflow_metrics(dev_m, "dev.")
    mets.update(M.mlflow_metrics(fr["oos_union_metrics"], "oos."))
    mets.update({"candidates_total": len(agg["candidates"]), "holdout_sealed_candidates": len(agg["holdout"]),
                 "baseline_no_trade.net_r": 0.0, "folds": len(fr["folds"]),
                 "counterfactual_records": len(agg["counterfactuals"])})
    tracker.log_metrics(parent, mets)
    tracker.set_tags(parent, {"fold_count": str(len(fr["folds"])), "folds_status": "ALL_COMPLETE"})
    for name in ("cost_config.json", "execution_assumptions.json", "label_contract_reference.json"):
        tracker.log_artifact(parent, rdir / name, "config")
    for name in ("candidate_inventory_summary.json", "fold_summary.json", "aggregate_report.json", "outcome_counts.json",
                 "exclusion_report.json", "dataset_manifest_reference.json", "cumulative_net_r.png"):
        tracker.log_artifact(parent, rdir / name, "reports")
    tracker.log_artifact(parent, out_dir / "execution_ledger" / "trade_ledger.jsonl.gz", "ledger")
    tracker.log_artifact(parent, out_dir / "outcome_labels" / "outcomes.jsonl.gz", "ledger")
    from .report import render_report

    md = render_report(res, verification=None)
    write_once(rdir / "PHASE2_COHORT1_SIMULATION_REPORT.md", md.encode("utf-8"))
    tracker.log_artifact(parent, rdir / "PHASE2_COHORT1_SIMULATION_REPORT.md", "reports")
    res["mlflow_artifacts"] = dict(parent.artifacts)
    return res


def write_final(result: Mapping[str, Any], rdir: Path) -> None:
    from .report import render_report

    man = {
        "manifest": "phase2-cohort1-simulation-manifest-v1", "attempt": result["attempt"],
        "status": "COMPLETE_VERIFIED_PENDING_INDEPENDENT_CHECK" if result["mlflow_verification"]["complete"] else "INCOMPLETE",
        "experiment": result["experiment"], "experiment_id": result["experiment_id"],
        "parent_run_id": result["parent_run_id"], "child_run_ids": result["child_run_ids"],
        "mlflow_verification": result["mlflow_verification"], "mlflow_artifacts_sha256": result["mlflow_artifacts"],
        "input_manifest": {"path": rel(INPUT_MANIFEST), "sha256": sha256_file(INPUT_MANIFEST),
                           "content_sha256": result["doc"]["content_sha256"]},
        "outputs": result["files"],
        "reports": {p.name: {"path": rel(p), "sha256": sha256_file(p)} for p in sorted(rdir.iterdir()) if p.is_file()},
        "lineage": result["lineage"],
    }
    write_once(rdir / "phase2_cohort1_simulation_manifest.attempt.json", pretty(man))
    md = render_report(result, verification=result["mlflow_verification"])
    write_once(rdir / "PHASE2_COHORT1_SIMULATION_REPORT.final.md", md.encode("utf-8"))
    write_once(rdir / "run_result.json", pretty({k: v for k, v in result.items() if k != "health"}))


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.phase2.run")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("freeze")
    r = sub.add_parser("run")
    r.add_argument("--workers", type=int, default=3)
    r.add_argument("--legacy-unverified-tick-ref", default=None,
                   help="OD-1: required to simulate with the legacy unverified $0.01 tick (exact archived reproduction)")
    a = ap.parse_args(argv)
    if Path.cwd().resolve() != REPO.resolve():
        print(f"run from {REPO}", file=sys.stderr)
        return 2
    if a.cmd == "run":
        from ..simulator.tick_policy import UnverifiedTickError, require_legacy_tick_ref
        try:
            require_legacy_tick_ref(a.legacy_unverified_tick_ref, context="phase2.run run")
        except UnverifiedTickError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    if a.cmd == "freeze":
        doc = freeze_inputs(ExecutionSpec())
        print(json.dumps({"content_sha256": doc["content_sha256"], "totals": doc["content"]["totals"]}, indent=1))
        return 0
    res = official_run(workers=max(1, a.workers), log=lambda s: print(f"[{datetime.now(UTC).strftime('%H:%M:%S')}] {s}", flush=True))
    print(json.dumps({"parent_run_id": res["parent_run_id"], "children": res["child_run_ids"],
                      "mlflow_complete": res["mlflow_verification"]["complete"], "report_dir": res["report_dir"]}, indent=1))
    return 0 if res["mlflow_verification"]["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
