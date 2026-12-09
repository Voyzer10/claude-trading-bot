"""Gate 1 parity & safety regression tests for isolated H5 research modules.

Covers PT-01..PT-06, PT-08..PT-10A (pre-tick scope only), replay_audit / no_lookahead_violations,
RTX < 2020-04-03 cutoff, HQ-07 pre-tick enforcement, and 2026+ holdout isolation guards.
All tests run completely offline on synthetic fixtures without mutating frozen artifacts.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Sequence, Tuple

import pytest

from ml_data.phase2 import quality_restrictions as QR
from ml_data.phase2.bars import Bar, GapIndex
from ml_data.phase2.scanner_replay import rows_sha256
from ml_data.strategy_h5_research import (
    CANDIDATE_SCHEMA_VERSION,
    EXTRACTOR_VERSION,
    HoldoutBoundaryViolation,
    PreTickBoundaryError,
    assert_pre_tick_only,
)
from ml_data.strategy_h5_research import candidate_builder as CB
from ml_data.strategy_h5_research import structure_extractor as SE
from ml_data.strategy_h5_research.sufficiency import _dev_segments_only, run_dev_candidate_sufficiency
from scanner_v6.data.candle_models import CandleSeries
from scanner_v6.engine import no_lookahead_violations, replay_audit

UTC = timezone.utc
D = Decimal


def _make_bar(
    start: datetime,
    o: str,
    h: str,
    l: str,
    c: str,
    *,
    symbol: str = "SYN",
    exchange: str = "XNAS",
    idx: int = 0,
) -> Bar:
    return Bar(
        start=start,
        end=start + timedelta(minutes=5),
        open=D(o),
        high=D(h),
        low=D(l),
        close=D(c),
        volume=D("1000"),
        trading_date=start.date(),
        exchange=exchange,
        instrument_id=f"US:{exchange}:EQUITY:{symbol}#1",
        source_record_id=f"{symbol}:{idx}",
        calendar_version="test-cal-v1",
    )


def _session_bars(
    d: date,
    ohlc_list: Sequence[Tuple[float, float, float, float]],
    *,
    open_utc: datetime,
    symbol: str = "SYN",
    exchange: str = "XNAS",
    start_idx: int = 0,
    skip_first_bar: bool = False,
) -> List[Bar]:
    out: List[Bar] = []
    offset_bars = 1 if skip_first_bar else 0
    for k, (o, h, l, c) in enumerate(ohlc_list):
        ts = open_utc + timedelta(minutes=5 * (k + offset_bars))
        out.append(
            _make_bar(
                ts,
                f"{o:.2f}",
                f"{h:.2f}",
                f"{l:.2f}",
                f"{c:.2f}",
                symbol=symbol,
                exchange=exchange,
                idx=start_idx + k,
            )
        )
    return out


class _MockSessions:
    def __init__(self, close_overrides: Dict[date, time] | None = None) -> None:
        self.close_overrides = close_overrides or {}

    def bounds(self, exchange: str, day: date) -> Tuple[datetime, datetime]:
        # Standard NYSE/NASDAQ regular open 14:30 UTC (EST), close 21:00 UTC or override
        close_t = self.close_overrides.get(day, time(21, 0))
        return (
            datetime.combine(day, time(14, 30), tzinfo=UTC),
            datetime.combine(day, close_t, tzinfo=UTC),
        )


def _bullish_continuation_bars() -> List[Bar]:
    """Deterministic multi-day synthetic bars producing ESTABLISHED BULLISH + CONTINUATION BOS."""
    d1 = date(2024, 1, 2)
    d2 = date(2024, 1, 3)
    # Build two progressive higher highs & higher lows on day 1 so structure becomes BULLISH,
    # followed on day 2 by a clean continuation break with strong positive body displacement.
    # Each bar pattern ensures strict L2/R2 pivots and BULLISH establishment before d2 continuation.
    d1_ohlc: List[Tuple[float, float, float, float]] = [
        (100.0, 100.4, 99.6, 100.0),   # 0
        (100.0, 100.5, 99.7, 100.2),   # 1
        (100.2, 102.0, 100.1, 101.8),  # 2: SH1 = 102.0
        (101.8, 101.9, 100.9, 101.0),  # 3
        (101.0, 101.2, 100.2, 100.5),  # 4
        (100.5, 100.8, 99.8, 100.0),   # 5: SL1 = 99.8
        (100.0, 101.0, 100.0, 100.9),  # 6
        (100.9, 101.5, 100.6, 101.2),  # 7
        (101.2, 103.5, 101.0, 103.2),  # 8: BOS above SH1 (PRE_STRUCTURE) + SH2 = 103.5
        (103.2, 103.3, 102.4, 102.5),  # 9
        (102.5, 102.7, 101.9, 102.1),  # 10
        (102.1, 102.3, 101.2, 101.5),  # 11: SL2 = 101.2 (HL > 99.8)
        (101.5, 102.4, 101.4, 102.3),  # 12
        (102.3, 102.8, 102.0, 102.6),  # 13: SL2 confirms -> ESTABLISHED BULLISH
        (102.6, 103.0, 102.3, 102.8),  # 14
        (102.8, 103.2, 102.5, 103.0),  # 15
        (103.0, 104.2, 102.9, 103.9),  # 16: BOS above SH2 + SH3 = 104.2 (CONTINUATION on d1)
        (103.9, 104.0, 103.1, 103.3),  # 17
        (103.3, 103.6, 102.8, 103.0),  # 18
        (103.0, 103.2, 102.4, 102.7),  # 19: SL3 = 102.4
        (102.7, 103.4, 102.6, 103.3),  # 20
        (103.3, 103.9, 103.1, 103.7),  # 21
    ]
    # Add 14 tight consolidation bars on day 1 so n_warm == 36 (>= 35 min scan rows on day 2).
    for _ in range(14):
        d1_ohlc.append((103.5, 103.8, 103.2, 103.6))
    d2_ohlc: List[Tuple[float, float, float, float]] = []
    # Keep day 2 tight below 104.2 until bar k=6 creates SH_ref=105.0, then breakout strongly at k=16.
    px = 103.5
    for k in range(18):
        if k == 6:
            d2_ohlc.append((103.5, 105.0, 103.4, 103.9))  # new SH_ref = 105.0 without breaking SH3=104.2
            px = 103.9
        elif k in (7, 8, 9):
            d2_ohlc.append((px, px + 0.2, px - 0.3, px - 0.2))
            px -= 0.2
        elif k == 10:
            d2_ohlc.append((px, px + 0.2, 102.9, 103.2))  # HL = 102.9 (> SL3=102.4)
            px = 103.2
        elif k == 16:
            # Strong bullish breakout bar closing strictly > 105.0 with large body >> ATR14_pre
            d2_ohlc.append((103.8, 107.2, 103.7, 107.0))
            px = 107.0
        else:
            d2_ohlc.append((px, px + 0.20, px - 0.15, px + 0.02))
            px += 0.02

    bars = _session_bars(d1, d1_ohlc, open_utc=datetime(2024, 1, 2, 14, 30, tzinfo=UTC), start_idx=0)
    bars.extend(_session_bars(d2, d2_ohlc, open_utc=datetime(2024, 1, 3, 14, 30, tzinfo=UTC), start_idx=len(d1_ohlc)))
    return bars


# ------------------------------------------------------------------ PT-02 / PT-03 / PT-04 / PT-10A
def test_pt02_pt03_replay_audit_and_no_lookahead_pass_for_continuation_bos() -> None:
    bars = _bullish_continuation_bars()
    series = CandleSeries.from_rows([b.scanner_row() for b in bars], symbol="SYN", timeframe="5m")

    violations = no_lookahead_violations(SE.detect_continuation_bos, series)
    assert violations == []

    report = replay_audit(
        series,
        detector=SE.detect_continuation_bos,
        make_stream=SE.ContinuationBOSStream,
    )
    assert report.ok, f"replay_audit problems: {report.findings}"
    assert report.categories() == []


def test_pt01_pt04_pt05_pt10a_structure_extraction_split_reset_and_min_rows() -> None:
    bars = _bullish_continuation_bars()
    events_full, stats = SE.extract_structure_events(
        "SYN",
        bars,
        split_dates=[],
        compute_snapshot_sha256=True,
    )
    assert stats["trading_dates"] == 2
    assert stats["split_reset_days"] == 0
    assert len(events_full) >= 2
    # PT-10A: Day 2 must NOT re-emit Day 1 events, and snapshots must match canonical rows_sha256
    assert len({e.event_id for e in events_full}) == len(events_full)
    d2_events = [e for e in events_full if e.trading_date == date(2024, 1, 3)]
    assert len(d2_events) >= 1
    assert all(e.bos_role == "CONTINUATION" and e.pre_state == "BULLISH" for e in events_full)
    assert any(not e.below_min_scan_rows and e.protected_source in ("PB_ORIGIN", "SR2_FALLBACK") for e in d2_events)
    assert d2_events[-1].input_snapshot_sha256 == rows_sha256([b.scanner_row() for b in bars[: d2_events[-1].bar_index_in_window + 1]])

    # PT-01: split ex-date on day 2 resets the D4 window so day 2 starts from 0 rows (< 35 rows)
    events_split, split_stats = SE.extract_structure_events(
        "SYN",
        bars,
        split_dates=[date(2024, 1, 3)],
        compute_snapshot_sha256=False,
    )
    assert split_stats["split_reset_days"] == 1
    assert [e for e in events_split if e.trading_date == date(2024, 1, 3)] == []


# ------------------------------------------------------------------ PT-06 / PT-08 / PT-09 / Layer B pre-tick gates
def test_pt06_pt08_pt09_layer_b_pre_tick_gates_and_exclusions() -> None:
    d2 = date(2024, 1, 3)
    d1_bars = _bullish_continuation_bars()
    sessions = _MockSessions()
    cands, _ = CB.build_symbol_pre_tick_candidates(
        "SYN",
        d1_bars,
        split_dates=[],
        unsupported_ca_dates=[],
        min_clean_window_start_date=None,
        sessions=sessions,  # type: ignore[arg-type]
        gaps=GapIndex([]),
    )
    assert len(cands) >= 2
    # All candidates must obey strict pre-tick HQ-07 Option D invariants
    for c in cands:
        assert c.initial_stop_price is None
        assert c.stop_loss is None
        assert c.take_profit is None
        assert c.actual_entry_price is None
        assert c.r_initial_per_share is None
        assert c.tick_policy_status == "UNRESOLVED_HQ07_OPTION_D"
        assert c.candidate_schema_version == CANDIDATE_SCHEMA_VERSION
        assert c.extractor_version == EXTRACTOR_VERSION

    d2_cands = [c for c in cands if c.trading_date == d2]
    assert d2_cands[-1].candidate_status == CB.STATUS_PRE_TICK_ELIGIBLE
    assert d2_cands[-1].exclusion_reason is None
    assert Decimal(str(d2_cands[-1].displacement_ratio)) >= Decimal("1")

    # PT-06: NO_VALID_PROTECTED_SWING forces exclusion
    ev_no_prot = SE.extract_structure_events("SYN", d1_bars, split_dates=[], compute_snapshot_sha256=False)[0][-1]
    ev_fake_none = replace(ev_no_prot, protected_swing_id=None, protected_price=None, protected_source="NONE")
    c_no_prot = CB.build_pre_tick_candidate(
        ev_fake_none,
        window_upto_k=d1_bars[: ev_fake_none.bar_index_in_window + 1],
        session_bounds=sessions.bounds("XNAS", d2),
        unsupported_ca_dates=[],
        min_clean_window_start_date=None,
        window_dates=[date(2024, 1, 2), d2],
        missing_by_date={date(2024, 1, 2): [], d2: []},
        gaps=GapIndex([]),
    )
    assert c_no_prot.candidate_status == CB.STATUS_EXCLUDED
    assert c_no_prot.exclusion_reason == CB.EXCLUSION_NO_PROTECTED_SWING

    # PT-08: weak displacement body (< 1.0 * ATR14_pre) triggers DISPLACEMENT_BELOW_THRESHOLD
    bars_weak = list(d1_bars)
    idx_last = ev_no_prot.bar_index_in_window
    orig = bars_weak[idx_last]
    # Keep high/close > 105.0 ref, open almost equal to close so body is tiny (0.10 vs ATR ~ 0.6+)
    bars_weak[idx_last] = Bar(
        orig.start, orig.end, D("106.95"), D("107.20"), D("106.80"), D("107.00"),
        orig.volume, orig.trading_date, orig.exchange, orig.instrument_id, orig.source_record_id, orig.calendar_version
    )
    c_weak = CB.build_pre_tick_candidate(
        ev_no_prot,
        window_upto_k=bars_weak[: idx_last + 1],
        session_bounds=sessions.bounds("XNAS", d2),
        unsupported_ca_dates=[],
        min_clean_window_start_date=None,
        window_dates=[date(2024, 1, 2), d2],
        missing_by_date={date(2024, 1, 2): [], d2: []},
        gaps=GapIndex([]),
    )
    assert c_weak.candidate_status == CB.STATUS_EXCLUDED
    assert c_weak.exclusion_reason == CB.EXCLUSION_DISPLACEMENT

    # PT-09: first-bar-of-session (gap-resume first present bar when 09:30 missing) + early-close 13:00 flat cutoff
    ev_first_present = replace(ev_no_prot, is_session_first_present_bar=True)
    c_first = CB.build_pre_tick_candidate(
        ev_first_present,
        window_upto_k=d1_bars[: idx_last + 1],
        session_bounds=sessions.bounds("XNAS", d2),
        unsupported_ca_dates=[],
        min_clean_window_start_date=None,
        window_dates=[date(2024, 1, 2), d2],
        missing_by_date={date(2024, 1, 2): [], d2: []},
        gaps=GapIndex([]),
    )
    assert c_first.candidate_status == CB.STATUS_EXCLUDED
    assert c_first.exclusion_reason == CB.EXCLUSION_FIRST_BAR
    assert c_first.is_first_bar_of_session is True

    early_sessions = _MockSessions(close_overrides={d2: time(16, 0)})  # e.g. early close at 16:00 UTC (after bar at 15:55+)
    # bar index on day 2 at 15:55 UTC ends at 16:00 UTC -> >= close - 5m
    early_close_bounds = (datetime(2024, 1, 3, 14, 30, tzinfo=UTC), ev_no_prot.decision_ts_utc + timedelta(minutes=5))
    c_early = CB.build_pre_tick_candidate(
        ev_no_prot,
        window_upto_k=d1_bars[: idx_last + 1],
        session_bounds=early_close_bounds,
        unsupported_ca_dates=[],
        min_clean_window_start_date=None,
        window_dates=[date(2024, 1, 2), d2],
        missing_by_date={date(2024, 1, 2): [], d2: []},
        gaps=GapIndex([]),
    )
    assert c_early.at_or_after_calendar_flat_cutoff is True
    assert early_sessions.bounds("XNAS", d2)[1].hour == 16


# ------------------------------------------------------------------ Safety, RTX Cutoff, Holdout & Pre-Tick Guards
def test_gate1_rtx_cutoff_quarantine_and_boundary_guards() -> None:
    with pytest.raises(PreTickBoundaryError):
        assert_pre_tick_only(tick_size=Decimal("0.01"))
    with pytest.raises(PreTickBoundaryError):
        assert_pre_tick_only(apply_tick_rounding=True)
    with pytest.raises(PreTickBoundaryError):
        assert_pre_tick_only(compute_stop_loss=True)
    with pytest.raises(PreTickBoundaryError):
        assert_pre_tick_only(simulate_outcomes=True)

    # 2026+ bar rejected by Layer A holdout guard
    b_2026 = _make_bar(datetime(2026, 1, 2, 14, 30, tzinfo=UTC), "10.00", "10.10", "9.90", "10.05")
    with pytest.raises(HoldoutBoundaryViolation):
        SE.extract_structure_events("SYN", [b_2026], split_dates=[])

    # Serial workers guard in sufficiency runner
    with pytest.raises(ValueError, match="workers=1"):
        run_dev_candidate_sufficiency(workers=2)

    # 2026 segments filtered out before reading Parquet
    dev_segs, skipped = _dev_segments_only([
        {"actual_start_utc": "2025-01-02T09:00:00+00:00", "actual_end_utc": "2025-12-31T21:00:00+00:00"},
        {"actual_start_utc": "2026-01-02T09:00:00+00:00", "actual_end_utc": "2026-11-27T21:00:00+00:00"},
    ])
    assert len(dev_segs) == 1 and skipped == 1

    # RTX pre-2020-04-03 cutoff enforced even if explicit cutoff omitted
    d_rtx_bars = [
        Bar(
            datetime(2020, 4, 1, 14, 30, tzinfo=UTC) + timedelta(minutes=5 * i),
            datetime(2020, 4, 1, 14, 35, tzinfo=UTC) + timedelta(minutes=5 * i),
            D("50"), D("51"), D("49"), D("50.5"), D("100"),
            date(2020, 4, 1), "XNYS", "US:XNYS:EQUITY:RTX#1", f"RTX:{i}", "test-cal-v1"
        )
        for i in range(40)
    ]
    fake_ev = SE.H5StructureEvent(
        event_id="ev1", extractor_version=EXTRACTOR_VERSION, symbol="RTX",
        instrument_id="US:XNYS:EQUITY:RTX#1", exchange="XNYS",
        trading_date=date(2020, 4, 1),
        decision_bar_start_utc=d_rtx_bars[-1].start,
        decision_ts_utc=d_rtx_bars[-1].end,
        direction="BULLISH", side="long", bos_id="bos:bullish:sw1",
        bos_role="CONTINUATION", broken_swing_id="sw1", broken_swing_price=50.4,
        pre_state="BULLISH", post_state="BULLISH",
        same_bar_choch=False, same_bar_opposite_bos=False,
        protected_swing_id="sw0", protected_price=49.5, protected_source="PB_ORIGIN",
        is_session_first_present_bar=False, below_min_scan_rows=False,
        window_start_date=date(2020, 4, 1), window_rows=40, window_sessions=1,
        split_reset=False, n_warm=0, bar_index_in_window=39, bar_index_in_day=39,
        decision_bar_source_record_id="RTX:39", window_first_source_record_id="RTX:0",
        input_snapshot_sha256="0" * 64,
    )
    c_rtx = CB.build_pre_tick_candidate(
        fake_ev,
        window_upto_k=d_rtx_bars,
        session_bounds=(datetime(2020, 4, 1, 13, 30, tzinfo=UTC), datetime(2020, 4, 1, 20, 0, tzinfo=UTC)),
        unsupported_ca_dates=[],
        min_clean_window_start_date=None,
        window_dates=[date(2020, 4, 1)],
        missing_by_date={date(2020, 4, 1): []},
        gaps=GapIndex([]),
    )
    assert c_rtx.candidate_status == CB.STATUS_EXCLUDED
    assert c_rtx.exclusion_reason == CB.EXCLUSION_RTX_PRE_CUTOFF
    assert c_rtx.quality_restriction_state == QR.COMPLETE
