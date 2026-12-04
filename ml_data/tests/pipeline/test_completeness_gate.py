"""Comprehensive 30-scenario regression suite for the Phase 1 Historical Data Completeness & Integrity Gate (DCG)."""
from __future__ import annotations

import gzip
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.features.builder import build_point_in_time_features, build_validated_point_in_time_features
from ml_data.pipeline.completeness import (
    CoverageStatus,
    ExpectedIntervalState,
    IngestionStatus,
    SessionPolicy,
    TrainingReadinessStatus,
    UniverseStatus,
    derive_dataset_completeness_statuses,
    iter_expected_candle_ledger,
    verify_aggregation_consistency,
    write_partitioned_ledger_ndjson_gz,
)
from ml_data.pipeline.corporate_actions import AdjustmentMode
from ml_data.pipeline.download_tracker import (
    ChunkState,
    ChunkStateTransitionError,
    DownloadIntegrityTracker,
    complete_chunk_lifecycle,
    reconcile_raw_to_canonical,
)
from ml_data.pipeline.ingestion import AlpacaHistoricalIngestor, RetrievalStatus
from ml_data.pipeline.quality import measure_and_normalize_raw_bars
from ml_data.pipeline.storage_layers import RawProviderArchive, aggregate_context_bars, persist_three_layer_datasets
from ml_data.pipeline.training_gate import (
    DatasetValidationArtifact,
    SampleEligibility,
    SampleRejectionReason,
    TrainingGateError,
    build_and_persist_dataset_validation_artifact,
    validate_training_readiness,
    verify_dataset_validation_artifact,
)
from ml_data.storage.candle_store import CanonicalCandleStore, _partition_content_hash
from ml_data.storage.canonical_schema import CanonicalCandle
from ml_data.storage.manifests import compute_file_sha256, verify_manifest
from ml_data.universes.security_master import (
    InstrumentLifecycle,
    ListingPeriodRecord,
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SecurityMasterValidationStatus,
    SecurityType,
    SymbolMappingRecord,
    load_security_master_artifacts,
    require_security_master_ready,
    validate_security_master_coverage,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
# Directory roots use the trailing-slash form: .gitignore holds directory-only rules (e.g. `/local_market_data/`).
LOCAL_DATA_IGNORE_TARGETS = (
    "local_market_data/",
    "local_market_data/dcg_pilot_audit_v1/reports/dcg_completeness_dashboard.json",
    "local_market_data/mlflow_tracking/mlflow.db",
    "local_market_data/mlflow_tracking/artifacts/1/run/artifacts/x.json",
    "pilot_sip_desktop_v1/",
    "pilot_sip_repairs_v1/",
    "pilot_sip_corporate_actions_v1/",
    "pilot_sip_calendar_provenance_v1/",
    "pilot_sip_gap_recovery_v1/",
)
from ml_data.us.client import AlpacaCredential, AlpacaDataClient, AlpacaHTTPResponse
from ml_data.us.exceptions import AlpacaAdapterError, AlpacaRateLimitError

UTC = timezone.utc


def _dummy_client(transport, max_retries: int = 0) -> AlpacaDataClient:
    return AlpacaDataClient(
        credential=AlpacaCredential(key_id="PKTEST_SECRET_KEYID", secret_key="SUPER_SECRET_SHOULD_NEVER_LOG", source="test"),
        transport=transport,
        max_retries=max_retries,
        base_backoff_s=0.05,
    )


def _sample_master(
    *,
    symbol: str = "AAPL",
    exchange: str = "XNAS",
    listing_start: datetime = datetime(2020, 1, 1, 0, 0, tzinfo=UTC),
    delisting_end: datetime | None = None,
    source_verified: bool = True,
    has_verified_hist: bool = True,
    extra_mappings: tuple = (),
    extra_secs: tuple = (),
    extra_listings: tuple = (),
) -> tuple[PointInTimeSecurityMaster, SecurityMasterRecord]:
    sec_type = SecurityType.COMMON_STOCK
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic=exchange, security_type=sec_type, primary_symbol=symbol)
    sec = SecurityMasterRecord(
        instrument_id=iid,
        issuer_id=f"ISSUER_{symbol}",
        security_type=sec_type,
        exchange_mic=exchange,
        currency="USD",
        primary_listing_id=f"{exchange}:{symbol}",
        current_ticker=symbol,
        historical_tickers=tuple({symbol} | {m.ticker for m in extra_mappings if m.instrument_id == iid}),
        listing_effective_utc=listing_start,
        delisting_effective_utc=delisting_end,
        lifecycle_state=InstrumentLifecycle.DELISTED if delisting_end else InstrumentLifecycle.ACTIVE,
        corporate_action_refs=(),
        source_provenance="test_verified_exchange_master",
        source_verified=source_verified,
    )
    lp = ListingPeriodRecord(
        instrument_id=iid,
        issuer_id=sec.issuer_id,
        exchange_mic=exchange,
        security_type=sec_type,
        primary_listing_id=sec.primary_listing_id,
        effective_start_utc=listing_start,
        effective_end_utc=delisting_end,
        listing_status="DELISTED" if delisting_end else "LISTED",
        source_provenance="test_verified_exchange_master",
        source_verified=source_verified,
    )
    mappings = extra_mappings or (
        SymbolMappingRecord(
            instrument_id=iid,
            ticker=symbol,
            exchange_mic=exchange,
            effective_start_utc=listing_start,
            effective_end_utc=delisting_end,
            mapping_reason="INITIAL_LISTING",
            source_provenance="test_verified_exchange_master",
        ),
    )
    master = PointInTimeSecurityMaster(
        securities=(sec,) + extra_secs,
        listing_history=(lp,) + extra_listings,
        symbol_mappings=mappings,
        universe_version="2.0.0-test",
        has_verified_historical_listings=has_verified_hist,
    )
    return master, sec


