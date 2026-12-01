"""Regression tests for 2019-2026 US exchange calendars, SIP ingestion, checkpoint resume replay, and chart parity."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

from ml_data.calendars import USEquityCalendarAdapter, VERIFIED_CALENDAR_SPECS, audit_calendar
from ml_data.charts.png import validate_chart_png
from ml_data.charts.renderer import render_and_persist_chart_snapshot
from ml_data.charts.snapshot import build_data_snapshot
from ml_data.charts.spec import AVAILABILITY_AS_KNOWN, ChartSpec
from ml_data.pipeline.corporate_actions import AdjustmentMode
from ml_data.pipeline.ingestion import AlpacaHistoricalIngestor
from ml_data.pipeline.pilot_sip import (
    PILOT_END_UTC,
    PILOT_START_UTC,
    YEAR_CHUNKS,
    _build_instrument_spec_version,
)
from ml_data.pipeline.quality import verify_calendar_coverage
from ml_data.pipeline.storage_layers import RawProviderArchive, persist_three_layer_datasets, replay_dataset
from ml_data.storage.checkpoints import IngestionCheckpointStore
from ml_data.storage.manifests import verify_manifest
from ml_data.storage.parquet import read_candles_parquet
from ml_data.universes.security_master import (
    InstrumentLifecycle,
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SecurityType,
    SymbolMappingRecord,
)
from ml_data.us.client import AlpacaDataClient, AlpacaHTTPResponse
from ml_data.us.config import AlpacaCredential, NY_TZ
from ml_data.us.exceptions import USCalendarError
from ml_data.us.historical import expected_us_session_timestamps

UTC = timezone.utc


class _StubBarsTransport:
    def __init__(self, bars_by_year: Dict[int, List[Dict[str, Any]]]) -> None:
        self.bars_by_year = bars_by_year
        self.calls: List[Dict[str, Any]] = []

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        params: Optional[Mapping[str, Any]],
        timeout_s: float,
    ) -> AlpacaHTTPResponse:
        p = dict(params or {})
        self.calls.append(p)
        sym = str(p["symbols"])
        yr = datetime.fromisoformat(str(p["start"]).replace("Z", "+00:00")).year
        return AlpacaHTTPResponse(
            status_code=200,
            headers={"X-Request-ID": f"req-{sym}-{yr}"},
            body={"feed": "sip", "bars": {sym: self.bars_by_year.get(yr, [])}, "next_page_token": None},
        )


def _xom_sec() -> SecurityMasterRecord:
    iid = PointInTimeSecurityMaster.build_instrument_id(
        exchange_mic="XNYS",
        security_type=SecurityType.COMMON_STOCK,
        primary_symbol="XOM",
    )
    return SecurityMasterRecord(
        instrument_id=iid,
        issuer_id="issuer-xom",
        security_type=SecurityType.COMMON_STOCK,
        exchange_mic="XNYS",
        currency="USD",
        primary_listing_id="XNYS:XOM",
        current_ticker="XOM",
        historical_tickers=("XOM",),
        listing_effective_utc=PILOT_START_UTC,
        delisting_effective_utc=None,
        lifecycle_state=InstrumentLifecycle.ACTIVE,
        corporate_action_refs=(),
        source_provenance="test",
        source_verified=True,
    )


@pytest.mark.parametrize("yr", [2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026])
def test_us_equity_and_nasdaq_calendars_verified_2019_through_2026(yr: int) -> None:
    nyse_audit = audit_calendar("us_equity", yr)
    assert nyse_audit["content_valid"] is True
    assert nyse_audit["verification_status"] in ("VERIFIED_OFFICIAL", "VERIFIED_OFFICIAL_WITH_UPDATES")
    assert yr in nyse_audit["verified_years"]
    assert nyse_audit["unverified_years"] == []

    nas_audit = audit_calendar("nasdaq", yr)
    assert nas_audit["content_valid"] is True
    expected_nas_status = "VERIFIED_OFFICIAL_WITH_UPDATES" if yr in (2022, 2025) else "VERIFIED_OFFICIAL"
    assert nas_audit["verification_status"] == expected_nas_status
    assert yr in nas_audit["verified_years"]
    assert ("nasdaq", yr) in VERIFIED_CALENDAR_SPECS

    xnys = USEquityCalendarAdapter(calendar_id="XNYS", effective_year=yr)
    xnas = USEquityCalendarAdapter(calendar_id="XNAS", effective_year=yr)
    assert xnys.version_for_year(yr, require_verified=True) == f"{yr}.1"
    assert xnas.version_for_year(yr, require_verified=True) == f"{yr}.1"
    assert xnys.metadata.verification_status == "VERIFIED"
    assert xnas.metadata.verification_status == "VERIFIED"

    # Non-holiday ordinary trading weekday passes require_verified=True for XNYS
    d = date(yr, 3, 11)
    while d.weekday() >= 5 or not xnys.is_trading_day(d, require_verified=True):
        d += timedelta(days=1)
    assert xnys.classify_session(datetime(d.year, d.month, d.day, 10, 0, tzinfo=NY_TZ), require_verified=True) == "REGULAR"

    # Unverified future year still fails closed
    with pytest.raises(USCalendarError):
        xnys.is_trading_day(date(2029, 1, 5), require_verified=True)


def test_historical_holidays_and_early_closes_2019_to_2026() -> None:
    cal = USEquityCalendarAdapter(calendar_id="XNYS")
    expected_closed = [
        date(2019, 4, 19),   # Good Friday 2019
        date(2020, 7, 3),    # Independence Day observed 2020
        date(2021, 12, 24),  # Christmas observed 2021
        date(2022, 6, 20),   # Juneteenth observed 2022
        date(2023, 1, 2),    # New Year's observed 2023
        date(2024, 3, 29),   # Good Friday 2024
        date(2025, 1, 9),    # President Jimmy Carter National Day of Mourning
        date(2025, 6, 19),   # Juneteenth 2025
        date(2026, 6, 19),   # Juneteenth 2026
    ]
    for hol in expected_closed:
        assert cal.is_trading_day(hol, require_verified=True) is False, f"{hol} must be closed"

    # 2022-01-03 was a normal trading day (NYSE did NOT observe Saturday New Year's Day)
    assert cal.is_trading_day(date(2022, 1, 3), require_verified=True) is True

    expected_early = [
        date(2019, 12, 24),
        date(2020, 11, 27),
        date(2020, 12, 24),
        date(2021, 11, 26),
        date(2022, 11, 25),
        date(2023, 7, 3),
        date(2023, 11, 24),
        date(2024, 7, 3),
        date(2024, 11, 29),
        date(2024, 12, 24),
        date(2025, 7, 3),
        date(2025, 11, 28),
        date(2025, 12, 24),
        date(2026, 11, 27),
    ]
    for ec in expected_early:
        assert cal.is_trading_day(ec, require_verified=True) is True
        assert cal.classify_session(datetime(ec.year, ec.month, ec.day, 12, 55, tzinfo=NY_TZ), require_verified=True) == "REGULAR"
        assert cal.classify_session(datetime(ec.year, ec.month, ec.day, 13, 0, tzinfo=NY_TZ), require_verified=True) == "POST_MARKET"


@pytest.mark.parametrize("yr_label,y_start,y_end", YEAR_CHUNKS)
def test_pilot_year_chunks_pass_calendar_coverage_and_expected_timestamps(
    yr_label: str, y_start: datetime, y_end: datetime
) -> None:
    for exch in ("XNYS", "XNAS"):
        cal = USEquityCalendarAdapter(calendar_id=exch)
        verify_calendar_coverage(cal, exchange=exch, start_utc=y_start, end_utc=y_end)
        exp = expected_us_session_timestamps(
            cal.inner,
            "5Min",
            y_start,
            y_end,
            require_verified=True,
        )
        assert len(exp) > 10000, f"Unexpectedly few 5m timestamps for {exch} {yr_label}"


def test_xnys_ingestion_all_years_both_verify_modes_and_resume_replay_and_charts(tmp_path: Path) -> None:
    sec = _xom_sec()
    mapping = SymbolMappingRecord(
        instrument_id=sec.instrument_id,
        ticker="XOM",
        exchange_mic="XNYS",
        effective_start_utc=PILOT_START_UTC,
        effective_end_utc=None,
        mapping_reason="INITIAL_LISTING",
        source_provenance="test",
    )

    # Generate valid bar samples spanning all 7 years + >= 205 bars across pre/regular/post sessions in 2026
    bars_by_year: Dict[int, List[Dict[str, Any]]] = {}
    for yr_label, y_start, _ in YEAR_CHUNKS:
        yr = int(yr_label)
        cal_tmp = USEquityCalendarAdapter(calendar_id="XNYS")
        d = date(yr, 11, 10)
        bars: List[Dict[str, Any]] = []
        days_added = 0
        target_days = 4 if yr == 2026 else 1
        while days_added < target_days:
            if d.weekday() < 5 and cal_tmp.is_trading_day(d, require_verified=True):
                pre_dt = datetime(d.year, d.month, d.day, 9, 0, tzinfo=NY_TZ).astimezone(UTC)
                for i in range(6):
                    ts = (pre_dt + timedelta(minutes=5 * i)).isoformat().replace("+00:00", "Z")
                    bars.append({"t": ts, "o": "100", "h": "101", "l": "99", "c": "100.5", "v": 1000, "n": 10, "S": "XOM"})
                reg_dt = datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY_TZ).astimezone(UTC)
                for i in range(78):
                    ts = (reg_dt + timedelta(minutes=5 * i)).isoformat().replace("+00:00", "Z")
                    bars.append({"t": ts, "o": "100.5", "h": "101", "l": "100", "c": "100.8", "v": 1000, "n": 10, "S": "XOM"})
                post_dt = datetime(d.year, d.month, d.day, 16, 5, tzinfo=NY_TZ).astimezone(UTC)
                bars.append({"t": post_dt.isoformat().replace("+00:00", "Z"), "o": "100.8", "h": "101", "l": "100", "c": "100.9", "v": 200, "n": 2, "S": "XOM"})
                days_added += 1
            d += timedelta(days=1)
        bars_by_year[yr] = bars

    client = AlpacaDataClient(
        credential=AlpacaCredential(key_id="k", secret_key="s", source="env"),
        transport=_StubBarsTransport(bars_by_year),
    )
    ckpt_store = IngestionCheckpointStore(str(tmp_path / "ckpts"))
    ing = AlpacaHistoricalIngestor(client=client, checkpoint_store=ckpt_store, feed="sip", adjustment="raw", requests_per_second=100.0)
    cal = USEquityCalendarAdapter(calendar_id="XNYS")

    # 1. Both require_verified_calendar=False and True must succeed across all 7 YEAR_CHUNKS
    raw_arch = RawProviderArchive(str(tmp_path / "raw"))
    all_can_paths: List[str] = []
    last_can_man = None
    for yr_label, y_start, y_end in YEAR_CHUNKS:
        ret = ing.fetch_instrument_5m(
            sec,
            symbol_mappings=[mapping],
            start_utc=y_start,
            end_utc=y_end,
            calendar=cal,
            require_verified_calendar=True,
        )
        assert ret.pagination_complete is True
        assert ret.raw_bar_count > 0

        # 2. Simulate Ctrl+C checkpoint resume before persistence (raw_pages=() -> raw_pages or None)
        resumed = ing.fetch_instrument_5m(
            sec,
            symbol_mappings=[mapping],
            start_utc=y_start,
            end_utc=y_end,
            calendar=cal,
            require_verified_calendar=False,
        )
        assert resumed.raw_pages == ()
        raw_rec, q_rep, can_man, res_mans = persist_three_layer_datasets(
            raw_archive=raw_arch,
            canonical_root=str(tmp_path / "canonical"),
            research_root=str(tmp_path / "research"),
            instrument_id=sec.instrument_id,
            symbol="XOM",
            exchange="XNYS",
            expected_historical_tickers=("XOM",),
            raw_bars=resumed.raw_bars,
            calendar=cal,
            requested_start_utc=y_start,
            requested_end_utc=y_end,
            dataset_id=f"pilot_xom_{yr_label}",
            dataset_version="v1",
            universe_version="2.0.0-pilot20",
            feed="sip",
            adjustment_mode=AdjustmentMode.RAW,
            partial_policy="MARK",
            request_metadata={"pages_fetched": resumed.pages_fetched, "pagination_complete": resumed.pagination_complete},
            raw_pages=resumed.raw_pages or None,
            require_verified_calendar=True,
            partition_granularity="month",
        )
        can_man_path = str(tmp_path / "canonical" / "manifests" / f"pilot_xom_{yr_label}_can_5m" / "v1.json")
        verify_manifest(can_man_path)
        rep = replay_dataset(
            raw_archive=raw_arch,
            raw_record=raw_rec,
            exchange="XNYS",
            expected_historical_tickers=("XOM",),
            calendar=cal,
            expected_manifest=can_man,
            feed="sip",
            expected_quality_report=q_rep,
            adjustment_mode=AdjustmentMode.RAW,
            research_manifests=res_mans,
            partial_policy="MARK",
            manifest_path=can_man_path,
            require_verified_calendar=True,
        )
        assert rep.reproducible is True, f"Replay failed for {yr_label}: {rep.details}"
        all_can_paths.extend(can_man.file_paths)
        last_can_man = can_man

    # 3. Chart rendering with PRE_MARKET/REGULAR/POST_MARKET + warmup must pass parity_ok
    assert last_can_man is not None
    tail_paths = last_can_man.file_paths[-3:]
    tail_candles = sorted(
        (c for fp in tail_paths for c in read_candles_parquet(fp) if c.timestamp_end_utc <= PILOT_END_UTC),
        key=lambda c: c.timestamp_start_utc,
    )
    inst_spec = _build_instrument_spec_version(sec, PILOT_START_UTC)
    vis = tail_candles[-200:]
    warm = tail_candles[: max(0, len(tail_candles) - len(vis))]
    ds_pre = build_data_snapshot(
        instrument_id=sec.instrument_id,
        timeframe="5m",
        decision_timestamp_utc=vis[-1].timestamp_end_utc,
        availability_mode=AVAILABILITY_AS_KNOWN,
        visible_candles=vis,
        warmup_candles=warm,
        dataset_manifest=last_can_man,
        instrument_spec_version=inst_spec,
    )
    cspec = ChartSpec.create(
        instrument_id=sec.instrument_id,
        timeframe="5m",
        decision_timestamp_utc=vis[-1].timestamp_end_utc,
        data_snapshot_id=ds_pre.data_snapshot_id,
        display_timezone="America/New_York",
        allowed_sessions=("PRE_MARKET", "REGULAR", "POST_MARKET"),
        warmup_candle_count=len(warm),
    )
    chart_dir = str(tmp_path / "charts" / "XOM")
    c_man, _, parity = render_and_persist_chart_snapshot(
        partition_paths=tail_paths,
        spec=cspec,
        dataset_manifest=last_can_man,
        spec_version=inst_spec,
        output_dir=chart_dir,
        created_at_utc=vis[-1].timestamp_end_utc,
    )
    assert c_man.image_path is not None
    validate_chart_png((Path(chart_dir) / c_man.image_path).read_bytes(), width_px=c_man.width_px, height_px=c_man.height_px)
    assert parity.parity_ok is True, f"Chart parity issues: {parity.issues}"
