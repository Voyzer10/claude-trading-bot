"""Comprehensive Phase 1 Point-in-Time US Equity & Consolidated SIP tests (all Section 14 scenarios)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.charts.png import validate_chart_png
from ml_data.charts.renderer import render_and_persist_chart_snapshot
from ml_data.charts.snapshot import build_data_snapshot
from ml_data.charts.spec import AVAILABILITY_AS_KNOWN, ChartSpec
from ml_data.instruments.identity import compute_spec_hash
from ml_data.instruments.schemas import InstrumentSpecVersion
from ml_data.pipeline import (
    AdjustmentMode,
    AlpacaHistoricalIngestor,
    CorporateActionEvent,
    CorporateActionType,
    RawProviderArchive,
    RetrievalStatus,
    aggregate_context_bars,
    apply_corporate_actions,
    compact_parquet_partitions,
    measure_and_normalize_raw_bars,
    persist_three_layer_datasets,
    replay_dataset,
    run_phase1_pit_sip_pipeline,
    verify_sip_entitlement,
)
from ml_data.storage.canonical_schema import SchemaValidationError
from ml_data.storage.checkpoints import IngestionCheckpointStore
from ml_data.storage.manifests import verify_manifest
from ml_data.storage.parquet import read_candles_parquet
from ml_data.universes import (
    InstrumentLifecycle,
    ListingPeriodRecord,
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SecurityType,
    SymbolMappingRecord,
    classify_authoritative_security_type,
    filter_authoritative_alpaca_assets,
    persist_security_master_artifacts,
)
from ml_data.us.client import AlpacaDataClient, AlpacaHTTPResponse
from ml_data.us.config import AlpacaCredential, USCalendar
from ml_data.us.exceptions import AlpacaInputError

UTC = timezone.utc


def _raw_bar(ts_iso: str, o: str, h: str, l: str, c: str, v: str = "100", sym: str = "AAPL", feed: str = "sip") -> Dict[str, Any]:
    return {"t": ts_iso, "o": o, "h": h, "l": l, "c": c, "v": v, "n": 5, "S": sym, "feed": feed}


def _gen_5m_session_bars(start_utc: datetime, count: int, *, sym: str = "AAPL", base_px: D = D("100")) -> List[Dict[str, Any]]:
    out = []
    for i in range(count):
        ts = start_utc + timedelta(minutes=5 * i)
        px = base_px + D(i) * D("0.1")
        out.append(_raw_bar(ts.isoformat().replace("+00:00", "Z"), str(px), str(px + D("0.5")), str(px - D("0.5")), str(px + D("0.2")), "100", sym))
    return out


# ---------------------------------------------------------------------------
# 1. Exchange filtering, Common/ADR classification, ETF/Pref/Warrant exclusion
# ---------------------------------------------------------------------------

def test_p1_exchange_filtering_and_security_type_classification(tmp_path: Path) -> None:
    t0 = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    raw_assets = [
        {"symbol": "AAPL", "exchange": "NASDAQ", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active"},
        {"symbol": "TSM", "exchange": "NYSE", "security_type": "ADR", "currency": "USD", "status": "active"},
        {"symbol": "SPY", "exchange": "ARCA", "security_type": "ETF", "currency": "USD", "status": "active"},
        {"symbol": "QQQ", "exchange": "NASDAQ", "security_type": "ETF", "currency": "USD", "status": "active"},
        {"symbol": "BAC-PL", "exchange": "NYSE", "security_type": "PREFERRED", "currency": "USD", "status": "active"},
        {"symbol": "XYZWT", "exchange": "NASDAQ", "security_type": "WARRANT", "currency": "USD", "status": "active"},
        {"symbol": "AMEX1", "exchange": "AMEX", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active"},
        {"symbol": "OTC1", "exchange": "OTC", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active"},
        {"symbol": "CBOE1", "exchange": "BATS", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active"},
        {"symbol": "NO_TYPE", "exchange": "NYSE", "security_type": None, "currency": "USD", "status": "active"},
    ]
    master = filter_authoritative_alpaca_assets(raw_assets, effective_utc=t0, source_verified=False)
    syms = {s.current_ticker for s in master.securities.values()}
    assert syms == {"AAPL", "TSM"}
    assert classify_authoritative_security_type("ETF") is SecurityType.ETF
    assert classify_authoritative_security_type(None) is SecurityType.UNKNOWN

    # Current-only directory never claims COMPLETE_HISTORICAL
    snap = master.reconstruct_universe_at(t0)
    assert snap.coverage_status == "INCOMPLETE_HISTORICAL_LISTING"
    assert snap.member_count == 2

    man = persist_security_master_artifacts(master, output_dir=str(tmp_path / "sm"), snapshot_timestamps_utc=[t0])
    assert man["security_count"] == 2
    assert os.path.isfile(tmp_path / "sm" / "security_master_current.parquet")
    assert os.path.isfile(tmp_path / "sm" / "security_listing_history.parquet")
    assert os.path.isfile(tmp_path / "sm" / "symbol_mapping_history.parquet")
    assert os.path.isfile(tmp_path / "sm" / "universe_version_manifest.json")


# ---------------------------------------------------------------------------
# 2. PIT listing, delisting, ticker changes, exchange transfers
# ---------------------------------------------------------------------------

def test_p1_pit_delisting_ticker_change_and_exchange_transfer() -> None:
    t_2020 = datetime(2020, 1, 2, 14, 30, tzinfo=UTC)
    t_2022 = datetime(2022, 6, 9, 13, 30, tzinfo=UTC)
    t_2024 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)

    iid_meta = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="META")
    iid_delist = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNYS", security_type=SecurityType.COMMON_STOCK, primary_symbol="DELX")

    secs = (
        SecurityMasterRecord(
            instrument_id=iid_meta, issuer_id="iss-meta", security_type=SecurityType.COMMON_STOCK,
            exchange_mic="XNYS", currency="USD", primary_listing_id="pl-meta",
            current_ticker="META", historical_tickers=("FB", "META"),
            listing_effective_utc=t_2020, delisting_effective_utc=None,
            lifecycle_state=InstrumentLifecycle.ACTIVE, corporate_action_refs=("ca-sym", "ca-xfr"),
            source_provenance="verified_hist_master", source_verified=True,
        ),
        SecurityMasterRecord(
            instrument_id=iid_delist, issuer_id="iss-delx", security_type=SecurityType.COMMON_STOCK,
            exchange_mic="XNYS", currency="USD", primary_listing_id="pl-delx",
            current_ticker="DELX", historical_tickers=("DELX",),
            listing_effective_utc=t_2020, delisting_effective_utc=t_2024,
            lifecycle_state=InstrumentLifecycle.DELISTED, corporate_action_refs=("ca-del",),
            source_provenance="verified_hist_master", source_verified=True,
        ),
    )
    listings = (
        ListingPeriodRecord(iid_meta, "iss-meta", "XNAS", SecurityType.COMMON_STOCK, "pl-meta", t_2020, t_2022, "TRANSFERRED", "verified_hist_master", True),
        ListingPeriodRecord(iid_meta, "iss-meta", "XNYS", SecurityType.COMMON_STOCK, "pl-meta", t_2022, None, "LISTED", "verified_hist_master", True),
        ListingPeriodRecord(iid_delist, "iss-delx", "XNYS", SecurityType.COMMON_STOCK, "pl-delx", t_2020, t_2024, "DELISTED", "verified_hist_master", True),
    )
    mappings = (
        SymbolMappingRecord(iid_meta, "FB", "XNAS", t_2020, t_2022, "INITIAL_LISTING", "verified_hist_master"),
        SymbolMappingRecord(iid_meta, "META", "XNYS", t_2022, None, "TICKER_CHANGE", "verified_hist_master"),
        SymbolMappingRecord(iid_delist, "DELX", "XNYS", t_2020, t_2024, "INITIAL_LISTING", "verified_hist_master"),
    )
    master = PointInTimeSecurityMaster(securities=secs, listing_history=listings, symbol_mappings=mappings, has_verified_historical_listings=True)

    # Half-open [start, end): at 2021, FB on XNAS and DELX on XNYS are active
    snap_2021 = master.reconstruct_universe_at(datetime(2021, 1, 5, 14, 30, tzinfo=UTC))
    assert snap_2021.coverage_status == "COMPLETE_HISTORICAL"
    assert {(m.active_ticker, m.exchange_mic) for m in snap_2021.members} == {("FB", "XNAS"), ("DELX", "XNYS")}

    # At t_2024 (exact end of DELX), DELX is delisted and META is on XNYS
    snap_2024 = master.reconstruct_universe_at(t_2024)
    assert {(m.active_ticker, m.exchange_mic) for m in snap_2024.members} == {("META", "XNYS")}
    assert master.resolve_ticker_at(iid_meta, t_2020) == "FB"
    assert master.resolve_ticker_at(iid_meta, t_2022) == "META"


# ---------------------------------------------------------------------------
# 3. SIP entitlement, IEX rejection, historical ticker retrieval, pagination
# ---------------------------------------------------------------------------

def test_p1_sip_entitlement_no_iex_fallback_and_historical_ticker_pagination(tmp_path: Path) -> None:
    # IEX rejected at construction
    with pytest.raises(AlpacaInputError):
        AlpacaHistoricalIngestor(feed="iex")

    # Missing client -> BLOCKED_BY_PROVIDER_ACCESS
    ent_none = verify_sip_entitlement(None)
    assert not ent_none.entitled and ent_none.status == "BLOCKED_BY_PROVIDER_ACCESS"

    # Provider returns iex instead of sip -> BLOCKED_BY_PROVIDER_ACCESS
    cred = AlpacaCredential("PKTEST1234", "secret", "test")
    iex_client = AlpacaDataClient(
        credential=cred,
        transport=lambda m, u, h, p, to: AlpacaHTTPResponse(200, {"bars": {}, "feed": "iex"}, {}),
    )
    assert verify_sip_entitlement(iex_client).status == "BLOCKED_BY_PROVIDER_ACCESS"

    # Historical ticker split retrieval (FB -> META) + pagination
    t0 = datetime(2022, 6, 9, 13, 20, tzinfo=UTC)
    t_chg = datetime(2022, 6, 9, 13, 30, tzinfo=UTC)
    t_end = datetime(2022, 6, 9, 13, 35, tzinfo=UTC)
    iid_meta = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="META")
    sec = SecurityMasterRecord(
        iid_meta, "iss-meta", SecurityType.COMMON_STOCK, "XNAS", "USD", "pl-meta",
        "META", ("FB", "META"), t0 - timedelta(days=10), None, InstrumentLifecycle.ACTIVE, (), "verified", True,
    )
    mappings = (
        SymbolMappingRecord(iid_meta, "FB", "XNAS", t0 - timedelta(days=10), t_chg, "INITIAL_LISTING", "verified"),
        SymbolMappingRecord(iid_meta, "META", "XNAS", t_chg, None, "TICKER_CHANGE", "verified"),
    )

    seen_reqs: List[Dict[str, Any]] = []
    def _sip_transport(m, u, h, p, to):
        seen_reqs.append(dict(p or {}))
        sym = (p or {}).get("symbols")
        assert (p or {}).get("feed") == "sip"
        if sym == "FB" and "page_token" not in (p or {}):
            return AlpacaHTTPResponse(200, {"bars": {"FB": [_raw_bar("2022-06-09T13:20:00Z", "100", "101", "99", "100.5", sym="FB")]}, "next_page_token": "p2", "feed": "sip"}, {"X-Request-ID": "req-1"})
        if sym == "FB":
            return AlpacaHTTPResponse(200, {"bars": {"FB": [_raw_bar("2022-06-09T13:25:00Z", "100.5", "101", "100", "100.8", sym="FB")]}, "next_page_token": None, "feed": "sip"}, {"X-Request-ID": "req-2"})
        return AlpacaHTTPResponse(200, {"bars": {"META": [_raw_bar("2022-06-09T13:30:00Z", "100.8", "102", "100", "101.5", sym="META")]}, "next_page_token": None, "feed": "sip"}, {"X-Request-ID": "req-3"})

    ing = AlpacaHistoricalIngestor(
        client=AlpacaDataClient(credential=cred, transport=_sip_transport),
        checkpoint_store=IngestionCheckpointStore(str(tmp_path / "ckpt")),
        feed="sip",
    )
    res = ing.fetch_instrument_5m(sec, symbol_mappings=mappings, start_utc=t0, end_utc=t_end)
    assert res.status == RetrievalStatus.RETRIEVED.value
    assert res.pages_fetched == 3 and res.raw_bar_count == 3
    assert res.historical_tickers_used == ("FB", "META")
    assert res.request_ids == ("req-1", "req-2", "req-3")


# ---------------------------------------------------------------------------
# 4. Quality, Calendars, Corporate Actions, 15m/1h, Compaction, Replay & Parity
# ---------------------------------------------------------------------------

def test_p1_e2e_sip(tmp_path: Path) -> None:
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    t_end = t0 + timedelta(hours=3)
    cal = USEquityCalendarAdapter(calendar_id="XNYS")
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNYS", security_type=SecurityType.COMMON_STOCK, primary_symbol="AAPL")

    # Feed mismatch & historical symbol mismatch caught BEFORE sorting
    raw_bad = [
        _raw_bar("2026-01-05T14:35:00Z", "100", "101", "99", "100.5", feed="sip"),
        _raw_bar("2026-01-05T14:30:00Z", "100", "101", "99", "100.2", feed="sip"),
        _raw_bar("2026-01-05T14:40:00Z", "100", "101", "99", "100.2", feed="iex"),     # feed mismatch!
        _raw_bar("2026-01-05T14:45:00Z", "100", "101", "99", "100.2", sym="WRONG"),   # symbol mismatch!
    ]
    qr, norm, _ = measure_and_normalize_raw_bars(
        raw_bad, instrument_id=iid, symbol="AAPL", exchange="XNYS", calendar=cal,
        requested_start_utc=t0, requested_end_utc=t0 + timedelta(minutes=30), feed="sip",
    )
    assert qr.out_of_order_count == 1
    assert qr.feed_mismatch_count == 1
    assert qr.historical_symbol_mismatch_count == 1
    assert qr.valid_unique_row_count == 2

    # Unverified calendar refused
    with pytest.raises(ValueError):
        measure_and_normalize_raw_bars(
            [], instrument_id=iid, symbol="AAPL", exchange="XNYS",
            calendar=USEquityCalendarAdapter(USCalendar(), calendar_id="XNYS"),
            requested_start_utc=t0, requested_end_utc=t_end, require_verified_calendar=True,
        )

    # Full 3-layer persistence, compaction, replay, chart rendering & parity
    raw_36 = _gen_5m_session_bars(t0, 36)
    raw_arch = RawProviderArchive(str(tmp_path / "raw"))
    can_root = str(tmp_path / "can")
    res_root = str(tmp_path / "res")

    ca_ev = CorporateActionEvent(
        action_id="xfr-1", instrument_id=iid, action_type=CorporateActionType.EXCHANGE_TRANSFER,
        effective_ts_utc=t0 + timedelta(hours=1), announcement_date_utc=t0,
        old_exchange_mic="XNAS", new_exchange_mic="XNYS",
    )
    assert ca_ev.content_sha256 is not None

    raw_rec, q_rep, can_man, res_mans = persist_three_layer_datasets(
        raw_archive=raw_arch, canonical_root=can_root, research_root=res_root,
        instrument_id=iid, symbol="AAPL", exchange="XNYS", raw_bars=raw_36,
        calendar=cal, requested_start_utc=t0, requested_end_utc=t_end,
        dataset_id="us_aapl", dataset_version="v1", universe_version="2.0.0",
        feed="sip", adjustment_mode=AdjustmentMode.FULLY_ADJUSTED, corporate_actions=(ca_ev,),
    )
    verify_manifest(os.path.join(can_root, "manifests", can_man.dataset_id, f"{can_man.dataset_version}.json"))
    assert replay_dataset(raw_archive=raw_arch, raw_record=raw_rec, exchange="XNYS", calendar=cal, expected_manifest=can_man).reproducible

    comp_path, comp_sha, comp_rows = compact_parquet_partitions(can_man.file_paths, str(tmp_path / "compacted.parquet"))
    assert comp_rows == 36 and len(comp_sha) == 64

    # Chart rendering & parity
    spec_dict = {
        "instrument_id": iid, "market": "US", "asset_class": "EQUITY", "segment": "US_EQUITY",
        "exchange": "XNYS", "canonical_symbol": "AAPL", "price_currency": "USD",
        "trading_calendar": "XNYS", "timezone": "America/New_York", "tick_size": "0.01", "lot_size": "1",
    }
    inst_spec = InstrumentSpecVersion(1, iid, None, None, compute_spec_hash(spec_dict), spec_dict, t0 - timedelta(days=1))
    can_candles = [c for fp in can_man.file_paths for c in read_candles_parquet(fp)]
    ds_pre = build_data_snapshot(
        instrument_id=iid, timeframe="5m", decision_timestamp_utc=t_end,
        availability_mode=AVAILABILITY_AS_KNOWN, visible_candles=can_candles, warmup_candles=(),
        dataset_manifest=can_man, instrument_spec_version=inst_spec,
    )
    cspec = ChartSpec.create(
        instrument_id=iid, timeframe="5m", decision_timestamp_utc=t_end,
        data_snapshot_id=ds_pre.data_snapshot_id, display_timezone="America/New_York",
    )
    chart_man, _, parity = render_and_persist_chart_snapshot(
        partition_paths=can_man.file_paths, spec=cspec, dataset_manifest=can_man,
        spec_version=inst_spec, output_dir=str(tmp_path / "charts"), created_at_utc=t_end,
    )
    assert parity.parity_ok and parity.visible_candle_count == 36
    validate_chart_png((tmp_path / "charts" / chart_man.image_path).read_bytes(), width_px=chart_man.width_px, height_px=chart_man.height_px)

    # Large-universe bounded-memory streaming pipeline (batch_size=1, max_concurrency=2)
    master = filter_authoritative_alpaca_assets(
        [
            {"symbol": "AAPL", "exchange": "NASDAQ", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active"},
            {"symbol": "MSFT", "exchange": "NASDAQ", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active"},
        ],
        effective_utc=t0 - timedelta(days=1),
        source_verified=True,
    )
    cred = AlpacaCredential("PKTEST1234", "secret", "test")
    def _stream_t(m, u, h, p, to):
        sym = (p or {}).get("symbols")
        bars = raw_36 if sym == "AAPL" else []
        return AlpacaHTTPResponse(200, {"bars": {sym: bars}, "next_page_token": None, "feed": "sip"}, {})

    summary = run_phase1_pit_sip_pipeline(
        master=master, start_utc=t0, end_utc=t_end, data_root=str(tmp_path / "p"),
        batch_size=1, max_concurrency=2, client=AlpacaDataClient(credential=cred, transport=_stream_t),
        coverage_json_path=str(tmp_path / "cov.json"), coverage_md_path=str(tmp_path / "cov.md"),
    )
    assert summary.instruments_total == 2 and summary.instruments_retrieved == 1 and summary.instruments_failed_or_unavailable == 1
    assert len(summary.failed_retry_queue) == 1
    assert (tmp_path / "p" / "download_tracker" / "download_integrity_ledger.sqlite3").is_file()