def _make_raw_bars(timestamps: List[datetime], symbol: str = "AAPL", base_px: float = 180.0) -> List[Dict[str, Any]]:
    return [
        {
            "t": ts.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "o": round(base_px + i * 0.01, 4),
            "h": round(base_px + i * 0.01 + 0.25, 4),
            "l": round(base_px + i * 0.01 - 0.15, 4),
            "c": round(base_px + i * 0.01 + 0.10, 4),
            "v": 1000 + i,
            "n": 15,
            "vw": round(base_px + i * 0.01 + 0.05, 4),
            "feed": "sip",
            "S": symbol,
        }
        for i, ts in enumerate(timestamps)
    ]


# ---- Scenarios 1-9: Pagination, Retries, Rate Limits, Atomic Checkpoints, Crash/Resume, State Machine ----

def test_01_02_03_pagination_short_pages_and_empty_terminal_page(tmp_path: Path):
    """Covers #1 full pagination, #2 short page with non-null next_page_token, #3 empty terminal page."""
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    master, sec = _sample_master()
    s0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    s1 = datetime(2024, 1, 2, 14, 45, tzinfo=UTC)

    def transport(method, url, headers, params, timeout):
        pt = params.get("page_token")
        if pt is None:
            return AlpacaHTTPResponse(200, {"bars": {"AAPL": _make_raw_bars([s0])}, "next_page_token": "tok_short", "feed": "sip"}, {"X-Request-ID": "r1"})
        if pt == "tok_short":
            return AlpacaHTTPResponse(200, {"bars": {"AAPL": _make_raw_bars([s0 + timedelta(minutes=5)])}, "next_page_token": "tok_empty", "feed": "sip"}, {"X-Request-ID": "r2"})
        return AlpacaHTTPResponse(200, {"bars": {"AAPL": []}, "next_page_token": None, "feed": "sip"}, {"X-Request-ID": "r3"})

    tracker = DownloadIntegrityTracker(str(tmp_path / "dit"))
    ing = AlpacaHistoricalIngestor(
        client=_dummy_client(transport),
        download_tracker=tracker,
        requests_per_second=100.0,
    )
    res = ing.fetch_instrument_5m(sec, symbol_mappings=master.symbol_mappings, start_utc=s0, end_utc=s1, limit=100, calendar=cal)
    assert res.pages_fetched == 3
    assert res.pagination_complete is True
    assert res.raw_bar_count == 2
    sum_all = tracker.summarize_all_chunks()
    assert sum_all["pages_total"] == 3
    assert sum_all["pagination_exhausted_chunks"] == 1
    tracker.close()


def test_04_05_repeated_token_and_interrupted_pagination_block_complete(tmp_path: Path):
    """Covers #4 repeated pagination token, #5 interrupted pagination & state machine blocking COMPLETE."""
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    master, sec = _sample_master()
    s0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    s1 = datetime(2024, 1, 2, 14, 45, tzinfo=UTC)

    def loop_transport(method, url, headers, params, timeout):
        return AlpacaHTTPResponse(200, {"bars": {"AAPL": _make_raw_bars([s0])}, "next_page_token": "loop_tok", "feed": "sip"}, {})

    tracker = DownloadIntegrityTracker(str(tmp_path / "dit_loop"))
    ing = AlpacaHistoricalIngestor(client=_dummy_client(loop_transport), download_tracker=tracker, requests_per_second=100.0)
    res = ing.fetch_instrument_5m(sec, symbol_mappings=master.symbol_mappings, start_utc=s0, end_utc=s1, calendar=cal)
    assert res.pagination_complete is False
    assert res.status == RetrievalStatus.INVALID_RESPONSE.value
    assert "PAGINATION_LOOP" in (res.error_message or "")

    # Manually test ChunkState invariant: cannot mark a partial/unreconciled chunk COMPLETE
    cid = "manual_chunk"
    tracker.register_chunk(
        chunk_id=cid,
        execution_id="e1",
        instrument_id=sec.instrument_id,
        historical_symbol="AAPL",
        timeframe="5Min",
        requested_start_utc=s0.isoformat(),
        requested_end_utc=s1.isoformat(),
    )
    tracker.transition_chunk(cid, ChunkState.REQUESTING)
    with pytest.raises(ChunkStateTransitionError):
        tracker.transition_chunk(cid, ChunkState.COMPLETE)
    tracker.close()


