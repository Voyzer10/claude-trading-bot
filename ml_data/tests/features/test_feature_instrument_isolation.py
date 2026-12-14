"""P0-A Regression Tests: Cross-Instrument Feature, VWAP Session, SMC, and MTF Context Isolation."""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import List

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.features.builder import (
    FeatureSnapshot,
    read_feature_snapshots_parquet,
    write_feature_snapshots_parquet,
)
from ml_data.pipeline.quality import measure_and_normalize_raw_bars
from ml_data.pipeline.storage_layers import aggregate_context_bars
from ml_data.pipeline.training_gate import SampleRejectionReason, validate_training_readiness
from ml_data.universes.security_master import (
    InstrumentLifecycle,
    SecurityMasterRecord,
    SecurityType,
    PointInTimeSecurityMaster,
)
from ml_data.features.builder import build_point_in_time_features

UTC = timezone.utc


def _build_candles(
    symbol: str,
    exchange: str,
    start_utc: datetime,
    n_bars: int,
    *,
    base_price: float,
    price_step: float,
    base_volume: int,
    wick_mult: float = 0.4,
):
    iid = PointInTimeSecurityMaster.build_instrument_id(
        exchange_mic=exchange, security_type=SecurityType.COMMON_STOCK, primary_symbol=symbol
    )
    cal = USEquityCalendarAdapter(calendar_id=exchange)
    raw = []
    for i in range(n_bars):
        ts = start_utc + timedelta(minutes=5 * i)
        o = base_price + price_step * i
        c = o + price_step * (1.2 if i % 3 != 0 else -0.8)
        hi = max(o, c) + wick_mult + (0.5 if i % 5 == 0 else 0.0)
        lo = min(o, c) - wick_mult
        raw.append(
            {
                "t": ts.isoformat().replace("+00:00", "Z"),
                "o": round(o, 4),
                "h": round(hi, 4),
                "l": round(lo, 4),
                "c": round(c, 4),
                "v": base_volume + i * 37,
                "n": 20 + i,
                "vw": round((hi + lo + c) / 3.0, 4),
                "feed": "sip",
                "S": symbol,
            }
        )
    _, norm, rej = measure_and_normalize_raw_bars(
        raw,
        instrument_id=iid,
        symbol=symbol,
        exchange=exchange,
        calendar=cal,
        requested_start_utc=start_utc - timedelta(minutes=5),
        requested_end_utc=start_utc + timedelta(minutes=5 * n_bars + 5),
    )
    assert not rej
    return iid, list(norm)


