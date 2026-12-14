"""Synthetic quarantine & execution-contract tests for H5 Gate 2B.

Uses strictly small in-memory synthetic 5m REGULAR fixtures (<= 10 bars per test).
Zero historical Parquet reads, zero 93-symbol scans, zero outcome persistence.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List

import pytest

from ml_data.phase2 import quality_restrictions as QR
from ml_data.strategy_h5_research import HoldoutBoundaryViolation
from ml_data.strategy_h5_research.models import (
    ExecutionState,
    ExitReason,
    NON_EXECUTABLE_SYNTHETIC_OUTCOME_NOTICE,
    QuarantineCategory,
    SyntheticBarInput,
    SyntheticContractValidationError,
    sha256_canonical,
)
from ml_data.strategy_h5_research.quarantine import (
    classify_instrument_eligibility,
    classify_stop_observation_gap,
    classify_tick_policy_eligibility,
    classify_window_and_ca_quarantine,
    resolve_quarantine_precedence,
)
from ml_data.strategy_h5_research.synthetic_execution import (
    EXCLUSION_ENTRY_AT_OR_AFTER_FLAT,
    EXCLUSION_NO_NEXT_BAR_IN_SESSION,
    EXCLUSION_POSITION_OPEN,
    evaluate_position_exit,
    evaluate_single_candidate_contract,
)

UTC = timezone.utc
D2024 = date(2024, 6, 12)
BASE_T0 = datetime(2024, 6, 12, 15, 0, tzinfo=UTC)
FLAT_UTC = datetime(2024, 6, 12, 19, 55, tzinfo=UTC)
DEV_END_UTC = datetime(2025, 12, 31, 21, 0, tzinfo=UTC)


def _bar(
    start: datetime,
    o: str,
    h: str,
    l: str,
    c: str,
    *,
    sym: str = "AAPL",
    exchange: str = "XNAS",
) -> SyntheticBarInput:
    return SyntheticBarInput(
        start=start,
        end=start + timedelta(minutes=5),
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(l),
        close=Decimal(c),
        volume=Decimal("1000"),
        trading_date=start.date(),
        exchange=exchange,
        instrument_id=f"US:{exchange}:EQUITY:{sym}#1",
        source_record_id=f"rec_{int(start.timestamp())}",
    )


def _cand(
    *,
    symbol: str = "AAPL",
    exchange: str = "XNAS",
    trading_date: date = D2024,
    dec_start: datetime = BASE_T0,
    side: str = "long",
    proposed_entry: str = "102.00",
    raw_protected_price: str = "100.02",
    quality_state: str = QR.COMPLETE,
    missing_bars: Dict[str, int] | None = None,
    unsupported_ca: List[str] | None = None,
    status: str = "PRE_TICK_ELIGIBLE",
) -> Dict[str, Any]:
    return {
        "candidate_id": f"cand_{symbol}_{side}_{int(dec_start.timestamp())}",
        "event_id": f"evt_{symbol}_{side}_{int(dec_start.timestamp())}",
        "symbol": symbol,
        "instrument_id": f"US:{exchange}:EQUITY:{symbol}#1",
        "exchange": exchange,
        "trading_date": trading_date,
        "decision_bar_start_utc": dec_start,
        "decision_ts_utc": dec_start + timedelta(minutes=5),
        "side": side,
        "proposed_entry": proposed_entry,
        "raw_protected_price": raw_protected_price,
        "quality_restriction_state": quality_state,
        "input_window_missing_bars": missing_bars or {},
        "unsupported_ca_in_window": unsupported_ca or [],
        "candidate_status": status,
        "partition": "DEVELOPMENT",
        "input_snapshot_sha256": "a" * 64,
    }


def test_stop_gap_versus_candle_touch_proxy_xor() -> None:
    """9. Post-entry STOP_GAP fires exclusively at bar.open (never double-counted as STOP)."""
    bars = [
        _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10"),
        # Post-entry gap-down open 99.40 <= stop(100.00) AND low 99.00 <= stop(100.00)
        _bar(BASE_T0 + timedelta(minutes=10), "99.40", "100.20", "99.00", "99.60"),
    ]
    res = evaluate_single_candidate_contract(
        candidate=_cand(side="long", raw_protected_price="100.02"),
        day_bars=bars,
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res.execution_state == ExecutionState.EXITED
    assert res.trigger_and_fill is not None
    assert res.trigger_and_fill.exit_reason == ExitReason.STOP_GAP
    assert res.trigger_and_fill.base_synthetic_exit_fill == Decimal("99.40")
    assert res.trigger_and_fill.exit_idx == 2
    assert res.trigger_and_fill.entry_bar_stop_touch is False
    assert res.risk_accounting is not None
    assert res.risk_accounting.initial_stop == Decimal("100.00")
    assert res.risk_accounting.gross_r < Decimal("-1")


def test_exact_at_stop_touch_boundary_and_short_touch() -> None:
    """10. Exact bar.low == stop (Long) and bar.high == stop (Short) trigger STOP."""
    bars_long = [
        _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.40", "101.00", "102.10"),
        _bar(BASE_T0 + timedelta(minutes=10), "100.50", "100.80", "100.00", "100.60"),
    ]
    res_l = evaluate_single_candidate_contract(
        candidate=_cand(side="long", raw_protected_price="100.02"),
        day_bars=bars_long,
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_l.trigger_and_fill is not None
    assert res_l.trigger_and_fill.exit_reason == ExitReason.STOP
    assert res_l.trigger_and_fill.stop_exact_touch_tie is True
    assert res_l.trigger_and_fill.base_synthetic_exit_fill == Decimal("100.00")

    bars_short = [
        _bar(BASE_T0, "99.00", "99.20", "97.80", "98.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "98.00", "99.00", "97.50", "97.90"),
        _bar(BASE_T0 + timedelta(minutes=10), "99.50", "100.00", "99.10", "99.20"),
    ]
    res_s = evaluate_single_candidate_contract(
        candidate=_cand(side="short", proposed_entry="98.00", raw_protected_price="99.98"),
        day_bars=bars_short,
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_s.trigger_and_fill is not None
    assert res_s.trigger_and_fill.exit_reason == ExitReason.STOP
    assert res_s.trigger_and_fill.stop_exact_touch_tie is True
    assert res_s.trigger_and_fill.base_synthetic_exit_fill == Decimal("100.00")


def test_active_entry_index_stop_touch_conservative_handling() -> None:
    """11. Entry bar opening safely above stop yet touching stop intrabar exits immediately on entry_idx."""
    bars = [
        _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00"),
        # Opens 101.00 > stop(100.00), touches 99.80 <= 100.00, closes higher at 102.50
        _bar(BASE_T0 + timedelta(minutes=5), "101.00", "102.60", "99.80", "102.50"),
    ]
    res = evaluate_single_candidate_contract(
        candidate=_cand(side="long", raw_protected_price="100.02"),
        day_bars=bars,
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res.execution_state == ExecutionState.EXITED
    assert res.trigger_and_fill is not None
    assert res.trigger_and_fill.exit_reason == ExitReason.STOP
    assert res.trigger_and_fill.exit_idx == 1
    assert res.trigger_and_fill.entry_bar_stop_touch is True
    assert res.trigger_and_fill.base_synthetic_exit_fill == Decimal("100.00")


def test_stop_versus_timeout_precedence_and_early_close() -> None:
    """12. HQ-09/HQ-10 STOP strictly precedes TIMEOUT when bar.end == flat (incl. early close)."""
    early_flat = datetime(2024, 6, 12, 16, 55, tzinfo=UTC)
    bars_conflict = [
        _bar(early_flat - timedelta(minutes=10), "101.00", "102.20", "100.80", "102.00"),
        _bar(early_flat - timedelta(minutes=5), "102.00", "102.50", "99.90", "102.40"),
    ]
    res_stop = evaluate_single_candidate_contract(
        candidate=_cand(dec_start=early_flat - timedelta(minutes=10)),
        day_bars=bars_conflict,
        flat_ts_utc=early_flat,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_stop.trigger_and_fill is not None
    assert res_stop.trigger_and_fill.exit_reason == ExitReason.STOP
    assert res_stop.trigger_and_fill.stop_and_flat_same_bar is True

    bars_clean_flat = [
        _bar(early_flat - timedelta(minutes=10), "101.00", "102.20", "100.80", "102.00"),
        _bar(early_flat - timedelta(minutes=5), "102.00", "103.50", "101.10", "103.20"),
    ]
    res_to = evaluate_single_candidate_contract(
        candidate=_cand(dec_start=early_flat - timedelta(minutes=10)),
        day_bars=bars_clean_flat,
        flat_ts_utc=early_flat,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_to.trigger_and_fill is not None
    assert res_to.trigger_and_fill.exit_reason == ExitReason.TIMEOUT
    assert res_to.trigger_and_fill.base_synthetic_exit_fill == Decimal("103.20")


def test_missing_regular_session_bar_quarantine_not_tick_failure() -> None:
    """13. Missing lookback bars produce DATA_COVERAGE_GAP (never UNVERIFIED_TICK_POLICY); path gap produces STOP_OBSERVATION_INCOMPLETE."""
    # Case A: lookback PROVIDER_DATA_GAP on clean $150 AAPL -> DATA_COVERAGE_GAP
    bars = [
        _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10"),
    ]
    res_gap = evaluate_single_candidate_contract(
        candidate=_cand(quality_state=QR.QUARANTINED, missing_bars={"PROVIDER_DATA_GAP": 2}),
        day_bars=bars,
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_gap.execution_state == ExecutionState.QUARANTINED
    assert res_gap.quarantine_decision is not None
    assert res_gap.quarantine_decision["category"] == QuarantineCategory.DATA_COVERAGE_GAP.value
    assert res_gap.quarantine_decision["category"] != QuarantineCategory.UNVERIFIED_TICK_POLICY.value

    # Case B: post-entry missing 5m bar before flat -> STOP_OBSERVATION_INCOMPLETE
    bars_missing_path = [
        _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10"),
        _bar(BASE_T0 + timedelta(minutes=15), "102.10", "102.80", "101.50", "102.60"),
    ]
    res_obs = evaluate_single_candidate_contract(
        candidate=_cand(),
        day_bars=bars_missing_path,
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_obs.execution_state == ExecutionState.STOP_OBSERVATION_INCOMPLETE
    assert res_obs.quarantine_decision is not None
    assert res_obs.quarantine_decision["category"] == QuarantineCategory.STOP_OBSERVATION_INCOMPLETE.value
    assert res_obs.quarantine_decision["scope"] == "CANDIDATE"

    # Case C: right-censored at data_end
    bars_dev_end = [
        _bar(DEV_END_UTC - timedelta(minutes=10), "101.00", "102.20", "100.80", "102.00"),
        _bar(DEV_END_UTC - timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10"),
    ]
    res_rc = evaluate_single_candidate_contract(
        candidate=_cand(trading_date=date(2025, 12, 31), dec_start=DEV_END_UTC - timedelta(minutes=10)),
        day_bars=bars_dev_end,
        flat_ts_utc=DEV_END_UTC + timedelta(minutes=10) if False else datetime(2025, 12, 31, 21, 5, tzinfo=UTC),
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_rc.execution_state == ExecutionState.STOP_OBSERVATION_INCOMPLETE
    assert res_rc.quarantine_decision is not None
    assert res_rc.quarantine_decision["scope"] == "RIGHT_CENSORED"


def test_corporate_action_and_unsupported_instrument_quarantine() -> None:
    """14 & 15. RTX < 2020-04-03 triggers CA interval quarantine; QQQ / pre-IPO triggers UNSUPPORTED_INSTRUMENT."""
    bars = [
        _bar(datetime(2020, 4, 2, 15, 0, tzinfo=UTC), "101.00", "102.20", "100.80", "102.00", sym="RTX", exchange="XNYS"),
        _bar(datetime(2020, 4, 2, 15, 5, tzinfo=UTC), "102.00", "102.50", "101.00", "102.10", sym="RTX", exchange="XNYS"),
    ]
    res_ca = evaluate_single_candidate_contract(
        candidate=_cand(
            symbol="RTX",
            exchange="XNYS",
            trading_date=date(2020, 4, 2),
            dec_start=datetime(2020, 4, 2, 15, 0, tzinfo=UTC),
        ),
        day_bars=bars,
        flat_ts_utc=datetime(2020, 4, 2, 19, 55, tzinfo=UTC),
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_ca.execution_state == ExecutionState.QUARANTINED
    assert res_ca.quarantine_decision["category"] == QuarantineCategory.CORPORATE_ACTION_UNVERIFIED.value
    assert res_ca.quarantine_decision["scope"] == "SYMBOL_DATE_INTERVAL"

    res_qqq = evaluate_single_candidate_contract(
        candidate=_cand(symbol="QQQ"),
        day_bars=[_bar(BASE_T0, "101.00", "102.20", "100.80", "102.00", sym="QQQ")],
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
        eligible_symbols=frozenset({"AAPL", "MSFT"}),
    )
    assert res_qqq.execution_state == ExecutionState.QUARANTINED
    assert res_qqq.quarantine_decision["category"] == QuarantineCategory.UNSUPPORTED_INSTRUMENT.value
    assert res_qqq.quarantine_decision["scope"] == "INSTRUMENT"

    res_ipo = evaluate_single_candidate_contract(
        candidate=_cand(symbol="ABNB"),
        day_bars=[_bar(BASE_T0, "101.00", "102.20", "100.80", "102.00", sym="ABNB")],
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
        listing_start_date=date(2024, 6, 15),
    )
    assert res_ipo.execution_state == ExecutionState.QUARANTINED
    assert res_ipo.quarantine_decision["category"] == QuarantineCategory.UNSUPPORTED_INSTRUMENT.value
    assert res_ipo.quarantine_decision["scope"] == "SYMBOL_DATE_INTERVAL"


def test_five_state_quarantine_precedence_and_no_silent_drops() -> None:
    """16. Precedence order UNSUPPORTED > CA > TICK > GAP > STOP_OBS preserves secondary flags."""
    q1 = classify_stop_observation_gap(reason="MISSING_BAR_IN_PATH")
    q2 = classify_window_and_ca_quarantine(
        symbol="RTX",
        trading_date=date(2020, 4, 1),
        quality_restriction_state=QR.QUARANTINED,
        input_window_missing_bars={"PROVIDER_DATA_GAP": 3},
    )
    q3 = classify_tick_policy_eligibility(trading_date=date(2024, 6, 12), exchange="UNKNOWN")
    q4 = classify_instrument_eligibility(
        symbol="BAD",
        instrument_id="US:XNAS:EQUITY:BAD#1",
        trading_date=date(2024, 6, 12),
        eligible_symbols=frozenset({"AAPL"}),
    )
    assert q3 is not None and q4 is not None
    resolved = resolve_quarantine_precedence([q1, *q2, q3, q4])
    assert resolved is not None
    assert resolved.category == QuarantineCategory.UNSUPPORTED_INSTRUMENT
    assert resolved.secondary_categories == (
        QuarantineCategory.CORPORATE_ACTION_UNVERIFIED,
        QuarantineCategory.UNVERIFIED_TICK_POLICY,
        QuarantineCategory.DATA_COVERAGE_GAP,
        QuarantineCategory.STOP_OBSERVATION_INCOMPLETE,
    )


def test_session_overlap_flat_duplicate_and_deterministic_provenance() -> None:
    """18. Overlap HQ-13, flat boundary, duplicate timestamp rejection, and deterministic JSON/SHA provenance."""
    bars = [
        _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10"),
        _bar(BASE_T0 + timedelta(minutes=10), "102.10", "102.60", "101.40", "102.50"),
    ]
    r1 = evaluate_single_candidate_contract(
        candidate=_cand(),
        day_bars=bars,
        flat_ts_utc=BASE_T0 + timedelta(minutes=15),
        dev_data_end_utc=DEV_END_UTC,
    )
    r2 = evaluate_single_candidate_contract(
        candidate=_cand(),
        day_bars=bars,
        flat_ts_utc=BASE_T0 + timedelta(minutes=15),
        dev_data_end_utc=DEV_END_UTC,
    )
    assert sha256_canonical(r1.to_dict()) == sha256_canonical(r2.to_dict())
    assert r1.disclaimer_notice == NON_EXECUTABLE_SYNTHETIC_OUTCOME_NOTICE
    assert r1.outcome_id and r1.bars_day_sha256

    # HQ-13 active position overlap vs exact exit_ts_utc allowed boundary
    res_overlap = evaluate_single_candidate_contract(
        candidate=_cand(),
        day_bars=bars,
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
        active_exit_ts_utc=BASE_T0 + timedelta(minutes=10),
        blocking_candidate_id="prev_cand_1",
    )
    assert res_overlap.execution_state == ExecutionState.EXCLUDED
    assert res_overlap.exclusion_reason == EXCLUSION_POSITION_OPEN
    assert res_overlap.blocking_candidate_id == "prev_cand_1"

    res_at_flat = evaluate_single_candidate_contract(
        candidate=_cand(),
        day_bars=bars,
        flat_ts_utc=BASE_T0 + timedelta(minutes=5),
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_at_flat.exclusion_reason == EXCLUSION_ENTRY_AT_OR_AFTER_FLAT

    res_no_next = evaluate_single_candidate_contract(
        candidate=_cand(),
        day_bars=bars[:1],
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_no_next.exclusion_reason == EXCLUSION_NO_NEXT_BAR_IN_SESSION

    with pytest.raises(SyntheticContractValidationError):
        evaluate_single_candidate_contract(
            candidate=_cand(),
            day_bars=[bars[0], bars[0]],
            flat_ts_utc=FLAT_UTC,
            dev_data_end_utc=DEV_END_UTC,
        )

    cand_holdout = _cand(trading_date=date(2026, 1, 2), dec_start=datetime(2026, 1, 2, 15, 0, tzinfo=UTC))
    with pytest.raises(HoldoutBoundaryViolation):
        evaluate_single_candidate_contract(
            candidate=cand_holdout,
            day_bars=[],
            flat_ts_utc=FLAT_UTC,
            dev_data_end_utc=DEV_END_UTC,
        )


# ------------------------------------------------------------------ F-01 / F-02 / F-03 / F-05 Gate 2B-H Regression Tests
def test_bar_identity_wrong_exchange_session_continuity_and_closures() -> None:
    """F-01/F-05: Reject cross-instrument/exchange/date & out-of-session bars; bridge holidays/weekends cleanly."""
    b0 = _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00")
    b1_good = _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10")
    b1_other_sym = _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10", sym="MSFT")
    b1_other_exch = SyntheticBarInput(
        start=BASE_T0 + timedelta(minutes=5),
        end=BASE_T0 + timedelta(minutes=10),
        open=Decimal("102.00"),
        high=Decimal("102.50"),
        low=Decimal("101.00"),
        close=Decimal("102.10"),
        volume=Decimal("1000"),
        trading_date=D2024,
        exchange="XNYS",
        instrument_id="US:XNAS:EQUITY:AAPL#1",
        source_record_id="rec_wrong_exch",
    )

    with pytest.raises(SyntheticContractValidationError, match="instrument_id"):
        evaluate_single_candidate_contract(
            candidate=_cand(),
            day_bars=[b0, b1_other_sym],
            flat_ts_utc=FLAT_UTC,
            dev_data_end_utc=DEV_END_UTC,
        )

    with pytest.raises(SyntheticContractValidationError, match="exchange"):
        evaluate_single_candidate_contract(
            candidate=_cand(),
            day_bars=[b0, b1_other_exch],
            flat_ts_utc=FLAT_UTC,
            dev_data_end_utc=DEV_END_UTC,
        )

    res_bad_exch = evaluate_single_candidate_contract(
        candidate=_cand(exchange="BATS"),
        day_bars=[
            _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00", exchange="BATS"),
            _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10", exchange="BATS"),
        ],
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_bad_exch.execution_state == ExecutionState.QUARANTINED
    assert res_bad_exch.quarantine_decision["category"] == QuarantineCategory.UNVERIFIED_TICK_POLICY.value
    assert res_bad_exch.quarantine_decision["scope"] == "INSTRUMENT"

    cand_bad_dur = _cand()
    cand_bad_dur["decision_ts_utc"] = BASE_T0 + timedelta(minutes=1)
    with pytest.raises(SyntheticContractValidationError, match="5m"):
        evaluate_single_candidate_contract(
            candidate=cand_bad_dur,
            day_bars=[b0, b1_good],
            flat_ts_utc=FLAT_UTC,
            dev_data_end_utc=DEV_END_UTC,
        )

    # Out-of-session bar outside supplied regular-session interval fails closed
    session_iv = [(BASE_T0, BASE_T0 + timedelta(minutes=15))]
    b_after = _bar(BASE_T0 + timedelta(minutes=15), "102.10", "102.50", "101.80", "102.40")
    with pytest.raises(SyntheticContractValidationError, match="out-of-session"):
        evaluate_single_candidate_contract(
            candidate=_cand(),
            day_bars=[b0, b1_good, _bar(BASE_T0 + timedelta(minutes=10), "102.10", "102.50", "101.80", "102.30"), b_after],
            flat_ts_utc=BASE_T0 + timedelta(minutes=15),
            dev_data_end_utc=DEV_END_UTC,
            expected_session_intervals_utc=session_iv,
        )

    # Pre-decision unexpected missing active-session bar inside active interval -> DATA_COVERAGE_GAP (not UNVERIFIED_TICK_POLICY)
    res_pre_gap = evaluate_single_candidate_contract(
        candidate=_cand(dec_start=BASE_T0 + timedelta(minutes=10)),
        day_bars=[b0, _bar(BASE_T0 + timedelta(minutes=10), "102.10", "102.40", "101.20", "102.20"), _bar(BASE_T0 + timedelta(minutes=15), "102.20", "102.60", "101.80", "102.50")],
        flat_ts_utc=BASE_T0 + timedelta(minutes=20),
        dev_data_end_utc=DEV_END_UTC,
        expected_session_intervals_utc=[(BASE_T0, BASE_T0 + timedelta(minutes=20))],
    )
    assert res_pre_gap.execution_state == ExecutionState.QUARANTINED
    assert res_pre_gap.quarantine_decision["category"] == QuarantineCategory.DATA_COVERAGE_GAP.value

    # Weekend / holiday closure bridge: Friday close 21:00 UTC -> Monday open 14:30 UTC (after weekend, not DATA_COVERAGE_GAP)
    fri_open = datetime(2024, 6, 14, 20, 50, tzinfo=UTC)
    fri_end = datetime(2024, 6, 14, 21, 0, tzinfo=UTC)
    mon_open = datetime(2024, 6, 17, 14, 30, tzinfo=UTC)
    mon_flat = datetime(2024, 6, 17, 14, 40, tzinfo=UTC)
    multi_bars = [
        _bar(fri_open, "101.00", "102.20", "100.80", "102.00"),
        _bar(fri_open + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10"),
        _bar(mon_open, "102.10", "102.60", "101.40", "102.50"),
        _bar(mon_open + timedelta(minutes=5), "102.50", "103.00", "102.00", "102.90"),
    ]
    exit_weekend = evaluate_position_exit(
        day_bars=multi_bars,
        entry_idx=1,
        side="long",
        quantized_synthetic_stop=Decimal("100.00"),
        flat_ts_utc=mon_flat,
        dev_data_end_utc=DEV_END_UTC,
        expected_session_intervals_utc=[(fri_open, fri_end), (mon_open, mon_flat)],
    )
    assert not hasattr(exit_weekend, "category")
    assert exit_weekend.exit_reason == ExitReason.TIMEOUT
    assert exit_weekend.base_synthetic_exit_fill == Decimal("102.90")

    # Multi-session bars without expected_session_intervals_utc fail closed instead of guessing closures
    with pytest.raises(SyntheticContractValidationError, match="session intervals"):
        evaluate_position_exit(
            day_bars=multi_bars,
            entry_idx=1,
            side="long",
            quantized_synthetic_stop=Decimal("100.00"),
            flat_ts_utc=mon_flat,
            dev_data_end_utc=DEV_END_UTC,
        )


def test_fail_closed_missing_empty_and_unknown_quality_restriction_states() -> None:
    """F-02/F-05: Missing/None fails closed via validation; empty/unknown/contradictory metadata -> DATA_COVERAGE_GAP."""
    bars = [
        _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.60", "101.20", "102.50"),
    ]
    flat_short = BASE_T0 + timedelta(minutes=10)

    cand_missing_qr = _cand()
    del cand_missing_qr["quality_restriction_state"]
    with pytest.raises(SyntheticContractValidationError):
        evaluate_single_candidate_contract(
            candidate=cand_missing_qr,
            day_bars=bars,
            flat_ts_utc=flat_short,
            dev_data_end_utc=DEV_END_UTC,
        )

    cand_none_missing = _cand()
    cand_none_missing["input_window_missing_bars"] = None
    with pytest.raises(SyntheticContractValidationError):
        evaluate_single_candidate_contract(
            candidate=cand_none_missing,
            day_bars=bars,
            flat_ts_utc=flat_short,
            dev_data_end_utc=DEV_END_UTC,
        )

    for bad_state, miss_map in [
        ("", {}),
        ("UNKNOWN_STATE", {}),
        (QR.COMPLETE, {"PROVIDER_DATA_GAP": 1}),
        (QR.COMPLETE, {"VERIFIED_NO_TRADE": 1}),
        (QR.VERIFIED_MARKET_EVENT, {}),
    ]:
        res_bad = evaluate_single_candidate_contract(
            candidate=_cand(quality_state=bad_state, missing_bars=miss_map),
            day_bars=bars,
            flat_ts_utc=flat_short,
            dev_data_end_utc=DEV_END_UTC,
        )
        assert res_bad.execution_state == ExecutionState.QUARANTINED
        assert res_bad.quarantine_decision["category"] == QuarantineCategory.DATA_COVERAGE_GAP.value
        assert res_bad.quarantine_decision["category"] != QuarantineCategory.UNVERIFIED_TICK_POLICY.value

    res_verified_halt = evaluate_single_candidate_contract(
        candidate=_cand(quality_state=QR.VERIFIED_MARKET_EVENT, missing_bars={"VERIFIED_MARKET_WIDE_HALT": 1}),
        day_bars=bars,
        flat_ts_utc=flat_short,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_verified_halt.execution_state == ExecutionState.EXITED


def test_short_post_entry_stop_gap_and_exact_open_tie() -> None:
    """F-05: Short STOP_GAP and exact bar.open == stop tie trigger STOP_GAP at bar.open."""
    bars_short_gap = [
        _bar(BASE_T0, "99.00", "99.20", "97.80", "98.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "98.00", "99.00", "97.50", "97.90"),
        _bar(BASE_T0 + timedelta(minutes=10), "100.40", "100.80", "99.90", "100.20"),
    ]
    res_sg = evaluate_single_candidate_contract(
        candidate=_cand(side="short", proposed_entry="98.00", raw_protected_price="99.98"),
        day_bars=bars_short_gap,
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_sg.trigger_and_fill is not None
    assert res_sg.trigger_and_fill.exit_reason == ExitReason.STOP_GAP
    assert res_sg.trigger_and_fill.base_synthetic_exit_fill == Decimal("100.40")
    assert res_sg.risk_accounting is not None and res_sg.risk_accounting.gross_r < Decimal("-1")

    bars_short_tie = [
        _bar(BASE_T0, "99.00", "99.20", "97.80", "98.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "98.00", "99.00", "97.50", "97.90"),
        _bar(BASE_T0 + timedelta(minutes=10), "100.00", "100.50", "99.60", "100.20"),
    ]
    res_tie = evaluate_single_candidate_contract(
        candidate=_cand(side="short", proposed_entry="98.00", raw_protected_price="99.98"),
        day_bars=bars_short_tie,
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_tie.trigger_and_fill is not None
    assert res_tie.trigger_and_fill.exit_reason == ExitReason.STOP_GAP
    assert res_tie.trigger_and_fill.base_synthetic_exit_fill == Decimal("100.00")


def test_hq13_exact_exit_timestamp_reentry_allowed_and_rtx_cutoff_boundary() -> None:
    """F-05: HQ-13 permits exact entry_ts == active_exit_ts_utc and RTX 2020-04-03 clears CA cutoff."""
    bars = [
        _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10"),
        _bar(BASE_T0 + timedelta(minutes=10), "102.10", "102.60", "101.40", "102.50"),
    ]
    # Exact tie: prev position exited at BASE_T0 + 5m == new entry_bar.start -> permitted
    res_exact = evaluate_single_candidate_contract(
        candidate=_cand(),
        day_bars=bars,
        flat_ts_utc=BASE_T0 + timedelta(minutes=15),
        dev_data_end_utc=DEV_END_UTC,
        active_exit_ts_utc=BASE_T0 + timedelta(minutes=5),
        blocking_candidate_id="prev_cand_exact",
    )
    assert res_exact.execution_state == ExecutionState.EXITED

    rtx_day = date(2020, 4, 3)
    rtx_t0 = datetime(2020, 4, 3, 15, 0, tzinfo=UTC)
    rtx_bars = [
        _bar(rtx_t0, "101.00", "102.20", "100.80", "102.00", sym="RTX", exchange="XNYS"),
        _bar(rtx_t0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10", sym="RTX", exchange="XNYS"),
    ]
    res_rtx_ok = evaluate_single_candidate_contract(
        candidate=_cand(symbol="RTX", exchange="XNYS", trading_date=rtx_day, dec_start=rtx_t0),
        day_bars=rtx_bars,
        flat_ts_utc=rtx_t0 + timedelta(minutes=10),
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_rtx_ok.execution_state == ExecutionState.EXITED


def test_end_to_end_five_state_precedence_and_raw_price_tick_check() -> None:
    """F-03/F-05: End-to-end 5-state precedence, post-quantization quarantine evidence, and raw_price check."""
    res_multi = evaluate_single_candidate_contract(
        candidate=_cand(
            symbol="QQQ",
            exchange="BATS",
            quality_state=QR.QUARANTINED,
            missing_bars={"PROVIDER_DATA_GAP": 2},
        ),
        day_bars=[_bar(BASE_T0, "101.00", "102.20", "100.80", "102.00", sym="QQQ", exchange="BATS")],
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
        eligible_symbols=frozenset({"AAPL"}),
        min_clean_window_start_date=date(2024, 6, 15),
    )
    assert res_multi.execution_state == ExecutionState.QUARANTINED
    assert res_multi.quarantine_decision["category"] == QuarantineCategory.UNSUPPORTED_INSTRUMENT.value
    assert res_multi.quarantine_decision["secondary_categories"] == [
        QuarantineCategory.CORPORATE_ACTION_UNVERIFIED.value,
        QuarantineCategory.UNVERIFIED_TICK_POLICY.value,
        QuarantineCategory.DATA_COVERAGE_GAP.value,
    ]

    # End-to-end post-quantization short crossover preserves raw_price and crossed_price in quarantine evidence
    res_post_q = evaluate_single_candidate_contract(
        candidate=_cand(side="short", proposed_entry="0.9950", raw_protected_price="0.99975"),
        day_bars=[_bar(BASE_T0, "0.9960", "0.9990", "0.9940", "0.9950")],
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
    )
    assert res_post_q.execution_state == ExecutionState.QUARANTINED
    assert res_post_q.quarantine_decision["category"] == QuarantineCategory.UNVERIFIED_TICK_POLICY.value
    assert res_post_q.quarantine_decision["details"]["raw_price"] == "0.99975"
    assert res_post_q.quarantine_decision["details"]["crossed_price"] == "1.0000"

    with pytest.raises(SyntheticContractValidationError):
        classify_tick_policy_eligibility(trading_date=D2024, exchange="XNAS", raw_price=None, tier_crossover=True)
    with pytest.raises(SyntheticContractValidationError):
        classify_tick_policy_eligibility(trading_date=D2024, exchange="XNAS", raw_price=1.015, tier_crossover=False)  # type: ignore[arg-type]


def test_r01_r02_reject_none_provenance_coercion_and_empty_day_bars_with_intervals() -> None:
    """Batch F (R-01/R-02): None provenance fields never coerce to 'None'; empty day_bars with active intervals quarantines DATA_COVERAGE_GAP."""
    # R-01: explicit None or blank on provenance string fields must fail closed
    for key in ("candidate_id", "event_id", "symbol", "instrument_id", "exchange", "side"):
        bad = {**_cand(), key: None}
        with pytest.raises(SyntheticContractValidationError, match=f"missing or invalid candidate field {key!r}"):
            evaluate_single_candidate_contract(
                candidate=bad,
                day_bars=[_bar(BASE_T0, "101.00", "102.20", "100.80", "102.00")],
                flat_ts_utc=FLAT_UTC,
                dev_data_end_utc=DEV_END_UTC,
            )

    # Non-string optional status/snapshot fields also fail closed instead of coercing "None"
    with pytest.raises(SyntheticContractValidationError, match="invalid candidate string field 'input_snapshot_sha256'"):
        evaluate_single_candidate_contract(
            candidate={**_cand(), "input_snapshot_sha256": None},
            day_bars=[_bar(BASE_T0, "101.00", "102.20", "100.80", "102.00")],
            flat_ts_utc=FLAT_UTC,
            dev_data_end_utc=DEV_END_UTC,
        )

    # R-02: empty day_bars alongside explicit expected_session_intervals_utc covering decision bar -> DATA_COVERAGE_GAP
    res_empty_bars = evaluate_single_candidate_contract(
        candidate=_cand(),
        day_bars=[],
        flat_ts_utc=FLAT_UTC,
        dev_data_end_utc=DEV_END_UTC,
        expected_session_intervals_utc=[(datetime(2024, 6, 12, 13, 30, tzinfo=UTC), datetime(2024, 6, 12, 20, 0, tzinfo=UTC))],
    )
    assert res_empty_bars.execution_state == ExecutionState.QUARANTINED
    assert res_empty_bars.quarantine_decision["category"] == QuarantineCategory.DATA_COVERAGE_GAP.value