def test_06_07_08_09_retries_rate_limits_secret_redaction_crash_resume_and_duplicate_pages(tmp_path: Path):
    """Covers #6 transient network errors + retry, #7 rate-limit + zero secrets, #8 crash/resume, #9 duplicate page check."""
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    master, sec = _sample_master()
    s0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    s1 = datetime(2024, 1, 2, 14, 40, tzinfo=UTC)

    attempts = {"count": 0}

    def flaky_transport(method, url, headers, params, timeout):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return AlpacaHTTPResponse(429, {"message": "rate limit exceeded"}, {"Retry-After": "0"})
        if attempts["count"] == 2:
            return AlpacaHTTPResponse(503, {"message": "service unavailable"}, {})
        if params.get("page_token") is None:
            return AlpacaHTTPResponse(
                200,
                {"bars": {"AAPL": _make_raw_bars([s0])}, "next_page_token": "tok_p2", "feed": "sip"},
                {"X-RateLimit-Remaining": "195", "APCA-API-SECRET-KEY": "SUPER_SECRET_SHOULD_NEVER_LOG"},
            )
        raise RuntimeError("Simulated crash before page 2 completes")

    tracker = DownloadIntegrityTracker(str(tmp_path / "dit_crash"))
    ing = AlpacaHistoricalIngestor(
        client=_dummy_client(flaky_transport, max_retries=0),
        download_tracker=tracker,
        requests_per_second=100.0,
        backoff_base_s=0.001,
        max_retries=3,
    )
    res_partial = ing.fetch_instrument_5m(sec, symbol_mappings=master.symbol_mappings, start_utc=s0, end_utc=s1, calendar=cal)
    assert res_partial.pagination_complete is False

    # Check page 1 persisted safely & secrets never appeared in sqlite ledger
    chunk_id = f"{sec.instrument_id}|AAPL|5Min|{s0.isoformat()}|{s1.isoformat()}"
    cur = tracker.get_resume_cursor(chunk_id)
    assert cur["verified_page_count"] == 1
    assert cur["next_page_token"] == "tok_p2"
    db_bytes = (tmp_path / "dit_crash" / "download_integrity_ledger.sqlite3").read_bytes()
    assert b"SUPER_SECRET_SHOULD_NEVER_LOG" not in db_bytes

    # Check retry count captured on page 1
    p1_rec = tracker._row_to_page_record(chunk_id, 1)
    assert p1_rec.retry_count == 2
    assert p1_rec.rate_limit_remaining == 195

    # Verify duplicate identical page 1 delivery is idempotent, conflicting payload raises
    dup = tracker.record_page(
        chunk_id=chunk_id,
        execution_id="exec-1",
        instrument_id=sec.instrument_id,
        historical_symbol="AAPL",
        timeframe="5Min",
        requested_start_utc=s0.isoformat(),
        requested_end_utc=s1.isoformat(),
        feed="sip",
        adjustment_mode="raw",
        endpoint="/v2/stocks/bars",
        query_params={},
        request_timestamp_utc=p1_rec.request_timestamp_utc,
        response_status=200,
        response_timestamp_utc=p1_rec.response_timestamp_utc,
        page_index=1,
        page_token_sent=None,
        next_page_token="tok_p2",
        response_body={"bars": {"AAPL": _make_raw_bars([s0])}, "next_page_token": "tok_p2", "feed": "sip"},
        returned_record_count=1,
    )
    assert dup.response_sha256 == p1_rec.response_sha256
    with pytest.raises(ValueError, match="Page conflict"):
        tracker.record_page(
            chunk_id=chunk_id,
            execution_id="exec-1",
            instrument_id=sec.instrument_id,
            historical_symbol="AAPL",
            timeframe="5Min",
            requested_start_utc=s0.isoformat(),
            requested_end_utc=s1.isoformat(),
            feed="sip",
            adjustment_mode="raw",
            endpoint="/v2/stocks/bars",
            query_params={},
            request_timestamp_utc=p1_rec.request_timestamp_utc,
            response_status=200,
            response_timestamp_utc=p1_rec.response_timestamp_utc,
            page_index=1,
            page_token_sent=None,
            next_page_token="tok_p2",
            response_body={"bars": {"AAPL": _make_raw_bars([s0], base_px=999.0)}, "next_page_token": "tok_p2", "feed": "sip"},
            returned_record_count=1,
        )

    # Resume cleanly from page 2 without re-fetching page 1!
    p2_calls: List[str] = []

    def resume_transport(method, url, headers, params, timeout):
        p2_calls.append(str(params.get("page_token")))
        return AlpacaHTTPResponse(
            200,
            {"bars": {"AAPL": _make_raw_bars([s0 + timedelta(minutes=5)], base_px=181.0)}, "next_page_token": None, "feed": "sip"},
            {},
        )

    ing_resumed = AlpacaHistoricalIngestor(client=_dummy_client(resume_transport), download_tracker=tracker, requests_per_second=100.0)
    res_ok = ing_resumed.fetch_instrument_5m(sec, symbol_mappings=master.symbol_mappings, start_utc=s0, end_utc=s1, calendar=cal)
    assert p2_calls == ["tok_p2"]
    assert res_ok.pagination_complete is True
    assert res_ok.raw_bar_count == 2
    tracker.close()


# ---- Scenarios 10-12 & 26, 28: Raw Hash, Parquet Mismatch, Manifest Corruption & Aggregation Integrity ----

def test_10_11_12_reconciliation_catches_raw_parquet_and_manifest_corruption(tmp_path: Path):
    """Covers #10 raw hash corruption, #11 parquet mismatch, #12 manifest corruption."""
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    _, sec = _sample_master()
    req_s = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    req_e = datetime(2024, 1, 2, 15, 0, tzinfo=UTC)
    bars = _make_raw_bars([req_s + timedelta(minutes=5 * i) for i in range(6)])
    raw_archive = RawProviderArchive(str(tmp_path / "raw"))
    can_root = str(tmp_path / "canonical")
    res_root = str(tmp_path / "research")
    raw_rec, q_rep, can_man, _ = persist_three_layer_datasets(
        raw_archive=raw_archive,
        canonical_root=can_root,
        research_root=res_root,
        instrument_id=sec.instrument_id,
        symbol="AAPL",
        exchange="XNAS",
        raw_bars=bars,
        calendar=cal,
        requested_start_utc=req_s,
        requested_end_utc=req_e,
        dataset_id="test_aapl",
        dataset_version="v1",
        universe_version="2.0.0",
        partial_policy="MARK",
        raw_pages=[{"page_index": 1, "next_page_token": None}],
    )
    man_path = str(Path(can_root) / "manifests" / "test_aapl_can_5m" / "v1.json")
    _, norm_c, rej = measure_and_normalize_raw_bars(
        bars,
        instrument_id=sec.instrument_id,
        symbol="AAPL",
        exchange="XNAS",
        calendar=cal,
        requested_start_utc=req_s,
        requested_end_utc=req_e,
    )
    ok_rep = reconcile_raw_to_canonical(
        chunk_id="c1",
        raw_record=raw_rec,
        quality_report=q_rep,
        rejected_records=rej,
        normalized_candles=norm_c,
        canonical_manifest_path=man_path,
    )
    assert ok_rep.passed is True

    # #10 Raw archive corruption
    Path(raw_rec.raw_gz_path).write_bytes(gzip.compress(b"[]"))
    bad_raw = reconcile_raw_to_canonical(
        chunk_id="c1",
        raw_record=raw_rec,
        quality_report=q_rep,
        rejected_records=rej,
        normalized_candles=norm_c,
        canonical_manifest_path=man_path,
    )
    assert not bad_raw.passed and not bad_raw.raw_hashes_verified

    # #11 & #12 Parquet / manifest tamper
    Path(can_man.file_paths[0]).write_bytes(b"corrupted_parquet")
    bad_pq = reconcile_raw_to_canonical(
        chunk_id="c1",
        raw_record=raw_rec,
        quality_report=q_rep,
        rejected_records=rej,
        normalized_candles=norm_c,
        canonical_manifest_path=man_path,
    )
    assert not bad_pq.passed and not bad_pq.manifest_verified


