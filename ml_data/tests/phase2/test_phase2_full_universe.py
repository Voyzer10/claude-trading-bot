"""Regression tests for Phase 2 Full Universe (93 US equities) input assembly, simulation guards,
checkpoint integrity, dispositions, fold accounting, quality restrictions, and parity checks.

All tests run completely offline on synthetic fixtures without modifying real Phase 1 or Phase 2 artifacts.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.phase2 import execution as X
from ml_data.phase2 import folds as F
from ml_data.phase2 import full_universe_independent_check as FUIC
from ml_data.phase2 import full_universe_input as FUI
from ml_data.phase2 import full_universe_run as FUR
from ml_data.phase2 import metrics as M
from ml_data.phase2 import quality_restrictions as QR
from ml_data.phase2.bars import GapIndex, InputIntegrityError, sha256_file
from ml_data.phase2.spec import COHORT1, ExecutionSpec, sha256_json
from ml_data.tests.phase2.helpers import UTC, FakeSessions, bar, candidate, flat_day, put, synthetic_checkpoints

D = Decimal
SPEC = ExecutionSpec()


# ------------------------------------------------------------------ 1. Universe, preflight, and code fingerprint guards
def test_verify_phase1_preflight_rejects_non_pass_and_hash_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel_dir = tmp_path / "phase1_final_release_v1"
    rel_dir.mkdir(parents=True)
    data_file = rel_dir / "datasets.json"
    data_bytes = b'{"datasets": []}\n'
    data_file.write_bytes(data_bytes)
    rel_man = rel_dir / "release_manifest.json"
    rel_man.write_text(json.dumps({"files_sha256": {"datasets.json": hashlib.sha256(data_bytes).hexdigest()}}))
    audit_p = rel_dir / "INDEPENDENT_FINAL_RELEASE_AUDIT.json"
    audit_p.write_text(json.dumps({"verdict": "PASS", "failed_checks": 0}))
    tracker_p = tmp_path / "PHASE1_CLOSURE_TRACKER.r8.json"
    tracker_p.write_text(json.dumps({"phase1_complete": True}))
    elig_p = tmp_path / "instrument_eligibility_v3.json"
    elig_bytes = b'{"training_universe": [], "instruments": []}\n'
    elig_p.write_bytes(elig_bytes)
    elig_man = tmp_path / "eligibility_v3_manifest.json"
    elig_man.write_text(json.dumps({"files_sha256": {"instrument_eligibility_v3.json": hashlib.sha256(elig_bytes).hexdigest()}}))

    monkeypatch.setattr(FUI, "PHASE1_RELEASE_DIR", rel_dir)
    monkeypatch.setattr(FUI, "PHASE1_TRACKER_R8", tracker_p)
    monkeypatch.setattr(FUI, "ELIGIBILITY_V3", elig_p)
    monkeypatch.setattr(FUI, "ELIGIBILITY_V3_MANIFEST", elig_man)

    res = FUI.verify_phase1_preflight()
    assert len(res["release_manifest_sha256"]) == 64

    # Corrupt audit verdict -> fails
    audit_p.write_text(json.dumps({"verdict": "FAIL", "failed_checks": 1}))
    with pytest.raises(RuntimeError, match="audit"):
        FUI.verify_phase1_preflight()
    audit_p.write_text(json.dumps({"verdict": "PASS", "failed_checks": 0}))

    # Corrupt data file -> fails release_manifest hash check
    data_file.write_bytes(b'{"datasets": ["tampered"]}\n')
    with pytest.raises(RuntimeError, match="sha256"):
        FUI.verify_phase1_preflight()


def test_serial_workers_enforced_and_fingerprint_determinism(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="workers=1"):
        FUR.run_simulation(workers=2)
    with pytest.raises(ValueError, match="workers=1"):
        FUR.run_simulation(workers=0)

    fp1 = FUR.full_universe_code_fingerprint()
    fp2 = FUR.full_universe_code_fingerprint()
    assert fp1 == fp2 and len(fp1) == 64


def test_write_once_and_csv_writer_roundtrip(tmp_path: Path) -> None:
    p = tmp_path / "sample.csv"
    rows = [
        {"sym": "AAPL", "note": "clean, ok", "net_r": "1.25"},
        {"sym": "RTX", "note": "pre-2020-04-03 spin-off", "net_r": "-0.50"},
    ]
    h1 = FUR._write_csv(p, ["sym", "note", "net_r"], rows)
    h2 = FUR._write_csv(p, ["sym", "note", "net_r"], rows)
    assert h1 == h2 == sha256_file(p)

    with p.open("r", encoding="utf-8", newline="") as f:
        parsed = list(csv.DictReader(f))
    assert parsed == rows

    with pytest.raises(FileExistsError):
        FUR._write_once(p, b"tampered\n")


# ------------------------------------------------------------------ 2. Checkpoint atomicity, sidecar hashes & resume
def _fake_checkpoint_payload(sym: str, fp: str) -> Dict[str, Any]:
    return {
        "symbol": sym,
        "cohort": "final55",
        "exchanges": ["XNAS"],
        "stats": {"candidates": 1},
        "regular_bars": 100,
        "manifest_rows_read": 100,
        "data_start_utc": "2020-04-03T13:30:00+00:00",
        "data_end_utc": "2026-11-27T21:00:00+00:00",
        "trading_dates": 2,
        "candidates": [{"candidate_id": "c1", "partition": "DEVELOPMENT"}],
        "outcomes": [{"candidate_id": "c1", "outcome_state": "POSITIVE"}],
        "counterfactuals": [],
        "input_fingerprint": fp,
    }


def test_checkpoint_write_verify_tamper_and_superseded_move(tmp_path: Path) -> None:
    ckpt_dir = tmp_path / "checkpoints_v1"
    fp1 = "a" * 64
    fp2 = "b" * 64
    res = _fake_checkpoint_payload("RTX", fp1)

    assert FUR.load_checkpoint(ckpt_dir, "RTX", fp1) is None
    FUR.write_checkpoint(ckpt_dir, "RTX", res)
    p, side, status_p = FUR.ckpt_paths(ckpt_dir, "RTX")
    assert p.exists() and side.exists() and status_p.exists()

    status = json.loads(status_p.read_text(encoding="utf-8"))
    assert status["status"] == "COMPLETE"
    assert status["executed_trades"] == 1
    assert status["holdout_sealed"] == 0

    loaded = FUR.load_checkpoint(ckpt_dir, "RTX", fp1)
    assert loaded is not None and loaded["symbol"] == "RTX"

    # Tamper payload -> detected via sidecar SHA-256
    orig = p.read_bytes()
    p.write_bytes(gzip.compress(b'{"tampered": true}'))
    with pytest.raises(InputIntegrityError, match="sidecar hash"):
        FUR.load_checkpoint(ckpt_dir, "RTX", fp1)
    p.write_bytes(orig)

    # Missing sidecar -> refused
    side_bytes = side.read_bytes()
    side.unlink()
    with pytest.raises(InputIntegrityError, match="sidecar"):
        FUR.load_checkpoint(ckpt_dir, "RTX", fp1)
    side.write_bytes(side_bytes)

    # Stale fingerprint -> archived into superseded/<prefix>/ and returns None for clean recompute
    assert FUR.load_checkpoint(ckpt_dir, "RTX", fp2) is None
    assert not p.exists()
    archived = ckpt_dir / "superseded" / fp1[:16] / "RTX.json.gz"
    assert archived.exists() and archived.read_bytes() == orig


# ------------------------------------------------------------------ 3. RTX pre-2020-04-03 CA cutoff & ABNB / T / JNJ edge cases
def test_rtx_min_clean_window_start_date_exclusion_in_simulate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify simulate_full_symbol excludes pre-2020-04-03 RTX windows while simulating clean later windows."""
    d_pre = date(2020, 4, 8)
    d_post = date(2020, 11, 10)
    bars_pre = flat_day("60.00", day=d_pre, n=78)
    bars_post = flat_day("65.00", day=d_post, n=78)
    put(bars_post, 42, "65.50", "67.10", "65.20", "67.05")
    all_bars = bars_pre + bars_post

    c_pre = candidate(bars_pre, 40, cid="rtx_pre")
    c_pre["symbol"] = "RTX"
    c_pre["partition"] = "DEVELOPMENT"
    c_pre["source_5m"]["window_start_date"] = "2020-04-02"

    c_post = candidate(
        bars_post,
        40,
        signal="65.00",
        stop="64.00",
        target="67.00",
        sweep_low="64.02",
        sweep_high="65.50",
        pools=[{"pool_id": "bsl1", "side": "BSL", "price": "67.01", "formed_index": 3, "status": "ACTIVE"}],
        cid="rtx_post",
    )
    c_post["symbol"] = "RTX"
    c_post["partition"] = "DEVELOPMENT"
    c_post["source_5m"]["window_start_date"] = "2020-11-04"

    c_hold = candidate(bars_post, 50, cid="rtx_hold")
    c_hold["symbol"] = "RTX"
    c_hold["partition"] = "FINAL_HOLDOUT_SEALED"
    c_hold["source_5m"]["window_start_date"] = "2025-12-20"

    monkeypatch.setattr(FUR, "load_regular_bars", lambda _segs: (all_bars, len(all_bars)))
    monkeypatch.setattr(
        FUR,
        "replay_symbol",
        lambda *args, **kwargs: ([c_pre, c_post, c_hold], {"candidates": 3, "confirmed_setups": 3}),
    )

    sym_inputs = {
        "cohort": "final55",
        "exchanges": ["XNYS"],
        "segments": [],
        "split_ex_dates": [],
        "unsupported_ca_dates": ["2020-04-03"],
        "min_clean_window_start_date": "2020-04-03",
    }
    res = FUR.simulate_full_symbol("RTX", sym_inputs, SPEC, cls_records=[])
    by_id = {o["candidate_id"]: o for o in res["outcomes"]}
    assert by_id["rtx_pre"]["outcome_state"] == "EXCLUDED"
    assert by_id["rtx_pre"]["outcome_reason"] == "CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03"
    assert by_id["rtx_pre"]["detail"]["window_start_date"] == "2020-04-02"
    assert by_id["rtx_post"]["outcome_state"] == "POSITIVE"
    assert by_id["rtx_hold"]["outcome_state"] == "SEALED_HOLDOUT"
    assert by_id["rtx_hold"]["outcome_reason"] == "FINAL_HOLDOUT_NOT_SIMULATED"
    assert FUR.candidate_disposition(by_id["rtx_pre"]) == "CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03"
    assert FUR.candidate_disposition(by_id["rtx_post"]) == "EXECUTABLE_CANDIDATE"
    assert FUR.candidate_disposition(by_id["rtx_hold"]) == "FINAL_HOLDOUT_SEALED"


