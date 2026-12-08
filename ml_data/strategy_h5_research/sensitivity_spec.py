"""Specification-level-only slippage & transaction-cost interface for H5 Gate 2B.

Approved at specification level ONLY (Decision I of H5-GATE2A-OWNER-APPROVAL-V1):
- Classifies the seven microstructure/cost components cleanly by epistemic status.
- Rejects empirical validity claims and rejects Phase 2's uncalibrated 4 bps as validated H5 cost.
- Zero numeric default cost invention, zero sweeps, and zero sensitivity projection functions.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Dict, Mapping

from .models import (
    CostComponentStatus,
    SlippageSensitivityProfileSpec,
    SyntheticContractValidationError,
    require_exact_decimal,
)

REQUIRED_COST_COMPONENTS = (
    "commission",
    "regulatory_fees",
    "exchange_fees",
    "bid_ask_spread",
    "stop_gap_impact",
    "slippage",
    "liquidity_market_impact",
)

UNVALIDATED_SYNTHETIC_STATUS = "UNVALIDATED_SYNTHETIC_ASSUMPTION"

_COST_FIELD_COMPONENT_MAP = (
    ("commission_per_share", "commission"),
    ("regulatory_fee_bps", "regulatory_fees"),
    ("exchange_fee_bps", "exchange_fees"),
    ("entry_half_spread_bps", "bid_ask_spread"),
    ("timeout_half_spread_bps", "bid_ask_spread"),
    ("stop_exit_extra_bps", "slippage"),
    ("stop_gap_extra_bps", "stop_gap_impact"),
)


def validate_sensitivity_profile(profile: SlippageSensitivityProfileSpec) -> None:
    """Validate structure and epistemic tags of a sensitivity specification without computing projections."""
    if type(profile) is not SlippageSensitivityProfileSpec:
        raise SyntheticContractValidationError(
            f"profile must be exact SlippageSensitivityProfileSpec, got {type(profile).__name__}"
        )
    if not isinstance(profile.profile_id, str) or not profile.profile_id.strip():
        raise SyntheticContractValidationError("profile_id must be non-empty")
    if profile.validation_status != UNVALIDATED_SYNTHETIC_STATUS:
        raise SyntheticContractValidationError(
            f"validation_status must equal {UNVALIDATED_SYNTHETIC_STATUS!r}; empirical fill claims prohibited"
        )
    if not isinstance(profile.component_statuses, Mapping):
        raise SyntheticContractValidationError("component_statuses must be a Mapping")

    expected_keys = frozenset(REQUIRED_COST_COMPONENTS)
    actual_keys = list(profile.component_statuses.keys())
    if any(not isinstance(k, str) for k in actual_keys):
        raise SyntheticContractValidationError("component_statuses keys must be strings")
    actual_key_set = frozenset(actual_keys)
    missing = sorted(expected_keys - actual_key_set)
    unknown = sorted(actual_key_set - expected_keys)
    if missing or unknown:
        raise SyntheticContractValidationError(
            f"component_statuses key mismatch (missing={missing}, unknown={unknown})"
        )

    for k, st in profile.component_statuses.items():
        if not isinstance(st, CostComponentStatus):
            raise SyntheticContractValidationError(f"invalid status for {k!r}: {st!r}")

    for fname, component in _COST_FIELD_COMPONENT_MAP:
        val = getattr(profile, fname)
        if val is not None:
            require_exact_decimal(val, fname, allow_zero=True)
            if profile.component_statuses[component] == CostComponentStatus.UNAVAILABLE:
                raise SyntheticContractValidationError(
                    f"{fname} is populated ({val}) while component {component!r} is tagged Unavailable"
                )


def build_gross_only_structural_profile() -> SlippageSensitivityProfileSpec:
    """Return an explicit zero-cost structural ceiling profile without inventing slippage values."""
    statuses: Dict[str, CostComponentStatus] = {
        "commission": CostComponentStatus.UNAVAILABLE,
        "regulatory_fees": CostComponentStatus.UNAVAILABLE,
        "exchange_fees": CostComponentStatus.UNAVAILABLE,
        "bid_ask_spread": CostComponentStatus.UNAVAILABLE,
        "stop_gap_impact": CostComponentStatus.EMPIRICALLY_OBSERVED,
        "slippage": CostComponentStatus.UNAVAILABLE,
        "liquidity_market_impact": CostComponentStatus.UNAVAILABLE,
    }
    profile = SlippageSensitivityProfileSpec(
        profile_id="GROSS_STRUCTURAL_CEILING",
        validation_status=UNVALIDATED_SYNTHETIC_STATUS,
        component_statuses=statuses,
    )
    validate_sensitivity_profile(profile)
    return profile


__all__ = [
    "CostComponentStatus",
    "REQUIRED_COST_COMPONENTS",
    "UNVALIDATED_SYNTHETIC_STATUS",
    "build_gross_only_structural_profile",
    "validate_sensitivity_profile",
]