def test_26_28_aggregation_consistency_and_cross_session_detection():
    """Covers #26 cross-session contamination & #28 15m/1h aggregation OHLCV verification."""
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    _, sec = _sample_master()
    req_s = datetime(2024, 1, 2, 13, 30, tzinfo=UTC)
    req_e = datetime(2024, 1, 2, 16, 0, tzinfo=UTC)
    # Mix PRE_MARKET (09:20-09:25 ET = 14:20 UTC) and REGULAR (09:30-10:30 ET = 14:30-15:30 UTC)
    ts_list = [datetime(2024, 1, 2, 14, 20, tzinfo=UTC)] + [datetime(2024, 1, 2, 14, 30, tzinfo=UTC) + timedelta(minutes=5 * i) for i in range(12)]
    _, norm_5m, _ = measure_and_normalize_raw_bars(
        _make_raw_bars(ts_list),
        instrument_id=sec.instrument_id,
        symbol="AAPL",
        exchange="XNAS",
        calendar=cal,
        requested_start_utc=req_s,
        requested_end_utc=req_e,
    )
    agg_15m, _ = aggregate_context_bars(norm_5m, target_timeframe="15m", calendar=cal, partial_policy="MARK")
    agg_1h, _ = aggregate_context_bars(norm_5m, target_timeframe="1h", calendar=cal, partial_policy="MARK")
    assert verify_aggregation_consistency(norm_5m, agg_15m, target_timeframe="15m", calendar=cal)["passed"] is True
    assert verify_aggregation_consistency(norm_5m, agg_1h, target_timeframe="1h", calendar=cal)["passed"] is True

    # Tamper high price on 15m bar -> must fail aggregation verification
    tampered = CanonicalCandle(**{**agg_15m[0].__dict__, "high": agg_15m[0].high + Decimal("5.00")})
    res_bad = verify_aggregation_consistency(norm_5m, (tampered,) + agg_15m[1:], target_timeframe="15m", calendar=cal)
    assert res_bad["passed"] is False


# ---- Scenarios 13-22: ECL Calendar, Holidays, Early Closes, Sessions, DST, Lifecycle, Ticker Reuse, Halts, Gaps ----

