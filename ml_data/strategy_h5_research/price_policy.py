"""Isolated historical synthetic H5 Decimal price-grid & rounding policy (HQ-07 Option H2).

Strictly implements Owner Decision A, E, F, G from H5-GATE2A-OWNER-APPROVAL-V1:
- 2020-2025 SEC Rule 612 increment as internal synthetic research convention ONLY ($0.01 >= $1.00; $0.0001 < $1.00).
- Never claims historical broker order acceptance or execution fill prices.
- Zero reliance on binary float or shared frozen V6 TICKS["US"] / ROUND_HALF_UP helpers.
"""
from __future__ import annotations

from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext
from typing import Any

from .models import (
    HoldoutBoundaryViolation,
    PricePolicyContext,
    SyntheticContractValidationError,
    require_exact_decimal,
)
from .quarantine import HISTORICAL_END_DATE, HISTORICAL_START_DATE, SUPPORTED_EXCHANGES

POLICY_ID = "HQ-07-OPTION-H2-INTERNAL-2020-2025"
HISTORICAL_SCOPE = "2020-01-02..2025-12-31_DEVELOPMENT_INTERNAL_SYNTHETIC_ONLY"

RULE612_DOLLAR_THRESHOLD = Decimal("1.00")
TICK_GE_DOLLAR = Decimal("0.01")
TICK_LT_DOLLAR = Decimal("0.0001")

_ROUNDING_MODE_BY_SIDE = {
    "long": ("ROUND_FLOOR", ROUND_FLOOR),
    "short": ("ROUND_CEILING", ROUND_CEILING),
}


def parse_exact_decimal(value: Any, field_name: str = "price") -> Decimal:
    """Parse exact strictly positive finite Decimal, rejecting binary float, NaN, and Infinity."""
    return require_exact_decimal(value, field_name, allow_zero=False)


def resolve_historical_grid_tick(raw_price: Any, trading_date: date, exchange: str) -> Decimal:
    """Resolve approved 2020-2025 Rule 612 internal synthetic grid increment ($0.01 >= $1.00; $0.0001 < $1.00)."""
    px = parse_exact_decimal(raw_price, "raw_price")
    if trading_date >= date(2026, 1, 1):
        raise HoldoutBoundaryViolation(f"trading_date {trading_date.isoformat()} enters 2026+ sealed partition")
    if trading_date < HISTORICAL_START_DATE or trading_date > HISTORICAL_END_DATE:
        raise SyntheticContractValidationError(
            f"trading_date {trading_date.isoformat()} outside approved 2020-2025 H5 policy period"
        )
    if exchange not in SUPPORTED_EXCHANGES:
        raise SyntheticContractValidationError(f"unsupported exchange {exchange!r} for HQ-07 Option H2")
    return TICK_GE_DOLLAR if px >= RULE612_DOLLAR_THRESHOLD else TICK_LT_DOLLAR


def quantize_directional_synthetic_stop(unrounded_stop: Any, side: str, grid_tick: Any) -> Decimal:
    """Quantize synthetic stop using exact Decimal outward directional rounding (Long FLOOR / Short CEILING)."""
    if side not in _ROUNDING_MODE_BY_SIDE:
        raise SyntheticContractValidationError(f"side must be 'long' or 'short', got {side!r}")
    stop_dec = parse_exact_decimal(unrounded_stop, "buffer_adjusted_unrounded_stop")
    tick_dec = parse_exact_decimal(grid_tick, "grid_tick")
    if tick_dec not in (TICK_GE_DOLLAR, TICK_LT_DOLLAR):
        raise SyntheticContractValidationError(f"unexpected grid_tick {tick_dec!r}")
    _, mode = _ROUNDING_MODE_BY_SIDE[side]
    with localcontext() as ctx:
        ctx.prec = 50
        quantized = stop_dec.quantize(tick_dec, rounding=mode)
    if quantized <= Decimal("0"):
        raise SyntheticContractValidationError("quantized stop became non-positive")
    return quantized


def build_price_policy_context(
    *,
    raw_price: Any,
    trading_date: date,
    exchange: str,
    side: str,
) -> PricePolicyContext:
    """Build immutable non-broker-equivalent PricePolicyContext for one candidate."""
    if side not in _ROUNDING_MODE_BY_SIDE:
        raise SyntheticContractValidationError(f"invalid side {side!r}")
    tick = resolve_historical_grid_tick(raw_price, trading_date, exchange)
    rounding_label, _ = _ROUNDING_MODE_BY_SIDE[side]
    return PricePolicyContext(
        policy_id=POLICY_ID,
        historical_scope=HISTORICAL_SCOPE,
        rule612_threshold=RULE612_DOLLAR_THRESHOLD,
        grid_tick_unit=tick,
        rounding_mode=rounding_label,
        is_broker_equivalent=False,
    )


__all__ = [
    "HISTORICAL_SCOPE",
    "POLICY_ID",
    "RULE612_DOLLAR_THRESHOLD",
    "TICK_GE_DOLLAR",
    "TICK_LT_DOLLAR",
    "build_price_policy_context",
    "parse_exact_decimal",
    "quantize_directional_synthetic_stop",
    "resolve_historical_grid_tick",
]
