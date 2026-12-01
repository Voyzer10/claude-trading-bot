"""Regression & integration tests for Phase 1 Priority 4 missing candle investigation & recovery."""
from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.pipeline.gap_recovery import (
    DEFAULT_OFFICIAL_HALT_EVENTS,
    GapClassification,
    MissingCandleRecord,
    _analyze_sip_trades,
    _fetch_paginated_alpaca_window,
    build_contiguous_intervals,
    build_missing_candle_inventory,
    classify_missing_timestamp,
    run_recovery_and_audit,
)
from ml_data.storage.candle_store import CanonicalCandleStore, _partition_content_hash
from ml_data.storage.canonical_schema import CanonicalCandle
from ml_data.storage.manifests import compute_file_sha256, verify_manifest
from ml_data.storage.parquet import read_candles_parquet
from ml_data.universes.security_master import load_security_master_artifacts
from ml_data.us.client import AlpacaCredential, AlpacaDataClient, AlpacaHTTPResponse
from ml_data.us.config import NY_TZ
from ml_data.us.historical import expected_us_session_timestamps

UTC = timezone.utc


def _make_record(
    *,
    symbol: str = "AAPL",
    exchange: str = "XNAS",
    ts_utc: datetime,
    year: Optional[int] = None,
) -> MissingCandleRecord:
    ts_u = ts_utc.astimezone(UTC)
    ts_e = ts_u + timedelta(minutes=5)
    ts_ny = ts_u.astimezone(NY_TZ)
    ts_e_ny = ts_e.astimezone(NY_TZ)
    return MissingCandleRecord(
        instrument_id=f"US:{exchange}:EQUITY:{symbol}#test",
        symbol=symbol,
        exchange=exchange,
        year=year or ts_ny.year,
        timestamp_start_utc=ts_u.isoformat(),
        timestamp_end_utc=ts_e.isoformat(),
        timestamp_start_ny=ts_ny.isoformat(),
        timestamp_end_ny=ts_e_ny.isoformat(),
        trading_date=ts_ny.date().isoformat(),
        trading_session="REGULAR",
        calendar_version=f"{ts_ny.year}.1-verified",
        source_dataset_id=f"pilot_{symbol.lower()}_{ts_ny.year}_can_5m",
        source_manifest_id=f"pilot_{symbol.lower()}_{ts_ny.year}_can_5m/v1",
        source_manifest_sha256="0" * 64,
        raw_meta_path="raw/test.meta.json",
        raw_meta_sha256="1" * 64,
    )


def _dummy_client(transport) -> AlpacaDataClient:
    return AlpacaDataClient(
        credential=AlpacaCredential(key_id="PKTEST0000", secret_key="SECRET0000", source="test"),
        transport=transport,
        max_retries=0,
    )


def test_contiguous_intervals_grouping():
    base = datetime(2020, 3, 9, 13, 35, tzinfo=UTC)
    recs = [
        _make_record(symbol="AAPL", ts_utc=base),
        _make_record(symbol="AAPL", ts_utc=base + timedelta(minutes=5)),
        _make_record(symbol="AAPL", ts_utc=datetime(2021, 6, 3, 17, 55, tzinfo=UTC)),
    ]
    intervals = build_contiguous_intervals(recs)
    assert len(intervals) == 2
    assert intervals[0]["bar_count"] == 2
    assert intervals[0]["window_et_hhmm"] == "09:35-09:45"
    assert intervals[1]["bar_count"] == 1
    assert intervals[1]["window_et_hhmm"] == "13:55-14:00"


