"""Regression tests for Stage D benchmark comparison, Stage F multi-CA/multi-replay release, and US calendar boundaries."""
from __future__ import annotations

import gzip
import hashlib
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ml_data.calendars.verified_schedules import build_verified_us_equity_calendar
from ml_data.pipeline import adjusted_benchmark_v2 as AB
from ml_data.pipeline import phase1_release as R

UTC = timezone.utc


def _w_json(p: Path, obj: Any) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return p


def _w_parquet_close(p: Path, rows: list[tuple[datetime, float]]) -> str:
    p.parent.mkdir(parents=True, exist_ok=True)
    tbl = pa.table({
        "timestamp_start_utc": pa.array([r[0] for r in rows], type=pa.timestamp("us", tz="UTC")),
        "close": pa.array([r[1] for r in rows], type=pa.float64()),
    })
    pq.write_table(tbl, p)
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_adjusted_benchmark_compare_and_blocked_mode(tmp_path: Path) -> None:
    t0 = datetime(2024, 6, 13, 14, 30, tzinfo=UTC)
    t1 = datetime(2024, 6, 14, 14, 30, tzinfo=UTC)
    raw_p = tmp_path / "raw.parquet"
    raw_sha = _w_parquet_close(raw_p, [(t0, 100.0), (t1, 101.0)])
    raw_man = _w_json(tmp_path / "raw_man.json", {"file_paths": [str(raw_p)], "file_sha256s": {str(raw_p): raw_sha}})

    ca_dir = tmp_path / "ca"
    div_p = ca_dir / "div.parquet"
    # Pre-ex-date bar multiplied by 0.995; post-ex-date unchanged
    div_sha = _w_parquet_close(div_p, [(t0, 99.5), (t1, 101.0)])
    _w_json(ca_dir / "research/manifests/v2_meta_dividend_adjusted_res_5m/v1.json", {
        "file_paths": [str(div_p)], "file_sha256s": {str(div_p): div_sha},
    })
    # SPLIT_ADJUSTED matches raw; SPLIT_AND_DIVIDEND_ADJUSTED matches div; FULLY_ADJUSTED intentionally omitted (blocked)
    _w_json(ca_dir / "research/manifests/v2_meta_split_adjusted_res_5m/v1.json", {
        "file_paths": [str(raw_p)], "file_sha256s": {str(raw_p): raw_sha},
    })
    _w_json(ca_dir / "research/manifests/v2_meta_split_and_dividend_adjusted_res_5m/v1.json", {
        "file_paths": [str(div_p)], "file_sha256s": {str(div_p): div_sha},
    })

    item = {
        "item_id": "META_2024-06-09_2024-06-17",
        "symbol": "META",
        "ca_dir": str(ca_dir),
        "start_utc": "2024-06-09T00:00:00+00:00",
        "end_utc": "2024-06-17T00:00:00+00:00",
        "ex_dates": ["2024-06-14"],
        "labels": ["CASH_DIVIDEND 2024-06-14"],
    }
    plan_obj = {"adjustments": ["raw", "split", "dividend", "split,dividend", "all"], "items": [item]}
    out_dir = tmp_path / "bench"
    alp_dir = out_dir / "alpaca_bars"
    alp_dir.mkdir(parents=True)
    host = "https://data.alpaca.markets"
    for adj in plan_obj["adjustments"]:
        bars = [{"t": t0.isoformat().replace("+00:00", "Z"), "c": 99.5 if "dividend" in adj or adj == "all" else 100.0},
                {"t": t1.isoformat().replace("+00:00", "Z"), "c": 101.0}]
        body = {"bars": {"META": bars}, "next_page_token": None}
        payload = {"version": AB.VERSION, "item": item, "adjustment": adj, "pagination_complete": True,
                   "pages": [{"page_index": 0, "body": body, "body_sha256": AB._sha(AB._canon(body))}]}
        raw_b = AB._canon(payload)
        gz = gzip.compress(raw_b, mtime=0)
        mp, gp = AB._paths(alp_dir, item, adj)
        gp.write_bytes(gz)
        mp.write_bytes(AB._dump({
            "version": AB.VERSION, "provider_host": host, "query_fingerprint": AB._fp(item, adj, host),
            "raw_gz_sha256": AB._sha(gz), "raw_payload_sha256": AB._sha(raw_b),
        }))

    res = AB.compare(plan_obj=plan_obj, out_dir=out_dir, raw_manifests={"META": [str(raw_man)]})
    assert res["windows"] == 1
    cmps = res["cases"][0]["comparisons"]
    assert cmps["raw"]["max_abs_close_bps"] == 0.0
    assert cmps["dividend"]["max_abs_close_bps"] == 0.0 and cmps["dividend"]["event_step_bps"] == [0.0]
    assert cmps["all"]["verdict"] == "LOCAL_NOT_BUILT"