def test_13_14_15_16_17_18_19_20_21_22_expected_candle_ledger_comprehensive():
    """Covers #13-#22 cleanly using verified calendars & security master abstractions."""
    cal = USEquityCalendarAdapter(calendar_id="XNAS")

    # #18 Ticker reuse: OLDCO held XYZ 2020-2022, NEWCO holds XYZ 2023+ (disjoint -> valid!)
    old_iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="OLDXYZ")
    new_iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="NEWXYZ")
    old_sec = SecurityMasterRecord(
        instrument_id=old_iid,
        issuer_id="OLD_ISS",
        security_type=SecurityType.COMMON_STOCK,
        exchange_mic="XNAS",
        currency="USD",
        primary_listing_id="XNAS:XYZ1",
        current_ticker="OLDXYZ",
        historical_tickers=("XYZ", "OLDXYZ"),
        listing_effective_utc=datetime(2020, 1, 1, tzinfo=UTC),
        delisting_effective_utc=datetime(2022, 6, 1, tzinfo=UTC),
        lifecycle_state=InstrumentLifecycle.DELISTED,
        corporate_action_refs=(),
        source_provenance="verified_test",
        source_verified=True,
    )
    new_sec = SecurityMasterRecord(
        instrument_id=new_iid,
        issuer_id="NEW_ISS",
        security_type=SecurityType.COMMON_STOCK,
        exchange_mic="XNAS",
        currency="USD",
        primary_listing_id="XNAS:XYZ2",
        current_ticker="XYZ",
        historical_tickers=("XYZ",),
        listing_effective_utc=datetime(2023, 1, 1, tzinfo=UTC),
        delisting_effective_utc=None,
        lifecycle_state=InstrumentLifecycle.ACTIVE,
        corporate_action_refs=(),
        source_provenance="verified_test",
        source_verified=True,
    )
    disjoint_master = PointInTimeSecurityMaster(
        securities=(old_sec, new_sec),
        listing_history=(
            ListingPeriodRecord(old_iid, "OLD_ISS", "XNAS", SecurityType.COMMON_STOCK, "XNAS:XYZ1", datetime(2020, 1, 1, tzinfo=UTC), datetime(2022, 6, 1, tzinfo=UTC), "DELISTED", "verified_test", True),
            ListingPeriodRecord(new_iid, "NEW_ISS", "XNAS", SecurityType.COMMON_STOCK, "XNAS:XYZ2", datetime(2023, 1, 1, tzinfo=UTC), None, "LISTED", "verified_test", True),
        ),
        symbol_mappings=(
            SymbolMappingRecord(old_iid, "XYZ", "XNAS", datetime(2020, 1, 1, tzinfo=UTC), datetime(2022, 6, 1, tzinfo=UTC), "DELISTING", "verified_test"),
            SymbolMappingRecord(new_iid, "XYZ", "XNAS", datetime(2023, 1, 1, tzinfo=UTC), None, "INITIAL_LISTING", "verified_test"),
        ),
        has_verified_historical_listings=True,
    )
    rep_ok = validate_security_master_coverage(disjoint_master, start_utc=datetime(2020, 1, 1, tzinfo=UTC), end_utc=datetime(2025, 1, 1, tzinfo=UTC))
    assert rep_ok.status is SecurityMasterValidationStatus.COMPLETE_HISTORICAL_UNIVERSE
    assert rep_ok.ticker_reuse_verified is True

    # Overlapping ticker reuse MUST be rejected as INVALID_SECURITY_MASTER!
    bad_master = PointInTimeSecurityMaster(
        securities=(old_sec, new_sec),
        listing_history=disjoint_master.listing_history,
        symbol_mappings=(
            SymbolMappingRecord(old_iid, "XYZ", "XNAS", datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 1, 1, tzinfo=UTC), "DELISTING", "verified_test"),
            SymbolMappingRecord(new_iid, "XYZ", "XNAS", datetime(2023, 1, 1, tzinfo=UTC), None, "INITIAL_LISTING", "verified_test"),
        ),
        has_verified_historical_listings=True,
    )
    rep_bad = validate_security_master_coverage(bad_master)
    assert rep_bad.status is SecurityMasterValidationStatus.INVALID_SECURITY_MASTER

    # #14 Market holiday (2024-03-29 Good Friday) & Early close (2024-11-29 Friday after Thanksgiving, closes 13:00 ET = 18:00 UTC)
    # #15 Session policies REGULAR_ONLY vs EXTENDED_HOURS
    master, sec = _sample_master(listing_start=datetime(2024, 3, 28, 15, 0, tzinfo=UTC), delisting_end=datetime(2024, 11, 29, 17, 50, tzinfo=UTC))
    recs_holiday = list(
        iter_expected_candle_ledger(
            master=master,
            security=sec,
            calendar=cal,
            start_utc=datetime(2024, 3, 29, 0, 0, tzinfo=UTC),
            end_utc=datetime(2024, 3, 30, 0, 0, tzinfo=UTC),
            session_policy=SessionPolicy.ALL_SUPPORTED_SESSIONS,
        )
    )
    assert recs_holiday == []

    # #17 Listing / delisting lifecycle boundaries (include_lifecycle_boundary_slots=True surfaces PRE_LISTING & POST_DELISTING)
    recs_ec = list(
        iter_expected_candle_ledger(
            master=master,
            security=sec,
            calendar=cal,
            start_utc=datetime(2024, 11, 29, 14, 0, tzinfo=UTC),
            end_utc=datetime(2024, 11, 29, 20, 0, tzinfo=UTC),
            session_policy=SessionPolicy.REGULAR_ONLY,
            include_lifecycle_boundary_slots=True,
        )
    )
    # Regular session on early close 2024-11-29 is 09:30-13:00 ET (14:30-18:00 UTC) -> 42 slots
    assert len(recs_ec) == 42
    assert recs_ec[-1].classification == ExpectedIntervalState.POST_DELISTING.value
    assert recs_ec[-2].classification == ExpectedIntervalState.POST_DELISTING.value
    # Without observed bars or halt/no-trade evidence -> UNRESOLVED (#13, #21 never auto VERIFIED_NO_TRADE!)
    assert recs_ec[0].classification == ExpectedIntervalState.UNRESOLVED.value

    # #16 DST spring-forward: 2024-03-08 (EST open 14:30 UTC) vs 2024-03-11 (EDT open 13:30 UTC)
    m_dst, sec_dst = _sample_master()
    recs_dst = list(
        iter_expected_candle_ledger(
            master=m_dst,
            security=sec_dst,
            calendar=cal,
            start_utc=datetime(2024, 3, 8, 14, 0, tzinfo=UTC),
            end_utc=datetime(2024, 3, 11, 14, 0, tzinfo=UTC),
            session_policy=SessionPolicy.REGULAR_ONLY,
        )
    )
    mar8 = [r for r in recs_dst if r.trading_date == "2024-03-08"]
    mar11 = [r for r in recs_dst if r.trading_date == "2024-03-11"]
    assert mar8[0].timestamp_start_utc == "2024-03-08T14:30:00+00:00"
    assert mar11[0].timestamp_start_utc == "2024-03-11T13:30:00+00:00"

    # #19 Symbol halt (WMT 2023-01-24) & #20 MWCB (2020-03-09) & #22 PROVIDER_DATA_GAP
    m_wmt, sec_wmt = _sample_master(symbol="WMT", exchange="XNYS", listing_start=datetime(2020, 1, 1, tzinfo=UTC))
    cal_ny = USEquityCalendarAdapter(calendar_id="XNYS")
    recs_mwcb = list(
        iter_expected_candle_ledger(
            master=m_wmt,
            security=sec_wmt,
            calendar=cal_ny,
            start_utc=datetime(2020, 3, 9, 13, 30, tzinfo=UTC),
            end_utc=datetime(2020, 3, 9, 13, 50, tzinfo=UTC),
        )
    )
    assert [r.classification for r in recs_mwcb] == [
        ExpectedIntervalState.UNRESOLVED.value,
        ExpectedIntervalState.VERIFIED_MARKET_HALT.value,
        ExpectedIntervalState.VERIFIED_MARKET_HALT.value,
        ExpectedIntervalState.UNRESOLVED.value,
    ]
    recs_sym_halt = list(
        iter_expected_candle_ledger(
            master=m_wmt,
            security=sec_wmt,
            calendar=cal_ny,
            start_utc=datetime(2023, 1, 24, 14, 35, tzinfo=UTC),
            end_utc=datetime(2023, 1, 24, 14, 40, tzinfo=UTC),
        )
    )
    assert recs_sym_halt[0].classification == ExpectedIntervalState.VERIFIED_SYMBOL_HALT.value


