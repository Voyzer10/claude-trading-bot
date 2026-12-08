"""H5 three-stage synthetic stop-price builder & pre-entry stop geometry checks.

Preserves HQ-14 (two-tick protected swing stop), C2 three-field separation
(raw_protected_swing_price -> buffer_adjusted_unrounded_stop -> quantized_synthetic_stop),
quantization strictly AFTER buffer application, and HQ-17 close/entry geometry validation.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, localcontext
from typing import Any, Optional

from .models import SyntheticContractValidationError, ThreeStageStopPrices
from .price_policy import (
    RULE612_DOLLAR_THRESHOLD,
    build_price_policy_context,
    parse_exact_decimal,
    quantize_directional_synthetic_stop,
    resolve_historical_grid_tick,
)

HQ14_BUFFER_TICKS = Decimal("2")
EXCLUSION_SIGNAL_CLOSE_BEYOND_STOP = "SIGNAL_CLOSE_BEYOND_PROTECTED_STOP"
EXCLUSION_ENTRY_BEYOND_STOP = "ENTRY_BEYOND_PROTECTED_STOP"
EXCLUSION_ADVERSE_GAP_EXCEEDS_MAX = "ADVERSE_GAP_EXCEEDS_MAX"


class TierCrossoverQuarantineError(SyntheticContractValidationError):
    """Raised when HQ-14 buffer or directional quantization crosses the $1.00 Rule 612 tier."""

    def __init__(
        self,
        message: str,
        *,
        raw_price: Optional[Decimal] = None,
        crossed_price: Optional[Decimal] = None,
        stage: str = "UNKNOWN",
    ) -> None:
        super().__init__(message)
        self.raw_price = raw_price
        self.crossed_price = crossed_price
        self.stage = stage


def build_three_stage_stop(
    *,
    raw_swing_price: Any,
    side: str,
    trading_date: date,
    exchange: str,
) -> ThreeStageStopPrices:
    """Compute segregated raw swing, post-HQ-14 buffered stop, and quantized synthetic stop."""
    if side not in ("long", "short"):
        raise SyntheticContractValidationError(f"invalid side {side!r}")
    raw = parse_exact_decimal(raw_swing_price, "raw_protected_swing_price")
    tick = resolve_historical_grid_tick(raw, trading_date, exchange)
    ctx = build_price_policy_context(
        raw_price=raw,
        trading_date=trading_date,
        exchange=exchange,
        side=side,
    )

    with localcontext() as dctx:
        dctx.prec = 50
        offset = HQ14_BUFFER_TICKS * tick
        buffered = (raw - offset) if side == "long" else (raw + offset)

    if buffered <= Decimal("0"):
        raise SyntheticContractValidationError("buffer_adjusted_unrounded_stop <= 0")

    raw_ge_one = raw >= RULE612_DOLLAR_THRESHOLD
    buf_ge_one = buffered >= RULE612_DOLLAR_THRESHOLD
    if raw_ge_one != buf_ge_one:
        raise TierCrossoverQuarantineError(
            f"HQ-14 buffer crossed $1.00 tier boundary ({raw} -> {buffered})",
            raw_price=raw,
            crossed_price=buffered,
            stage="HQ14_BUFFER",
        )

    quantized = quantize_directional_synthetic_stop(buffered, side, tick)
    final_tick = resolve_historical_grid_tick(quantized, trading_date, exchange)
    if (quantized >= RULE612_DOLLAR_THRESHOLD) != raw_ge_one or final_tick != tick:
        raise TierCrossoverQuarantineError(
            f"post-quantization stop crossed $1.00 tier boundary ({raw} -> {buffered} -> {quantized}; tick {tick} -> {final_tick})",
            raw_price=raw,
            crossed_price=quantized,
            stage="POST_QUANTIZATION",
        )
    return ThreeStageStopPrices(
        raw_protected_swing_price=raw,
        buffer_adjusted_unrounded_stop=buffered,
        quantized_synthetic_stop=quantized,
        grid_tick_unit=tick,
        rounding_mode=ctx.rounding_mode,
    )


def validate_pre_entry_stop_geometry(
    *,
    side: str,
    proposed_entry: Any,
    entry_open: Any,
    stop_prices: ThreeStageStopPrices,
    max_adverse_gap_ratio: Decimal = Decimal("0.5"),
) -> Optional[str]:
    """Validate PT-07 signal close, HQ-17 positive initial-risk open, and HQ-08 max adverse gap."""
    if side not in ("long", "short"):
        raise SyntheticContractValidationError(f"invalid side {side!r}")
    sig_close = parse_exact_decimal(proposed_entry, "proposed_entry")
    open_px = parse_exact_decimal(entry_open, "entry_open")
    stop = stop_prices.quantized_synthetic_stop

    with localcontext() as dctx:
        dctx.prec = 50
        if side == "long":
            if sig_close <= stop:
                return EXCLUSION_SIGNAL_CLOSE_BEYOND_STOP
            if open_px <= stop:
                return EXCLUSION_ENTRY_BEYOND_STOP
            adverse_gap = sig_close - open_px
        else:
            if sig_close >= stop:
                return EXCLUSION_SIGNAL_CLOSE_BEYOND_STOP
            if open_px >= stop:
                return EXCLUSION_ENTRY_BEYOND_STOP
            adverse_gap = open_px - sig_close

        proposed_risk = abs(sig_close - stop)
        if adverse_gap > (max_adverse_gap_ratio * proposed_risk):
            return EXCLUSION_ADVERSE_GAP_EXCEEDS_MAX
    return None


__all__ = [
    "EXCLUSION_ADVERSE_GAP_EXCEEDS_MAX",
    "EXCLUSION_ENTRY_BEYOND_STOP",
    "EXCLUSION_SIGNAL_CLOSE_BEYOND_STOP",
    "HQ14_BUFFER_TICKS",
    "TierCrossoverQuarantineError",
    "build_three_stage_stop",
    "validate_pre_entry_stop_geometry",
]