def test_jnj_and_universe_quality_restrictions_registry() -> None:
    """Verify split-window JNJ restriction behavior and ML training eligibility checks."""
    cands = [
        {
            "candidate_id": "clean_1",
            "symbol": "AAPL",
            "trading_date": "2024-02-01",
            "decision_ts_utc": "2024-02-01T15:00:00+00:00",
            "partition": "DEVELOPMENT",
            "source_5m": {"window_start_date": "2024-01-25"},
            "input_window_missing_bars": {},
        },
        {
            "candidate_id": "jnj_2023_split",
            "symbol": "JNJ",
            "trading_date": "2023-08-29",
            "decision_ts_utc": "2023-08-29T16:00:00+00:00",
            "partition": "DEVELOPMENT",
            "source_5m": {"window_start_date": "2023-08-23"},
            "input_window_missing_bars": {"VERIFIED_NO_TRADE": 1},
        },
        {
            "candidate_id": "bad_vendor_gap",
            "symbol": "MSFT",
            "trading_date": "2022-05-04",
            "decision_ts_utc": "2022-05-04T16:00:00+00:00",
            "partition": "DEVELOPMENT",
            "source_5m": {"window_start_date": "2022-04-28"},
            "input_window_missing_bars": {"PROVIDER_DATA_GAP": 2},
        },
    ]
    reg = QR.build_registry(cands, source={"manifest": "synthetic-test"})
    QR.validate_registry(reg)
    assert len(reg["records"]) == 2  # clean_1 is implicit COMPLETE
    by_rec = {r["candidate_id"]: r for r in reg["records"]}
    assert QR.ml_training_eligible("clean_1", reg) is True
    assert QR.ml_training_eligible("jnj_2023_split", reg) is True
    assert by_rec["jnj_2023_split"]["restriction_state"] == "VERIFIED_MARKET_EVENT"
    assert QR.ml_training_eligible("bad_vendor_gap", reg) is False
    assert by_rec["bad_vendor_gap"]["restriction_state"] == QR.QUARANTINED
    QR.assert_training_eligible(["clean_1", "jnj_2023_split"], reg)
    with pytest.raises(QR.QualityRestrictionError):
        QR.assert_training_eligible(["clean_1", "bad_vendor_gap"], reg)