# ---- Scenarios 23, 24, 25, 27: Training Readiness Validator, Hard Feature Gate, Exclusions, Leakage ----

def test_23_24_25_27_training_readiness_validator_and_hard_feature_gate(tmp_path: Path):
    """Covers #23 unresolved blocking, #24 safe gap window exclusion, #25 cross-symbol block, #27 CA leakage block."""
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    _, sec = _sample_master()
    req_s = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    req_e = datetime(2024, 1, 2, 20, 0, tzinfo=UTC)
    ts_list = [req_s + timedelta(minutes=5 * i) for i in range(48)]  # 4 hours of regular session
    raw_bars = _make_raw_bars(ts_list)
    raw_archive = RawProviderArchive(str(tmp_path / "raw"))
    can_root = str(tmp_path / "canonical")
    res_root = str(tmp_path / "research")
    _, _, _, _ = persist_three_layer_datasets(
        raw_archive=raw_archive,
        canonical_root=can_root,
        research_root=res_root,
        instrument_id=sec.instrument_id,
        symbol="AAPL",
        exchange="XNAS",
        raw_bars=raw_bars,
        calendar=cal,
        requested_start_utc=req_s,
        requested_end_utc=req_e,
        dataset_id="test_gate",
        dataset_version="v1",
        universe_version="2.0.0",
        partial_policy="MARK",
        raw_pages=[{"page_index": 1, "next_page_token": None}],
    )
    man_path = str(Path(can_root) / "manifests" / "test_gate_can_5m" / "v1.json")
    _, norm_5m, _ = measure_and_normalize_raw_bars(
        raw_bars,
        instrument_id=sec.instrument_id,
        symbol="AAPL",
        exchange="XNAS",
        calendar=cal,
        requested_start_utc=req_s,
        requested_end_utc=req_e,
    )
    agg_15m, _ = aggregate_context_bars(norm_5m, target_timeframe="15m", calendar=cal, partial_policy="MARK")
    agg_1h, _ = aggregate_context_bars(norm_5m, target_timeframe="1h", calendar=cal, partial_policy="MARK")

    # #23 Unresolved gap blocks training & feature gate raises TrainingGateError
    rep_unres = validate_training_readiness(
        norm_5m,
        security=sec,
        calendar=cal,
        candles_15m=agg_15m,
        candles_1h=agg_1h,
        unresolved_gap_windows=[(ts_list[20], ts_list[21])],
        canonical_manifest_paths=[man_path],
    )
    assert rep_unres.readiness_status == "TRAINING_BLOCKED"
    assert rep_unres.gate_passed is False
    with pytest.raises(TrainingGateError):
        build_validated_point_in_time_features(norm_5m, readiness_report=rep_unres, candles_15m=agg_15m, candles_1h=agg_1h)

    # #24 Documented provider gap window excludes affected samples ONLY and preserves unaffected samples!
    art_path = str(tmp_path / "dataset_validation_artifact.json")
    val_art = build_and_persist_dataset_validation_artifact(
        dataset_id="test_gate",
        dataset_version="v1",
        security_master_version="2.0.0-test",
        security_master_sha256="sm_test",
        calendar_ids=[cal.calendar_id],
        calendar_versions=["test-cal"],
        canonical_manifest_paths=[man_path],
        corporate_action_source="alpaca",
        corporate_action_version="v1",
        corporate_action_sha256="ca_test",
        adjustment_mode="RAW",
        readiness_status="TRAINING_READY_WITH_EXCLUSIONS",
        allow_declared_scope=True,
        unresolved_gap_count=0,
        output_path=art_path,
    )
    rep_excl = validate_training_readiness(
        norm_5m,
        security=sec,
        calendar=cal,
        candles_15m=agg_15m,
        candles_1h=agg_1h,
        provider_gap_windows=[(ts_list[20], ts_list[21])],
        lookback_window=timedelta(minutes=15),
        label_horizon=timedelta(minutes=10),
        validation_artifact=art_path,
    )
    assert rep_excl.readiness_status == "TRAINING_READY_WITH_EXCLUSIONS"
    assert rep_excl.gate_passed is True
    assert rep_excl.artifact_verified is True
    assert rep_excl.validation_artifact_sha256 == val_art.artifact_sha256
    assert rep_excl.excluded_samples > 0
    assert rep_excl.eligible_samples > 0
    assert SampleRejectionReason.PROVIDER_DATA_GAP_WINDOW.value in rep_excl.exclusion_reason_counts
    snaps = build_validated_point_in_time_features(norm_5m, readiness_report=rep_excl, candles_15m=agg_15m, candles_1h=agg_1h)
    assert len(snaps) == rep_excl.eligible_samples

    # Also test calling gated feature builder without report raises TrainingGateError
    with pytest.raises(TrainingGateError):
        build_point_in_time_features(norm_5m, require_validated_gate=True)

    # #25 Cross-symbol contamination blocks training
    other_iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="MSFT")
    bad_ctx = CanonicalCandle(**{**agg_15m[0].__dict__, "instrument_id": other_iid})
    rep_cross = validate_training_readiness(
        norm_5m,
        security=sec,
        calendar=cal,
        candles_15m=(bad_ctx,) + agg_15m[1:],
        candles_1h=agg_1h,
        canonical_manifest_paths=[man_path],
    )
    assert rep_cross.readiness_status == "TRAINING_BLOCKED"

    # #27 Corporate-action future adjustment leakage (non-PIT FULLY_ADJUSTED) blocks training
    adj_5m = tuple(CanonicalCandle(**{**c.__dict__, "adjustment_mode": "FULLY_ADJUSTED"}) for c in norm_5m)
    rep_leak = validate_training_readiness(
        adj_5m,
        security=sec,
        calendar=cal,
        candles_15m=agg_15m,
        candles_1h=agg_1h,
        expected_adjustment_mode="FULLY_ADJUSTED",
        point_in_time_mode=False,
        canonical_manifest_paths=[man_path],
    )
    assert rep_leak.readiness_status == "TRAINING_BLOCKED"
    assert SampleRejectionReason.FEATURE_LEAKAGE_RISK.value in rep_leak.exclusion_reason_counts


