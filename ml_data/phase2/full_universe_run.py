"""Phase 2 Full Universe Expansion V1 (93 US equities): resumable simulation, walk-forward, and MLflow logging.

    python -m ml_data.phase2.full_universe_run simulate --workers 1 [--symbols AAPL RTX ...]
    python -m ml_data.phase2.full_universe_run finalize [--tracking-uri http://127.0.0.1:5001]

Preserves Cohort 1 artifacts, Phase 1 Final Release V1, core simulation modules (bars/execution/scanner_replay/spec),
and 2026 sealed holdout untouched.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import shutil
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import folds as F
from . import metrics as M
from . import quality_restrictions as QR
from .bars import GapIndex, InputIntegrityError, SessionBook, date_index, load_regular_bars, sha256_file
from .execution import EXECUTED_STATES, simulate
from .full_universe_input import FULL_UNIVERSE_OUT, INPUT_RELEASE_DIR, REPO, load_frozen_input, verify_phase1_preflight
from .run import ReconciliationError, phase2_code_fingerprint
from .scanner_replay import replay_symbol, scanner_code_fingerprint
from .spec import (CANDIDATE_GENERATION_VERSION, COHORT1, LABEL_CONTRACT_VERSION, SIMULATOR_VERSION, ExecutionSpec,
                   canonical_json, sha256_json, verify_against_owner_record)

UTC = timezone.utc
RUN_VERSION = "phase2-full-universe-run-v1"
EXPERIMENT = "V6_Phase2_FullUniverse_ExecutionSimulation"
OWNER_RECORD = Path("local_market_data/phase2_simulation_v1/cohort1/manifests/PHASE2_OWNER_DECISIONS.v1.json")
COHORT1_CHECKPOINTS = Path("local_market_data/phase2_simulation_v1/cohort1/checkpoints")
CKPT_DIR = FULL_UNIVERSE_OUT / "checkpoints_v1"

PARENT_TAGS = {
    "project": "V6",
    "phase": "Phase2_FullUniverse_ExecutionSimulation",
    "experiment_type": "HistoricalScannerSimulation",
    "model_type": "NONE_UNFILTERED_SCANNER_BASELINE",
    "validation_type": "WalkForwardExpanding",
    "run_purpose": "full_universe_93_execution_simulation",
    "model_training": "false",
    "dataset_type": "historical_full_universe_93_equities",
    "result_validity": "SIMULATION_RESULT_NOT_MODEL_RESULT",
    "holdout_policy": "SEALED_COUNT_ONLY",
}

CHILD_REQUIRED_METRICS = ("test.candidates", "test.executed_trades", "test.net_r", "test.gross_r", "train.candidates",
                          "val.candidates")
PARENT_REQUIRED_METRICS = ("dev.candidates", "dev.executed_trades", "dev.net_r", "dev.gross_r", "oos.net_r",
                           "oos.executed_trades", "candidates_total", "holdout_sealed_candidates",
                           "baseline_no_trade.net_r", "folds")


def _rel(p: Path) -> str:
    return Path(p).as_posix()


def _gz_bytes(data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=6) as fh:
        fh.write(data)
    return buf.getvalue()


def _jsonl(rows: Iterable[Mapping[str, Any]]) -> bytes:
    return b"".join(canonical_json(r) + b"\n" for r in rows)


def _pretty(obj: Any) -> bytes:
    return (json.dumps(M.to_jsonable(obj), indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


def _write_once(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    if path.exists():
        if sha256_file(path) != digest:
            raise FileExistsError(f"{path} exists with different content; versioned outputs are never overwritten")
        return digest
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return digest


def _write_csv(path: Path, cols: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({k: r.get(k, "") for k in cols})
    return _write_once(path, buf.getvalue().encode("utf-8"))


def full_universe_code_fingerprint() -> str:
    h = hashlib.sha256()
    h.update(b"phase2_core\0" + phase2_code_fingerprint().encode())
    for name in ("full_universe_input.py", "full_universe_run.py", "folds.py", "metrics.py", "quality_restrictions.py"):
        h.update(name.encode() + b"\0" + (REPO / "ml_data" / "phase2" / name).read_bytes())
    return h.hexdigest()


def symbol_fingerprint(sym: str, content: Mapping[str, Any]) -> str:
    return sha256_json({
        "run_version": RUN_VERSION,
        "symbol": sym,
        "symbol_inputs": content["symbols"][sym],
        "execution_spec_sha256": content["execution_spec_sha256"],
        "scanner": content["scanner"]["code_fingerprint"],
        "phase2_core_code": phase2_code_fingerprint(),
    })


def simulate_full_symbol(
    sym: str,
    sym_inputs: Mapping[str, Any],
    spec: ExecutionSpec,
    *,
    cls_records: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run deterministic V6 replay + development execution & counterfactuals for one equity."""
    bars, counts = load_regular_bars(sym_inputs["segments"])
    if cls_records is None:
        cls_p = Path(sym_inputs["classification_source"])
        if sha256_file(cls_p) != sym_inputs["classification_sha256"]:
            raise InputIntegrityError(f"{cls_p} sha256 mismatch")
        cls_records = json.loads(cls_p.read_text(encoding="utf-8"))["records"]
    gaps = GapIndex.from_classification(cls_records, sym)
    sessions = SessionBook()
    splits = [datetime.fromisoformat(d).date() for d in sym_inputs["split_ex_dates"]]
    unsup = [datetime.fromisoformat(d).date() for d in sym_inputs["unsupported_ca_dates"]]
    cands, stats = replay_symbol(sym, bars, split_dates=splits, unsupported_ca_dates=unsup, spec=spec,
                                 sessions=sessions, gaps=gaps)
    dates, rng = date_index(bars)
    data_end = bars[-1].end
    min_clean_ws = sym_inputs.get("min_clean_window_start_date")
    outcomes: List[Dict[str, Any]] = []
    cfs: List[Dict[str, Any]] = []
    for c in cands:
        if c["partition"] == "FINAL_HOLDOUT_SEALED":
            outcomes.append({
                "candidate_id": c["candidate_id"], "symbol": sym, "side": c["side"], "setup": c["setup"],
                "decision_ts_utc": c["decision_ts_utc"], "trading_date": c["trading_date"],
                "outcome_state": "SEALED_HOLDOUT", "outcome_reason": "FINAL_HOLDOUT_NOT_SIMULATED",
                "simulator_version": SIMULATOR_VERSION,
            })
            continue
        if min_clean_ws and c["source_5m"]["window_start_date"] < min_clean_ws:
            outcomes.append({
                "candidate_id": c["candidate_id"], "symbol": sym, "side": c["side"], "setup": c["setup"],
                "decision_ts_utc": c["decision_ts_utc"], "trading_date": c["trading_date"],
                "simulator_version": SIMULATOR_VERSION, "source": "SIMULATED_HISTORICAL_SCANNER_CANDIDATE",
                "proposed_entry": c["proposed_entry"], "signal_stop_loss": c["stop_loss"],
                "signal_take_profit": c["take_profit"],
                "outcome_state": "EXCLUDED",
                "outcome_reason": "CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03",
                "detail": {"min_clean_window_start_date": min_clean_ws,
                           "window_start_date": c["source_5m"]["window_start_date"]},
            })
            continue
        lo, hi = rng[datetime.fromisoformat(c["trading_date"]).date()]
        day = bars[lo:hi]
        idx = next(i for i, b in enumerate(day) if b.end.isoformat() == c["decision_ts_utc"])
        o, cf = simulate(c, day, idx, spec=spec, sessions=sessions, gaps=gaps, data_end=data_end)
        outcomes.append(o)
        if cf is not None:
            cfs.append(cf)

    return {
        "symbol": sym,
        "cohort": sym_inputs["cohort"],
        "exchanges": sym_inputs["exchanges"],
        "stats": stats,
        "regular_bars": len(bars),
        "manifest_rows_read": counts,
        "data_start_utc": bars[0].start.isoformat(),
        "data_end_utc": data_end.isoformat(),
        "trading_dates": len(dates),
        "candidates": cands,
        "outcomes": outcomes,
        "counterfactuals": cfs,
    }


