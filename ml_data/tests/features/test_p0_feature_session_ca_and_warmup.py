"""Synthetic unit & anti-leakage tests for P0-03 & P1-05 (Session/Gap Isolation, REGULAR Calendar Filtering, CA Split Resets, Warm-up Masks)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import List

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.features import FEATURE_NAMES, build_point_in_time_features, read_feature_snapshots_parquet, write_feature_snapshots_parquet
from ml_data.features.builder import filter_valid_feature_snapshots
from ml_data.features.indicators import (
    FEATURE_STATE_POLICIES,
    compute_point_in_time_feature_matrix,
    compute_point_in_time_feature_rows,
)
from ml_data.pipeline.corporate_actions import CorporateActionEvent, CorporateActionType
from ml_data.storage.canonical_schema import CanonicalCandle, resample_candles

UTC = timezone.utc


def _mk_candle(
    iid: str,
    symbol: str,
    start_utc: datetime,
    *,
    o: str,
    h: str,
    l: str,
    c: str,
    v: str = "1000",
    session: str = "REGULAR",
    exchange: str = "XNAS",
    adjustment_mode: str = "RAW",
    quality_flags: tuple[str, ...] = (),
) -> CanonicalCandle:
    end_utc = start_utc + timedelta(minutes=5)
    return CanonicalCandle(
        instrument_id=iid,
        market="US",
        asset_class="EQUITY",
        segment="US_EQUITY",
        exchange=exchange,
        provider="alpaca",
        provider_symbol=symbol,
        provider_instrument_id=symbol,
        timestamp_start_utc=start_utc,
        timestamp_end_utc=end_utc,
        event_time_utc=end_utc,
        received_at_utc=end_utc,
        timeframe="5m",
        trading_date=start_utc.date(),
        trading_session=session,
        session_id=f"{exchange}_{start_utc.date().isoformat()}",
        calendar_id=exchange,
        calendar_version="2024.1",
        open=D(o),
        high=D(h),
        low=D(l),
        close=D(c),
        volume=D(v),
        provider_feed="sip",
        source_snapshot_id="snap-synth",
        source_record_id=f"rec:{symbol}:{start_utc.isoformat()}",
        dataset_version="synth-v1",
        adjustment_mode=adjustment_mode,
        retrieval_run_id="run-1",
        quality_status="VERIFIED",
        quality_flags=quality_flags,
    )


def _session_bars(
    iid: str,
    symbol: str,
    day: date,
    n_bars: int,
    *,
    base_px: float,
    step: float = 0.25,
    open_hour_utc: int = 14,
    open_min_utc: int = 30,
) -> List[CanonicalCandle]:
    start = datetime(day.year, day.month, day.day, open_hour_utc, open_min_utc, tzinfo=UTC)
    out: List[CanonicalCandle] = []
    px = base_px
    for i in range(n_bars):
        dlt = step if i % 3 != 0 else -step * 0.4
        o = px
        c = o + dlt
        hi = max(o, c) + 0.30
        lo = min(o, c) - 0.30
        px = c
        out.append(
            _mk_candle(
                iid,
                symbol,
                start + timedelta(minutes=5 * i),
                o=f"{o:.2f}",
                h=f"{hi:.2f}",
                l=f"{lo:.2f}",
                c=f"{c:.2f}",
                v=str(1000 + i * 25),
            )
        )
    return out


def test_p0_03_feature_state_policy_table_complete_and_explicit() -> None:
    assert set(FEATURE_STATE_POLICIES.keys()) == set(FEATURE_NAMES)
    for name, pol in FEATURE_STATE_POLICIES.items():
        assert pol["classification"] in ("SESSION_LOCAL", "REGULAR_SESSION_HISTORICAL")
        assert pol["symbol_reset"] is True
        assert pol["warmup_bars"] >= 1
        assert pol["causal_timestamp"] == "timestamp_end_utc"


def test_p0_03_consecutive_sessions_large_overnight_gap_isolation() -> None:
    """Large +50% overnight gap must NOT contaminate session-local returns, realized_vol_12, FVG, VWAP, ATR TR, or RSI."""
    iid = "US:EQUITY:XNAS:AAPL"
    d1 = date(2024, 1, 2)
    d2 = date(2024, 1, 3)
    day1 = _session_bars(iid, "AAPL", d1, 30, base_px=100.0, step=0.2)
    # Deliberately large +50% overnight price jump (day1 ends ~102 -> day2 opens at 155)
    day2 = _session_bars(iid, "AAPL", d2, 20, base_px=155.0, step=0.3)

    rows_two = compute_point_in_time_feature_rows(day1 + day2)
    rows_d2_only = compute_point_in_time_feature_rows(day2)
    assert len(rows_two) == 50
    assert len(rows_d2_only) == 20

    # At bar 0 of Day 2 (idx 30): ret_1, ret_3, ret_6, ret_12, realized_vol_12, smc_fvg MUST be invalid (None), not +50% overnight spikes!
    _, d2_b0 = rows_two[30]
    assert d2_b0.is_session_first_bar is True
    for col in ("ret_1", "ret_3", "ret_6", "ret_12", "realized_vol_12", "smc_fvg"):
        assert d2_b0.values[col] is None
        assert d2_b0.valid_mask[col] is False

    # Intra-session returns, realized_vol_12, VWAP, FVG on ALL Day 2 bars match standalone Day-2-only computation identically
    for k in range(len(day2)):
        _, r_comb = rows_two[30 + k]
        _, r_solo = rows_d2_only[k]
        for col in ("ret_1", "ret_3", "ret_6", "ret_12", "realized_vol_12", "vwap_dev", "smc_fvg"):
            assert r_comb.values[col] == r_solo.values[col]
            assert r_comb.valid_mask[col] == r_solo.valid_mask[col]

    # Regular-session historical indicators carry prior REGULAR state cleanly across sessions (e.g. ema_21_50_spread warm-up reaches 50 on last bar!)
    _, last_r = rows_two[-1]
    assert last_r.valid_mask["ema_21_50_spread"] is True
    assert last_r.values["ema_21_50_spread"] is not None
    # Bar-0 ATR(14) & RSI(14) must stay bounded (never spike from 50-point overnight |H - prev_close|)
    assert d2_b0.values["atr_14_pct"] is not None and d2_b0.values["atr_14_pct"] < D("0.05")
    assert d2_b0.values["rsi_14"] is not None and D("0") <= d2_b0.values["rsi_14"] <= D("1")


def test_p1_05_regular_calendar_filtering_early_close_and_spoof_rejection() -> None:
    """PRE/POST/CLOSED and mislabeled extended-hours or past-early-close bars must NOT enter indicator state."""
    iid = "US:EQUITY:XNAS:AAPL"
    # 2024-07-03 is a verified XNAS 13:00 ET (17:00 UTC in EDT) early close!
    d_ec = date(2024, 7, 3)
    pre_bar = _mk_candle(iid, "AAPL", datetime(2024, 7, 3, 13, 25, tzinfo=UTC), o="999", h="1000", l="998", c="999", session="PRE_MARKET")
    spoof_pre = _mk_candle(iid, "AAPL", datetime(2024, 7, 3, 13, 20, tzinfo=UTC), o="999", h="1000", l="998", c="999", session="REGULAR")  # mislabeled PRE
    reg1 = _mk_candle(iid, "AAPL", datetime(2024, 7, 3, 13, 30, tzinfo=UTC), o="100", h="101", l="99", c="100.5", session="REGULAR")
    reg2 = _mk_candle(iid, "AAPL", datetime(2024, 7, 3, 16, 55, tzinfo=UTC), o="100.5", h="101.5", l="100", c="101", session="REGULAR")  # last 12:55-13:00 ET
    spoof_after_early = _mk_candle(iid, "AAPL", datetime(2024, 7, 3, 17, 0, tzinfo=UTC), o="500", h="510", l="490", c="500", session="REGULAR")  # 13:00 ET POST!

    snaps = build_point_in_time_features([pre_bar, spoof_pre, reg1, reg2, spoof_after_early], unsafe_diagnostic_bypass=True)
    assert [s.as_of_utc for s in snaps] == [reg1.timestamp_end_utc, reg2.timestamp_end_utc]

    rows = compute_point_in_time_feature_rows([pre_bar, spoof_pre, reg1, reg2, spoof_after_early])
    assert len(rows) == 2
    assert rows[0][1].is_session_first_bar is True
    assert rows[1][1].is_session_last_bar is True


def test_p0_03_corporate_action_split_reset_pit_and_unresolved_ca_block() -> None:
    """RAW 10:1 split resets all historical state on ex_date; future CA does not leak pre-ex_date; unresolved CA fails closed."""
    iid = "US:EQUITY:XNAS:NVDA"
    d_pre = date(2024, 6, 7)
    d_ex = date(2024, 6, 10)  # Monday split ex-date (verified XNAS trading day)
    pre_bars = _session_bars(iid, "NVDA", d_pre, 55, base_px=1000.0, step=1.0)
    post_bars = _session_bars(iid, "NVDA", d_ex, 20, base_px=100.0, step=0.2)

    split_ev = CorporateActionEvent(
        action_id="nvda-10-1",
        instrument_id=iid,
        action_type=CorporateActionType.FORWARD_SPLIT,
        effective_ts_utc=datetime(2024, 6, 10, 9, 0, tzinfo=UTC),
        ratio=D("10"),
        ex_date="2024-06-10",
        verification_status="VERIFIED",
        event_status="PROCESSED",
    )

    # 1. Pre-split evaluation at 2024-06-07 is identical with or without future split event (zero CA lookahead!)
    snaps_pre_with = build_point_in_time_features(pre_bars, corporate_action_events=[split_ev], unsafe_diagnostic_bypass=True)
    snaps_pre_without = build_point_in_time_features(pre_bars, corporate_action_events=[], unsafe_diagnostic_bypass=True)
    assert [s.content_sha256 for s in snaps_pre_with] == [s.content_sha256 for s in snaps_pre_without]

    # 2. On split ex-date d_ex, EMA/MACD/RSI/ATR/BB/rel_vol/SMC reset cleanly (post_bars alone == combined[55:])
    bars_15m = resample_candles(pre_bars + post_bars, "15m", partial_policy="MARK")
    bars_1h = resample_candles(pre_bars + post_bars, "1h", partial_policy="MARK")
    rows_combined = compute_point_in_time_feature_rows(
        pre_bars + post_bars,
        candles_15m=bars_15m,
        candles_1h=bars_1h,
        corporate_action_events=[split_ev],
    )
    rows_post_solo = compute_point_in_time_feature_rows(
        post_bars,
        candles_15m=resample_candles(post_bars, "15m", partial_policy="MARK"),
        candles_1h=resample_candles(post_bars, "1h", partial_policy="MARK"),
        corporate_action_events=[split_ev],
    )
    assert rows_combined[55][1].ca_reset_applied is True
    assert "CA_SPLIT_RESET" in rows_combined[55][1].invalid_reasons
    # First post-split bar cannot use 50 pre-split $1000 bars for ema_21_50_spread!
    assert rows_combined[55][1].valid_mask["ema_21_50_spread"] is False
    assert rows_combined[55][1].values["ema_21_50_spread"] is None
    # Every post-split bar matches post-split standalone state identically (zero $1000 contamination!)
    for j in range(len(post_bars)):
        assert rows_combined[55 + j][1].values == rows_post_solo[j][1].values
        assert rows_combined[55 + j][1].valid_mask == rows_post_solo[j][1].valid_mask

    # 3. Unresolved CA / ADJUSTMENT_RESTRICTED fails closed without silently switching to adjusted prices
    unres_ev = CorporateActionEvent(
        action_id="spinoff-unres",
        instrument_id=iid,
        action_type=CorporateActionType.SPIN_OFF,
        effective_ts_utc=datetime(2024, 6, 10, 9, 0, tzinfo=UTC),
        ex_date="2024-06-10",
        verification_status="VERIFIED",
        event_status="PROCESSED",
    )
    rows_unres = compute_point_in_time_feature_rows(pre_bars + post_bars, corporate_action_events=[unres_ev])
    assert rows_unres[55][1].unresolved_ca_blocked is True
    assert rows_unres[55][1].warmup_valid is False
    assert all(v is None for v in rows_unres[55][1].values.values())
    assert "UNRESOLVED_CORPORATE_ACTION" in rows_unres[55][1].invalid_reasons


def test_p0_03_cross_symbol_ca_isolation_and_missing_bar_gap_and_warmup_parquet(tmp_path: Path) -> None:
    """Split on AAPL never resets MSFT; missing intra-session bar breaks ret/vol/fvg; warmup nulls preserve in Parquet."""
    iid_aapl = "US:EQUITY:XNAS:AAPL"
    iid_msft = "US:EQUITY:XNAS:MSFT"
    d1 = date(2024, 1, 2)
    d2 = date(2024, 1, 3)

    aapl = _session_bars(iid_aapl, "AAPL", d1, 30, base_px=200.0) + _session_bars(iid_aapl, "AAPL", d2, 25, base_px=100.0)
    msft = _session_bars(iid_msft, "MSFT", d1, 30, base_px=350.0) + _session_bars(iid_msft, "MSFT", d2, 25, base_px=355.0)
    msft_solo = compute_point_in_time_feature_rows(msft)
    mixed = compute_point_in_time_feature_rows(aapl + msft, split_reset_dates={iid_aapl: [d2]})
    msft_from_mixed = [pair for pair in mixed if pair[0].instrument_id == iid_msft]
    assert [r[1].values for r in msft_from_mixed] == [r[1].values for r in msft_solo]

    # Missing bar inside a session (drop bar index 5 on single day -> 10m gap)
    bars_gap = _session_bars(iid_aapl, "AAPL", d1, 25, base_px=180.0)
    del bars_gap[5]
    gap_rows = compute_point_in_time_feature_rows(bars_gap)
    # Bar at index 5 (was index 6) immediately after gap: ret_1 MUST be invalid (None), not cross-10m return!
    _, after_gap = gap_rows[5]
    assert after_gap.values["ret_1"] is None
    assert after_gap.valid_mask["ret_1"] is False
    assert "INTRA_SESSION_MISSING_BAR" in after_gap.invalid_reasons

    # Warm-up masks + ZERO silent zero substitution + Parquet round-trip preservation + filter helper
    snaps = build_point_in_time_features(bars_gap[:20], unsafe_diagnostic_bypass=True)
    assert snaps[0].warmup_valid is False
    assert snaps[0].as_masked_dict()["ema_21_50_spread"] is None
    assert snaps[0].is_feature_valid("ema_21_50_spread") is False
    assert len(filter_valid_feature_snapshots(snaps)) == 0  # < 50 bars so core ema50 incomplete!

    pq_file = str(tmp_path / "masked_snaps.parquet")
    write_feature_snapshots_parquet(snaps, pq_file)
    reloaded = read_feature_snapshots_parquet(pq_file)
    assert reloaded[0].valid_mask == snaps[0].valid_mask
    assert reloaded[0].masked_values == snaps[0].masked_values
    assert reloaded[0].as_masked_dict()["ret_1"] is None
    assert reloaded[0].warmup_valid is False

    # Future leakage check & duplicate timestamp rejection
    t_cut = bars_gap[10].timestamp_end_utc
    snaps_cut = build_point_in_time_features(bars_gap, as_of_utc=t_cut, unsafe_diagnostic_bypass=True)
    snaps_11 = build_point_in_time_features(bars_gap[:11], unsafe_diagnostic_bypass=True)
    assert [s.content_sha256 for s in snaps_cut] == [s.content_sha256 for s in snaps_11]

    with pytest.raises(ValueError, match="Duplicate 5m timestamp"):
        compute_point_in_time_feature_matrix([bars_gap[0], bars_gap[0]])
