"""Workstream 3: Deterministic Hard Safety Boundaries (independent of ML confidence/fusion)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, Optional, Tuple

from ..predictions.prediction import Prediction, SessionKind
from ..predictions.risk_assessment import (
    DEFAULT_LIMIT_EVIDENCE_MAX_AGES,
    HARD_CONTROLS,
    CheckResult,
    LimitKind,
    MAX_LIMIT_EVIDENCE_AGE_CEILINGS,
    RiskAssessment,
    RiskStatus,
    SessionVerification,
    is_execution_eligible,
    verify_risk_assessment,
)
from ..predictions.state import PredictionStateRecord
from .exceptions import SafetyPolicyError

SAFETY_POLICY_VERSION = "1.0.0"
# Reference only: the simulator's default is 0.25, not a universal market safety ceiling.
REFERENCE_SIMULATOR_DEFAULT_MAX_PARTICIPATION_RATE = Decimal("0.25")
# Backward-compatible alias. It is deliberately not enforced as a universal limit.
VERIFIED_SIMULATOR_MAX_PARTICIPATION_RATE = REFERENCE_SIMULATOR_DEFAULT_MAX_PARTICIPATION_RATE
# VERIFIED from ml_data/predictions/risk_assessment.py (DEFAULT_LIMIT_EVIDENCE_MAX_AGES[LimitKind.MAX_SPREAD] = 10)
VERIFIED_DEFAULT_MAX_DATA_AGE_SECONDS = DEFAULT_LIMIT_EVIDENCE_MAX_AGES[LimitKind.MAX_SPREAD]
# VERIFIED from ml_data/predictions/risk_assessment.py (MAX_LIMIT_EVIDENCE_AGE_CEILINGS[LimitKind.MAX_SPREAD] = 30)
VERIFIED_MAX_SPREAD_EVIDENCE_AGE_SECONDS = MAX_LIMIT_EVIDENCE_AGE_CEILINGS[LimitKind.MAX_SPREAD]


class SafetyDecision(str, Enum):
    ALLOWED = "ALLOWED"
    REJECTED = "REJECTED"


def _check_finite_decimal(val: Any, name: str, *, allow_zero: bool = True) -> Decimal:
    if isinstance(val, (bool, float, int)) or not isinstance(val, Decimal) or not val.is_finite():
        raise SafetyPolicyError(f"{name} must be a finite Decimal")
    if allow_zero and val < 0:
        raise SafetyPolicyError(f"{name} must be >= 0 (got {val})")
    if not allow_zero and val <= 0:
        raise SafetyPolicyError(f"{name} must be > 0 (got {val})")
    return val


@dataclass(frozen=True)
class HardSafetyPolicy:
    """Typed, versioned, deep-frozen hard safety policy. Missing mandatory policy fails closed."""

    policy_id: str
    policy_version: str
    max_position_units_by_segment: Mapping[str, Decimal]
    max_per_trade_risk_pct: Decimal
    max_gross_exposure_pct: Decimal
    max_leverage_by_segment: Mapping[str, Decimal]
    max_daily_loss_pct: Decimal
    max_drawdown_pct: Decimal
    max_spread_bps_by_segment: Mapping[str, Decimal]
    max_participation_rate: Decimal
    max_data_age_seconds: int = VERIFIED_DEFAULT_MAX_DATA_AGE_SECONDS
    require_verified_session: bool = True

    def __post_init__(self) -> None:
        if not self.policy_id or not self.policy_version:
            raise SafetyPolicyError("HardSafetyPolicy requires non-empty policy_id and policy_version")
        for name in (
            "max_per_trade_risk_pct",
            "max_gross_exposure_pct",
            "max_daily_loss_pct",
            "max_drawdown_pct",
            "max_participation_rate",
        ):
            _check_finite_decimal(getattr(self, name), f"HardSafetyPolicy.{name}", allow_zero=False)
        if self.max_participation_rate > Decimal("1"):
            raise SafetyPolicyError("max_participation_rate cannot exceed 1.0 (100% of the relevant volume measure)")
        if isinstance(self.max_data_age_seconds, bool) or not isinstance(self.max_data_age_seconds, int) or self.max_data_age_seconds <= 0:
            raise SafetyPolicyError("max_data_age_seconds must be a positive int")
        if self.max_data_age_seconds > VERIFIED_MAX_SPREAD_EVIDENCE_AGE_SECONDS:
            raise SafetyPolicyError(
                f"max_data_age_seconds cannot exceed VERIFIED ceiling {VERIFIED_MAX_SPREAD_EVIDENCE_AGE_SECONDS}s"
            )
        for mname in ("max_position_units_by_segment", "max_leverage_by_segment", "max_spread_bps_by_segment"):
            m = getattr(self, mname)
            if not isinstance(m, Mapping) or not m:
                raise SafetyPolicyError(f"HardSafetyPolicy.{mname} must be a non-empty Mapping")
            frozen_copy: dict[str, Decimal] = {}
            for k, v in m.items():
                if not isinstance(k, str) or not k:
                    raise SafetyPolicyError(f"HardSafetyPolicy.{mname} keys must be non-empty strings")
                frozen_copy[k] = _check_finite_decimal(v, f"HardSafetyPolicy.{mname}[{k!r}]", allow_zero=False)
            object.__setattr__(self, mname, MappingProxyType(frozen_copy))


@dataclass(frozen=True)
class SafetyPortfolioState:
    kill_switch_active: bool
    daily_loss_pct: Decimal
    current_drawdown_pct: Decimal
    current_position_units: Decimal
    proposed_order_units: Decimal
    proposed_trade_risk_pct: Decimal
    gross_exposure_pct_after_trade: Decimal
    leverage_after_trade: Decimal
    restricted_instrument: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.kill_switch_active, bool) or not isinstance(self.restricted_instrument, bool):
            raise SafetyPolicyError("kill_switch_active and restricted_instrument must be bools")
        for name in (
            "daily_loss_pct",
            "current_drawdown_pct",
            "proposed_trade_risk_pct",
            "gross_exposure_pct_after_trade",
            "leverage_after_trade",
        ):
            _check_finite_decimal(getattr(self, name), f"SafetyPortfolioState.{name}", allow_zero=True)
        for name in ("current_position_units", "proposed_order_units"):
            val = getattr(self, name)
            if isinstance(val, (bool, float, int)) or not isinstance(val, Decimal) or not val.is_finite():
                raise SafetyPolicyError(f"SafetyPortfolioState.{name} must be a finite Decimal")


@dataclass(frozen=True)
class SafetyMarketState:
    instrument_id: str
    segment: str
    data_valid: bool
    data_age_seconds: int
    spread_bps: Decimal
    participation_rate: Decimal
    observed_at_utc: datetime

    def __post_init__(self) -> None:
        if not self.instrument_id or not self.segment:
            raise SafetyPolicyError("SafetyMarketState.instrument_id and segment must be non-empty")
        if not isinstance(self.data_valid, bool):
            raise SafetyPolicyError("SafetyMarketState.data_valid must be a bool")
        if isinstance(self.data_age_seconds, bool) or not isinstance(self.data_age_seconds, int) or self.data_age_seconds < 0:
            raise SafetyPolicyError("SafetyMarketState.data_age_seconds must be a non-negative int")
        _check_finite_decimal(self.spread_bps, "SafetyMarketState.spread_bps", allow_zero=True)
        _check_finite_decimal(self.participation_rate, "SafetyMarketState.participation_rate", allow_zero=True)
        if self.participation_rate > Decimal("1"):
            raise SafetyPolicyError("SafetyMarketState.participation_rate cannot exceed 1.0")
        if self.observed_at_utc.tzinfo is None or self.observed_at_utc.utcoffset() is None:
            raise SafetyPolicyError("SafetyMarketState.observed_at_utc must be timezone-aware UTC")


@dataclass(frozen=True)
class SafetyEvaluationResult:
    decision: SafetyDecision
    rejection_reasons: Tuple[str, ...]
    hard_controls_checked: Tuple[LimitKind, ...]


def evaluate_hard_safety(
    policy: Optional[HardSafetyPolicy],
    portfolio: Optional[SafetyPortfolioState],
    market: Optional[SafetyMarketState],
    *,
    prediction: Optional[Prediction] = None,
    state_record: Optional[PredictionStateRecord] = None,
    risk_assessment: Optional[RiskAssessment] = None,
    evaluated_at_utc: Optional[datetime] = None,
    calendar: Any = None,
    registry: Any = None,
    snapshot_resolver: Any = None,
    label_resolver: Any = None,
    evidence_resolver: Any = None,
    policy_resolver: Any = None,
    artifact_resolver: Any = None,
) -> SafetyEvaluationResult:
    """Deterministic hard safety gate. Revalidates Step 3 RiskAssessment & execution eligibility directly."""
    checked = tuple(sorted(HARD_CONTROLS, key=lambda k: k.value))
    if (
        not isinstance(policy, HardSafetyPolicy)
        or not isinstance(portfolio, SafetyPortfolioState)
        or not isinstance(market, SafetyMarketState)
        or not isinstance(prediction, Prediction)
        or not isinstance(state_record, PredictionStateRecord)
        or not isinstance(risk_assessment, RiskAssessment)
        or evaluated_at_utc is None
        or evaluated_at_utc.tzinfo is None
        or evaluated_at_utc.utcoffset() is None
    ):
        return SafetyEvaluationResult(
            decision=SafetyDecision.REJECTED,
            rejection_reasons=("MISSING_MANDATORY_SAFETY_CONFIG_OR_EVIDENCE",),
            hard_controls_checked=checked,
        )

    reasons: list[str] = []
    if portfolio.kill_switch_active:
        reasons.append("KILL_SWITCH_ACTIVE")
    if portfolio.restricted_instrument:
        reasons.append("RESTRICTED_INSTRUMENT_ACTIVE")
    if portfolio.daily_loss_pct >= policy.max_daily_loss_pct:
        reasons.append("MAX_DAILY_LOSS_EXCEEDED")
    if portfolio.current_drawdown_pct >= policy.max_drawdown_pct:
        reasons.append("MAX_DRAWDOWN_EXCEEDED")
    if portfolio.proposed_trade_risk_pct > policy.max_per_trade_risk_pct:
        reasons.append("PER_TRADE_RISK_LIMIT_EXCEEDED")
    if portfolio.gross_exposure_pct_after_trade > policy.max_gross_exposure_pct:
        reasons.append("GROSS_EXPOSURE_LIMIT_EXCEEDED")

    max_pos = policy.max_position_units_by_segment.get(market.segment)
    if max_pos is None or (abs(portfolio.current_position_units) + abs(portfolio.proposed_order_units)) > max_pos:
        reasons.append("POSITION_LIMIT_EXCEEDED_OR_UNCONFIGURED")

    max_lev = policy.max_leverage_by_segment.get(market.segment)
    if max_lev is None or portfolio.leverage_after_trade > max_lev:
        reasons.append("LEVERAGE_LIMIT_EXCEEDED_OR_UNCONFIGURED")

    if (
        not market.data_valid
        or market.data_age_seconds < 0
        or market.data_age_seconds > policy.max_data_age_seconds
        or market.observed_at_utc > evaluated_at_utc
        or (evaluated_at_utc - market.observed_at_utc).total_seconds() > policy.max_data_age_seconds
    ):
        reasons.append("DATA_STALE_OR_INVALID")

    max_spread = policy.max_spread_bps_by_segment.get(market.segment)
    if max_spread is None or market.spread_bps > max_spread:
        reasons.append("SPREAD_LIMIT_EXCEEDED_OR_UNCONFIGURED")

    if market.participation_rate > policy.max_participation_rate:
        reasons.append("LIQUIDITY_PARTICIPATION_LIMIT_EXCEEDED")

    if (
        market.instrument_id != prediction.instrument_id
        or risk_assessment.instrument_id != prediction.instrument_id
        or prediction.segment != market.segment
    ):
        reasons.append("INSTRUMENT_OR_SEGMENT_MISMATCH")

    # The spread used by the hard safety gate must be the same instrument-scoped,
    # independently reverified MAX_SPREAD evidence carried by the RiskAssessment.
    spread_check = next(
        (check for check in risk_assessment.limit_checks if check.limit_kind is LimitKind.MAX_SPREAD),
        None,
    )
    if (
        spread_check is None
        or spread_check.result is not CheckResult.PASS
        or spread_check.observed_value != market.spread_bps
        or spread_check.observed_at_utc != market.observed_at_utc
    ):
        reasons.append("MARKET_SPREAD_NOT_BOUND_TO_VERIFIED_RISK_EVIDENCE")

    if risk_assessment.assessed_at_utc > evaluated_at_utc or (
        (evaluated_at_utc - risk_assessment.assessed_at_utc).total_seconds() > policy.max_data_age_seconds
    ):
        reasons.append("RISK_ASSESSMENT_EXPIRED_OR_FUTURE")

    if risk_assessment.status is not RiskStatus.APPROVED:
        reasons.append("RISK_ASSESSMENT_NOT_APPROVED")

    # Ensure every HARD_CONTROL is explicitly present & PASS on RiskAssessment
    hc_map = {lc.limit_kind: lc for lc in risk_assessment.limit_checks}
    for hc in HARD_CONTROLS:
        lc = hc_map.get(hc)
        if lc is None or lc.result is not CheckResult.PASS:
            reasons.append(f"HARD_CONTROL_FAILED:{hc.value}")

    # Require SessionVerification.VERIFIED on exchange sessions (and reject UNVERIFIED always)
    if policy.require_verified_session:
        if (
            prediction.horizon.session_kind is SessionKind.EXCHANGE_SESSION
            and risk_assessment.session_verification is not SessionVerification.VERIFIED
        ):
            reasons.append("SESSION_NOT_VERIFIED")
        elif (
            prediction.horizon.session_kind is SessionKind.CONTINUOUS
            and risk_assessment.session_verification is not SessionVerification.NOT_REQUIRED
        ):
            reasons.append("CONTINUOUS_SESSION_VERIFICATION_MUST_BE_NOT_REQUIRED")

    # Authoritatively reverify through Step 3's verify_risk_assessment + is_execution_eligible
    try:
        verify_risk_assessment(
            risk_assessment,
            prediction,
            state_record,
            calendar=calendar,
            registry=registry,
            snapshot_resolver=snapshot_resolver,
            label_resolver=label_resolver,
            evidence_resolver=evidence_resolver,
            policy_resolver=policy_resolver,
            artifact_resolver=artifact_resolver,
        )
    except Exception:
        reasons.append("RISK_ASSESSMENT_REVERIFICATION_FAILED")

    try:
        eligible = is_execution_eligible(
            prediction,
            state_record,
            risk_assessment,
            calendar=calendar,
            registry=registry,
            snapshot_resolver=snapshot_resolver,
            label_resolver=label_resolver,
            evidence_resolver=evidence_resolver,
            policy_resolver=policy_resolver,
            artifact_resolver=artifact_resolver,
        )
    except Exception:
        eligible = False
        reasons.append("EXECUTION_ELIGIBILITY_REVERIFICATION_FAILED")
    if not eligible:
        reasons.append("EXECUTION_NOT_ELIGIBLE")

    return SafetyEvaluationResult(
        decision=SafetyDecision.ALLOWED if not reasons else SafetyDecision.REJECTED,
        rejection_reasons=tuple(reasons),
        hard_controls_checked=checked,
    )