def test_mwcb_and_late_out_of_sequence_prints_classify_as_market_wide_halt():
    cal_xnas = USEquityCalendarAdapter(calendar_id="XNAS")
    cal_xnys = USEquityCalendarAdapter(calendar_id="XNYS")

    # March 16, 2020 09:35 ET during 09:30:01-09:45:01 halt, with FINRA TRF late 'Z'/'4'/'I' prints
    rec_avgo = _make_record(symbol="AVGO", exchange="XNAS", ts_utc=datetime(2020, 3, 16, 13, 35, tzinfo=UTC))
    analysis = _analyze_sip_trades(
        [
            {"c": ["@", "4", "Z", "I"], "p": 208.18, "s": 40, "t": "2020-03-16T13:36:50.559Z"},
            {"c": ["@", "4", "Z"], "p": 208.18, "s": 76, "t": "2020-03-16T13:36:50.560Z"},
        ]
    )
    assert analysis["ohlc_eligible_count"] == 0
    cls, details = classify_missing_timestamp(
        rec_avgo,
        recovered_bars_by_ts={},
        conflict_timestamps=set(),
        validated_recovered_ts=set(),
        invalid_recovered_ts=set(),
        trade_summary={**analysis, "probe_windows": [{"trades_count": 2}]},
        calendar=cal_xnas,
    )
    assert cls == GapClassification.VERIFIED_MARKET_WIDE_HALT
    assert details["event_id"] == "MWCB_2020_03_16_L1"

    # Extended reopening auction window on 2020-03-09 09:45 ET applies to JPM/PG/XOM, not BAC
    ts_ext = datetime(2020, 3, 9, 13, 45, tzinfo=UTC)
    cls_jpm, _ = classify_missing_timestamp(
        _make_record(symbol="JPM", exchange="XNYS", ts_utc=ts_ext),
        recovered_bars_by_ts={},
        conflict_timestamps=set(),
        validated_recovered_ts=set(),
        invalid_recovered_ts=set(),
        trade_summary={"total_trades": 0, "ohlc_eligible_count": 0, "probe_windows": [{"trades_count": 0}]},
        calendar=cal_xnys,
    )
    cls_bac, _ = classify_missing_timestamp(
        _make_record(symbol="BAC", exchange="XNYS", ts_utc=ts_ext),
        recovered_bars_by_ts={},
        conflict_timestamps=set(),
        validated_recovered_ts=set(),
        invalid_recovered_ts=set(),
        trade_summary={"total_trades": 0, "ohlc_eligible_count": 0, "probe_windows": [{"trades_count": 0}]},
        calendar=cal_xnys,
    )
    assert cls_jpm == GapClassification.VERIFIED_MARKET_WIDE_HALT
    assert cls_bac == GapClassification.PROVIDER_DATA_GAP


def test_symbol_specific_halt_vs_odd_lot_no_trade_vs_provider_gap():
    cal_xnys = USEquityCalendarAdapter(calendar_id="XNYS")
    cal_xnas = USEquityCalendarAdapter(calendar_id="XNAS")

    # WMT 2023-01-24 09:35 ET matches SEC 34-104934 NYSE LULD opening auction halt
    cls_wmt, det_wmt = classify_missing_timestamp(
        _make_record(symbol="WMT", exchange="XNYS", ts_utc=datetime(2023, 1, 24, 14, 35, tzinfo=UTC)),
        recovered_bars_by_ts={},
        conflict_timestamps=set(),
        validated_recovered_ts=set(),
        invalid_recovered_ts=set(),
        trade_summary={"total_trades": 0, "ohlc_eligible_count": 0, "probe_windows": [{"trades_count": 0}]},
        calendar=cal_xnys,
    )
    assert cls_wmt == GapClassification.VERIFIED_SYMBOL_SPECIFIC_HALT
    assert det_wmt["event_id"] == "NYSE_2023_01_24_PILLAR_LULD_WMT"

    # Non-halted XNYS symbol at same timestamp is not matched to WMT halt
    cls_xom, _ = classify_missing_timestamp(
        _make_record(symbol="XOM", exchange="XNYS", ts_utc=datetime(2023, 1, 24, 14, 35, tzinfo=UTC)),
        recovered_bars_by_ts={},
        conflict_timestamps=set(),
        validated_recovered_ts=set(),
        invalid_recovered_ts=set(),
        trade_summary={"total_trades": 0, "ohlc_eligible_count": 0, "probe_windows": [{"trades_count": 0}]},
        calendar=cal_xnys,
    )
    assert cls_xom == GapClassification.PROVIDER_DATA_GAP

    # COST 2025-09-12 12:35 ET with 100% 'I'/'W' SIP prints -> VERIFIED_NO_TRADE
    analysis_cost = _analyze_sip_trades(
        [
            {"c": ["@", "I"], "p": 962.89, "s": 7},
            {"c": ["@", "W"], "p": 962.75, "s": 100},
        ]
    )
    cls_cost, _ = classify_missing_timestamp(
        _make_record(symbol="COST", exchange="XNAS", ts_utc=datetime(2025, 9, 12, 16, 35, tzinfo=UTC)),
        recovered_bars_by_ts={},
        conflict_timestamps=set(),
        validated_recovered_ts=set(),
        invalid_recovered_ts=set(),
        trade_summary={**analysis_cost, "probe_windows": [{"trades_count": 2}]},
        calendar=cal_xnas,
    )
    assert cls_cost == GapClassification.VERIFIED_NO_TRADE


