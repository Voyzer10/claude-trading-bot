"""Synthetic contract & Decimal price-policy unit tests for H5 Gate 2B.

Uses strictly small in-memory synthetic inputs (zero real historical data, zero scans,
zero persistence, zero sensitivity projections).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from ml_data.strategy_h5_research import HoldoutBoundaryViolation, assert_pre_tick_only, PreTickBoundaryError
from ml_data.strategy_h5_research import risk_accounting, sensitivity_spec
from ml_data.strategy_h5_research.models import (
    CostComponentStatus,
    NON_EXECUTABLE_SYNTHETIC_OUTCOME_NOTICE,
    SlippageSensitivityProfileSpec,
    SyntheticBarInput,
    SyntheticContractValidationError,
    sha256_canonical,
)
from ml_data.strategy_h5_research.price_policy import (
    RULE612_DOLLAR_THRESHOLD,
    TICK_GE_DOLLAR,
    TICK_LT_DOLLAR,
    build_price_policy_context,
    parse_exact_decimal,
    quantize_directional_synthetic_stop,
    resolve_historical_grid_tick,
)
from ml_data.strategy_h5_research.risk_accounting import compute_base_risk_accounting
from ml_data.strategy_h5_research.sensitivity_spec import (
    UNVALIDATED_SYNTHETIC_STATUS,
    build_gross_only_structural_profile,
    validate_sensitivity_profile,
)
from ml_data.strategy_h5_research.stop_contract import (
    EXCLUSION_ADVERSE_GAP_EXCEEDS_MAX,
    EXCLUSION_ENTRY_BEYOND_STOP,
    EXCLUSION_SIGNAL_CLOSE_BEYOND_STOP,
    TierCrossoverQuarantineError,
    build_three_stage_stop,
    validate_pre_entry_stop_geometry,
)

UTC = timezone.utc
D2024 = date(2024, 6, 12)


def test_long_and_short_directional_symmetry() -> None:
    """1. Long (FLOOR) and short (CEILING) outward rounding preserve mirrored buffer & risk."""
    long_stops = build_three_stage_stop(
        raw_swing_price="100.005",
        side="long",
        trading_date=D2024,
        exchange="XNAS",
    )
    short_stops = build_three_stage_stop(
        raw_swing_price="100.005",
        side="short",
        trading_date=D2024,
        exchange="XNAS",
    )
    assert long_stops.quantized_synthetic_stop == Decimal("99.98")
    assert short_stops.quantized_synthetic_stop == Decimal("100.03")

    long_risk = compute_base_risk_accounting(
        side="long",
        actual_entry_price="102.005",
        initial_stop_price=long_stops.quantized_synthetic_stop,
        base_exit_fill="103.005",
    )
    short_risk = compute_base_risk_accounting(
        side="short",
        actual_entry_price="98.005",
        initial_stop_price=short_stops.quantized_synthetic_stop,
        base_exit_fill="97.005",
    )
    assert long_risk.r_initial_per_share == short_risk.r_initial_per_share == Decimal("2.025")
    assert long_risk.gross_r == short_risk.gross_r


def test_exact_decimal_parsing_and_quantization_validation() -> None:
    """2. Exact Decimal parsing and directional rounding modes (Long FLOOR / Short CEILING)."""
    assert parse_exact_decimal("101.250", "p") == Decimal("101.250")
    assert quantize_directional_synthetic_stop("99.999", "long", TICK_GE_DOLLAR) == Decimal("99.99")
    assert quantize_directional_synthetic_stop("100.001", "short", TICK_GE_DOLLAR) == Decimal("100.01")
    assert quantize_directional_synthetic_stop("0.50009", "long", TICK_LT_DOLLAR) == Decimal("0.5000")
    assert quantize_directional_synthetic_stop("0.50001", "short", TICK_LT_DOLLAR) == Decimal("0.5001")


def test_dollar_one_price_tier_boundary_and_policy_isolation() -> None:
    """3. Exact $1.00 boundary uses $0.01 >= $1.00 and $0.0001 < $1.00 (no $1.05 cutoff)."""
    assert RULE612_DOLLAR_THRESHOLD == Decimal("1.00")
    assert resolve_historical_grid_tick("1.00", D2024, "XNAS") == TICK_GE_DOLLAR
    assert resolve_historical_grid_tick("1.0000", D2024, "XNYS") == TICK_GE_DOLLAR
    assert resolve_historical_grid_tick("0.9999", D2024, "XNAS") == TICK_LT_DOLLAR
    assert resolve_historical_grid_tick("1.02", date(2020, 1, 2), "XNAS") == TICK_GE_DOLLAR
    assert resolve_historical_grid_tick("1.02", date(2025, 12, 31), "XNYS") == TICK_GE_DOLLAR

    ctx = build_price_policy_context(raw_price="100.00", trading_date=D2024, exchange="XNAS", side="long")
    assert ctx.is_broker_equivalent is False

    with pytest.raises(HoldoutBoundaryViolation):
        resolve_historical_grid_tick("100.00", date(2026, 1, 2), "XNAS")
    with pytest.raises(SyntheticContractValidationError):
        resolve_historical_grid_tick("100.00", date(2019, 12, 31), "XNAS")
    with pytest.raises(SyntheticContractValidationError):
        resolve_historical_grid_tick("100.00", D2024, "BATS")


def test_price_tier_evaluated_after_two_tick_buffer() -> None:
    """4. HQ-14 buffer crossing $1.00 boundary triggers explicit TierCrossoverQuarantineError."""
    with pytest.raises(TierCrossoverQuarantineError):
        build_three_stage_stop(
            raw_swing_price="1.015",
            side="long",
            trading_date=D2024,
            exchange="XNAS",
        )


def test_hq14_two_tick_buffer_preservation_and_three_field_segregation() -> None:
    """5 & 6. Three price fields stay cleanly segregated with >= 2t structural clearance."""
    stops_long = build_three_stage_stop(
        raw_swing_price="101.203",
        side="long",
        trading_date=D2024,
        exchange="XNYS",
    )
    assert stops_long.raw_protected_swing_price == Decimal("101.203")
    assert stops_long.buffer_adjusted_unrounded_stop == Decimal("101.183")
    assert stops_long.quantized_synthetic_stop == Decimal("101.18")
    assert stops_long.raw_protected_swing_price - stops_long.quantized_synthetic_stop >= Decimal("0.02")

    stops_short = build_three_stage_stop(
        raw_swing_price="98.801",
        side="short",
        trading_date=D2024,
        exchange="XNAS",
    )
    assert stops_short.raw_protected_swing_price == Decimal("98.801")
    assert stops_short.buffer_adjusted_unrounded_stop == Decimal("98.821")
    assert stops_short.quantized_synthetic_stop == Decimal("98.83")
    assert stops_short.quantized_synthetic_stop - stops_short.raw_protected_swing_price >= Decimal("0.02")


@pytest.mark.parametrize(
    "bad_value",
    [100.01, float("nan"), float("inf"), "NaN", "Infinity", "-Infinity", "0", "-10.00", "", None, True],
)
def test_float_nan_infinity_and_invalid_price_inputs_rejected(bad_value: object) -> None:
    """7. Binary float, NaN, Infinity, non-positive, boolean, and empty values fail closed."""
    with pytest.raises(SyntheticContractValidationError):
        parse_exact_decimal(bad_value, "test_price")


def test_nonpositive_initial_risk_rejected_everywhere() -> None:
    """8. Nonpositive R_initial fails pre-entry geometry and base risk accounting."""
    stops = build_three_stage_stop(raw_swing_price="100.02", side="long", trading_date=D2024, exchange="XNAS")
    assert stops.quantized_synthetic_stop == Decimal("100.00")

    assert (
        validate_pre_entry_stop_geometry(
            side="long",
            proposed_entry="100.00",
            entry_open="100.50",
            stop_prices=stops,
        )
        == EXCLUSION_SIGNAL_CLOSE_BEYOND_STOP
    )
    assert (
        validate_pre_entry_stop_geometry(
            side="long",
            proposed_entry="101.00",
            entry_open="100.00",
            stop_prices=stops,
        )
        == EXCLUSION_ENTRY_BEYOND_STOP
    )
    assert (
        validate_pre_entry_stop_geometry(
            side="long",
            proposed_entry="101.00",
            entry_open="100.40",
            stop_prices=stops,
        )
        == EXCLUSION_ADVERSE_GAP_EXCEEDS_MAX
    )

    with pytest.raises(SyntheticContractValidationError):
        compute_base_risk_accounting(
            side="long",
            actual_entry_price="100.00",
            initial_stop_price="100.00",
            base_exit_fill="100.00",
        )
    with pytest.raises(SyntheticContractValidationError):
        compute_base_risk_accounting(
            side="short",
            actual_entry_price="100.05",
            initial_stop_price="100.00",
            base_exit_fill="99.50",
        )


def test_slippage_independent_initial_stop_and_risk_denominator_plus_spec_interface() -> None:
    """17. Initial stop & R_initial remain invariant across exit fills; sensitivity stays spec-only."""
    base_a = compute_base_risk_accounting(
        side="long",
        actual_entry_price="102.00",
        initial_stop_price="100.00",
        base_exit_fill="100.00",
    )
    base_b = compute_base_risk_accounting(
        side="long",
        actual_entry_price="102.00",
        initial_stop_price="100.00",
        base_exit_fill="99.90",
    )
    assert base_a.initial_stop == base_b.initial_stop == Decimal("100.00")
    assert base_a.r_initial_per_share == base_b.r_initial_per_share == Decimal("2.00")
    assert base_a.base_exit_fill != base_b.base_exit_fill
    assert base_b.gross_r < base_a.gross_r

    gross_profile = build_gross_only_structural_profile()
    validate_sensitivity_profile(gross_profile)
    assert gross_profile.validation_status == UNVALIDATED_SYNTHETIC_STATUS

    param_profile = SlippageSensitivityProfileSpec(
        profile_id="SYNTHETIC_PLACEHOLDER_PROFILE",
        validation_status=UNVALIDATED_SYNTHETIC_STATUS,
        component_statuses={
            "commission": CostComponentStatus.UNAVAILABLE,
            "regulatory_fees": CostComponentStatus.UNAVAILABLE,
            "exchange_fees": CostComponentStatus.UNAVAILABLE,
            "bid_ask_spread": CostComponentStatus.SYNTHETIC_PARAMETER,
            "stop_gap_impact": CostComponentStatus.EMPIRICALLY_OBSERVED,
            "slippage": CostComponentStatus.SYNTHETIC_PARAMETER,
            "liquidity_market_impact": CostComponentStatus.UNAVAILABLE,
        },
        stop_exit_extra_bps=Decimal("5"),
    )
    validate_sensitivity_profile(param_profile)

    bad_validated = SlippageSensitivityProfileSpec(
        profile_id="INVALID_CLAIMED_EMPIRICAL",
        validation_status="VALIDATED",
        component_statuses=gross_profile.component_statuses,
    )
    with pytest.raises(SyntheticContractValidationError):
        validate_sensitivity_profile(bad_validated)

    assert not hasattr(risk_accounting, "apply_parametric_sensitivity_projection")
    assert not hasattr(sensitivity_spec, "apply_parametric_sensitivity_projection")
    assert "NON-EXECUTABLE SYNTHETIC OUTCOME NOTICE" in NON_EXECUTABLE_SYNTHETIC_OUTCOME_NOTICE


def test_bar_input_rejects_holdout_and_existing_gate1_pre_tick_untouched() -> None:
    """Gate 1 pre-tick boundary remains intact and bar input enforces 2026+ block."""
    with pytest.raises(PreTickBoundaryError):
        assert_pre_tick_only(tick_size=Decimal("0.01"))

    with pytest.raises(HoldoutBoundaryViolation):
        SyntheticBarInput(
            start=datetime(2026, 1, 2, 14, 35, tzinfo=UTC),
            end=datetime(2026, 1, 2, 14, 40, tzinfo=UTC),
            open=Decimal("100.00"),
            high=Decimal("101.00"),
            low=Decimal("99.50"),
            close=Decimal("100.50"),
            volume=Decimal("1000"),
            trading_date=date(2026, 1, 2),
            exchange="XNAS",
            instrument_id="US:XNAS:EQUITY:AAPL#1",
            source_record_id="rec_holdout",
        )

    assert len(sha256_canonical({"a": 1, "b": "1.00"})) == 64


# ------------------------------------------------------------------ F-01 / F-03 / F-04 / F-05 Gate 2B-H Regression Tests
def test_short_upward_tier_crossover_and_post_quantization_boundary() -> None:
    """F-03/F-05: Short upward $1.00 crossover, post-quantization ROUND_CEILING cross, and near-$1.00 sides."""
    safe_short = build_three_stage_stop(
        raw_swing_price="0.9990",
        side="short",
        trading_date=D2024,
        exchange="XNAS",
    )
    assert safe_short.quantized_synthetic_stop == Decimal("0.9992")
    assert safe_short.grid_tick_unit == TICK_LT_DOLLAR

    safe_long = build_three_stage_stop(
        raw_swing_price="1.02",
        side="long",
        trading_date=D2024,
        exchange="XNAS",
    )
    assert safe_long.buffer_adjusted_unrounded_stop == Decimal("1.00")
    assert safe_long.quantized_synthetic_stop == Decimal("1.00")
    assert safe_long.grid_tick_unit == TICK_GE_DOLLAR

    with pytest.raises(TierCrossoverQuarantineError) as buf_exc:
        build_three_stage_stop(
            raw_swing_price="0.9999",
            side="short",
            trading_date=D2024,
            exchange="XNAS",
        )
    assert buf_exc.value.stage == "HQ14_BUFFER"
    assert buf_exc.value.raw_price == Decimal("0.9999")

    # Sub-dollar 5-decimal swing: buffer stays < $1.00 (0.99995), ROUND_CEILING pushes quantized to 1.0000 >= $1.00
    with pytest.raises(TierCrossoverQuarantineError) as post_exc:
        build_three_stage_stop(
            raw_swing_price="0.99975",
            side="short",
            trading_date=D2024,
            exchange="XNAS",
        )
    assert post_exc.value.stage == "POST_QUANTIZATION"
    assert post_exc.value.raw_price == Decimal("0.99975")
    assert post_exc.value.crossed_price == Decimal("1.0000")


def test_exact_half_r_adverse_gap_allowed_vs_exceeded() -> None:
    """F-05: Exact 0.50R adverse opening gap passes while > 0.50R fails cleanly for both sides."""
    long_stops = build_three_stage_stop(raw_swing_price="100.02", side="long", trading_date=D2024, exchange="XNAS")
    assert (
        validate_pre_entry_stop_geometry(
            side="long",
            proposed_entry="101.00",
            entry_open="100.50",
            stop_prices=long_stops,
        )
        is None
    )
    assert (
        validate_pre_entry_stop_geometry(
            side="long",
            proposed_entry="101.00",
            entry_open="100.49",
            stop_prices=long_stops,
        )
        == EXCLUSION_ADVERSE_GAP_EXCEEDS_MAX
    )

    short_stops = build_three_stage_stop(raw_swing_price="99.98", side="short", trading_date=D2024, exchange="XNAS")
    assert (
        validate_pre_entry_stop_geometry(
            side="short",
            proposed_entry="99.00",
            entry_open="99.50",
            stop_prices=short_stops,
        )
        is None
    )
    assert (
        validate_pre_entry_stop_geometry(
            side="short",
            proposed_entry="99.00",
            entry_open="99.51",
            stop_prices=short_stops,
        )
        == EXCLUSION_ADVERSE_GAP_EXCEEDS_MAX
    )


def test_strict_sensitivity_component_keys_and_negative_cost_rejected() -> None:
    """F-04/F-05: Sensitivity schema rejects unknown keys, missing keys, non-Mappings, negative & un-tagged costs."""
    base = build_gross_only_structural_profile()

    with pytest.raises(SyntheticContractValidationError, match="unknown"):
        validate_sensitivity_profile(
            SlippageSensitivityProfileSpec(
                profile_id="EXTRA_KEY",
                validation_status=UNVALIDATED_SYNTHETIC_STATUS,
                component_statuses={**base.component_statuses, "slippage_bps": CostComponentStatus.UNAVAILABLE},
            )
        )

    incomplete = dict(base.component_statuses)
    del incomplete["commission"]
    with pytest.raises(SyntheticContractValidationError, match="missing"):
        validate_sensitivity_profile(
            SlippageSensitivityProfileSpec(
                profile_id="MISSING_KEY",
                validation_status=UNVALIDATED_SYNTHETIC_STATUS,
                component_statuses=incomplete,
            )
        )

    with pytest.raises(SyntheticContractValidationError):
        validate_sensitivity_profile(
            SlippageSensitivityProfileSpec(
                profile_id="BAD_MAP",
                validation_status=UNVALIDATED_SYNTHETIC_STATUS,
                component_statuses=["commission"],  # type: ignore[arg-type]
            )
        )

    with pytest.raises(SyntheticContractValidationError):
        validate_sensitivity_profile(
            SlippageSensitivityProfileSpec(
                profile_id="NEG_COST",
                validation_status=UNVALIDATED_SYNTHETIC_STATUS,
                component_statuses={**base.component_statuses, "commission": CostComponentStatus.SYNTHETIC_PARAMETER},
                commission_per_share=Decimal("-0.01"),
            )
        )

    with pytest.raises(SyntheticContractValidationError):
        validate_sensitivity_profile(
            SlippageSensitivityProfileSpec(
                profile_id="CONTRADICTORY_UNAVAILABLE",
                validation_status=UNVALIDATED_SYNTHETIC_STATUS,
                component_statuses=base.component_statuses,
                commission_per_share=Decimal("0"),
            )
        )


def test_bar_model_duration_timezone_utc_midnight_and_identity() -> None:
    """F-01/F-05: Enforce 5m bar duration, aware UTC normalization, exchange-local midnight, and holdout date."""
    with pytest.raises(SyntheticContractValidationError):
        SyntheticBarInput(
            start=datetime(2024, 6, 12, 15, 0, tzinfo=UTC),
            end=datetime(2024, 6, 12, 15, 1, tzinfo=UTC),
            open=Decimal("100.00"),
            high=Decimal("101.00"),
            low=Decimal("99.50"),
            close=Decimal("100.50"),
            volume=Decimal("1000"),
            trading_date=D2024,
            exchange="XNAS",
            instrument_id="US:XNAS:EQUITY:AAPL#1",
            source_record_id="rec_1m",
        )

    with pytest.raises(SyntheticContractValidationError):
        SyntheticBarInput(
            start=datetime(2024, 6, 12, 15, 0),  # naive datetime
            end=datetime(2024, 6, 12, 15, 5, tzinfo=UTC),
            open=Decimal("100.00"),
            high=Decimal("101.00"),
            low=Decimal("99.50"),
            close=Decimal("100.50"),
            volume=Decimal("1000"),
            trading_date=D2024,
            exchange="XNAS",
            instrument_id="US:XNAS:EQUITY:AAPL#1",
            source_record_id="rec_naive",
        )

    # Aware America/New_York bar crossing UTC midnight (20:00 EDT == 00:00 UTC next calendar day) belongs to 2024-06-12 NY
    ny_tz = ZoneInfo("America/New_York")
    bar_utc_midnight = SyntheticBarInput(
        start=datetime(2024, 6, 12, 20, 0, tzinfo=ny_tz),
        end=datetime(2024, 6, 12, 20, 5, tzinfo=ny_tz),
        open=Decimal("100.00"),
        high=Decimal("101.00"),
        low=Decimal("99.50"),
        close=Decimal("100.50"),
        volume=Decimal("1000"),
        trading_date=D2024,
        exchange="XNAS",
        instrument_id="US:XNAS:EQUITY:AAPL#1",
        source_record_id="rec_ny_late",
    )
    assert bar_utc_midnight.start == datetime(2024, 6, 13, 0, 0, tzinfo=UTC)
    assert bar_utc_midnight.start.tzinfo == UTC

    with pytest.raises(SyntheticContractValidationError):
        SyntheticBarInput(
            start=datetime(2024, 6, 13, 0, 0, tzinfo=UTC),
            end=datetime(2024, 6, 13, 0, 5, tzinfo=UTC),
            open=Decimal("100.00"),
            high=Decimal("101.00"),
            low=Decimal("99.50"),
            close=Decimal("100.50"),
            volume=Decimal("1000"),
            trading_date=date(2024, 6, 13),  # wrongly treated UTC midnight as NY trading_date
            exchange="XNAS",
            instrument_id="US:XNAS:EQUITY:AAPL#1",
            source_record_id="rec_wrong_ny_date",
        )

    with pytest.raises(HoldoutBoundaryViolation):
        SyntheticBarInput(
            start=datetime(2025, 12, 31, 20, 50, tzinfo=UTC),
            end=datetime(2025, 12, 31, 20, 55, tzinfo=UTC),
            open=Decimal("100.00"),
            high=Decimal("101.00"),
            low=Decimal("99.50"),
            close=Decimal("100.50"),
            volume=Decimal("1000"),
            trading_date=date(2026, 1, 1),
            exchange="XNAS",
            instrument_id="US:XNAS:EQUITY:AAPL#1",
            source_record_id="rec_2026_date",
        )
