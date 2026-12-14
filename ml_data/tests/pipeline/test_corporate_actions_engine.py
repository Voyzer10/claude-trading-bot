"""Comprehensive unit & integration tests for the Phase 1 Priority 2 Corporate Actions Engine."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.features.builder import build_point_in_time_features
from ml_data.pipeline.corporate_actions import (
    AdjustmentMode,
    CorporateActionCoverageEvidence,
    CorporateActionEvent,
    CorporateActionType,
    apply_corporate_actions,
)
from ml_data.pipeline.corporate_actions_ingestion import (
    AlpacaCorporateActionsIngestor,
    normalize_alpaca_corporate_actions,
)
from ml_data.pipeline.storage_layers import aggregate_context_bars
from ml_data.storage.canonical_schema import CanonicalCandle
from ml_data.universes.security_master import (
    InstrumentLifecycle,
    ListingPeriodRecord,
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SecurityType,
    SymbolMappingRecord,
)
from ml_data.us.client import AlpacaDataClient, AlpacaHTTPResponse

UTC = timezone.utc


def _candle(
    iid: str,
    symbol: str,
    ts_start: datetime,
    price: str,
    vol: str = "1000",
    *,
    session: str = "REGULAR",
    exchange: str = "XNAS",
    adj_mode: str = "RAW",
) -> CanonicalCandle:
    p = Decimal(price)
    t_date = (ts_start - timedelta(hours=5)).date()
    ts_end = ts_start + timedelta(minutes=5)
    return CanonicalCandle(
        instrument_id=iid,
        market="US",
        asset_class="EQUITY",
        segment="CASH",
        exchange=exchange,
        provider="alpaca",
        provider_symbol=symbol,
        provider_instrument_id=symbol,
        timestamp_start_utc=ts_start,
        timestamp_end_utc=ts_end,
        event_time_utc=ts_start,
        received_at_utc=ts_end,
        timeframe="5m",
        trading_date=t_date,
        trading_session=session,
        session_id=f"{exchange}_{t_date.isoformat()}",
        calendar_id=exchange,
        calendar_version="2026.1",
        open=p,
        high=p * Decimal("1.01"),
        low=p * Decimal("0.99"),
        close=p,
        volume=Decimal(vol),
        provider_feed="sip",
        source_snapshot_id="snap_test",
        source_record_id=f"{symbol}_{ts_start.isoformat()}",
        dataset_version="v1",
        adjustment_mode=adj_mode,
        retrieval_run_id="run_test",
        quality_status="VALID",
        quality_flags=(),
    )


def _mini_master() -> PointInTimeSecurityMaster:
    t0 = datetime(2019, 1, 1, 0, 0, tzinfo=UTC)
    specs = [
        ("US:EQUITY:XNAS:NVDA", "NVDA", "XNAS"),
        ("US:EQUITY:XNAS:COST", "COST", "XNAS"),
        ("US:EQUITY:XNYS:XOM", "XOM", "XNYS"),
        ("US:EQUITY:XNYS:JNJ", "JNJ", "XNYS"),
        ("US:EQUITY:XNAS:META", "META", "XNAS"),
    ]
    secs = []
    listings = []
    mappings = []
    for iid, sym, ex in specs:
        hist = ("FB", "META") if sym == "META" else (sym,)
        secs.append(
            SecurityMasterRecord(
                instrument_id=iid,
                issuer_id=f"ISS_{sym}",
                security_type=SecurityType.COMMON_STOCK,
                exchange_mic=ex,
                currency="USD",
                primary_listing_id=iid,
                current_ticker=sym,
                historical_tickers=hist,
                listing_effective_utc=t0,
                delisting_effective_utc=None,
                lifecycle_state=InstrumentLifecycle.ACTIVE,
                corporate_action_refs=(),
                source_provenance="test",
                source_verified=True,
            )
        )
        listings.append(
            ListingPeriodRecord(
                instrument_id=iid,
                issuer_id=f"ISS_{sym}",
                exchange_mic=ex,
                security_type=SecurityType.COMMON_STOCK,
                primary_listing_id=iid,
                effective_start_utc=t0,
                effective_end_utc=None,
                listing_status="LISTED",
                source_provenance="test",
                source_verified=True,
            )
        )
        if sym == "META":
            t_chg = datetime(2022, 6, 9, 8, 0, tzinfo=UTC)
            mappings.append(SymbolMappingRecord(iid, "FB", ex, t0, t_chg, "INITIAL_LISTING", "test"))
            mappings.append(SymbolMappingRecord(iid, "META", ex, t_chg, None, "TICKER_CHANGE", "test"))
        else:
            mappings.append(SymbolMappingRecord(iid, sym, ex, t0, None, "INITIAL_LISTING", "test"))
    return PointInTimeSecurityMaster(
        securities=secs,
        listing_history=listings,
        symbol_mappings=mappings,
        universe_version="test_2.0",
        has_verified_historical_listings=True,
    )


def test_forward_reverse_and_sequential_splits() -> None:
    iid = "US:EQUITY:XNAS:NVDA"
    c1 = _candle(iid, "NVDA", datetime(2021, 7, 19, 19, 55, tzinfo=UTC), "800", "100")
    c2 = _candle(iid, "NVDA", datetime(2024, 6, 7, 19, 55, tzinfo=UTC), "1200", "200")
    c3 = _candle(iid, "NVDA", datetime(2024, 6, 10, 13, 30, tzinfo=UTC), "120", "2000")

    s1 = CorporateActionEvent(
        "nvda-4-1", iid, CorporateActionType.FORWARD_SPLIT,
        datetime(2021, 7, 20, 8, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca", ratio=Decimal("4"),
    )
    s2 = CorporateActionEvent(
        "nvda-10-1", iid, CorporateActionType.FORWARD_SPLIT,
        datetime(2024, 6, 10, 8, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca", ratio=Decimal("10"),
    )
    rev = CorporateActionEvent(
        "rev-1-5", iid, CorporateActionType.REVERSE_SPLIT,
        datetime(2020, 1, 2, 9, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca", ratio=Decimal("0.2"),
    )
    res = apply_corporate_actions(
        [c1, c2, c3], [rev, s1, s2],
        adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
        as_of_utc=datetime(2026, 1, 1, tzinfo=UTC),
        has_complete_event_coverage=True,
    )
    assert res.candles[0].close == Decimal("20")  # 800 / (4 * 10)
    assert res.candles[0].volume == Decimal("4000")  # 100 * 40
    assert res.candles[1].close == Decimal("120")  # 1200 / 10
    assert res.candles[1].volume == Decimal("2000")
    assert res.candles[2].close == Decimal("120")
    assert res.unexplained_jump_flags == ()

    # Explicit reverse split check (10-for-1 reverse -> ratio=0.1 -> price x10, vol /10)
    c_pre_rev = _candle(iid, "NVDA", datetime(2020, 1, 1, 14, 30, tzinfo=UTC), "5", "1000")
    res_rev = apply_corporate_actions(
        [c_pre_rev], [rev],
        adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
        as_of_utc=datetime(2021, 1, 1, tzinfo=UTC),
        has_complete_event_coverage=True,
    )
    assert res_rev.candles[0].close == Decimal("25")
    assert res_rev.candles[0].volume == Decimal("200")


def test_ordinary_special_dividends_stock_dividend_and_regular_close_preference() -> None:
    iid = "US:EQUITY:XNAS:COST"
    c_reg = _candle(iid, "COST", datetime(2026, 11, 23, 20, 55, tzinfo=UTC), "1000", "50", session="REGULAR")
    # Post-market spike should NOT be picked as reference close when REGULAR session close exists
    c_post = _candle(iid, "COST", datetime(2026, 11, 23, 23, 55, tzinfo=UTC), "1200", "5", session="POST_MARKET")
    c_ex = _candle(iid, "COST", datetime(2026, 11, 24, 14, 30, tzinfo=UTC), "970", "50", session="REGULAR")

    d_ord = CorporateActionEvent(
        "div-ord", iid, CorporateActionType.CASH_DIVIDEND,
        datetime(2026, 11, 24, 9, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca",
        cash_amount=Decimal("10"), ex_date="2026-11-24", process_date="2026-11-24",
    )
    d_spec = CorporateActionEvent(
        "div-spec", iid, CorporateActionType.CASH_DIVIDEND,
        datetime(2026, 11, 24, 9, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca",
        cash_amount=Decimal("20"), is_special=True, ex_date="2026-11-24", process_date="2026-12-04",
    )
    # Same ex-date telescoping check: (1000 - 10)/1000 * (990 - 20)/990 == 970/1000 == 0.97
    res = apply_corporate_actions(
        [c_reg, c_post, c_ex], [d_ord, d_spec],
        adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED,
        as_of_utc=datetime(2026, 11, 27, 23, 59, 59, tzinfo=UTC),
        has_complete_event_coverage=True,
    )
    assert res.candles[0].close == Decimal("970")
    assert res.candles[2].close == Decimal("970")

    # Stock dividend (10% -> ratio = 1.1)
    sd = CorporateActionEvent(
        "sd-10pct", iid, CorporateActionType.STOCK_DIVIDEND,
        datetime(2026, 11, 24, 9, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca",
        stock_dividend_rate=Decimal("0.10"),
    )
    res_sd = apply_corporate_actions(
        [c_reg], [sd],
        adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
        as_of_utc=datetime(2026, 11, 27, 23, 59, 59, tzinfo=UTC),
        has_complete_event_coverage=True,
    )
    assert res_sd.candles[0].close * Decimal("1.10") == Decimal("1000")
    assert res_sd.candles[0].volume == Decimal("55")


def test_spinoff_resolved_vs_unresolved_blocks_fully_adjusted() -> None:
    iid = "US:EQUITY:XNAS:COST"
    c1 = _candle(iid, "COST", datetime(2025, 1, 2, 14, 30, tzinfo=UTC), "100")

    sp_ok = CorporateActionEvent(
        "spin-ok", iid, CorporateActionType.SPIN_OFF,
        datetime(2025, 2, 1, 9, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca", ratio=Decimal("1.25"),
    )
    res_ok = apply_corporate_actions(
        [c1], [sp_ok],
        adjustment_mode=AdjustmentMode.FULLY_ADJUSTED,
        as_of_utc=datetime(2025, 3, 1, tzinfo=UTC),
        has_complete_event_coverage=True,
    )
    assert res_ok.candles[0].close == Decimal("80")

    sp_bad = CorporateActionEvent(
        "spin-unres", iid, CorporateActionType.SPIN_OFF,
        datetime(2025, 2, 1, 9, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca", ratio=None,
    )
    with pytest.raises(ValueError, match="unresolved valuation"):
        apply_corporate_actions(
            [c1], [sp_bad],
            adjustment_mode=AdjustmentMode.FULLY_ADJUSTED,
            as_of_utc=datetime(2025, 3, 1, tzinfo=UTC),
            has_complete_event_coverage=True,
        )

    # SPLIT_AND_DIVIDEND_ADJUSTED preserves unresolved tracking instead of failing silently
    res_partial = apply_corporate_actions(
        [c1], [sp_bad],
        adjustment_mode=AdjustmentMode.SPLIT_AND_DIVIDEND_ADJUSTED,
        as_of_utc=datetime(2025, 3, 1, tzinfo=UTC),
        has_complete_event_coverage=True,
    )
    assert res_partial.unresolved_action_ids == ("spin-unres",)
    assert res_partial.candles[0].close == Decimal("100")


def test_lifecycle_unverified_double_adjustment_and_raw_immutability() -> None:
    iid = "US:EQUITY:XNAS:NVDA"
    c1 = _candle(iid, "NVDA", datetime(2024, 6, 7, 14, 30, tzinfo=UTC), "1000")
    s_cancel = CorporateActionEvent(
        "s-cancel", iid, CorporateActionType.FORWARD_SPLIT,
        datetime(2024, 6, 10, 8, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca",
        ratio=Decimal("10"), event_status="CANCELLED",
    )
    s_prelim = CorporateActionEvent(
        "s-prelim", iid, CorporateActionType.FORWARD_SPLIT,
        datetime(2024, 6, 10, 8, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca",
        ratio=Decimal("10"), event_status="PRELIMINARY",
    )
    res_skip = apply_corporate_actions(
        [c1], [s_cancel, s_prelim],
        adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
        as_of_utc=datetime(2024, 7, 1, tzinfo=UTC),
        has_complete_event_coverage=True,
    )
    assert res_skip.candles[0].close == Decimal("1000")
    assert set(res_skip.skipped_action_ids) == {"s-cancel", "s-prelim"}

    # Anti-double-adjustment
    with pytest.raises(ValueError, match="double adjustment"):
        apply_corporate_actions(
            res_skip.candles, [s_cancel],
            adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
            as_of_utc=datetime(2024, 7, 1, tzinfo=UTC),
            has_complete_event_coverage=True,
        )

    # Unverified event must raise
    unv = CorporateActionEvent(
        "s-unv", iid, CorporateActionType.FORWARD_SPLIT,
        datetime(2024, 6, 10, 8, 0, tzinfo=UTC), verification_status="UNVERIFIED", source="alpaca", ratio=Decimal("10"),
    )
    with pytest.raises(ValueError, match="unverified"):
        apply_corporate_actions(
            [c1], [unv],
            adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
            as_of_utc=datetime(2024, 7, 1, tzinfo=UTC),
            has_complete_event_coverage=True,
        )


def test_normalization_dedup_revisions_ticker_change_and_acquirer_merger_segregation() -> None:
    master = _mini_master()
    raw_bundle = {
        "corporate_actions": {
            "cash_dividends": [
                {"id": "d1", "symbol": "JNJ", "cusip": "478160104", "ex_date": "2024-08-27", "process_date": "2024-08-27", "rate": "1.24", "special": False, "foreign": False, "unknown_flag": "abc"},
                # Exact duplicate -> deduplicated
                {"id": "d1", "symbol": "JNJ", "cusip": "478160104", "ex_date": "2024-08-27", "process_date": "2024-08-27", "rate": "1.24", "special": False, "foreign": False, "unknown_flag": "abc"},
                # Revision -> recorded explicitly
                {"id": "d2", "symbol": "JNJ", "cusip": "478160104", "ex_date": "2025-08-26", "process_date": "2025-08-26", "rate": "1.30"},
                {"id": "d2", "symbol": "JNJ", "cusip": "478160104", "ex_date": "2025-08-26", "process_date": "2025-08-26", "rate": "1.32"},
                # Out of pilot window -> segregated
                {"id": "d_old", "symbol": "JNJ", "cusip": "478160104", "ex_date": "2019-11-22", "process_date": "2019-11-22", "rate": "0.95"},
            ],
            "cash_mergers": [
                # Pilot symbol (JNJ) is ACQUIRER; ITCI is external acquiree -> must NOT adjust JNJ!
                {"id": "m1", "acquirer_symbol": "JNJ", "acquirer_cusip": "478160104", "acquiree_symbol": "ITCI", "acquiree_cusip": "46116X101", "rate": "132", "effective_date": "2025-04-02", "process_date": "2025-04-02"},
            ],
            "name_changes": [
                {"id": "nc1", "old_symbol": "XOM", "old_cusip": "30231G102", "new_symbol": "XOM", "new_cusip": "30233Q108", "process_date": "2026-07-02"},
            ],
            "forward_splits": [
                {"id": "bad_date", "symbol": "NVDA", "old_rate": "1", "new_rate": "4"},
            ],
        }
    }
    norm = normalize_alpaca_corporate_actions(
        raw_bundle=raw_bundle,
        raw_payload_sha256="abc123",
        execution_id="exec_1",
        security_master=master,
        pilot_symbols=("NVDA", "COST", "XOM", "JNJ", "META"),
    )
    assert len(norm["duplicate_records"]) == 1
    assert len(norm["revision_records"]) == 1
    assert "unknown_flag" in norm["unknown_fields_by_group"]["cash_dividends"]
    assert len(norm["out_of_window_events"]) == 1
    classes = {e["classification"] for e in norm["external_or_unresolved"]}
    assert "MERGER_ACQUIRER_ROLE_NON_ADJUSTING" in classes
    assert "MISSING_EFFECTIVE_DATE" in classes
    assert norm["cusip_audit"]["US:EQUITY:XNYS:XOM"]["consistent_single_cusip_or_explained_name_change"] is True
    assert all(ev.action_type is not CorporateActionType.CASH_MERGER for ev in norm["events"])


def test_pit_no_leakage_cost_and_nvda_features() -> None:
    cost_iid = "US:EQUITY:XNAS:COST"
    bars = [
        _candle(cost_iid, "COST", datetime(2026, 11, 23, 14, 30, tzinfo=UTC) + timedelta(minutes=5 * i), str(1000 + i), "100")
        for i in range(10)
    ]
    bars.append(_candle(cost_iid, "COST", datetime(2026, 11, 24, 14, 30, tzinfo=UTC), "970", "100"))

    # Future ex-date (2026-11-24) with late process_date (2026-12-04) and NO declaration_date
    div_future = CorporateActionEvent(
        "cost-30", cost_iid, CorporateActionType.CASH_DIVIDEND,
        datetime(2026, 11, 24, 9, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca",
        cash_amount=Decimal("30"), is_special=True, ex_date="2026-11-24", process_date="2026-12-04",
    )
    # 1. Evaluated at T = 2026-11-23T20:00Z BEFORE ex_date: zero leakage
    t_pre = datetime(2026, 11, 23, 20, 0, tzinfo=UTC)
    pre_bars = [c for c in bars if c.timestamp_end_utc <= t_pre]
    cov_pre = CorporateActionCoverageEvidence("cov_pre", "alpaca", t_pre, (cost_iid,), 1, True)
    res_with_future = apply_corporate_actions(
        pre_bars, [div_future], adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED,
        as_of_utc=t_pre, coverage_evidence=cov_pre, pit_availability_mode="POINT_IN_TIME",
    )
    res_without_future = apply_corporate_actions(
        pre_bars, [], adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED,
        as_of_utc=t_pre, has_complete_event_coverage=True, pit_availability_mode="POINT_IN_TIME",
    )
    f_with = build_point_in_time_features(res_with_future.candles, as_of_utc=t_pre, unsafe_diagnostic_bypass=True)
    f_without = build_point_in_time_features(res_without_future.candles, as_of_utc=t_pre, unsafe_diagnostic_bypass=True)
    assert [x.content_sha256 for x in f_with] == [x.content_sha256 for x in f_without]

    # 2. Evaluated at 2026-11-27T23:59Z BEFORE process_date 2026-12-04:
    # POINT_IN_TIME refuses to observe unprocessed dividend without declaration_date; RESEARCH applies it
    t_mid = datetime(2026, 11, 27, 23, 59, 59, tzinfo=UTC)
    cov_mid = CorporateActionCoverageEvidence("cov_mid", "alpaca", t_mid, (cost_iid,), 1, True)
    res_pit = apply_corporate_actions(
        bars, [div_future], adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED,
        as_of_utc=t_mid, coverage_evidence=cov_mid, pit_availability_mode="POINT_IN_TIME",
    )
    res_res = apply_corporate_actions(
        bars, [div_future], adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED,
        as_of_utc=t_mid, coverage_evidence=cov_mid, pit_availability_mode="RESEARCH",
    )
    assert res_pit.applied_action_ids == ()
    assert res_res.applied_action_ids == ("cost-30",)


def test_deterministic_rebuild_and_session_isolated_aggregation() -> None:
    iid = "US:EQUITY:XNAS:NVDA"
    cal = USEquityCalendarAdapter(calendar_id="XNYS")
    # Build one full trading day (premarket + regular open hour) cleanly before a 10:1 split
    day_bars = [
        _candle(iid, "NVDA", datetime(2024, 6, 7, 13, 30, tzinfo=UTC) + timedelta(minutes=5 * i), "1000", "10", session="REGULAR")
        for i in range(12)
    ]
    pre_bar = _candle(iid, "NVDA", datetime(2024, 6, 7, 12, 30, tzinfo=UTC), "1000", "10", session="PRE_MARKET")
    split = CorporateActionEvent(
        "s1", iid, CorporateActionType.FORWARD_SPLIT,
        datetime(2024, 6, 10, 8, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca", ratio=Decimal("10"),
    )
    r1 = apply_corporate_actions(
        [pre_bar] + day_bars, [split], adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
        as_of_utc=datetime(2024, 7, 1, tzinfo=UTC), has_complete_event_coverage=True,
    )
    r2 = apply_corporate_actions(
        [pre_bar] + day_bars, [split], adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
        as_of_utc=datetime(2024, 7, 1, tzinfo=UTC), has_complete_event_coverage=True,
    )
    assert r1.result_sha256 == r2.result_sha256

    c15, agg15 = aggregate_context_bars(r1.candles, target_timeframe="15m", calendar=cal, partial_policy="MARK")
    c1h, agg1h = aggregate_context_bars(r1.candles, target_timeframe="1h", calendar=cal, partial_policy="MARK")
    assert len(c15) >= 4
    assert len(c1h) == 2  # PRE_MARKET bar and REGULAR 09:30-10:30 bar remain strictly isolated!
    assert {c.trading_session for c in c1h} == {"PRE_MARKET", "REGULAR"}
    assert all(c.close == Decimal("100") for c in c1h)
    assert agg15.aggregation_sha256 and agg1h.aggregation_sha256


def test_ingestor_pagination_and_checkpoint_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALPACA_KEY_ID", "test_key_never_logged")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test_secret_never_logged")
    calls = {"n": 0}

    def fake_transport(method: str, url: str, headers: dict, params: dict | None, timeout_s: float) -> AlpacaHTTPResponse:
        calls["n"] += 1
        token = (params or {}).get("page_token")
        if token is None:
            return AlpacaHTTPResponse(
                200,
                {"corporate_actions": {"forward_splits": [{"id": "s1", "symbol": "NVDA"}]}, "next_page_token": "tok2"},
                {"X-RateLimit-Remaining": "199", "X-Request-ID": "req1"},
            )
        return AlpacaHTTPResponse(
            200,
            {"corporate_actions": {"cash_dividends": [{"id": "d1", "symbol": "COST", "rate": "30"}]}, "next_page_token": None},
            {"X-RateLimit-Remaining": "198", "X-Request-ID": "req2"},
        )

    client = AlpacaDataClient(transport=fake_transport, approved_sandbox_hosts=("data.alpaca.markets",))
    ing = AlpacaCorporateActionsIngestor(client=client, output_dir=tmp_path)
    meta = ing.fetch_and_archive(symbols=("NVDA", "COST"), start_date="2020-01-01", end_date="2026-12-31")
    assert meta["pages_fetched"] == 2
    assert meta["pagination_complete"] is True
    assert meta["total_raw_events"] == 2
    assert Path(meta["raw_bundle_gz_path"]).is_file()

    # Re-run with resume=True must use completed checkpoint and issue 0 extra HTTP requests
    meta2 = ing.fetch_and_archive(symbols=("NVDA", "COST"), start_date="2020-01-01", end_date="2026-12-31", resume=True)
    assert calls["n"] == 2
    assert meta2["resumed_from_checkpoint"] is True
    assert "test_secret_never_logged" not in Path(meta2["meta_path"]).read_text(encoding="utf-8")


def test_cash_dividend_at_or_before_first_bar_adjusts_nothing_and_is_reported() -> None:
    """Final55 AXP: ex-date 2020-01-02 == first session in range. No bar precedes it, so it must be reported as
    no-prior-bar (never given a fabricated factor) and leave every bar unchanged; a later dividend still applies."""
    iid = "US:EQUITY:XNYS:AXP"
    b1 = _candle(iid, "AXP", datetime(2020, 1, 2, 14, 30, tzinfo=UTC), "100", exchange="XNYS")
    b2 = _candle(iid, "AXP", datetime(2020, 1, 3, 14, 30, tzinfo=UTC), "100", exchange="XNYS")
    b3 = _candle(iid, "AXP", datetime(2020, 1, 6, 14, 30, tzinfo=UTC), "99", exchange="XNYS")
    first = CorporateActionEvent(
        "div-first", iid, CorporateActionType.CASH_DIVIDEND,
        datetime(2020, 1, 2, 9, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca",
        cash_amount=Decimal("0.43"), ex_date="2020-01-02", process_date="2020-01-02",
    )
    later = CorporateActionEvent(
        "div-later", iid, CorporateActionType.CASH_DIVIDEND,
        datetime(2020, 1, 6, 9, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca",
        cash_amount=Decimal("1"), ex_date="2020-01-06", process_date="2020-01-06",
    )
    res = apply_corporate_actions(
        [b1, b2, b3], [first, later], adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED,
        as_of_utc=datetime(2020, 1, 10, tzinfo=UTC), has_complete_event_coverage=True,
    )
    assert res.no_prior_bar_action_ids == ("div-first",)
    assert "div-first" not in res.applied_action_ids and "div-later" in res.applied_action_ids
    assert [a.action_id for a in res.adjustments] == ["div-later"]
    assert res.candles[0].close == Decimal("99") and res.candles[1].close == Decimal("99")  # 100 * (1 - 1/100)
    assert res.candles[2].close == Decimal("99")
    # an instrument with no bars at all still fails loudly
    other = CorporateActionEvent(
        "div-orphan", "US:EQUITY:XNYS:NONE", CorporateActionType.CASH_DIVIDEND,
        datetime(2020, 1, 6, 9, 0, tzinfo=UTC), verification_status="VERIFIED", source="alpaca",
        cash_amount=Decimal("1"), ex_date="2020-01-06", process_date="2020-01-06",
    )
    with pytest.raises(ValueError, match="Missing verified reference price"):
        apply_corporate_actions(
            [b1], [other], adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED,
            as_of_utc=datetime(2020, 1, 10, tzinfo=UTC), has_complete_event_coverage=True,
        )