def test_pre_listing_post_delisting_and_calendar_mismatch():
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    rec_pre = _make_record(symbol="AAPL", ts_utc=datetime(2019, 12, 31, 15, 0, tzinfo=UTC))
    cls_pre, _ = classify_missing_timestamp(
        rec_pre,
        recovered_bars_by_ts={},
        conflict_timestamps=set(),
        validated_recovered_ts=set(),
        invalid_recovered_ts=set(),
        trade_summary={"total_trades": 0, "ohlc_eligible_count": 0, "probe_windows": []},
        calendar=cal,
        listing_effective_utc=datetime(2020, 1, 1, 0, 0, tzinfo=UTC),
    )
    assert cls_pre == GapClassification.PRE_LISTING_OR_POST_DELISTING

    # Good Friday 2024-03-29 is closed -> CALENDAR_MISMATCH
    rec_holiday = _make_record(symbol="AAPL", ts_utc=datetime(2024, 3, 29, 14, 0, tzinfo=UTC))
    cls_hol, _ = classify_missing_timestamp(
        rec_holiday,
        recovered_bars_by_ts={},
        conflict_timestamps=set(),
        validated_recovered_ts=set(),
        invalid_recovered_ts=set(),
        trade_summary={"total_trades": 0, "ohlc_eligible_count": 0, "probe_windows": []},
        calendar=cal,
    )
    assert cls_hol == GapClassification.CALENDAR_MISMATCH


def test_paginated_alpaca_window_fetches_all_pages():
    calls = []

    def transport(method, url, headers, params, timeout):
        calls.append(params.get("page_token"))
        if params.get("page_token") is None:
            return AlpacaHTTPResponse(200, {"trades": {"COST": [{"i": 1, "c": ["@", "I"], "s": 5}]}, "next_page_token": "tok2"}, {})
        return AlpacaHTTPResponse(200, {"trades": {"COST": [{"i": 2, "c": ["@", "I"], "s": 3}]}, "next_page_token": None}, {})

    client = _dummy_client(transport)
    rows, pages, done, toks = _fetch_paginated_alpaca_window(
        client,
        path="/v2/stocks/trades",
        payload_key="trades",
        symbol="COST",
        start_utc=datetime(2024, 8, 23, 17, 0, tzinfo=UTC),
        end_utc=datetime(2024, 8, 23, 17, 5, tzinfo=UTC),
    )
    assert pages == 2
    assert done is True
    assert [r["i"] for r in rows] == [1, 2]
    assert calls == [None, "tok2"]
    assert toks == ["tok2", None]