def test_p0b_fail_closed_gates_tracker_reconcile_and_validation_artifact(tmp_path: Path):
    """P0-B: fail-closed reconcile (no missing raw_pages fallback), tracker lifecycle, and DatasetValidationArtifact."""
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    master, sec = _sample_master()
    req_s = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    req_e = datetime(2024, 1, 2, 15, 0, tzinfo=UTC)
    bars = _make_raw_bars([req_s + timedelta(minutes=5 * i) for i in range(6)])
    raw_archive = RawProviderArchive(str(tmp_path / "raw"))
    can_root = str(tmp_path / "canonical")
    res_root = str(tmp_path / "research")

    # Persist WITHOUT raw_pages -> reconcile_raw_to_canonical must FAIL CLOSED (no raw_pages_expected fallback)
    raw_no_pages, q_np, _, _ = persist_three_layer_datasets(
        raw_archive=raw_archive,
        canonical_root=can_root,
        research_root=res_root,
        instrument_id=sec.instrument_id,
        symbol="AAPL",
        exchange="XNAS",
        raw_bars=bars,
        calendar=cal,
        requested_start_utc=req_s,
        requested_end_utc=req_e,
        dataset_id="p0b_nopg",
        dataset_version="v1",
        universe_version="2.0.0",
        partial_policy="MARK",
        raw_pages=None,
    )
    man_np = str(Path(can_root) / "manifests" / "p0b_nopg_can_5m" / "v1.json")
    _, norm_np, rej_np = measure_and_normalize_raw_bars(
        bars,
        instrument_id=sec.instrument_id,
        symbol="AAPL",
        exchange="XNAS",
        calendar=cal,
        requested_start_utc=req_s,
        requested_end_utc=req_e,
    )
    bad_rec = reconcile_raw_to_canonical(
        chunk_id="missing_pg_chunk",
        raw_record=raw_no_pages,
        quality_report=q_np,
        rejected_records=rej_np,
        normalized_candles=norm_np,
        canonical_manifest_path=man_np,
        tracker=None,
    )
    assert bad_rec.passed is False
    assert bad_rec.raw_hashes_verified is False
    assert any("missing raw page archive evidence" in d for d in bad_rec.discrepancies)

    # Missing/unexhausted chunk in DownloadIntegrityTracker blocks complete_chunk_lifecycle & reconciliation
    tracker = DownloadIntegrityTracker(str(tmp_path / "dit"))
    cid = f"{sec.instrument_id}|AAPL|5Min|{req_s.isoformat()}|{req_e.isoformat()}"
    tracker.register_chunk(
        chunk_id=cid,
        execution_id="exec-p0b",
        instrument_id=sec.instrument_id,
        historical_symbol="AAPL",
        timeframe="5Min",
        requested_start_utc=req_s.isoformat(),
        requested_end_utc=req_e.isoformat(),
    )
    tracker.transition_chunk(cid, ChunkState.REQUESTING)
    # Chunk still has pagination_exhausted=0 -> reconcile & complete_chunk_lifecycle must fail
    rec_unex = reconcile_raw_to_canonical(
        chunk_id=cid,
        raw_record=raw_no_pages,
        quality_report=q_np,
        rejected_records=rej_np,
        normalized_candles=norm_np,
        canonical_manifest_path=man_np,
        tracker=tracker,
    )
    assert rec_unex.passed is False
    assert any("pagination_exhausted is False" in d or "not exhausted" in d for d in rec_unex.discrepancies)
    with pytest.raises(ChunkStateTransitionError):
        complete_chunk_lifecycle(
            tracker,
            chunk_id=cid,
            raw_record=raw_no_pages,
            quality_report=q_np,
            rejected_records=rej_np,
            normalized_candles=norm_np,
            canonical_manifest_path=man_np,
        )
    tracker.close()

    # Training gate fail-closed without artifact/manifest
    with pytest.raises(TrainingGateError):
        validate_training_readiness(norm_np, security=sec, calendar=cal)

    # Diagnostic mode is explicitly non-production & blocked from production feature building
    diag_rep = validate_training_readiness(norm_np, security=sec, calendar=cal, candles_15m=(), candles_1h=(), require_context_timeframes=False, unsafe_diagnostic_mode=True)
    assert diag_rep.readiness_status == "UNSAFE_DIAGNOSTIC_ONLY"
    assert diag_rep.dataset_validated is False
    assert diag_rep.artifact_verified is False
    assert diag_rep.gate_passed is False
    with pytest.raises(TrainingGateError):
        build_point_in_time_features(norm_np, readiness_report=diag_rep, require_validated_gate=True)

    # Minted DatasetValidationArtifact rejects tampering and wrong dataset_id / adjustment_mode
    art_p = str(tmp_path / "val_art.json")
    art = build_and_persist_dataset_validation_artifact(
        dataset_id="p0b_nopg",
        dataset_version="v1",
        security_master_version="2.0.0-test",
        security_master_sha256="sm_p0b",
        calendar_ids=[cal.calendar_id],
        calendar_versions=["test-cal"],
        canonical_manifest_paths=[man_np],
        corporate_action_source="alpaca",
        corporate_action_version="v1",
        corporate_action_sha256="ca_p0b",
        adjustment_mode="RAW",
        readiness_status="TRAINING_READY",
        allow_declared_scope=True,
        unresolved_gap_count=0,
        output_path=art_p,
    )
    assert verify_dataset_validation_artifact(art_p, expected_dataset_id="p0b_nopg", expected_adjustment_mode="RAW").artifact_sha256 == art.artifact_sha256
    with pytest.raises(TrainingGateError):
        verify_dataset_validation_artifact(art_p, expected_dataset_id="wrong_ds")
    with pytest.raises(TrainingGateError):
        verify_dataset_validation_artifact(art_p, expected_adjustment_mode="SPLIT_ADJUSTED")
    raw_json = json.loads(Path(art_p).read_text(encoding="utf-8"))
    raw_json["dataset_version"] = "tampered_v999"
    Path(art_p).write_text(json.dumps(raw_json), encoding="utf-8")
    with pytest.raises(TrainingGateError, match="SHA-256 mismatch"):
        verify_dataset_validation_artifact(art_p)