def ckpt_paths(ckpt_dir: Path, sym: str) -> Tuple[Path, Path, Path]:
    p = ckpt_dir / f"{sym}.json.gz"
    return p, p.with_name(p.name + ".sha256"), ckpt_dir / f"{sym}.status.json"


def write_checkpoint(ckpt_dir: Path, sym: str, res: Mapping[str, Any]) -> None:
    p, side, stat_p = ckpt_paths(ckpt_dir, sym)
    data = _gz_bytes(canonical_json(res))
    if p.exists():
        raise FileExistsError(f"{p} exists; checkpoint never overwritten")
    sha = _write_once(p, data)
    _write_once(side, _pretty({"sha256": sha, "input_fingerprint": res["input_fingerprint"], "symbol": sym}))
    status_obj = {
        "symbol": sym,
        "cohort": res["cohort"],
        "input_fingerprint": res["input_fingerprint"],
        "code_fingerprint": full_universe_code_fingerprint(),
        "date_range": [res["data_start_utc"], res["data_end_utc"]],
        "regular_bars": res["regular_bars"],
        "candidates": len(res["candidates"]),
        "executed_trades": sum(1 for o in res["outcomes"] if o["outcome_state"] in EXECUTED_STATES),
        "excluded_or_nonexec": sum(1 for o in res["outcomes"] if o["outcome_state"] not in EXECUTED_STATES and o["outcome_state"] != "SEALED_HOLDOUT"),
        "holdout_sealed": sum(1 for o in res["outcomes"] if o["outcome_state"] == "SEALED_HOLDOUT"),
        "counterfactuals": len(res["counterfactuals"]),
        "output_sha256": sha,
        "status": "COMPLETE",
        "completed_at_utc": datetime.now(UTC).isoformat(),
    }
    _write_once(stat_p, _pretty(status_obj))


def load_checkpoint(ckpt_dir: Path, sym: str, fp: str) -> Optional[Dict[str, Any]]:
    p, side, _ = ckpt_paths(ckpt_dir, sym)
    if not p.exists():
        return None
    if not side.exists():
        raise InputIntegrityError(f"{p} has no .sha256 sidecar; inspect before resuming")
    meta = json.loads(side.read_text(encoding="utf-8"))
    if sha256_file(p) != meta["sha256"]:
        raise InputIntegrityError(f"{p}: checkpoint bytes mismatch sidecar hash")
    if meta["input_fingerprint"] != fp:
        dst = ckpt_dir / "superseded" / meta["input_fingerprint"][:16]
        dst.mkdir(parents=True, exist_ok=True)
        for fp_src in ckpt_paths(ckpt_dir, sym):
            if fp_src.exists():
                shutil.move(str(fp_src), str(dst / fp_src.name))
        return None
    res = json.loads(gzip.decompress(p.read_bytes()))
    if res.get("input_fingerprint") != fp or res.get("symbol") != sym:
        raise InputIntegrityError(f"{p}: checkpoint payload mismatch")
    return res


def run_simulation(
    *,
    symbols: Optional[Sequence[str]] = None,
    workers: int = 1,
    ckpt_dir: Path = CKPT_DIR,
    log: Callable[[str], None] = print,
) -> Dict[str, Any]:
    if workers != 1:
        raise ValueError("Full universe simulation requires serial workers=1 execution to respect memory constraints")
    spec = ExecutionSpec()
    verify_against_owner_record(spec, OWNER_RECORD)
    verify_phase1_preflight()
    doc = load_frozen_input(INPUT_RELEASE_DIR)
    content = doc["content"]
    target_syms = list(symbols) if symbols else sorted(content["symbols"])
    fps = {s: symbol_fingerprint(s, content) for s in target_syms}

    cls_cache: Dict[str, List[Dict[str, Any]]] = {}
    reused, computed = 0, 0
    for idx, sym in enumerate(target_syms, 1):
        ck = load_checkpoint(ckpt_dir, sym, fps[sym])
        if ck is not None:
            reused += 1
            log(f"[{idx}/{len(target_syms)}] {sym}: verified checkpoint reused (candidates={len(ck['candidates'])})")
            continue
        si = content["symbols"][sym]
        cls_path = si["classification_source"]
        if cls_path not in cls_cache:
            cp = Path(cls_path)
            if sha256_file(cp) != si["classification_sha256"]:
                raise InputIntegrityError(f"{cp} sha256 mismatch")
            cls_cache[cls_path] = json.loads(cp.read_text(encoding="utf-8"))["records"]
        res = simulate_full_symbol(sym, si, spec, cls_records=cls_cache[cls_path])
        res["input_fingerprint"] = fps[sym]
        write_checkpoint(ckpt_dir, sym, res)
        computed += 1
        ex_cnt = sum(1 for o in res["outcomes"] if o["outcome_state"] in EXECUTED_STATES)
        log(f"[{idx}/{len(target_syms)}] {sym}: DONE bars={res['regular_bars']} cands={len(res['candidates'])} exec={ex_cnt} cf={len(res['counterfactuals'])}")
    return {"symbols": len(target_syms), "reused": reused, "computed": computed}