def test_p0a_multi_instrument_interleaved_and_permuted_exact_invariance():
    """AAPL/MSFT/NVDA interleaved and randomly permuted produce bit-for-bit identical per-instrument features."""
    t0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)  # 09:30 ET
    cal_xnas = USEquityCalendarAdapter(calendar_id="XNAS")

    iid_aapl, aapl_5m = _build_candles("AAPL", "XNAS", t0, 48, base_price=185.0, price_step=0.18, base_volume=1500)
    iid_msft, msft_5m = _build_candles("MSFT", "XNAS", t0, 48, base_price=375.0, price_step=-0.32, base_volume=9000)
    iid_nvda, nvda_5m = _build_candles("NVDA", "XNAS", t0, 48, base_price=490.0, price_step=0.65, base_volume=40000)

    aapl_15m, _ = aggregate_context_bars(aapl_5m, target_timeframe="15m", calendar=cal_xnas, partial_policy="MARK")
    aapl_1h, _ = aggregate_context_bars(aapl_5m, target_timeframe="1h", calendar=cal_xnas, partial_policy="MARK")
    msft_15m, _ = aggregate_context_bars(msft_5m, target_timeframe="15m", calendar=cal_xnas, partial_policy="MARK")
    msft_1h, _ = aggregate_context_bars(msft_5m, target_timeframe="1h", calendar=cal_xnas, partial_policy="MARK")

    # Standalone baselines
    solo_aapl = {s.as_of_utc: s for s in build_point_in_time_features(aapl_5m, candles_15m=aapl_15m, candles_1h=aapl_1h, unsafe_diagnostic_bypass=True)}
    solo_msft = {s.as_of_utc: s for s in build_point_in_time_features(msft_5m, candles_15m=msft_15m, candles_1h=msft_1h, unsafe_diagnostic_bypass=True)}
    solo_nvda = {s.as_of_utc: s for s in build_point_in_time_features(nvda_5m, unsafe_diagnostic_bypass=True)}

    # Interleaved + randomly shuffled order
    combined_5m = aapl_5m + msft_5m + nvda_5m
    rng = random.Random(42)
    shuffled_5m = list(combined_5m)
    rng.shuffle(shuffled_5m)
    combined_15m = list(aapl_15m) + list(msft_15m)
    rng.shuffle(combined_15m)
    combined_1h = list(aapl_1h) + list(msft_1h)
    rng.shuffle(combined_1h)

    multi_snaps = build_point_in_time_features(
        shuffled_5m,
        candles_15m=combined_15m,
        candles_1h=combined_1h,
        unsafe_diagnostic_bypass=True,
        source_dataset_id="multi_ds",
        source_manifest_id="multi_ds/v1",
    )
    assert len(multi_snaps) == 48 * 3

    by_key = {s.sample_key(): s for s in multi_snaps}
    assert len(by_key) == 48 * 3

    # Verify every indicator (EMA, RSI, MACD, ATR, VWAP, volume stats, SMC, MTF) matches solo computation identically
    for ts, ref_s in solo_aapl.items():
        got = by_key[(iid_aapl, ts)]
        assert got.content_sha256 == ref_s.content_sha256
        assert got.values == ref_s.values
        assert got.symbol == "AAPL"
        assert got.source_dataset_id == "multi_ds"
        assert got.source_manifest_id == "multi_ds/v1"

    for ts, ref_s in solo_msft.items():
        got = by_key[(iid_msft, ts)]
        assert got.content_sha256 == ref_s.content_sha256
        assert got.values == ref_s.values

    for ts, ref_s in solo_nvda.items():
        # NVDA had NO 15m/1h bars in combined_15m/combined_1h -> must NOT inherit AAPL/MSFT MTF bars!
        got = by_key[(iid_nvda, ts)]
        assert got.content_sha256 == ref_s.content_sha256
        d = got.as_dict()
        assert d["mtf_15m_ret_1"] == Decimal("0.00000000")
        assert d["mtf_1h_ret_1"] == Decimal("0.00000000")


def test_p0a_vwap_session_isolation_pre_regular_post_same_day():
    """PRE_MARKET, REGULAR, and POST_MARKET on the same session_id never leak into each other's VWAP accumulator."""
    # Start 09:00 ET (14:00 UTC) -> covers 6 PRE_MARKET bars + 12 REGULAR bars on 2024-01-02 (same session_id XNAS_2024-01-02)
    t_pre = datetime(2024, 1, 2, 14, 0, tzinfo=UTC)
    iid, mixed_sess_5m = _build_candles("AAPL", "XNAS", t_pre, 18, base_price=100.0, price_step=1.0, base_volume=10000)
    reg_only_5m = [c for c in mixed_sess_5m if c.trading_session == "REGULAR"]
    assert len(reg_only_5m) == 12
    assert mixed_sess_5m[0].session_id == reg_only_5m[0].session_id  # same daily session_id!

    snaps_with_pre = {s.as_of_utc: s for s in build_point_in_time_features(mixed_sess_5m, unsafe_diagnostic_bypass=True)}
    snaps_reg_only = {s.as_of_utc: s for s in build_point_in_time_features(reg_only_5m, unsafe_diagnostic_bypass=True)}

    # Because VWAP resets when trading_session changes PRE_MARKET -> REGULAR, first REGULAR bar must have vwap_dev identically aligned!
    first_reg_end = reg_only_5m[0].timestamp_end_utc
    assert snaps_with_pre[first_reg_end].as_dict()["vwap_dev"] == snaps_reg_only[first_reg_end].as_dict()["vwap_dev"]


