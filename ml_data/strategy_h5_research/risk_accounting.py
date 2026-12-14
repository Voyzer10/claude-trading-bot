"""Invariant initial-risk and gross outcome accounting for H5 Gate 2B.

Preserves HQ-21: R_initial = abs(actual_entry_price - initial_stop_price) > 0.
Initial stop remains distinct from synthetic exit fill and slippage specs.
Sensitivity projections and apply_parametric_sensitivity_projection() are excluded under Gate 2B.
"""
from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Any

from .models import RiskAccountingResult, SyntheticContractValidationError
from .price_policy import parse_exact_decimal


def compute_base_risk_accounting(
    *,
    side: str,
    actual_entry_price: Any,
    initial_stop_price: Any,
    base_exit_fill: Any,
) -> RiskAccountingResult:
    """Compute base structural gross PnL and normalized gross_R with exact Decimal invariance."""
    if side not in ("long", "short"):
        raise SyntheticContractValidationError(f"side must be 'long' or 'short', got {side!r}")

    entry = parse_exact_decimal(actual_entry_price, "actual_entry_price")
    stop = parse_exact_decimal(initial_stop_price, "initial_stop_price")
    exit_fill = parse_exact_decimal(base_exit_fill, "base_exit_fill")

    if side == "long" and entry <= stop:
        raise SyntheticContractValidationError(
            f"non-positive long initial risk: entry {entry} <= initial_stop {stop}"
        )
    if side == "short" and entry >= stop:
        raise SyntheticContractValidationError(
            f"non-positive short initial risk: entry {entry} >= initial_stop {stop}"
        )

    with localcontext() as ctx:
        ctx.prec = 50
        r_initial = abs(entry - stop)
        if r_initial <= Decimal("0"):
            raise SyntheticContractValidationError("r_initial_per_share must be > 0")
        side_sign = Decimal("1") if side == "long" else Decimal("-1")
        gross_pnl = (exit_fill - entry) * side_sign
        gross_r = gross_pnl / r_initial

    return RiskAccountingResult(
        initial_stop=stop,
        actual_entry_price=entry,
        r_initial_per_share=r_initial,
        base_exit_fill=exit_fill,
        gross_pnl_per_share=gross_pnl,
        gross_r=gross_r,
    )


__all__ = ["compute_base_risk_accounting"]
