"""Regression tests for Phase 1 Universe Eligibility V3 (offline, deterministic)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from ml_data.universes import eligibility_v3 as EV3


def _w(path: Path, obj: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _make_synthetic_v3_inputs(tmp_path: Path, *, meta_status: str = "VERIFIED", spy_mode: str = "RAW_ONLY") -> Dict[str, Any]:
    master = tmp_path / "master_v4_2"
    eq_syms = [f"S{i:02d}" for i in range(88)] + ["ABNB", "RTX", "T", "HON", "META"]
    assert len(eq_syms) == 93
    eq_members = [{"symbol": s, "instrument_id": f"US:XNAS:EQUITY:{s}#1"} for s in eq_syms]
    et_members = [
        {"symbol": "QQQ", "instrument_id": "US:XNAS:ETF:QQQ#1"},
        {"symbol": "SPY", "instrument_id": "US:ARCX:ETF:SPY#1"},
    ]
    eq_draft = _w(tmp_path / "eq_draft.json", {
        "universe_id": "us_core_common_adr_v1",
        "member_count": 93,
        "candidate_exclusions": [{"symbol": "SQ", "reason_code": "TICKER_CHANGE_CONTINUITY"}],
        "members": eq_members,
    })
    et_draft = _w(tmp_path / "et_draft.json", {
        "universe_id": "us_etf_benchmarks_v1",
        "member_count": 2,
        "members": et_members,
    })
    _w(master / "security_master_v4_manifest.json", {
        "master_version": "security_master_v4_2",
        "equity_master_content_sha256": "deadbeef" * 8,
    })
    c1_syms = eq_syms[:20]
    c2_syms = eq_syms[20:40]
    f55_eq = eq_syms[40:]
    pilot_recs = {s: {"status": "VERIFIED", "listing": {"basis": "ACTIVE_AT_BOUNDARY"}} for s in c1_syms + c2_syms}
    eq53_recs: Dict[str, Any] = {}
    for s in f55_eq:
        if s == "ABNB":
            eq53_recs[s] = {"status": "VERIFIED", "listing": {"basis": "LISTED_AFTER_BOUNDARY", "registration_date": "2020-12-08"}}
        elif s == "META":
            eq53_recs[s] = {"status": meta_status, "listing": {"basis": "ACTIVE_AT_BOUNDARY"}}
        else:
            eq53_recs[s] = {"status": "VERIFIED", "listing": {"basis": "ACTIVE_AT_BOUNDARY"}}
    _w(master / "identity_adjudication_v4.json", {
        "pilot_40": {"cohort1_symbols": c1_syms, "cohort2_symbols": c2_syms, "records": pilot_recs},
        "equities_53": eq53_recs,
    })
    _w(master / "etf_benchmark_registry.json", {
        "records": [
            {"symbol": "QQQ", "adjudication_status": "VERIFIED", "listing_mic": "XNAS", "structure_change": {"ok": True}},
            {"symbol": "SPY", "adjudication_status": "VERIFIED", "listing_mic": "ARCX"},
        ]
    })

    c1_dcg = _w(tmp_path / "c1_dcg.json", {"per_symbol": {s: {"samples": {"candidates": 100, "eligible": 99, "excluded": 1, "blocked": 0}} for s in c1_syms}})
    c2_dcg = _w(tmp_path / "c2_dcg.json", {"per_symbol": {s: {"samples": {"candidates": 100, "eligible": 98, "excluded": 1, "blocked": 1}} for s in c2_syms}})
    f55_dcg = _w(tmp_path / "f55_dcg.json", {"per_symbol": {s: {"samples": {"candidates": 100, "eligible": 95, "excluded": 2, "blocked": 3}} for s in f55_eq + ["QQQ"]}})

    c1_cls = _w(tmp_path / "c1_cls.json", {"records": [{"symbol": "S00", "classification": "VERIFIED_MARKET_WIDE_HALT"}]})
    c2_cls = _w(tmp_path / "c2_cls.json", {"records": [{"symbol": "S20", "classification": "PROVIDER_DATA_GAP"}]})
    f55_cls_sum = _w(tmp_path / "f55_cls_sum.json", {"by_symbol": {"ABNB": {"PRE_LISTING_OR_POST_DELISTING": 205}}})
    f55_inv_sum = _w(tmp_path / "f55_inv_sum.json", {"per_symbol": {
        "ABNB": {"listing_basis": "LISTED_AFTER_BOUNDARY", "first_regular_bar_utc": "2020-12-10T18:35:00+00:00", "pre_listing": 205},
    }})
    f55_pw = _w(tmp_path / "f55_pw.json", {"windows": [{"symbol": "ABNB", "window_id": "ABNB_PRE_LISTING", "registration_date": "2020-12-08"}]})
    pl_dir = tmp_path / "pre_listing_evidence"
    pl_dir.mkdir(parents=True, exist_ok=True)
    gz = b"fakegz"
    (pl_dir / "ABNB_PRE_LISTING.json.gz").write_bytes(gz)
    _w(pl_dir / "ABNB_PRE_LISTING.meta.json", {"raw_gz_sha256": hashlib.sha256(gz).hexdigest()})

    c1_rep = _w(tmp_path / "c1_rep.json", {"symbol_verification": {s: {"replay_status": "VERIFIED"} for s in c1_syms}})
    c2_rep = _w(tmp_path / "c2_rep.json", {"symbol_verification": {s: {"replay_status": "VERIFIED"} for s in c2_syms}})
    f55_rep_per = {s: {"segments": 7, "replay_verified": 7} for s in f55_eq + ["QQQ"]}
    if spy_mode != "RAW_ONLY":
        f55_rep_per["SPY"] = {"segments": 7, "replay_verified": 7}
    f55_rep = _w(tmp_path / "f55_rep.json", {"verdict": "PASS", "per_symbol": f55_rep_per})

    ca_dir = tmp_path / "ca_v2"
    per_ca: Dict[str, Any] = {}
    for s in eq_syms:
        if s in ("T", "HON"):
            modes = {
                "SPLIT_ADJUSTED": {"status": "BUILT_AND_VERIFIED"},
                "DIVIDEND_ADJUSTED": {"status": "BUILT_AND_VERIFIED"},
                "SPLIT_AND_DIVIDEND_ADJUSTED": {"status": "BUILT_AND_VERIFIED"},
                "FULLY_ADJUSTED": {"status": "BLOCKED", "reason": "unresolved spin-off"},
            }
        else:
            modes = {m: {"status": "BUILT_AND_VERIFIED"} for m in EV3.ADJ_MODES}
        per_ca[s] = {"modes": modes}
    _w(ca_dir / "reports" / "adjustment_build_report.json", {"per_symbol": per_ca})
    _w(ca_dir / "reports" / "cohort_corporate_actions_summary.json", {})

    cases = []
    for s in eq_syms:
        if s == "META":
            continue  # META excluded from benchmark plan
        comp = {bm: {"matched": 100, "max_abs_close_bps": 0.1, "ratio_span_bps": 0.2, "event_step_bps": [0.0]}
                for bm in ("raw", "split", "dividend", "split,dividend")}
        comp["all"] = {"verdict": "LOCAL_NOT_BUILT"} if s in ("T", "HON") else {"matched": 100, "max_abs_close_bps": 0.1, "ratio_span_bps": 0.2, "event_step_bps": [0.0]}
        cases.append({"item": f"{s}_W", "symbol": s, "comparisons": comp})
    bench = _w(tmp_path / "bench.json", {"windows": len(cases), "cases": cases})

    cqr = _w(tmp_path / "cqr.json", {"registry": {
        "quarantined_candidate_ids": ["3c9b2ffcd080df6658e74b320545e027"],
        "records": [{"symbol": "S00", "candidate_id": "3c9b2ffcd080df6658e74b320545e027",
                     "decision_ts_utc": "2021-10-27T14:30:00+00:00",
                     "quality_status": "QUARANTINED_INPUT_WINDOW_UNRECOVERED",
                     "missing_bars_by_class": {"PROVIDER_DATA_GAP": 77}}],
    }})

    return dict(
        master_v4_2_dir=master, equity_draft=eq_draft, etf_draft=et_draft,
        cohort1_dcg_path=c1_dcg, cohort2_dcg_path=c2_dcg, final55_dcg_path=f55_dcg,
        cohort1_cls_path=c1_cls, cohort2_cls_path=c2_cls,
        final55_cls_summary_path=f55_cls_sum, final55_inv_summary_path=f55_inv_sum,
        final55_prelisting_windows_path=f55_pw, final55_prelisting_dir=pl_dir,
        final55_replay_audit_path=f55_rep, cohort1_replay_path=c1_rep, cohort2_replay_path=c2_rep,
        ca_dirs=[ca_dir], benchmark_comparison_path=bench, candidate_restrictions_path=cqr,
    )


def test_eligibility_v3_gates_and_restrictions(tmp_path: Path) -> None:
    kw = _make_synthetic_v3_inputs(tmp_path)
    doc = EV3.build_v3(**kw)
    assert doc["eligibility_version"] == "phase1-eligibility-v3"
    assert len(doc["training_universe"]) == 93
    assert doc["benchmark_only_etfs"] == ["QQQ"]
    assert doc["raw_only_instruments"] == ["SPY"]
    by_sym = {x["symbol"]: x for x in doc["instruments"]}

    assert by_sym["SPY"]["data_state"] == "RAW_ONLY"
    assert by_sym["SPY"]["training_state"] == "NOT_ELIGIBLE"
    assert by_sym["QQQ"]["training_state"] == "BENCHMARK_ONLY"
    assert by_sym["QQQ"]["raw_series_training_eligible"] is False

    assert by_sym["T"]["adjustment_state"] == "ADJUSTMENT_RESTRICTED"
    assert by_sym["T"]["adjusted_modes"]["FULLY_ADJUSTED"]["eligible"] is False
    assert by_sym["T"]["adjusted_modes"]["SPLIT_ADJUSTED"]["eligible"] is True
    assert by_sym["HON"]["adjusted_modes"]["SPLIT_ADJUSTED"]["eligible"] is True
    assert by_sym["RTX"]["adjustment_state"] == "ADJUSTMENT_RESTRICTED"
    assert by_sym["RTX"]["adjusted_series_training_eligible"] is False
    assert by_sym["META"]["raw_series_training_eligible"] is True
    assert by_sym["META"]["adjusted_modes"]["DIVIDEND_ADJUSTED"]["status"] == "BUILT_UNBENCHMARKED_RESTRICTED"
    assert by_sym["ABNB"]["listing"]["pre_listing_bars"] == "VERIFIED_ZERO_PRINTS"
    assert by_sym["S00"]["sample_restrictions"][0]["candidate_id"] == "3c9b2ffcd080df6658e74b320545e027"

    hashes = EV3.write_v3(tmp_path / "out_v3", doc)
    assert hashlib.sha256((tmp_path / "out_v3" / "instrument_eligibility_v3.json").read_bytes()).hexdigest() == hashes["instrument_eligibility_v3.json"]
    with pytest.raises(FileExistsError):
        EV3.write_v3(tmp_path / "out_v3", doc)


def test_eligibility_v3_rejects_unverified_identity(tmp_path: Path) -> None:
    kw = _make_synthetic_v3_inputs(tmp_path, meta_status="PENDING_EVIDENCE")
    with pytest.raises(ValueError, match="META: identity status"):
        EV3.build_v3(**kw)


def test_eligibility_v3_reads_authoritative_restriction_state_field(tmp_path: Path) -> None:
    kw = _make_synthetic_v3_inputs(tmp_path)
    cqr_path = tmp_path / "cqr_authoritative.json"
    cqr_path.write_text(json.dumps({"registry": {
        "quarantined_candidate_ids": [],
        "records": [
            {
                "symbol": "S00",
                "candidate_id": "auth_q_1",
                "decision_ts_utc": "2021-10-27T14:30:00+00:00",
                "restriction_state": "QUARANTINED_INPUT_WINDOW_UNRECOVERED",
                "missing_bars_by_class": {"PROVIDER_DATA_GAP": 4},
            },
            {
                "symbol": "S01",
                "candidate_id": "auth_ok_1",
                "decision_ts_utc": "2020-03-24T15:25:00+00:00",
                "restriction_state": "VERIFIED_MARKET_EVENT",
                "missing_bars_by_class": {"VERIFIED_MARKET_WIDE_HALT": 2},
            },
        ],
    }}), encoding="utf-8")
    kw["candidate_restrictions_path"] = cqr_path
    doc = EV3.build_v3(**kw)
    by_sym = {x["symbol"]: x for x in doc["instruments"]}
    assert len(by_sym["S00"]["sample_restrictions"]) == 1
    rec = by_sym["S00"]["sample_restrictions"][0]
    assert rec["candidate_id"] == "auth_q_1"
    assert rec["restriction_state"] == "QUARANTINED_INPUT_WINDOW_UNRECOVERED"
    assert by_sym["S01"]["sample_restrictions"] == []