# ============================================================================================== aggregation & reporting
def candidate_disposition(outcome: Mapping[str, Any]) -> str:
    st = outcome["outcome_state"]
    if st in EXECUTED_STATES:
        return "EXECUTABLE_CANDIDATE"
    if st == "SEALED_HOLDOUT":
        return "FINAL_HOLDOUT_SEALED"
    if st == "EXCLUDED":
        return str(outcome.get("outcome_reason") or "EXCLUDED_OTHER")
    return str(st)  # INVALID_DATA or RIGHT_CENSORED


def check_cohort1_reconciliation(ckpts: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    diffs: List[str] = []
    checked = 0
    for sym in COHORT1:
        p = COHORT1_CHECKPOINTS / f"{sym}.json.gz"
        old = json.loads(gzip.decompress(p.read_bytes()))
        new = ckpts[sym]
        same_c = canonical_json(old["candidates"]) == canonical_json(new["candidates"])
        same_o = canonical_json(old["outcomes"]) == canonical_json(new["outcomes"])
        same_cf = canonical_json(old["counterfactuals"]) == canonical_json(new["counterfactuals"])
        if not (same_c and same_o and same_cf):
            diffs.append(f"{sym}: c={same_c} o={same_o} cf={same_cf}")
        checked += 1
    return {
        "policy": "Recomputed all 93 equities under one unified run (phase1_final_release_v1 inputs + Eligibility V3), "
                  "while preserving original Cohort 1 artifacts completely untouched and proving 20/20 parity.",
        "cohort1_symbols_checked": checked,
        "exact_parity_count": checked - len(diffs),
        "diffs": diffs,
        "verdict": "PASS" if not diffs else "FAIL",
    }


def finalize_full_universe(
    *,
    tracking_uri: Optional[str] = None,
    use_mlflow: bool = True,
    fold_anchor_mode: str = "cohort1_or_dynamic",
    log: Callable[[str], None] = print,
) -> Dict[str, Any]:
    from ..experiments.lineage import CodeEnvironment, DatasetIdentity, ExecutionIdentity, RunLineage, capture_code_environment, verify_lineage
    from ..experiments.mlflow_tracking import ExperimentTracker, TrackingSettings

    if Path.cwd().resolve() != REPO.resolve():
        raise RuntimeError(f"Run from {REPO}")
    spec = ExecutionSpec()
    verify_against_owner_record(spec, OWNER_RECORD)
    verify_phase1_preflight()
    doc = load_frozen_input(INPUT_RELEASE_DIR)
    content = doc["content"]
    all_syms = sorted(content["symbols"])
    assert len(all_syms) == 93

    # Load all 93 verified checkpoints
    ckpts: Dict[str, Any] = {}
    part_statuses: List[Dict[str, Any]] = []
    for sym in all_syms:
        fp = symbol_fingerprint(sym, content)
        ck = load_checkpoint(CKPT_DIR, sym, fp)
        if ck is None:
            raise RuntimeError(f"Missing checkpoint for {sym}; run `simulate` for all 93 symbols before finalizing")
        ckpts[sym] = ck
        _, _, st_p = ckpt_paths(CKPT_DIR, sym)
        part_statuses.append(json.loads(st_p.read_text(encoding="utf-8")))

    cands = sorted((c for ck in ckpts.values() for c in ck["candidates"]),
                   key=lambda c: (c["decision_ts_utc"], c["symbol"], c["candidate_id"]))
    outs = sorted((o for ck in ckpts.values() for o in ck["outcomes"]),
                  key=lambda o: (o["decision_ts_utc"], o["symbol"], o["candidate_id"]))
    cfs = sorted((o for ck in ckpts.values() for o in ck["counterfactuals"]),
                 key=lambda o: (o["decision_ts_utc"], o["symbol"], o["candidate_id"]))

    cids = [c["candidate_id"] for c in cands]
    if len(set(cids)) != len(cids):
        raise ReconciliationError("Duplicate candidate IDs detected across full universe")
    if sorted(cids) != sorted(o["candidate_id"] for o in outs):
        raise ReconciliationError("Outcomes do not correspond 1-to-1 with candidates")
    by_c = {c["candidate_id"]: c for c in cands}
    by_o = {o["candidate_id"]: o for o in outs}
    if {o["candidate_id"] for o in cfs} & {o["candidate_id"] for o in outs if o["outcome_state"] in EXECUTED_STATES}:
        raise ReconciliationError("Counterfactual record overlaps primary executed trade")

    dev = [o for o in outs if o["outcome_state"] != "SEALED_HOLDOUT"]
    hold = [o for o in outs if o["outcome_state"] == "SEALED_HOLDOUT"]
    for o in hold:
        if by_c[o["candidate_id"]]["partition"] != "FINAL_HOLDOUT_SEALED":
            raise ReconciliationError("SEALED_HOLDOUT on non-holdout candidate")
    for o in dev:
        if datetime.fromisoformat(o["decision_ts_utc"]) >= spec.folds.final_holdout_start_utc:
            raise ReconciliationError("Holdout timestamp found in development outcomes")

    # Lookahead checks
    look_probs: List[str] = []
    for o in dev:
        c = by_c[o["candidate_id"]]
        if c["decision_ts_utc"] != o["decision_ts_utc"] or c["source_5m"]["window_rows"] < spec.min_rows_for_scan:
            look_probs.append(f"{o['candidate_id']}: decision/window mismatch")
        if o["outcome_state"] in EXECUTED_STATES:
            d = datetime.fromisoformat(o["decision_ts_utc"])
            e = datetime.fromisoformat(o["entry_ts_utc"])
            x = datetime.fromisoformat(o["exit_ts_utc"])
            la = datetime.fromisoformat(o["label_available_ts_utc"])
            if not (e == d and d < x and la == x and e.date() == x.date()):
                look_probs.append(f"{o['candidate_id']}: timestamp ordering invalid")
    if look_probs:
        raise ReconciliationError(f"Lookahead check failed: {look_probs[:5]}")

    # Walk-forward folds: check dynamic global min_ts vs Cohort 1 anchor
    ex_dev = [o for o in dev if o["outcome_state"] in EXECUTED_STATES]
    dynamic_min_ts = min(datetime.fromisoformat(o["decision_ts_utc"]) for o in ex_dev)
    c1_fold_p = Path("local_market_data/phase2_simulation_v1/cohort1/reports/20261203T153219Z/fold_summary.json")
    c1_anchor = datetime.fromisoformat(json.loads(c1_fold_p.read_text())["anchor_min_decision_utc"])

    wins = F.fold_windows(dynamic_min_ts, spec.folds)
    if len(wins) != 6:
        raise RuntimeError(f"Dynamic anchor {dynamic_min_ts.isoformat()} produces {len(wins)} folds (expected 6); stop for manual fold-spec review")
    # Also verify against Cohort 1 windows for comparison metadata
    c1_wins = F.fold_windows(c1_anchor, spec.folds)

    asg = F.assign(dev, wins, spec.folds)
    by_id = {o["candidate_id"]: o for o in dev}
    folds: List[Dict[str, Any]] = []
    for f in asg["folds"]:
        leak = F.check_no_leakage(f, by_id, spec.folds.embargo)
        if leak:
            raise ReconciliationError(f"Fold {f['window']['fold_index']} leakage: {leak[:5]}")
        test = [by_id[c] for c in f["roles"]["test"]]
        tm = M.compute(test)
        folds.append({
            "fold_index": f["window"]["fold_index"],
            "window": f["window"],
            "counts": {r: len(v) for r, v in f["roles"].items()},
            "purged": f["purged"],
            "embargoed": f["embargoed"],
            "leakage_problems": leak,
            "test_metrics": tm,
            "test_candidate_ids_sha256": sha256_json(sorted(f["roles"]["test"])),
            "status": "COMPLETE",
        })

    t0 = datetime.fromisoformat(folds[0]["window"]["test_start"])
    t1 = datetime.fromisoformat(folds[-1]["window"]["test_end"])
    union = [o for o in dev if t0 <= datetime.fromisoformat(o["decision_ts_utc"]) < t1]
    pre = [o for o in dev if datetime.fromisoformat(o["decision_ts_utc"]) < t0]
    post = [o for o in dev if datetime.fromisoformat(o["decision_ts_utc"]) >= t1]
    fold_rec = {
        "tests_contiguous": all(folds[i]["window"]["test_end"] == folds[i + 1]["window"]["test_start"] for i in range(len(folds) - 1)),
        "fold_test_candidates_sum": sum(f["counts"]["test"] for f in folds),
        "fold_test_purged_sum": sum(f["purged"]["test"] for f in folds),
        "oos_union_candidates": len(union),
        "fold_test_executed_sum": sum(f["test_metrics"]["executed_trades"] for f in folds),
        "oos_union_executed": sum(1 for o in union if o["outcome_state"] in EXECUTED_STATES),
        "fold_test_net_r_sum": str(F.dsum(f["test_metrics"]["net_r"] for f in folds)),
        "oos_union_net_r": str(F.dsum(o["net_r"] for o in union if o["outcome_state"] in EXECUTED_STATES)),
        "fold_test_gross_r_sum": str(F.dsum(f["test_metrics"]["gross_r"] for f in folds)),
        "oos_union_gross_r": str(F.dsum(o["gross_r"] for o in union if o["outcome_state"] in EXECUTED_STATES)),
        "dev_partition": {"pre_first_test": len(pre), "oos_union": len(union), "after_last_test": len(post), "dev_total": len(dev)},
        "problems": [],
    }
    assert fold_rec["tests_contiguous"]
    assert fold_rec["fold_test_candidates_sum"] + fold_rec["fold_test_purged_sum"] == fold_rec["oos_union_candidates"]
    assert fold_rec["fold_test_executed_sum"] == fold_rec["oos_union_executed"]
    assert Decimal(fold_rec["fold_test_net_r_sum"]) == Decimal(fold_rec["oos_union_net_r"])
    assert Decimal(fold_rec["fold_test_gross_r_sum"]) == Decimal(fold_rec["oos_union_gross_r"])
    assert len(pre) + len(union) + len(post) == len(dev)

    # Dispositions & accounting (Stage B)
    disp_global = Counter()
    disp_by_sym: Dict[str, Counter] = defaultdict(Counter)
    disp_by_year: Dict[str, Counter] = defaultdict(Counter)
    disp_by_exch: Dict[str, Counter] = defaultdict(Counter)
    disp_by_part: Dict[str, Counter] = defaultdict(Counter)
    for c in cands:
        o = by_o[c["candidate_id"]]
        d = candidate_disposition(o)
        disp_global[d] += 1
        disp_by_sym[c["symbol"]][d] += 1
        disp_by_year[c["trading_date"][:4]][d] += 1
        disp_by_exch[c["exchange"]][d] += 1
        disp_by_part[c["partition"]][d] += 1
    assert sum(disp_global.values()) == len(cands)

    # Metrics, breakdowns, cost audit
    dev_m = M.compute(dev)
    oos_m = M.compute(union)
    cf_m = M.compute([o for o in cfs if o["outcome_state"] != "NOT_SIMULATABLE"])
    bd_sym = {s: M.compute([o for o in dev if o["symbol"] == s]) for s in all_syms}
    bd_year = M.breakdown(dev, lambda o: o["trading_date"][:4])
    bd_side = M.breakdown(dev, lambda o: o["side"])
    bd_setup = M.breakdown(dev, lambda o: o["setup"])
    bd_exch = M.breakdown(dev, lambda o: by_c[o["candidate_id"]]["exchange"])
    bd_sess = M.breakdown(dev, lambda o: M.session_bucket(o["decision_ts_utc"]))
    bd_pat = M.breakdown(dev, lambda o: by_c[o["candidate_id"]]["feature_snapshot"]["pattern_type"] or "NONE")

    # Cost audit across all executed trades
    cost_formula_mismatches = 0
    for o in ex_dev:
        ep, xp, risk = Decimal(o["entry_price"]), Decimal(o["exit_price"]), Decimal(o["risk_per_share"])
        exp_cost = (ep + xp) * Decimal("0.0002")
        if abs(exp_cost - Decimal(o["total_cost_per_share"])) > Decimal("1e-18"):
            cost_formula_mismatches += 1
        if abs(Decimal(o["gross_r"]) - Decimal(o["cost_r"]) - Decimal(o["net_r"])) > Decimal("1e-18"):
            cost_formula_mismatches += 1
    assert cost_formula_mismatches == 0

    # Concentration and robustness
    sym_pnl = sorted(
        [(s, Decimal(bd_sym[s]["net_r"]), bd_sym[s]["executed_trades"]) for s in all_syms],
        key=lambda x: x[1],
        reverse=True,
    )
    top5_syms = [{"symbol": s, "net_r": str(nr), "executed_trades": nt} for s, nr, nt in sym_pnl[:5]]
    bot5_syms = [{"symbol": s, "net_r": str(nr), "executed_trades": nt} for s, nr, nt in sym_pnl[-5:]]
    best_sym = sym_pnl[0]
    worst_sym = sym_pnl[-1]
    ex_net = Decimal(dev_m["net_r"])
    leave_one_out = {
        "without_best_symbol": {"excluded": best_sym[0], "net_r": str(ex_net - best_sym[1]), "executed_trades": dev_m["executed_trades"] - best_sym[2]},
        "without_worst_symbol": {"excluded": worst_sym[0], "net_r": str(ex_net - worst_sym[1]), "executed_trades": dev_m["executed_trades"] - worst_sym[2]},
    }
    hold_mins = sorted(o["holding_minutes"] for o in ex_dev)
    cost_to_risk = sorted(float(Decimal(o["cost_r"])) for o in ex_dev)

    # Cohort 1 parity
    c1_reconcile = check_cohort1_reconciliation(ckpts)

    # Quality restriction overlay (Stage E/I compliance: includes JNJ 3c9b2ffcd080df6658e74b320545e027)
    q_reg = QR.build_registry(cands, source={"full_universe_input_sha256": doc["content_sha256"],
                                             "candidate_inventory": "candidate_inventory_v1/candidates.jsonl.gz"})
    QR.validate_registry(q_reg)

    # Partitioned + global artifacts write-once
    cand_dir = FULL_UNIVERSE_OUT / "candidate_inventory_v1"
    prim_dir = FULL_UNIVERSE_OUT / "primary_simulation_v1"
    cf_dir = FULL_UNIVERSE_OUT / "counterfactual_v1"
    wf_dir = FULL_UNIVERSE_OUT / "walk_forward_v1"
    rep_dir = FULL_UNIVERSE_OUT / "reports_v1"
    man_dir = FULL_UNIVERSE_OUT / "manifests_v1"

    hashes: Dict[str, Dict[str, Any]] = {}

    def record_artifact(rel_p: str, raw: bytes, rows: Optional[int] = None) -> str:
        full = FULL_UNIVERSE_OUT / rel_p
        sha = _write_once(full, raw)
        hashes[rel_p] = {"path": _rel(full), "sha256": sha, "bytes": len(raw), **({"rows": rows} if rows is not None else {})}
        return sha

    # Write candidate partitions + global gz
    record_artifact("candidate_inventory_v1/candidates.jsonl.gz", _gz_bytes(_jsonl(cands)), len(cands))
    for sym in all_syms:
        sc = ckpts[sym]["candidates"]
        record_artifact(f"candidate_inventory_v1/by_symbol/{sym}.jsonl.gz", _gz_bytes(_jsonl(sc)), len(sc))

    cand_acct = {
        "total_candidates": len(cands),
        "dispositions_exhaustive": dict(sorted(disp_global.items())),
        "sum_dispositions_equals_total": sum(disp_global.values()) == len(cands),
        "duplicate_candidate_ids": 0,
        "by_partition": {k: dict(sorted(v.items())) for k, v in sorted(disp_by_part.items())},
        "by_exchange": {k: dict(sorted(v.items())) for k, v in sorted(disp_by_exch.items())},
        "by_year": {k: dict(sorted(v.items())) for k, v in sorted(disp_by_year.items())},
        "by_symbol": {s: dict(sorted(disp_by_sym[s].items())) for s in all_syms},
        "holdout_policy": "SEALED_COUNT_ONLY",
        "holdout_sealed_candidates": len(hold),
        "zero_candidate_symbols": [s for s in all_syms if not ckpts[s]["candidates"]],
        "scanner_code_fingerprint": content["scanner"]["code_fingerprint"],
    }
    record_artifact("candidate_inventory_v1/candidate_accounting.json", _pretty(cand_acct))
    record_artifact("candidate_inventory_v1/candidate_generation_manifest.json", _pretty({
        "version": CANDIDATE_GENERATION_VERSION,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "input_manifest_content_sha256": doc["content_sha256"],
        "symbols": len(all_syms),
        "total_candidates": len(cands),
        "partitions": part_statuses,
    }))

    # Primary outcomes, trade ledger, exclusions, cost audit, quality restrictions
    record_artifact("primary_simulation_v1/outcomes.jsonl.gz", _gz_bytes(_jsonl(outs)), len(outs))
    record_artifact("primary_simulation_v1/trade_ledger.jsonl.gz", _gz_bytes(_jsonl(ex_dev)), len(ex_dev))
    excl_recs = [{"candidate_id": o["candidate_id"], "symbol": o["symbol"], "decision_ts_utc": o["decision_ts_utc"],
                  "outcome_state": o["outcome_state"], "reason": o.get("outcome_reason"), "detail": o.get("detail")}
                 for o in dev if o["outcome_state"] in ("EXCLUDED", "INVALID_DATA", "RIGHT_CENSORED")]
    record_artifact("primary_simulation_v1/exclusion_report.json", _pretty({
        "count": len(excl_recs),
        "by_state_and_reason": {f"{s}:{r}": n for (s, r), n in sorted(Counter((x["outcome_state"], x["reason"]) for x in excl_recs).items())},
        "records": excl_recs,
    }))
    record_artifact("primary_simulation_v1/outcome_state_summary.json", _pretty({
        "development_totals": dev_m,
        "oos_union_totals": oos_m,
        "all_candidates_states": dict(sorted(Counter(o["outcome_state"] for o in outs).items())),
        "exit_reasons_executed": dev_m["exit_reasons"],
        "holdout": {"policy": "SEALED_COUNT_ONLY", "sealed_candidates": len(hold),
                    "by_symbol": dict(sorted(Counter(o["symbol"] for o in hold).items()))},
    }))
    record_artifact("primary_simulation_v1/execution_cost_audit.json", _pretty({
        "cost_profile_sha256": content["cost_profile_sha256"],
        "cost_formula": "total_cost_per_share = (entry_price + exit_price) * 0.0002 (1 bp spread + 1 bp slippage per fill)",
        "executed_trades_checked": len(ex_dev),
        "cost_and_net_r_mismatches": cost_formula_mismatches,
        "spread_cost_r": dev_m["spread_cost_r"],
        "slippage_cost_r": dev_m["slippage_cost_r"],
        "commission_r": dev_m["commission_r"],
        "other_fees_r": dev_m["other_fees_r"],
        "total_cost_r": dev_m["total_cost_r"],
        "avg_cost_r_per_trade": dev_m["avg_cost_r_per_trade"],
        "gross_r": dev_m["gross_r"],
        "net_r": dev_m["net_r"],
    }))
    record_artifact("primary_simulation_v1/candidate_quality_restrictions.json", _pretty(q_reg))

    # Counterfactual
    record_artifact("counterfactual_v1/counterfactual_outcomes.jsonl.gz", _gz_bytes(_jsonl(cfs)), len(cfs))
    record_artifact("counterfactual_v1/counterfactual_summary.json", _pretty({
        "records": len(cfs),
        "unique_ids": len({o["candidate_id"] for o in cfs}),
        "overlap_with_primary_executed": 0,
        "by_reason": dict(sorted(Counter(o["counterfactual_of"] for o in cfs).items())),
        "by_state": dict(sorted(Counter(o["outcome_state"] for o in cfs).items())),
        "metrics_simulatable": cf_m,
    }))

    # Walk-forward results + plot
    wf_doc = {
        "protocol": spec.folds.to_dict(),
        "anchor_min_decision_utc": dynamic_min_ts.isoformat(),
        "cohort1_anchor_min_decision_utc": c1_anchor.isoformat(),
        "cohort1_windows_comparison": [w.to_dict() for w in c1_wins],
        "folds": folds,
        "oos_union_metrics": oos_m,
        "reconciliation": fold_rec,
    }
    record_artifact("walk_forward_v1/walk_forward_results.json", _pretty(wf_doc))

    from .run import cumulative_plot
    plot_p = wf_dir / "cumulative_net_r.png"
    cumulative_plot(plot_p, ex_dev, folds)
    hashes["walk_forward_v1/cumulative_net_r.png"] = {"path": _rel(plot_p), "sha256": sha256_file(plot_p), "bytes": plot_p.stat().st_size}

    # Reports CSV + JSON
    sym_rows = []
    for s in all_syms:
        m = bd_sym[s]
        si = content["symbols"][s]
        q_cnt = sum(1 for r in q_reg["records"] if r["symbol"] == s and r["restriction_state"] == QR.QUARANTINED)
        sym_rows.append({
            "symbol": s,
            "cohort": si["cohort"],
            "exchanges": "|".join(si["exchanges"]),
            "total_candidates": len(ckpts[s]["candidates"]),
            "dev_candidates": m["candidates"],
            "holdout_sealed_candidates": sum(1 for o in ckpts[s]["outcomes"] if o["outcome_state"] == "SEALED_HOLDOUT"),
            "executed_trades": m["executed_trades"],
            "excluded_or_nonexec": m["candidates"] - m["executed_trades"],
            "positive": m["outcome_states"]["POSITIVE"],
            "negative": m["outcome_states"]["NEGATIVE"],
            "timeout": m["outcome_states"]["TIMEOUT"],
            "ambiguous": m["outcome_states"]["AMBIGUOUS"],
            "gross_r": str(m["gross_r"]),
            "total_cost_r": str(m["total_cost_r"]),
            "net_r": str(m["net_r"]),
            "net_expectancy_r": "" if m["net_expectancy_r"] is None else str(m["net_expectancy_r"]),
            "win_rate": "" if m["win_rate"] is None else str(m["win_rate"]),
            "profit_factor": "" if m["profit_factor"] is None else str(m["profit_factor"]),
            "max_drawdown_r": str(m["max_drawdown_r"]),
            "quarantined_candidates": q_cnt,
            "regular_bars": ckpts[s]["regular_bars"],
            "coverage_start": ckpts[s]["data_start_utc"][:10],
            "coverage_end": ckpts[s]["data_end_utc"][:10],
            "adjustment_state": si["eligibility"]["adjustment_state"],
        })
    sym_cols = list(sym_rows[0].keys())
    _write_csv(rep_dir / "symbol_performance.csv", sym_cols, sym_rows)
    sp = rep_dir / "symbol_performance.csv"
    hashes["reports_v1/symbol_performance.csv"] = {"path": _rel(sp), "sha256": sha256_file(sp), "bytes": sp.stat().st_size}

    yr_rows = []
    for yr, m in sorted(bd_year.items()):
        yr_rows.append({
            "year": yr,
            "dev_candidates": m["candidates"],
            "executed_trades": m["executed_trades"],
            "excluded_or_nonexec": m["candidates"] - m["executed_trades"],
            "profitable_trades": m["profitable_trades"],
            "losing_trades": m["losing_trades"],
            "timeout_trades": m["timeout_trades"],
            "ambiguous_trades": m["ambiguous_trades"],
            "gross_r": str(m["gross_r"]),
            "total_cost_r": str(m["total_cost_r"]),
            "net_r": str(m["net_r"]),
            "net_expectancy_r": "" if m["net_expectancy_r"] is None else str(m["net_expectancy_r"]),
            "win_rate": "" if m["win_rate"] is None else str(m["win_rate"]),
            "profit_factor": "" if m["profit_factor"] is None else str(m["profit_factor"]),
            "max_drawdown_r": str(m["max_drawdown_r"]),
        })
    yr_cols = list(yr_rows[0].keys())
    _write_csv(rep_dir / "year_performance.csv", yr_cols, yr_rows)
    yp = rep_dir / "year_performance.csv"
    hashes["reports_v1/year_performance.csv"] = {"path": _rel(yp), "sha256": sha256_file(yp), "bytes": yp.stat().st_size}

    conc_doc = {
        "top5_symbols_by_net_r": top5_syms,
        "bottom5_symbols_by_net_r": bot5_syms,
        "leave_one_out_sensitivity_descriptive_only": leave_one_out,
        "by_exchange_dev": M.to_jsonable(bd_exch),
        "by_side_dev": M.to_jsonable(bd_side),
        "by_session_bucket_dev": M.to_jsonable(bd_sess),
        "by_pattern_type_dev": M.to_jsonable(bd_pat),
        "holding_minutes_percentiles": {
            "min": hold_mins[0] if hold_mins else None,
            "p25": hold_mins[len(hold_mins) // 4] if hold_mins else None,
            "median": hold_mins[len(hold_mins) // 2] if hold_mins else None,
            "p75": hold_mins[(3 * len(hold_mins)) // 4] if hold_mins else None,
            "max": hold_mins[-1] if hold_mins else None,
        },
        "cost_r_percentiles": {
            "min": cost_to_risk[0] if cost_to_risk else None,
            "median": cost_to_risk[len(cost_to_risk) // 2] if cost_to_risk else None,
            "max": cost_to_risk[-1] if cost_to_risk else None,
        },
        "exploratory_vs_oos_note": "Full-dev take-all aggregates include all 2020-2025 decisions; walk_forward_results.json oos_union isolates strictly out-of-sample fold test windows.",
    }
    record_artifact("reports_v1/concentration_and_robustness.json", _pretty(conc_doc))
    record_artifact("reports_v1/cohort1_reconciliation.json", _pretty(c1_reconcile))

    # Candidate generation report
    cg_md = [
        "# Phase 2 Full Universe V1 — Candidate Generation Report", "",
        f"- **Training Equities Processed:** {len(all_syms)} (QQQ benchmark-only, SPY RAW_ONLY, SQ excluded)",
        f"- **Total Candidates Generated:** {len(cands)} (Development: {len(dev)}, Sealed Holdout 2026: {len(hold)})",
        f"- **Duplicate Candidate IDs:** 0 | **Zero-Candidate Symbols:** {cand_acct['zero_candidate_symbols']}",
        f"- **Holdout Policy:** `SEALED_COUNT_ONLY`", "",
        "## Mutually Exclusive Dispositions", "",
        "| Disposition | Count |", "|---|---:|",
        *[f"| {k} | {v} |" for k, v in sorted(disp_global.items())],
        f"| **TOTAL** | **{sum(disp_global.values())}** |", "",
    ]
    record_artifact("candidate_inventory_v1/candidate_generation_report.md", ("\n".join(cg_md)).encode("utf-8"))

    # Cost/execution/label reference files
    cost_cfg = {"cost_profile": content["execution"]["cost_profile"], "cost_profile_sha256": content["cost_profile_sha256"]}
    exec_cfg = {k: v for k, v in content["execution"].items() if k != "cost_profile"}
    label_ref = {"label_contract_version": LABEL_CONTRACT_VERSION,
                 "continuous_label": "net_r (cost-adjusted R per trade); label_available_ts_utc = exit bar end",
                 "binary_meta_label": "NOT DEFINED: TAKE/SKIP unapproved before Phase 3",
                 "counterfactual_policy": "separate ledger with source COUNTERFACTUAL_REJECTED_BY_EXECUTION_RULE"}
    record_artifact("manifests_v1/cost_config.json", _pretty(cost_cfg))
    record_artifact("manifests_v1/execution_assumptions.json", _pretty(exec_cfg))
    record_artifact("manifests_v1/label_contract_reference.json", _pretty(label_ref))

    # Build Lineage + Official MLflow logging
    starts = [v["coverage"]["start_utc"][:10] for v in content["symbols"].values()]
    ends = [v["coverage"]["end_utc"][:10] for v in content["symbols"].values()]
    ds_id = DatasetIdentity(
        dataset_release_id=f"phase2-sim-input-full-universe-v1:{doc['content_sha256'][:16]}",
        dataset_manifest_sha256=sha256_file(INPUT_RELEASE_DIR / "full_universe_input_manifest.json"),
        symbol_universe=tuple(all_syms),
        eligible_instrument_count=len(all_syms),
        start_date=min(starts),
        end_date=max(ends),
        timeframes=("5m",),
        total_row_count=int(content["totals"]["manifest_rows_all_sessions"]),
        feature_schema_version="v6-decision-snapshot-1 (scanner state; no ML features)",
        label_contract_version=LABEL_CONTRACT_VERSION,
        corporate_action_mode="RAW intraday execution; split reset; RTX pre-2020-04-03 excluded; CA v2 audit PASS + meta_ca_v2",
        calendar_eligibility_version="XNAS/XNYS verified calendars; Eligibility V3; Cohort 1+2+Final55 classifications",
        dataset_manifest_path=(INPUT_RELEASE_DIR / "full_universe_input_manifest.json").resolve().as_posix(),
    )
    ex_id = ExecutionIdentity(
        scanner_strategy_version=f"scanner_v6@{content['scanner']['code_fingerprint'][:16]}",
        candidate_generation_version=CANDIDATE_GENERATION_VERSION,
        simulator_version=SIMULATOR_VERSION,
        execution_cost_config_sha256=content["cost_profile_sha256"],
        entry_exit_policy="NEXT_BAR_OPEN; adverse gap <= 0.5R; revalidate (min R:R 1.0); FIXED_SL_TP; stop-first collision; flat 15:55 ET",
        prediction_horizon="same session, until 15:55 ET flat",
    )
    env: CodeEnvironment = capture_code_environment(random_seed=0, repo_root=REPO)
    lineage = RunLineage(dataset=ds_id, execution=ex_id, environment=env)
    verify_lineage(lineage, require_manifest_file=True, repo_root=REPO)

    mlflow_doc: Dict[str, Any] = {"enabled": use_mlflow}
    if use_mlflow:
        uri = (tracking_uri or os.environ.get("MLFLOW_TRACKING_URI") or "http://127.0.0.1:5001").strip()
        tracker = ExperimentTracker.official(TrackingSettings(tracking_uri=uri, experiment_name=EXPERIMENT, enabled=True))
        health = tracker.ensure_available()
        exp_id = tracker.experiment_id()
        attempt = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        run_name = f"full_universe_93_v6_take_all_{attempt}"
        req_arts = ("inputs/full_universe_input_manifest.json", "inputs/PHASE2_OWNER_DECISIONS.v1.json",
                    "reports/candidate_accounting.json", "reports/walk_forward_results.json",
                    "reports/outcome_state_summary.json", "reports/execution_cost_audit.json",
                    "reports/symbol_performance.csv", "reports/year_performance.csv",
                    "reports/concentration_and_robustness.json", "reports/cohort1_reconciliation.json",
                    "reports/cumulative_net_r.png", "ledger/trade_ledger.jsonl.gz", "ledger/outcomes.jsonl.gz")
        with tracker.parent_run(run_name, {**PARENT_TAGS, "dataset_id": ds_id.dataset_release_id},
                                required_params=("spec.sha256", "input_manifest.content_sha256", "scanner.code_fingerprint"),
                                required_metrics=PARENT_REQUIRED_METRICS, required_artifacts=req_arts) as parent:
            assert parent.run_id is not None
            parent_id = parent.run_id
            tracker.log_lineage(parent, lineage)
            tracker.log_params(parent, {
                "spec.sha256": content["execution_spec_sha256"],
                "spec.cost_profile_sha256": content["cost_profile_sha256"],
                "input_manifest.content_sha256": doc["content_sha256"],
                "input_manifest.file_sha256": sha256_file(INPUT_RELEASE_DIR / "full_universe_input_manifest.json"),
                "scanner.code_fingerprint": content["scanner"]["code_fingerprint"],
                "phase2.code_fingerprint": full_universe_code_fingerprint(),
                "folds.spec": json.dumps(content["execution"]["folds"], sort_keys=True),
                "execution.contract": "Phase 0 label/execution 1.0.0 + owner decisions 2026-12-03",
                "label.binary_meta_label": "NOT_DEFINED",
                "workers": 1,
            })
            tracker.log_artifact(parent, INPUT_RELEASE_DIR / "full_universe_input_manifest.json", "inputs")
            tracker.log_artifact(parent, OWNER_RECORD, "inputs")
            child_ids: List[str] = []
            child_arts: Dict[str, Any] = {}
            for f in folds:
                w, tm = f["window"], f["test_metrics"]
                with tracker.child_run(parent, str(f["fold_index"]),
                                       tags={"fold_status": f["status"], "model_training": "false",
                                             "result_validity": "SIMULATION_RESULT_NOT_MODEL_RESULT",
                                             "fold_role": "OOS_TEST_WINDOW_IS_THE_FOLD_RESULT"},
                                       required_metrics=CHILD_REQUIRED_METRICS) as ch:
                    tracker.log_params(ch, {
                        "fold.id": f["fold_index"], "fold.train_start_utc": w["train_start"],
                        "fold.train_end_utc": w["train_end"], "fold.val_start_utc": w["val_start"],
                        "fold.val_end_utc": w["val_end"], "fold.test_start_utc": w["test_start"],
                        "fold.test_end_utc": w["test_end"], "fold.status": f["status"],
                        "fold.test_candidate_ids_sha256": f["test_candidate_ids_sha256"],
                    })
                    mets = M.mlflow_metrics(tm, "test.")
                    mets.update({"train.candidates": f["counts"]["train"], "val.candidates": f["counts"]["val"],
                                 "test.eligible": tm["candidates"] - tm["excluded"],
                                 "train.purged": f["purged"]["train"], "val.purged": f["purged"]["val"],
                                 "test.purged": f["purged"]["test"], "embargoed": f["embargoed"]})
                    tracker.log_metrics(ch, mets)
                    tracker.log_dict(ch, M.to_jsonable(f), f"fold/fold_{f['fold_index']}.json")
                assert ch.run_id is not None
                child_ids.append(ch.run_id)
                child_arts[ch.run_id] = dict(ch.artifacts)
            pmets = M.mlflow_metrics(dev_m, "dev.")
            pmets.update(M.mlflow_metrics(oos_m, "oos."))
            pmets.update({"candidates_total": len(cands), "holdout_sealed_candidates": len(hold),
                          "baseline_no_trade.net_r": 0.0, "folds": len(folds), "counterfactual_records": len(cfs)})
            tracker.log_metrics(parent, pmets)
            tracker.set_tags(parent, {"fold_count": str(len(folds)), "folds_status": "ALL_COMPLETE"})
            for r_sub in ("candidate_inventory_v1/candidate_accounting.json",
                          "walk_forward_v1/walk_forward_results.json",
                          "primary_simulation_v1/outcome_state_summary.json",
                          "primary_simulation_v1/execution_cost_audit.json",
                          "primary_simulation_v1/exclusion_report.json",
                          "primary_simulation_v1/candidate_quality_restrictions.json",
                          "counterfactual_v1/counterfactual_summary.json",
                          "reports_v1/symbol_performance.csv",
                          "reports_v1/year_performance.csv",
                          "reports_v1/concentration_and_robustness.json",
                          "reports_v1/cohort1_reconciliation.json",
                          "walk_forward_v1/cumulative_net_r.png"):
                tracker.log_artifact(parent, FULL_UNIVERSE_OUT / r_sub, "reports")
            tracker.log_artifact(parent, prim_dir / "trade_ledger.jsonl.gz", "ledger")
            tracker.log_artifact(parent, prim_dir / "outcomes.jsonl.gz", "ledger")
            parent_arts = dict(parent.artifacts)
        post = tracker.verify_run(parent_id, required_metrics=PARENT_REQUIRED_METRICS, required_artifacts=req_arts,
                                  expected_artifact_sha256=parent_arts, require_complete_tag=True)
        child_checks = [tracker.verify_run(cid, required_metrics=CHILD_REQUIRED_METRICS,
                                           expected_artifact_sha256=child_arts[cid], require_complete_tag=True)
                        for cid in child_ids]
        mlflow_doc = {
            "enabled": True,
            "tracking_uri": uri,
            "experiment": EXPERIMENT,
            "experiment_id": exp_id,
            "parent_run_id": parent_id,
            "child_run_ids": child_ids,
            "health": health,
            "verification": {"parent": post, "children": child_checks,
                             "complete": post["complete"] and all(c["complete"] for c in child_checks)},
            "parent_artifacts_sha256": parent_arts,
        }
        assert mlflow_doc["verification"]["complete"]

    record_artifact("manifests_v1/mlflow_run_lineage.json", _pretty({"lineage": lineage.as_dict(), "mlflow": mlflow_doc}))
    record_artifact("manifests_v1/artifact_hash_inventory.json", _pretty(hashes))
    sim_man = {
        "version": RUN_VERSION,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "input_manifest_content_sha256": doc["content_sha256"],
        "phase2_full_universe_code_fingerprint": full_universe_code_fingerprint(),
        "phase2_core_code_fingerprint": phase2_code_fingerprint(),
        "scanner_code_fingerprint": content["scanner"]["code_fingerprint"],
        "training_equities": len(all_syms),
        "candidates_total": len(cands),
        "dev_candidates": len(dev),
        "holdout_sealed_candidates": len(hold),
        "executed_trades": dev_m["executed_trades"],
        "cohort1_reconciliation": c1_reconcile["verdict"],
        "mlflow": {"experiment": EXPERIMENT, "parent_run_id": mlflow_doc.get("parent_run_id"),
                   "child_run_ids": mlflow_doc.get("child_run_ids"),
                   "complete": (mlflow_doc.get("verification") or {}).get("complete")},
        "outputs": hashes,
    }
    _write_once(man_dir / "full_universe_simulation_manifest.json", _pretty(sim_man))
    log(f"FINALIZED full_universe: cands={len(cands)} dev={len(dev)} holdout={len(hold)} exec={dev_m['executed_trades']} net_r={dev_m['net_r']}")
    return sim_man


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Phase 2 Full Universe Expansion (93 US equities)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s_sim = sub.add_parser("simulate")
    s_sim.add_argument("--workers", type=int, default=1)
    s_sim.add_argument("--symbols", nargs="*", default=None)
    s_sim.add_argument("--legacy-unverified-tick-ref", default=None,
                       help="OD-1: required to simulate with the legacy unverified $0.01 tick (exact archived reproduction)")
    s_fin = sub.add_parser("finalize")
    s_fin.add_argument("--tracking-uri", default="http://127.0.0.1:5001")
    s_fin.add_argument("--no-mlflow", action="store_true")
    a = ap.parse_args(argv)
    if Path.cwd().resolve() != REPO.resolve():
        print(f"Run from {REPO}", file=sys.stderr)
        return 2
    if a.cmd == "simulate":
        from ..simulator.tick_policy import UnverifiedTickError, require_legacy_tick_ref
        try:
            require_legacy_tick_ref(a.legacy_unverified_tick_ref, context="phase2.full_universe_run simulate")
        except UnverifiedTickError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        r = run_simulation(symbols=a.symbols, workers=a.workers,
                           log=lambda m: print(f"[{datetime.now(UTC).strftime('%H:%M:%S')}] {m}", flush=True))
        print(json.dumps(r, indent=2))
        return 0
    r = finalize_full_universe(tracking_uri=a.tracking_uri, use_mlflow=not a.no_mlflow,
                               log=lambda m: print(f"[{datetime.now(UTC).strftime('%H:%M:%S')}] {m}", flush=True))
    print(json.dumps({k: v for k, v in r.items() if k != "outputs"}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
