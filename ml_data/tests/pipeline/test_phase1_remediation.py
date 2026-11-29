"""Regression tests for all Phase 1 Independent Audit Remediation items (Sections 2-10)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.charts.overlays import OverlaySpec
from ml_data.charts.png import validate_chart_png
from ml_data.charts.renderer import compute_overlay_series, render_and_persist_chart_snapshot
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
    apply_corporate_actions,
    compact_parquet_partitions_detailed,
    main as pipeline_main,
    persist_three_layer_datasets,
    replay_dataset,
    run_phase1_pit_sip_pipeline,
)
from ml_data.storage.canonical_schema import CanonicalCandle
from ml_data.storage.checkpoints import IngestionCheckpointStore
from ml_data.storage.parquet import read_candles_parquet, write_candles_parquet
from ml_data.universes import (
    InstrumentLifecycle,
    ListingPeriodRecord,
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SecurityMasterSourceInfo,
    SecurityType,
    SymbolMappingRecord,
    filter_authoritative_alpaca_assets,
    ingest_authoritative_security_master,
    load_security_master_artifacts,
    persist_security_master_artifacts,
)
from ml_data.us.client import AlpacaDataClient, AlpacaHTTPResponse
from ml_data.us.config import AlpacaCredential
from ml_data.us.exceptions import AlpacaAuthError, AlpacaRateLimitError

UTC = timezone.utc


def _raw_bar(ts_iso: str, o: str, h: str, l: str, c: str, v: str = "100", sym: str = "AAPL", feed: str = "sip") -> Dict[str, Any]:
    return {"t": ts_iso, "o": o, "h": h, "l": l, "c": c, "v": v, "n": 5, "S": sym, "feed": feed}


def _gen_5m_bars(start_utc: datetime, count: int, *, sym: str = "AAPL", base: D = D("100")) -> List[Dict[str, Any]]:
    out = []
    for i in range(count):
        ts = start_utc + timedelta(minutes=5 * i)
        px = base + D(i) * D("0.2")
        out.append(_raw_bar(ts.isoformat().replace("+00:00", "Z"), str(px), str(px + D("0.5")), str(px - D("0.5")), str(px + D("0.1")), "100", sym))
    return out


# ---------------------------------------------------------------------------
# 1. Security Master Remediation Tests
# ---------------------------------------------------------------------------

def test_remediation_security_master_load_verify_adr_and_inactive(tmp_path: Path) -> None:
    t0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    raw_assets = [
        {"symbol": "AAPL", "exchange": "NASDAQ", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active", "issuer_id": "iss-aapl"},
        {"symbol": "TSM", "exchange": "NYSE", "security_type": "ADR", "currency": "USD", "status": "active", "issuer_id": "iss-tsm"},
        {"symbol": "INACT", "exchange": "NYSE", "security_type": "COMMON_STOCK", "currency": "USD", "status": "inactive", "issuer_id": "iss-inact"},
        {"symbol": "SPY", "exchange": "ARCA", "security_type": "ETF", "currency": "USD", "status": "active"},
        {"symbol": "BAC-PL", "exchange": "NYSE", "security_type": "PREFERRED", "currency": "USD", "status": "active"},
        {"symbol": "XYZWT", "exchange": "NASDAQ", "security_type": "WARRANT", "currency": "USD", "status": "active"},
    ]
    master = filter_authoritative_alpaca_assets(raw_assets, effective_utc=t0, source_verified=False)
    assert {s.current_ticker for s in master.securities.values()} == {"AAPL", "TSM", "INACT"}

    # Inactive Alpaca asset must NOT get a fabricated delisting date and must NOT be active
    inact = [s for s in master.securities.values() if s.current_ticker == "INACT"][0]
    assert inact.lifecycle_state is InstrumentLifecycle.INACTIVE_UNVERIFIED
    assert inact.delisting_effective_utc is None
    snap = master.reconstruct_universe_at(t0 + timedelta(days=1))
    assert {m.active_ticker for m in snap.members} == {"AAPL", "TSM"}

    # Stable security identity across share classes
    sec_a = PointInTimeSecurityMaster.build_stable_security_id(issuer_id="iss-goog", security_type=SecurityType.COMMON_STOCK, share_class="CLASS_A")
    sec_c = PointInTimeSecurityMaster.build_stable_security_id(issuer_id="iss-goog", security_type=SecurityType.COMMON_STOCK, share_class="CLASS_C")
    assert sec_a != sec_c

    # Persist and reload with SHA-256 verification
    sm_dir = str(tmp_path / "sm")
    persist_security_master_artifacts(master, output_dir=sm_dir, snapshot_timestamps_utc=[t0])
    reloaded = load_security_master_artifacts(sm_dir, verify_hashes=True)
    assert reloaded.content_sha256() == master.content_sha256()

    # Tampered manifest hash fails closed
    man_path = tmp_path / "sm" / "universe_version_manifest.json"
    doc = json.loads(man_path.read_text(encoding="utf-8"))
    doc["security_master_content_sha256"] = "0" * 64
    man_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        load_security_master_artifacts(sm_dir, verify_hashes=True)


def test_remediation_authoritative_provider_and_invalid_intervals() -> None:
    t0 = datetime(2020, 1, 2, 14, 30, tzinfo=UTC)
    t1 = datetime(2022, 1, 2, 14, 30, tzinfo=UTC)
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="ACME")

    # DELISTED without effective_end_utc rejected
    with pytest.raises(ValueError, match="requires effective_end_utc"):
        ListingPeriodRecord(iid, "iss", "XNAS", SecurityType.COMMON_STOCK, "pl", t0, None, "DELISTED", "src", True)

    # Overlapping listing periods rejected
    with pytest.raises(ValueError, match="Overlapping"):
        PointInTimeSecurityMaster(
            securities=(
                SecurityMasterRecord(iid, "iss", SecurityType.COMMON_STOCK, "XNAS", "USD", "pl", "ACME", ("ACME",), t0, None, InstrumentLifecycle.ACTIVE, (), "src", True),
            ),
            listing_history=(
                ListingPeriodRecord(iid, "iss", "XNAS", SecurityType.COMMON_STOCK, "pl", t0, t1 + timedelta(days=5), "TRANSFERRED", "src", True),
                ListingPeriodRecord(iid, "iss", "XNYS", SecurityType.COMMON_STOCK, "pl", t1, None, "LISTED", "src", True),
            ),
            symbol_mappings=(SymbolMappingRecord(iid, "ACME", "XNAS", t0, None, "INITIAL_LISTING", "src"),),
            has_verified_historical_listings=True,
        )

    class _MockProvider:
        def fetch_security_master(self, *, as_of_utc: datetime):
            info = SecurityMasterSourceInfo(
                source_id="nasdaq_hist_v1",
                source_name="Authoritative Historical Directory",
                exchange_scope=("XNAS", "XNYS"),
                licensing_constraint="INTERNAL_RESEARCH_ONLY",
                provides_historical_listings=False,
                provides_delistings=False,
                retrieved_at_utc=as_of_utc,
                source_evidence_sha256="a" * 64,
            )
            sec = SecurityMasterRecord(iid, "iss", SecurityType.COMMON_STOCK, "XNAS", "USD", "pl", "ACME", ("ACME",), t0, None, InstrumentLifecycle.ACTIVE, (), "nasdaq_hist_v1", False)
            lp = ListingPeriodRecord(iid, "iss", "XNAS", SecurityType.COMMON_STOCK, "pl", t0, None, "LISTED", "nasdaq_hist_v1", False)
            mp = SymbolMappingRecord(iid, "ACME", "XNAS", t0, None, "INITIAL_LISTING", "nasdaq_hist_v1")
            return info, (sec,), (lp,), (mp,)

    m, _ = ingest_authoritative_security_master(_MockProvider(), as_of_utc=t1)
    assert not m.has_verified_historical_listings


# ---------------------------------------------------------------------------
# 2. CLI Remediation Tests
# ---------------------------------------------------------------------------

def test_remediation_cli_modes_and_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    t1 = t0 + timedelta(hours=1)
    sm_dir = str(tmp_path / "sm")

    # Empty security master rejected
    empty_master = PointInTimeSecurityMaster(securities=(), listing_history=(), symbol_mappings=())
    with pytest.raises(ValueError, match="empty"):
        run_phase1_pit_sip_pipeline(master=empty_master, start_utc=t0, end_utc=t1, data_root=str(tmp_path / "d"))

    # Missing persisted security master in full mode fails closed
    with pytest.raises(FileNotFoundError):
        pipeline_main(["--start", "2026-01-05T14:30:00Z", "--end", "2026-01-05T15:30:00Z", "--security-master-dir", sm_dir, "--dry-run"])

    # Incomplete historical listing refused in full live mode unless --allow-incomplete-universe
    incomplete_m = filter_authoritative_alpaca_assets(
        [{"symbol": "AAPL", "exchange": "NASDAQ", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active"}],
        effective_utc=t0 - timedelta(days=1),
        source_verified=False,
    )
    persist_security_master_artifacts(incomplete_m, output_dir=sm_dir)
    with pytest.raises(ValueError, match="lacks verified historical membership"):
        pipeline_main(["--start", "2026-01-05T14:30:00Z", "--end", "2026-01-05T15:30:00Z", "--security-master-dir", sm_dir])

    # Missing credentials in live mode fails closed
    monkeypatch.delenv("ALPACA_KEY_ID", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_API_SECRET", raising=False)
    with pytest.raises(AlpacaAuthError):
        pipeline_main([
            "--start", "2026-01-05T14:30:00Z", "--end", "2026-01-05T15:30:00Z",
            "--security-master-dir", sm_dir, "--allow-incomplete-universe",
        ])

    # --verify-only succeeds on persisted master
    rc = pipeline_main(["--start", "2026-01-05T14:30:00Z", "--end", "2026-01-05T15:30:00Z", "--security-master-dir", sm_dir, "--verify-only"])
    assert rc == 0

    # --smoke-test --dry-run succeeds
    rc_sm = pipeline_main([
        "--start", "2026-01-05T14:30:00Z", "--end", "2026-01-05T15:30:00Z",
        "--smoke-test", "--dry-run", "--data-root", str(tmp_path / "smoke_d"),
    ])
    assert rc_sm == 0


# ---------------------------------------------------------------------------
# 3. Historical Ingestion Coverage & Retry Remediation Tests
# ---------------------------------------------------------------------------

def test_remediation_ingestion_partial_coverage_rate_limit_and_delisted(tmp_path: Path) -> None:
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    t_end = t0 + timedelta(hours=1)  # 12 expected 5m bars
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="AAPL")
    sec = SecurityMasterRecord(iid, "iss", SecurityType.COMMON_STOCK, "XNAS", "USD", "pl", "AAPL", ("AAPL",), t0 - timedelta(days=5), None, InstrumentLifecycle.ACTIVE, (), "ver", True)
    mp = SymbolMappingRecord(iid, "AAPL", "XNAS", t0 - timedelta(days=5), None, "INITIAL_LISTING", "ver")
    cred = AlpacaCredential("PKTEST1234", "secret", "test")

    # Partial coverage (only 2 of 12 bars) must be PARTIALLY_RETRIEVED, never RETRIEVED
    attempts = {"n": 0}
    def _partial_after_429(m, u, h, p, to):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return AlpacaHTTPResponse(429, {"message": "rate limited"}, {})
        return AlpacaHTTPResponse(200, {"bars": {"AAPL": _gen_5m_bars(t0, 2)}, "next_page_token": None, "feed": "sip"}, {"X-Request-ID": "r1"})

    ing = AlpacaHistoricalIngestor(
        client=AlpacaDataClient(credential=cred, transport=_partial_after_429, sleeper=lambda _: None),
        checkpoint_store=IngestionCheckpointStore(str(tmp_path / "ckpt")),
        feed="sip",
        backoff_base_s=0.0,
    )
    res = ing.fetch_instrument_5m(sec, symbol_mappings=(mp,), start_utc=t0, end_utc=t_end)
    assert attempts["n"] == 2
    assert res.status == RetrievalStatus.PARTIALLY_RETRIEVED.value
    assert res.expected_bar_count == 12 and res.retrieved_bar_count == 2

    # Delisted before requested period -> DELISTED_BEFORE_PERIOD
    sec_del = SecurityMasterRecord(iid, "iss", SecurityType.COMMON_STOCK, "XNAS", "USD", "pl", "AAPL", ("AAPL",), t0 - timedelta(days=30), t0 - timedelta(days=1), InstrumentLifecycle.DELISTED, (), "ver", True)
    res_del = ing.fetch_instrument_5m(sec_del, symbol_mappings=(mp,), start_utc=t0, end_utc=t_end)
    assert res_del.status == RetrievalStatus.DELISTED_BEFORE_PERIOD.value


# ---------------------------------------------------------------------------
# 4. Corporate Actions Remediation Tests
# ---------------------------------------------------------------------------

def test_remediation_corporate_actions_dividend_pit_unverified_and_double_adj() -> None:
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    t_ex = datetime(2026, 1, 5, 14, 40, tzinfo=UTC)
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="AAPL")
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    from ml_data.pipeline.quality import measure_and_normalize_raw_bars
    _, candles, _ = measure_and_normalize_raw_bars(
        [
            _raw_bar("2026-01-05T14:30:00Z", "99", "101", "98", "100", "100"),
            _raw_bar("2026-01-05T14:35:00Z", "100", "102", "99", "100", "100"),  # ref_close = 100
            _raw_bar("2026-01-05T14:40:00Z", "98", "99", "97", "98", "100"),
        ],
        instrument_id=iid, symbol="AAPL", exchange="XNAS", calendar=cal,
        requested_start_utc=t0, requested_end_utc=t0 + timedelta(minutes=15),
    )

    # Dividend factor uses reference close 100 -> (100 - 2) / 100 = 0.98 uniformly across both prior bars
    div_ev = CorporateActionEvent(
        action_id="div-1", instrument_id=iid, action_type=CorporateActionType.CASH_DIVIDEND,
        effective_ts_utc=t_ex, announcement_date_utc=t0, cash_amount=D("2"), verification_status="VERIFIED",
    )
    future_ev = CorporateActionEvent(
        action_id="split-fut", instrument_id=iid, action_type=CorporateActionType.SPLIT,
        effective_ts_utc=t0 + timedelta(days=10), announcement_date_utc=t0, ratio=D("2"), verification_status="VERIFIED",
    )
    res = apply_corporate_actions(
        candles, (div_ev, future_ev), adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED, as_of_utc=t0 + timedelta(minutes=15),
    )
    assert res.applied_action_ids == ("div-1",)  # future_ev excluded!
    assert res.candles[0].close == D("98") and res.candles[1].close == D("98")
    assert res.candles[2].close == D("98")
    assert res.adjustments[0].adjustment_factor == "0.98"

    # Unverified event rejected
    unver = CorporateActionEvent(
        action_id="unv-1", instrument_id=iid, action_type=CorporateActionType.SPLIT,
        effective_ts_utc=t_ex, ratio=D("2"), verification_status="UNVERIFIED",
    )
    with pytest.raises(ValueError, match="unverified"):
        apply_corporate_actions(candles, (unver,), adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED, as_of_utc=t0 + timedelta(minutes=15))

    # Double-adjustment rejected
    with pytest.raises(ValueError, match="double adjustment"):
        apply_corporate_actions(res.candles, (div_ev,), adjustment_mode=AdjustmentMode.DIVIDEND_ADJUSTED, as_of_utc=t0 + timedelta(minutes=15))


# ---------------------------------------------------------------------------
# 5. Storage Compaction, Raw Provenance & Full Replay Remediation Tests
# ---------------------------------------------------------------------------

def test_remediation_compaction_dedup_conflict_raw_meta_and_full_replay(tmp_path: Path) -> None:
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    t_end = t0 + timedelta(hours=1)
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="AAPL")
    raw_12 = _gen_5m_bars(t0, 12)

    raw_arch = RawProviderArchive(str(tmp_path / "raw"))
    raw_rec, q_rep, can_man, res_mans = persist_three_layer_datasets(
        raw_archive=raw_arch, canonical_root=str(tmp_path / "can"), research_root=str(tmp_path / "res"),
        instrument_id=iid, symbol="AAPL", exchange="XNAS", raw_bars=raw_12, calendar=cal,
        requested_start_utc=t0, requested_end_utc=t_end, dataset_id="us_aapl", dataset_version="v1",
        universe_version="2.0.0", feed="sip", adjustment_mode=AdjustmentMode.RAW,
        request_metadata={"request_ids": ["rq-1"], "Authorization": "SECRET_MUST_BE_STRIPPED"},
    )
    meta_txt = Path(raw_rec.meta_path).read_text(encoding="utf-8")
    assert "SECRET_MUST_BE_STRIPPED" not in meta_txt
    assert "rq-1" in meta_txt

    # Full-chain replay passes
    rep_ok = replay_dataset(
        raw_archive=raw_arch, raw_record=raw_rec, exchange="XNAS", calendar=cal,
        expected_manifest=can_man, expected_quality_report=q_rep, research_manifests=res_mans,
        manifest_path=os.path.join(str(tmp_path / "can"), "manifests", can_man.dataset_id, f"{can_man.dataset_version}.json"),
    )
    assert rep_ok.reproducible and rep_ok.content_identity_ok and rep_ok.transformation_identity_ok and rep_ok.file_byte_identity_ok

    # Altered adjustment policy detected in replay
    rep_bad_adj = replay_dataset(
        raw_archive=raw_arch, raw_record=raw_rec, exchange="XNAS", calendar=cal,
        expected_manifest=can_man, research_manifests=res_mans,
        corporate_actions=(CorporateActionEvent("sp1", iid, CorporateActionType.SPLIT, t0 + timedelta(minutes=30), ratio=D("2")),),
        adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED,
    )
    assert not rep_bad_adj.reproducible and not rep_bad_adj.transformation_identity_ok

    # Compaction: exact duplicate removal + conflicting duplicate failure
    c0 = read_candles_parquet(can_man.file_paths[0])
    p_dup = str(tmp_path / "dup.parquet")
    write_candles_parquet(c0[:2], p_dup)
    crep = compact_parquet_partitions_detailed([can_man.file_paths[0], p_dup], str(tmp_path / "comp_ok.parquet"))
    assert crep.exact_duplicates_removed == 2 and crep.output_row_count == 12

    from dataclasses import replace as dc_replace
    c_conflict = [dc_replace(c0[0], high=c0[0].high + D("5"), close=c0[0].close + D("5"))]
    p_conf = str(tmp_path / "conf.parquet")
    write_candles_parquet(c_conflict, p_conf)
    with pytest.raises(ValueError, match="Conflicting duplicate"):
        compact_parquet_partitions_detailed([can_man.file_paths[0], p_conf], str(tmp_path / "comp_fail.parquet"))


# ---------------------------------------------------------------------------
# 6. Chart Overlays, Volume, No-Future Leakage & Pipeline Integration
# ---------------------------------------------------------------------------

def test_remediation_charts_overlays_volume_and_pipeline_integration(tmp_path: Path) -> None:
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    t_end = t0 + timedelta(hours=1)
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="AAPL")
    raw_12 = _gen_5m_bars(t0, 12)

    master = filter_authoritative_alpaca_assets(
        [{"symbol": "AAPL", "exchange": "NASDAQ", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active"}],
        effective_utc=t0 - timedelta(days=1), source_verified=True,
    )
    cred = AlpacaCredential("PKTEST1234", "secret", "test")
    client = AlpacaDataClient(
        credential=cred,
        transport=lambda m, u, h, p, to: AlpacaHTTPResponse(200, {"bars": {"AAPL": raw_12}, "next_page_token": None, "feed": "sip"}, {"X-Request-ID": "r1"}),
    )
    summary = run_phase1_pit_sip_pipeline(
        master=master, start_utc=t0, end_utc=t_end, data_root=str(tmp_path / "pipe"),
        client=client, coverage_json_path=str(tmp_path / "cov.json"), coverage_md_path=str(tmp_path / "cov.md"),
        render_charts=True,
    )
    assert summary.instruments_retrieved == 1
    assert summary.replay_verified_count == 1
    assert summary.chart_verified_count == 1

    # Verify overlay math (SMA, EMA, BOLLINGER, VWAP) on persisted canonical candles
    from ml_data.pipeline.quality import measure_and_normalize_raw_bars
    _, candles, _ = measure_and_normalize_raw_bars(
        raw_12, instrument_id=iid, symbol="AAPL", exchange="XNAS", calendar=cal,
        requested_start_utc=t0, requested_end_utc=t_end,
    )
    sma = OverlaySpec.create("SMA", {"period": 3, "source": "CLOSE"}, style_ref="sma_fast")
    ema = OverlaySpec.create("EMA", {"period": 3, "source": "CLOSE"}, style_ref="ema_fast")
    bb = OverlaySpec.create("BOLLINGER", {"period": 3, "source": "CLOSE", "stddev_multiplier": "2"}, style_ref="bollinger_band")
    vwap = OverlaySpec.create("VWAP", {"price_source": "HLC3", "reset": "SESSION"}, style_ref="vwap")

    assert compute_overlay_series(candles, 12, sma)["line"][2] == (candles[0].close + candles[1].close + candles[2].close) / D("3")
    assert compute_overlay_series(candles, 12, ema)["line"][2] is not None
    bb_s = compute_overlay_series(candles, 12, bb)
    bb_u, bb_m, bb_l = bb_s["upper"][2], bb_s["mid"][2], bb_s["lower"][2]
    assert bb_u is not None and bb_m is not None and bb_l is not None
    assert bb_u > bb_m > bb_l
    assert compute_overlay_series(candles, 12, vwap)["line"][0] is not None


def test_remediation_consolidated_directory_calendar_notrade_ca_pages_and_snapshot(tmp_path: Path) -> None:
    from ml_data.charts.exceptions import ChartContractError
    from ml_data.charts.renderer import render_candles_to_png_bytes
    from ml_data.pipeline import verify_calendar_coverage
    from ml_data.pipeline.quality import measure_and_normalize_raw_bars
    from ml_data.universes import parse_nasdaq_symbol_directory

    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    t_end = t0 + timedelta(minutes=15)

    # 1. Authoritative NASDAQ/NYSE directory parser (common + ADR, excludes ETF/Test, incomplete historical)
    dir_m, dir_info = parse_nasdaq_symbol_directory(
        [
            {"Symbol": "AAPL", "Security Name": "Apple Inc. Common Stock", "ETF": "N", "Test Issue": "N"},
            {"Symbol": "QQQ", "Security Name": "Invesco QQQ Trust", "ETF": "Y", "Test Issue": "N"},
            {"Symbol": "ZXZZT", "Security Name": "Test Stock", "ETF": "N", "Test Issue": "Y"},
        ],
        [
            {"ACT Symbol": "TSM", "Security Name": "Taiwan Semiconductor Manufacturing Co Ltd American Depositary Shares", "Exchange": "N", "ETF": "N", "Test Issue": "N"},
            {"ACT Symbol": "SPY", "Security Name": "SPDR S&P 500 ETF Trust", "Exchange": "P", "ETF": "Y", "Test Issue": "N"},
        ],
        as_of_utc=t0,
        source_evidence_sha256="c" * 64,
    )
    assert not dir_m.has_verified_historical_listings
    assert dir_info.provides_historical_listings is False
    assert {s.current_ticker for s in dir_m.securities.values()} == {"AAPL", "TSM"}
    assert {s.security_type for s in dir_m.securities.values()} == {SecurityType.COMMON_STOCK, SecurityType.ADR}

    # 2. Calendar verification per exchange & year
    cal_xnas = USEquityCalendarAdapter(calendar_id="XNAS")
    verify_calendar_coverage(cal_xnas, exchange="XNAS", start_utc=t0, end_utc=t_end)
    with pytest.raises(ValueError, match="exchange mismatch"):
        verify_calendar_coverage(cal_xnas, exchange="XNYS", start_utc=t0, end_utc=t_end)
    with pytest.raises(ValueError, match="lacks verified coverage"):
        verify_calendar_coverage(cal_xnas, exchange="XNAS", start_utc=datetime(1990, 1, 5, 14, 30, tzinfo=UTC), end_utc=t_end)

    # 3. Verified no-trade vs missing data
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="AAPL")
    qr_nt, norm_nt, _ = measure_and_normalize_raw_bars(
        [
            _raw_bar("2026-01-05T14:30:00Z", "100", "100", "100", "100", v="0") | {"n": 0},
            _raw_bar("2026-01-05T14:35:00Z", "100", "101", "99", "100.5", v="50"),
        ],
        instrument_id=iid, symbol="AAPL", exchange="XNAS", calendar=cal_xnas,
        requested_start_utc=t0, requested_end_utc=t_end,
    )
    assert qr_nt.valid_no_trade_count == 1
    assert qr_nt.missing_provider_data_count == 1  # 14:40 missing
    assert "VALID_NO_TRADE" in norm_nt[0].quality_flags

    # 4. Corporate actions reject adjusted mode without complete event coverage
    with pytest.raises(ValueError, match="complete verified corporate-action"):
        apply_corporate_actions(norm_nt, (), adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED, as_of_utc=t_end)

    # 5. Raw pages archival & replay verification
    raw_arch = RawProviderArchive(str(tmp_path / "rawp"))
    rec_p = raw_arch.write_raw(
        symbol="AAPL", instrument_id=iid, feed="sip", timeframe="5m",
        requested_start_utc=t0, requested_end_utc=t_end,
        raw_bars=[_raw_bar("2026-01-05T14:30:00Z", "100", "101", "99", "100.5")],
        raw_pages=[{"page_index": 1, "request_id": "rq-p1", "status_code": 200, "response_body": {"bars": {}}}],
    )
    assert rec_p.raw_pages_gz_path is not None and rec_p.raw_pages_sha256 is not None
    assert len(raw_arch.read_raw_pages(rec_p.raw_pages_gz_path, rec_p.raw_pages_sha256)) == 1

    # 6. Chart visible-candle limit enforcement (>200 candles rejected for intraday_v1_200bar)
    cspec_lim = ChartSpec.create(
        instrument_id=iid, timeframe="5m", decision_timestamp_utc=t_end,
        data_snapshot_id="a" * 64, display_timezone="America/New_York",
    )
    with pytest.raises(ChartContractError, match="exceeds spec.visible_candle_count"):
        render_candles_to_png_bytes([norm_nt[0]] * (cspec_lim.visible_candle_count + 1), spec=cspec_lim, price_axis_min=D("98"), price_axis_max=D("102"))

    # 7. Snapshot filtering in PointInTimeSecurityMaster
    snap_m = dir_m.filter_to_snapshot(t0 + timedelta(minutes=5))
    assert len(snap_m.securities) == 2


def test_remediation_final_one_pass_audit_findings(tmp_path: Path) -> None:
    from ml_data.pipeline import CorporateActionCoverageEvidence
    from ml_data.pipeline.quality import measure_and_normalize_raw_bars

    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    t_end = t0 + timedelta(minutes=15)
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="AAPL")
    iid2 = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="MSFT")

    # 1. Overlapping symbol mappings & ACTIVE+delisting contradiction rejected
    sec_ok = SecurityMasterRecord(iid, "iss1", SecurityType.COMMON_STOCK, "XNAS", "USD", "pl1", "AAPL", ("AAPL",), t0 - timedelta(days=10), None, InstrumentLifecycle.ACTIVE, (), "ver", True)
    with pytest.raises(ValueError, match="Overlapping symbol mappings"):
        PointInTimeSecurityMaster(
            securities=(sec_ok,),
            listing_history=(ListingPeriodRecord(iid, "iss1", "XNAS", SecurityType.COMMON_STOCK, "pl1", t0 - timedelta(days=10), None, "LISTED", "ver", True),),
            symbol_mappings=(
                SymbolMappingRecord(iid, "AAPL", "XNAS", t0 - timedelta(days=10), t_end, "INITIAL_LISTING", "ver"),
                SymbolMappingRecord(iid, "AAPL2", "XNAS", t0, None, "TICKER_CHANGE", "ver"),
            ),
            has_verified_historical_listings=True,
        )
    sec_bad_life = SecurityMasterRecord(iid, "iss1", SecurityType.COMMON_STOCK, "XNAS", "USD", "pl1", "AAPL", ("AAPL",), t0 - timedelta(days=10), t0, InstrumentLifecycle.ACTIVE, (), "ver", True)
    with pytest.raises(ValueError, match="ACTIVE SecurityMasterRecord"):
        PointInTimeSecurityMaster(securities=(sec_bad_life,), listing_history=(), symbol_mappings=())

    # Ambiguous ticker resolution across two instruments rejected
    sec2 = SecurityMasterRecord(iid2, "iss2", SecurityType.COMMON_STOCK, "XNAS", "USD", "pl2", "MSFT", ("MSFT",), t0 - timedelta(days=10), None, InstrumentLifecycle.ACTIVE, (), "ver", True)
    ambig_m = PointInTimeSecurityMaster(
        securities=(sec_ok, sec2),
        listing_history=(
            ListingPeriodRecord(iid, "iss1", "XNAS", SecurityType.COMMON_STOCK, "pl1", t0 - timedelta(days=10), None, "LISTED", "ver", True),
            ListingPeriodRecord(iid2, "iss2", "XNAS", SecurityType.COMMON_STOCK, "pl2", t0 - timedelta(days=10), None, "LISTED", "ver", True),
        ),
        symbol_mappings=(
            SymbolMappingRecord(iid, "DUP", "XNAS", t0 - timedelta(days=10), None, "INITIAL_LISTING", "ver"),
            SymbolMappingRecord(iid2, "DUP", "XNAS", t0 - timedelta(days=10), None, "INITIAL_LISTING", "ver"),
        ),
        has_verified_historical_listings=True,
    )
    with pytest.raises(ValueError, match="Ambiguous instrument resolution"):
        ambig_m.resolve_instrument_by_ticker_at("DUP", t0)

    # 2. Snapshot CLI mode fails closed on incomplete security master
    sm_dir = str(tmp_path / "sm_inc")
    inc_m = filter_authoritative_alpaca_assets(
        [{"symbol": "AAPL", "exchange": "NASDAQ", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active"}],
        effective_utc=t0 - timedelta(days=1), source_verified=False,
    )
    persist_security_master_artifacts(inc_m, output_dir=sm_dir)
    with pytest.raises(ValueError, match="lacks verified historical membership"):
        pipeline_main(["--start", "2026-01-05T14:30:00Z", "--end", "2026-01-05T14:45:00Z", "--universe", "snapshot", "--security-master-dir", sm_dir])

    # 3. CorporateActionCoverageEvidence validation
    _, candles, _ = measure_and_normalize_raw_bars(
        [_raw_bar("2026-01-05T14:30:00Z", "100", "101", "99", "100.5", v="50")],
        instrument_id=iid, symbol="AAPL", exchange="XNAS", calendar=cal,
        requested_start_utc=t0, requested_end_utc=t0 + timedelta(minutes=5),
    )
    bad_cov = CorporateActionCoverageEvidence("ev1", "src1", t_end, (iid,), 0, verified_complete=False)
    with pytest.raises(ValueError, match="not verified_complete"):
        apply_corporate_actions(candles, (), adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED, as_of_utc=t_end, coverage_evidence=bad_cov)
    good_cov = CorporateActionCoverageEvidence("ev2", "src1", t_end, (iid,), 0, verified_complete=True)
    res_cov = apply_corporate_actions(candles, (), adjustment_mode=AdjustmentMode.SPLIT_ADJUSTED, as_of_utc=t_end, coverage_evidence=good_cov)
    assert res_cov.adjustment_mode is AdjustmentMode.SPLIT_ADJUSTED

    # 4. No-trade NOT inferred when trade_count (n) is None
    b_no_tc = _raw_bar("2026-01-05T14:30:00Z", "100", "100", "100", "100", v="0")
    b_no_tc.pop("n", None)
    qr_inf, norm_inf, _ = measure_and_normalize_raw_bars(
        [b_no_tc], instrument_id=iid, symbol="AAPL", exchange="XNAS", calendar=cal,
        requested_start_utc=t0, requested_end_utc=t0 + timedelta(minutes=5),
    )
    assert qr_inf.valid_no_trade_count == 0
    assert "VALID_NO_TRADE" not in norm_inf[0].quality_flags

    # 5. Raw pages preserve request_params & ticker_window, and replay reconciles raw_pages vs raw_bars
    t_end_1h = t0 + timedelta(hours=1)
    cred = AlpacaCredential("PKTEST1234", "secret", "test")
    raw_12 = _gen_5m_bars(t0, 12)
    client = AlpacaDataClient(
        credential=cred,
        transport=lambda m, u, h, p, to: AlpacaHTTPResponse(200, {"bars": {"AAPL": raw_12}, "next_page_token": None, "feed": "sip"}, {"X-Request-ID": "rq-1"}),
    )
    ing = AlpacaHistoricalIngestor(client=client, feed="sip")
    ret = ing.fetch_instrument_5m(sec_ok, symbol_mappings=(SymbolMappingRecord(iid, "AAPL", "XNAS", t0 - timedelta(days=10), None, "INITIAL_LISTING", "ver"),), start_utc=t0, end_utc=t_end_1h)
    assert ret.raw_pages[0]["request_params"]["feed"] == "sip"
    assert ret.raw_pages[0]["ticker_window"]["ticker"] == "AAPL"

    raw_arch = RawProviderArchive(str(tmp_path / "raw_rec"))
    raw_rec, q_rep, can_man, _ = persist_three_layer_datasets(
        raw_archive=raw_arch, canonical_root=str(tmp_path / "can_r"), research_root=str(tmp_path / "res_r"),
        instrument_id=iid, symbol="AAPL", exchange="XNAS", raw_bars=ret.raw_bars, calendar=cal,
        requested_start_utc=t0, requested_end_utc=t_end_1h, dataset_id="us_aapl", dataset_version="v1",
        universe_version="2.0.0", feed="sip", raw_pages=ret.raw_pages,
    )
    rep_ok = replay_dataset(
        raw_archive=raw_arch, raw_record=raw_rec, exchange="XNAS", calendar=cal,
        expected_manifest=can_man, expected_quality_report=q_rep,
    )
    assert rep_ok.reproducible and "RAW_PAGES_RECONCILED_OK" in rep_ok.stage_checks