def test_p0a_mtf_no_future_leakage_and_missing_context_exclusion(tmp_path: Path):
    """Future MTF context bars are never used; missing MTF context excludes/blocks sample instead of borrowing sibling symbol."""
    t0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    iid_aapl, aapl_5m = _build_candles("AAPL", "XNAS", t0, 24, base_price=180.0, price_step=0.2, base_volume=1000)
    aapl_15m, _ = aggregate_context_bars(aapl_5m, target_timeframe="15m", calendar=cal, partial_policy="MARK")
    aapl_1h, _ = aggregate_context_bars(aapl_5m, target_timeframe="1h", calendar=cal, partial_policy="MARK")

    # Mutate future 15m/1h bars strictly ending after 15:30 UTC (first 12 5m bars end <= 15:30 UTC)
    cutoff = t0 + timedelta(minutes=60)
    snaps_before = build_point_in_time_features(aapl_5m[:12], candles_15m=aapl_15m[:4], candles_1h=aapl_1h[:1], unsafe_diagnostic_bypass=True)
    snaps_with_future = build_point_in_time_features(aapl_5m[:12], candles_15m=aapl_15m, candles_1h=aapl_1h, unsafe_diagnostic_bypass=True)
    assert [s.content_sha256 for s in snaps_before] == [s.content_sha256 for s in snaps_with_future]

    # Parquet persistence preserves extended FeatureSnapshot metadata cleanly
    pq_file = str(tmp_path / "snaps.parquet")
    snaps_full = build_point_in_time_features(aapl_5m, unsafe_diagnostic_bypass=True, source_dataset_id="ds_x", source_manifest_id="ds_x/v1")
    write_feature_snapshots_parquet(snaps_full, pq_file)
    reloaded = read_feature_snapshots_parquet(pq_file)
    assert reloaded[0].symbol == "AAPL"
    assert reloaded[0].source_dataset_id == "ds_x"
    assert reloaded[0].source_manifest_id == "ds_x/v1"
    assert reloaded[0].sample_key() == (iid_aapl, aapl_5m[0].timestamp_end_utc)

    # Missing context causes exclusion/blocking in validate_training_readiness (never silent sibling substitution)
    sec = SecurityMasterRecord(
        instrument_id=iid_aapl,
        issuer_id="ISS",
        security_type=SecurityType.COMMON_STOCK,
        exchange_mic="XNAS",
        currency="USD",
        primary_listing_id="XNAS:AAPL",
        current_ticker="AAPL",
        historical_tickers=("AAPL",),
        listing_effective_utc=datetime(2020, 1, 1, tzinfo=UTC),
        delisting_effective_utc=None,
        lifecycle_state=InstrumentLifecycle.ACTIVE,
        corporate_action_refs=(),
        source_provenance="test",
        source_verified=True,
    )
    _, msft_5m = _build_candles("MSFT", "XNAS", t0, 24, base_price=370.0, price_step=0.2, base_volume=2000)
    msft_15m, _ = aggregate_context_bars(msft_5m, target_timeframe="15m", calendar=cal, partial_policy="MARK")
    msft_1h, _ = aggregate_context_bars(msft_5m, target_timeframe="1h", calendar=cal, partial_policy="MARK")
    rep_bad = validate_training_readiness(
        aapl_5m,
        security=sec,
        calendar=cal,
        candles_15m=msft_15m,
        candles_1h=msft_1h,
        require_context_timeframes=True,
        unsafe_diagnostic_mode=True,
    )
    assert rep_bad.readiness_status == "TRAINING_BLOCKED"
    assert SampleRejectionReason.FEATURE_LEAKAGE_RISK.value in rep_bad.exclusion_reason_counts