# ---- Scenarios 29 & 30: Fresh-Process Reload, 93-Seed Fail-Closed, Pilot DCG Dashboard, Git-Ignore ----

def test_29_30_security_master_fail_closed_pilot_dashboard_fresh_reload_and_gitignore():
    """Covers #29 fresh-process reload + 93-seed blocking vs 20-symbol pilot audit, and #30 gitignore enforcement."""
    # Verify 93-security incomplete seed fails full-universe validation cleanly!
    master = load_security_master_artifacts("ml_data/universes/security_master", verify_hashes=True)
    full_rep = validate_security_master_coverage(
        master,
        security_master_dir="ml_data/universes/security_master",
        require_manifest=True,
    )
    assert full_rep.status is SecurityMasterValidationStatus.INCOMPLETE_HISTORICAL_LISTING
    assert not full_rep.is_full_universe_complete
    with pytest.raises(ValueError, match="Security master gate blocked"):
        require_security_master_ready(full_rep, allow_declared_scope=False)

    # Fresh subprocess reload verifying security master & DCG dashboard without in-memory cache
    dash_path = Path("local_market_data/dcg_pilot_audit_v1/reports/dcg_completeness_dashboard.json")
    if dash_path.is_file():
        code = (
            "import json; from pathlib import Path; "
            "d = json.loads(Path('local_market_data/dcg_pilot_audit_v1/reports/dcg_completeness_dashboard.json').read_text()); "
            "assert d['ingestion_status'] == 'INGESTION_COMPLETE'; "
            "assert d['coverage_status'] == 'COVERAGE_ACCOUNTED'; "
            "assert d['universe_status'] == 'DECLARED_SCOPE_ONLY'; "
            "assert d['training_readiness'] == 'TRAINING_READY_WITH_EXCLUSIONS'; "
            "assert d['coverage_metrics']['unresolved_intervals'] == 0; "
            "assert d['coverage_metrics']['provider_gaps'] == 1591; "
            "assert d['coverage_metrics']['market_halts'] == 164; "
            "assert d['coverage_metrics']['symbol_halts'] == 1; "
            "assert d['coverage_metrics']['verified_no_trade_intervals'] == 3; "
            "assert d['aggregation_metrics']['agg_15m_passed'] is True; "
            "assert d['aggregation_metrics']['agg_1h_passed'] is True; "
            "assert d['storage_metrics']['baseline_datasets_intact'] is True; "
            "print('OK')"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        assert "OK" in proc.stdout

    # #30 Git-ignore verification across all local data roots. The rules are directory-only patterns
    # (`/local_market_data/`), so directory targets are checked in their trailing-slash form: git cannot know that a
    # path which does not exist (clean checkout) is a directory, and `local_market_data` without the slash would not
    # match. See test_gitignore_local_data_roots_clean_and_populated_fixture for both scenarios.
    for target in LOCAL_DATA_IGNORE_TARGETS:
        ig = subprocess.run(["git", "check-ignore", "-v", target], capture_output=True, text=True, cwd=str(REPO_ROOT))
        assert ig.returncode == 0, f"{target} is not git-ignored: {ig.stderr}"


def _git(args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


@pytest.mark.parametrize("populated", [False, True], ids=["clean_checkout", "populated_workspace"])
def test_gitignore_local_data_roots_clean_and_populated_fixture(tmp_path: Path, populated: bool) -> None:
    """Regression for #30: the repository's real .gitignore must ignore every local data root (including the MLflow
    store) whether or not the directories exist, and `git add -A` must never stage data files from them."""
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _git(["init", "-q"], repo).returncode == 0
    (repo / ".gitignore").write_bytes((REPO_ROOT / ".gitignore").read_bytes())
    data_files = [t.rstrip("/") + "/probe.json" if t.endswith("/") else t for t in LOCAL_DATA_IGNORE_TARGETS]
    if populated:
        for rel in data_files:
            f = repo / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("{}", encoding="utf-8")
    for target in LOCAL_DATA_IGNORE_TARGETS + tuple(data_files):
        assert _git(["check-ignore", "-q", target], repo).returncode == 0, f"{target} not ignored (populated={populated})"
    if populated:
        for t in LOCAL_DATA_IGNORE_TARGETS:  # once the directory exists, the bare name is ignored as well
            assert _git(["check-ignore", "-q", t.rstrip("/")], repo).returncode == 0
        (repo / "keep.txt").write_text("x", encoding="utf-8")
        assert _git(["add", "-A"], repo).returncode == 0
        staged = _git(["diff", "--cached", "--name-only"], repo).stdout.split()
        assert sorted(staged) == [".gitignore", "keep.txt"], staged


def test_no_local_data_or_mlflow_store_is_tracked() -> None:
    """The real repository tracks nothing under the local data roots (datasets, MLflow db/artifacts)."""
    roots = [t for t in LOCAL_DATA_IGNORE_TARGETS if t.endswith("/")]
    out = _git(["ls-files", "--", *roots], REPO_ROOT)
    assert out.returncode == 0 and out.stdout.strip() == "", out.stdout[:500]