def test_end_to_end_recovery_builds_v2_manifest_and_flags_invalid_bar(tmp_path: Path):
    """Build a synthetic 1-symbol 1-year canonical store with 2 missing bars: recover 1 valid + reject 1 invalid."""
    sec_master = load_security_master_artifacts("ml_data/universes/security_master", verify_hashes=True)
    aapl_sec = next(s for s in sec_master.securities.values() if s.current_ticker == "AAPL")
    cal = USEquityCalendarAdapter(calendar_id="XNAS")

    req_start = datetime(2024, 1, 2, 0, 0, tzinfo=UTC)
    req_end = datetime(2024, 1, 3, 0, 0, tzinfo=UTC)
    expected_ts = expected_us_session_timestamps(cal.inner, "5Min", req_start, req_end, require_verified=True)
    missing_valid_ts = expected_ts[10]  # will be recovered validly
    missing_bad_ts = expected_ts[20]  # will fail OHLC check (high < low) -> CONFLICTING_SOURCE_DATA

    from ml_data.pipeline.quality import measure_and_normalize_raw_bars

    raw_rows = [
        {
            "t": ts.astimezone(UTC).isoformat(),
            "o": 185.0,
            "h": 185.5,
            "l": 184.5,
            "c": 185.2,
            "v": 1000,
            "n": 25,
            "vw": 185.1,
            "feed": "sip",
            "S": "AAPL",
        }
        for ts in expected_ts
        if ts not in (missing_valid_ts, missing_bad_ts)
    ]
    _, norm_tuple, rej = measure_and_normalize_raw_bars(
        raw_rows,
        instrument_id=aapl_sec.instrument_id,
        symbol="AAPL",
        exchange="XNAS",
        calendar=cal,
        requested_start_utc=req_start,
        requested_end_utc=req_end,
        provider="alpaca",
        feed="sip",
        timeframe="5m",
        dataset_version="v1",
        adjustment_mode="RAW",
        retrieval_run_id="run1",
        source_snapshot_id="snap1",
    )
    assert not rej
    candles = list(norm_tuple)

    src_dir = tmp_path / "src_pilot"
    raw_dir = src_dir / "raw" / "us_5m_sip"
    raw_dir.mkdir(parents=True, exist_ok=True)

    # Create matching raw meta + baseline 2024 canonical v1 manifest (plus stub 2020..2026 manifests only for AAPL 2024)
    # Use a helper local pilot subset calling build_missing_candle_inventory/run_recovery_and_audit on single-year fixture
    can_store = CanonicalCandleStore(
        canonical_root=str(src_dir / "canonical" / "exchange=XNAS"),
        manifest_root=str(src_dir / "canonical" / "manifests"),
    )
    can_store.write_partitioned(
        candles,
        dataset_id="pilot_aapl_2024_can_5m",
        dataset_version="v1",
        requested_start_utc=req_start,
        requested_end_utc=req_end,
        missing_timestamps_count=2,
        quality_summary={
            "exchange_membership": "XNAS",
            "feed": "sip",
            "content_digest": _partition_content_hash(candles),
        },
        partition_granularity="month",
    )
    meta_path = raw_dir / "AAPL_5m_sip_test.meta.json"
    meta_path.write_text(
        json.dumps(
            {
                "symbol": "AAPL",
                "instrument_id": aapl_sec.instrument_id,
                "requested_start_utc": req_start.isoformat(),
                "requested_end_utc": req_end.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    # Create empty placeholder v1 manifests for remaining years so AAPL 7-year scan works cleanly with 0 rows
    # Better yet: test YEAR_CHUNKS monkeypatched cleanly to ("2024", req_start, req_end)!
    import ml_data.pipeline.gap_recovery as gr_mod

    orig_chunks = gr_mod.YEAR_CHUNKS
    gr_mod.YEAR_CHUNKS = (("2024", req_start, req_end),)
    try:
        out_dir = tmp_path / "gap_out"
        inv_res = build_missing_candle_inventory(
            source_pilot_dir=str(src_dir),
            output_dir=str(out_dir),
            symbols=("AAPL",),
            baseline_dirs=[str(src_dir)],
        )
        assert inv_res["total_missing_bars"] == 2

        def mock_transport(method, url, headers, params, timeout):
            if "/v2/stocks/bars" in url:
                return AlpacaHTTPResponse(
                    200,
                    {
                        "bars": {
                            "AAPL": [
                                {"t": missing_valid_ts.isoformat().replace("+00:00", "Z"), "o": 185.1, "h": 185.4, "l": 185.0, "c": 185.3, "v": 1200, "n": 15, "vw": 185.2},
                                {"t": missing_bad_ts.isoformat().replace("+00:00", "Z"), "o": 185.1, "h": 184.0, "l": 185.0, "c": 185.3, "v": 1200, "n": 15, "vw": 185.2},
                            ]
                        },
                        "next_page_token": None,
                    },
                    {},
                )
            return AlpacaHTTPResponse(200, {"trades": {"AAPL": []}, "next_page_token": None}, {})

        res = run_recovery_and_audit(
            source_pilot_dir=str(src_dir),
            repairs_dir=str(tmp_path / "unused_rep"),
            ca_dir=str(tmp_path / "unused_ca"),
            cal_prov_dir=str(tmp_path / "unused_cp"),
            output_dir=str(out_dir),
            client=_dummy_client(mock_transport),
        )
        assert res["classification_counts"]["RECOVERED_FROM_ALPACA"] == 1
        assert res["classification_counts"]["CONFLICTING_SOURCE_DATA"] == 1
        assert res["dataset_update_status"] == "VERSIONED_V2_BUILT"

        v2_man_path = out_dir / "canonical" / "manifests" / "pilot_aapl_2024_can_5m" / "v2.json"
        v2_man = verify_manifest(str(v2_man_path))
        assert v2_man.row_count == len(candles) + 1
        assert v2_man.missing_timestamps_count == 1
        v2_rows = [c for fp in v2_man.file_paths for c in read_candles_parquet(fp)]
        assert any(c.timestamp_start_utc == missing_valid_ts for c in v2_rows)
        assert not any(c.timestamp_start_utc == missing_bad_ts for c in v2_rows)

        # Verify rebuilt 1h research manifest v2 exists & verifies
        res_1h_v2 = verify_manifest(str(out_dir / "research" / "manifests" / "pilot_aapl_2024_res_1h" / "v2.json"))
        assert res_1h_v2.row_count > 0
        ca_lin = json.loads((out_dir / "reports" / "corporate_actions_lineage_report.json").read_text())
        assert ca_lin["rebuild_required"] is True
    finally:
        gr_mod.YEAR_CHUNKS = orig_chunks


def test_conflicting_duplicate_candidate_flagged():
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    ts = datetime(2024, 5, 1, 14, 0, tzinfo=UTC)
    rec = _make_record(symbol="AAPL", exchange="XNAS", ts_utc=ts)
    cls, det = classify_missing_timestamp(
        rec,
        recovered_bars_by_ts={ts: {"t": ts.isoformat(), "o": 170.0}},
        conflict_timestamps={ts},
        validated_recovered_ts=set(),
        invalid_recovered_ts=set(),
        trade_summary={"total_trades": 0, "ohlc_eligible_count": 0, "probe_windows": []},
        calendar=cal,
    )
    assert cls == GapClassification.CONFLICTING_SOURCE_DATA
    assert "conflict" in det["reason"].lower()


def test_real_pilot_gap_recovery_artifacts_and_baseline_intact():
    out_root = Path("pilot_sip_gap_recovery_v1")
    if not (out_root / "reports" / "gap_classification_summary.json").is_file():
        pytest.skip("pilot_sip_gap_recovery_v1 outputs not present")

    expected_reports = (
        "missing_candle_inventory_report.json",
        "gap_classification_summary.json",
        "gap_classification_detailed.json",
        "market_wide_halt_verification.json",
        "symbol_specific_halt_verification.json",
        "alpaca_recovery_requests.json",
        "trade_evidence_report.json",
        "recovered_bars_validation.json",
        "reconciled_dataset_manifest_index.json",
        "residual_gaps_report.json",
        "corporate_actions_lineage_report.json",
        "recovery_replay_verification.json",
        "phase1_priority4_gap_recovery_report.md",
        "baseline_directories_snapshot.json",
        "baseline_directories_integrity_check.json",
    )
    for fn in expected_reports:
        assert (out_root / "reports" / fn).is_file(), f"Missing report {fn}"

    cls_sum = json.loads((out_root / "reports" / "gap_classification_summary.json").read_text())
    assert cls_sum["total_missing_bars"] == 1759
    assert cls_sum["counts"]["UNRESOLVED"] == 0
    assert cls_sum["counts"]["CONFLICTING_SOURCE_DATA"] == 0
    assert cls_sum["counts"]["VERIFIED_MARKET_WIDE_HALT"] == 164
    assert cls_sum["counts"]["VERIFIED_SYMBOL_SPECIFIC_HALT"] == 1
    assert cls_sum["counts"]["VERIFIED_NO_TRADE"] == 3
    assert cls_sum["counts"]["PROVIDER_DATA_GAP"] == 1591

    integ = json.loads((out_root / "reports" / "baseline_directories_integrity_check.json").read_text())
    assert integ["all_unchanged"] is True

    req_rep = json.loads((out_root / "reports" / "alpaca_recovery_requests.json").read_text())
    assert req_rep["total_intervals_queried"] == 108
    assert req_rep["total_overlap_bars_mismatched"] == 0
    assert req_rep["total_overlap_bars_matched"] > 0

    rep_ver = json.loads((out_root / "reports" / "recovery_replay_verification.json").read_text())
    assert rep_ver["all_reproducible"] is True