def test_phase1_release_merges_multi_ca_and_multi_replay(tmp_path: Path) -> None:
    root = tmp_path / "f55"
    _w_json(root / "reports/download_status.20261202T174708Z.json", {"results": [
        {"symbol": "META", "segment": "v2_meta_2022", "exchange_mic": "XNAS", "canonical": True},
        {"symbol": "QQQ", "segment": "v2_qqq_2022", "exchange_mic": "XNAS", "canonical": True},
        {"symbol": "SPY", "segment": "v2_spy_2022", "exchange_mic": "ARCX", "canonical": False},
    ]})
    for sym, iid in (("meta", "I:META"), ("qqq", "I:QQQ")):
        for kind, n in ((f"canonical/manifests/v2_{sym}_2022_can_5m", 10),
                        (f"research/manifests/v2_{sym}_2022_res_15m", 4),
                        (f"research/manifests/v2_{sym}_2022_res_1h", 1)):
            _w_json(root / kind / "v2.json", {"row_count": n, "file_paths": ["x"], "instrument_ids": [iid]})

    ca1 = tmp_path / "ca1"
    _w_json(ca1 / "reports/adjustment_build_report.json", {"per_symbol": {}})
    ca2 = tmp_path / "ca2"
    _w_json(ca2 / "reports/adjustment_build_report.json", {"per_symbol": {"META": {"modes": {
        "SPLIT_ADJUSTED": {"status": "BUILT_AND_VERIFIED"}, "DIVIDEND_ADJUSTED": {"status": "BUILT_AND_VERIFIED"},
        "SPLIT_AND_DIVIDEND_ADJUSTED": {"status": "BUILT_AND_VERIFIED"}, "FULLY_ADJUSTED": {"status": "BUILT_AND_VERIFIED"},
    }}}})
    for ca in (ca1, ca2):
        for f in ("reports/cohort_corporate_actions_summary.json", "adjustments/adjustment_factor_ledger.json",
                  "normalized/corporate_actions_normalized.json"):
            _w_json(ca / f, {})
    for m in R.ADJ_MODES:
        for tf in ("5m", "15m", "1h"):
            _w_json(ca2 / f"research/manifests/v2_meta_{m.lower()}_res_{tf}/v1.json", {"row_count": 5, "file_paths": ["y"]})

    rep1 = _w_json(tmp_path / "rep1.json", {"symbol_verification": {
        "META": {"replay_status": "VERIFIED", "expected_chunks": 1, "replay_verified_chunks": 1},
        "QQQ": {"replay_status": "FAILED", "expected_chunks": 1, "replay_verified_chunks": 0},
    }})
    rep2 = _w_json(tmp_path / "rep2.json", {"symbol_verification": {
        "QQQ": {"replay_status": "VERIFIED", "expected_chunks": 1, "replay_verified_chunks": 1},
    }})
    master = tmp_path / "m"
    for f in ("security_master_v4_manifest.json", "identity_adjudication_v4.json", "etf_benchmark_registry.json"):
        _w_json(master / f, {})
    _w_json(tmp_path / "cal/x.json", {})
    elig = _w_json(tmp_path / "elig.json", {"instruments": [
        {"symbol": "META", "instrument_id": "I:META", "asset_type": "EQUITY", "identity_state": "VERIFIED_IDENTITY",
         "data_state": "VERIFIED_DATA", "adjustment_state": "ADJUSTMENT_RESTRICTED", "training_state": "TRAINING_ELIGIBLE",
         "raw_series_training_eligible": True, "adjusted_series_training_eligible": False, "listing": {}, "reasons_not_eligible": []},
        {"symbol": "QQQ", "instrument_id": "I:QQQ", "asset_type": "ETF", "identity_state": "VERIFIED_IDENTITY",
         "data_state": "VERIFIED_DATA", "adjustment_state": "ETF_BENCHMARK_ONLY", "training_state": "BENCHMARK_ONLY",
         "raw_series_training_eligible": False, "adjusted_series_training_eligible": False, "listing": {}, "reasons_not_eligible": ["etf"]},
        {"symbol": "SPY", "instrument_id": "I:SPY", "asset_type": "ETF", "identity_state": "VERIFIED_IDENTITY",
         "data_state": "RAW_ONLY", "adjustment_state": "RAW_ONLY", "training_state": "NOT_ELIGIBLE",
         "raw_series_training_eligible": False, "adjusted_series_training_eligible": False, "listing": {}, "reasons_not_eligible": ["raw_only"]},
    ]})
    dcg = _w_json(tmp_path / "dcg.json", {"per_symbol": {"META": {"samples": {"eligible": 9}}, "QQQ": {"samples": {"eligible": 8}}}})
    cls = _w_json(tmp_path / "cls.json", {"records": []})
    extra = _w_json(tmp_path / "extra.json", {"ok": True})
    cfg = {
        "release_id": "rel-test", "master_dir": str(master), "eligibility": str(elig),
        "calendar_provenance_dir": str(tmp_path / "cal"), "extra_pins": [str(extra)],
        "groups": [{"name": "final55", "root": str(root), "classification": str(cls),
                    "ca_dirs": [str(ca1), str(ca2)], "dcg": str(dcg), "replays": [str(rep1), str(rep2)]}],
    }
    out = tmp_path / "release"
    res = R.build(cfg, out)
    inst = {i["symbol"]: i for i in json.loads((out / "instruments.json").read_text())["instruments"]}
    assert inst["META"]["adjusted_modes"]["FULLY_ADJUSTED"] == "BUILT_AND_VERIFIED"
    assert inst["QQQ"]["replay"]["replay_status"] == "VERIFIED"
    assert inst["SPY"]["released_datasets"].startswith("NONE")
    assert res["counts"]["training_eligible"] == 1
    assert res["counts"]["dcg_eligible_samples_training_universe"] == 9  # QQQ benchmark ETF excluded


def test_verified_us_calendars_cover_xnas_and_xnys_boundaries() -> None:
    xnas = build_verified_us_equity_calendar("XNAS")
    xnys = build_verified_us_equity_calendar("XNYS")
    # 2025-01-09 National Day of Mourning closed both exchanges
    assert xnas.is_trading_day(date(2025, 1, 9)) is False
    assert xnys.is_trading_day(date(2025, 1, 9)) is False
    # 2026-11-27 day after Thanksgiving is an early close (13:00 ET)
    assert str(xnas.early_closes[date(2026, 11, 27)]) == "13:00:00"
    assert str(xnys.early_closes[date(2026, 11, 27)]) == "13:00:00"