# ------------------------------------------------------------------ 4. Exhaustive dispositions, cost audit, folds & parity
def test_dispositions_cost_audit_and_walk_forward_reconciliation() -> None:
    ck = synthetic_checkpoints(symbols=("AAA", "BBB", "CCC", "DDD", "EEE", "FFF"))
    all_c = [c for v in ck.values() for c in v["candidates"]]
    all_o = [o for v in ck.values() for o in v["outcomes"]]
    all_cf = [o for v in ck.values() for o in v["counterfactuals"]]

    # Exhaustive disposition sum == total candidates
    disps = [FUR.candidate_disposition(o) for o in all_o]
    assert len(disps) == len(all_c)
    assert sum(1 for d in disps if d == "FINAL_HOLDOUT_SEALED") == sum(
        1 for c in all_c if c["partition"] == "FINAL_HOLDOUT_SEALED"
    )

    # Counterfactual isolation from primary executed trades
    exec_ids = {o["candidate_id"] for o in all_o if o["outcome_state"] in X.EXECUTED_STATES}
    cf_ids = {c["candidate_id"] for c in all_cf}
    assert not (exec_ids & cf_ids)

    # Cost identity on every executed trade: gross_r - cost_r == net_r and cost_r >= 0
    dev = [o for o in all_o if o["outcome_state"] != "SEALED_HOLDOUT"]
    ex_dev = [o for o in dev if o["outcome_state"] in X.EXECUTED_STATES]
    for o in ex_dev:
        assert D(o["gross_r"]) - D(o["cost_r"]) == D(o["net_r"])
        assert D(o["cost_r"]) >= 0

    # Dynamic walk-forward folds & reconciliation
    min_ts = min(datetime.fromisoformat(o["decision_ts_utc"]) for o in ex_dev)
    wins = F.fold_windows(min_ts, SPEC.folds)
    asg = F.assign(dev, wins, SPEC.folds)
    folds = asg["folds"]
    assert len(folds) == 6
    by_id = {o["candidate_id"]: o for o in dev}
    for f in folds:
        assert F.check_no_leakage(f, by_id, SPEC.folds.embargo) == []
    t0 = datetime.fromisoformat(folds[0]["window"]["test_start"])
    t1 = datetime.fromisoformat(folds[-1]["window"]["test_end"])
    union = [o for o in dev if t0 <= datetime.fromisoformat(o["decision_ts_utc"]) < t1]
    assert sum(len(f["roles"]["test"]) for f in folds) + sum(f["purged"]["test"] for f in folds) == len(union)
    assert M.compute(union)["net_r"] == M.exact_sum(
        M.compute([by_id[i] for i in f["roles"]["test"]])["net_r"] for f in folds
    )


def test_cohort1_reconciliation_pass_and_diff_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify check_cohort1_reconciliation passes on byte-identical payloads and catches single-field drifts."""
    c1_dir = tmp_path / "c1_checkpoints"
    c1_dir.mkdir(parents=True)
    ckpts: Dict[str, Dict[str, Any]] = {}
    for sym in COHORT1:
        payload = {
            "symbol": sym,
            "candidates": [{"candidate_id": f"{sym}_1"}],
            "outcomes": [{"candidate_id": f"{sym}_1", "outcome_state": "POSITIVE", "net_r": "1.96"}],
            "counterfactuals": [],
        }
        (c1_dir / f"{sym}.json.gz").write_bytes(gzip.compress(FUR.canonical_json(payload)))
        ckpts[sym] = payload

    monkeypatch.setattr(FUR, "COHORT1_CHECKPOINTS", c1_dir)
    ok = FUR.check_cohort1_reconciliation(ckpts)
    assert ok["verdict"] == "PASS" and ok["exact_parity_count"] == 20 and ok["diffs"] == []

    # Mutate one outcome -> FAIL reported on that exact symbol
    ckpts["AAPL"] = {
        **ckpts["AAPL"],
        "outcomes": [{"candidate_id": "AAPL_1", "outcome_state": "POSITIVE", "net_r": "1.95"}],
    }
    bad = FUR.check_cohort1_reconciliation(ckpts)
    assert bad["verdict"] == "FAIL" and bad["exact_parity_count"] == 19
    assert bad["diffs"] == ["AAPL: c=True o=False cf=True"]


def test_independent_audit_rtx_cutoff_aggregates_and_serial_guard() -> None:
    """Verify independent audit catches pre-2020-04-03 violations, cost mismatches, holdout leaks, and workers!=1."""
    with pytest.raises(ValueError, match="workers=1"):
        FUIC.run_full_universe_independent_check(workers=2)

    # check_rtx_cutoff_rule: valid case vs leaked pre-cutoff executed trade vs bogus exclusion
    sym_in = {"min_clean_window_start_date": "2020-04-03"}
    cands = [
        {"candidate_id": "pre", "partition": "DEVELOPMENT", "source_5m": {"window_start_date": "2020-04-02"}},
        {"candidate_id": "post", "partition": "DEVELOPMENT", "source_5m": {"window_start_date": "2020-04-03"}},
        {"candidate_id": "hold", "partition": "FINAL_HOLDOUT_SEALED", "source_5m": {"window_start_date": "2025-12-30"}},
    ]
    outs_ok = {
        "pre": {"outcome_state": "EXCLUDED", "outcome_reason": "CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03"},
        "post": {"outcome_state": "POSITIVE", "outcome_reason": None},
        "hold": {"outcome_state": "SEALED_HOLDOUT", "outcome_reason": "FINAL_HOLDOUT_NOT_SIMULATED"},
    }
    assert FUIC.check_rtx_cutoff_rule("RTX", sym_in, cands, outs_ok) == []

    outs_bad = {
        **outs_ok,
        "pre": {"outcome_state": "POSITIVE", "outcome_reason": None},
    }
    assert len(FUIC.check_rtx_cutoff_rule("RTX", sym_in, cands, outs_bad)) == 1

    # check_aggregates_full using synthetic checkpoints
    ck = synthetic_checkpoints(symbols=("AAA", "BBB", "CCC"))
    all_c = [c for v in ck.values() for c in v["candidates"]]
    all_o = [o for v in ck.values() for o in v["outcomes"]]
    all_cf = [o for v in ck.values() for o in v["counterfactuals"]]
    dev = [o for o in all_o if o["outcome_state"] != "SEALED_HOLDOUT"]
    hold = [o for o in all_o if o["outcome_state"] == "SEALED_HOLDOUT"]
    ex_dev = [o for o in dev if o["outcome_state"] in X.EXECUTED_STATES]
    dev_m = M.compute(dev)
    min_ts = min(datetime.fromisoformat(o["decision_ts_utc"]) for o in ex_dev)
    wins = F.fold_windows(min_ts, SPEC.folds)
    asg = F.assign(dev, wins, SPEC.folds)
    by_id = {o["candidate_id"]: o for o in dev}
    folds_out = []
    for f in asg["folds"]:
        tm = M.compute([by_id[i] for i in f["roles"]["test"]])
        folds_out.append({**f, "test_metrics": tm})
    t0 = datetime.fromisoformat(folds_out[0]["window"]["test_start"])
    t1 = datetime.fromisoformat(folds_out[-1]["window"]["test_end"])
    oos_m = M.compute([o for o in dev if t0 <= datetime.fromisoformat(o["decision_ts_utc"]) < t1])

    res = FUIC.check_aggregates_full(
        all_c,
        all_o,
        all_cf,
        acct={"total_candidates": len(all_c), "holdout_sealed_candidates": len(hold)},
        summary={"development_totals": {k: str(v) if isinstance(v, Decimal) else v for k, v in dev_m.items()}},
        wf={"folds": folds_out, "reconciliation": {"tests_contiguous": True, "problems": []},
            "oos_union_metrics": {k: str(v) if isinstance(v, Decimal) else v for k, v in oos_m.items()}},
        cost_audit={"cost_and_net_r_mismatches": 0},
    )
    assert res["problems"] == []
