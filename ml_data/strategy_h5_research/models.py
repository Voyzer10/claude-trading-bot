"""Versioned typed in-memory contracts for Gate 2B H5 synthetic execution specification.

Implements isolated Layer C data models strictly per H5-GATE2B-IMPLEMENTATION-AUTHORIZATION-V1
and H5-GATE2A-OWNER-APPROVAL-V1. Zero file/database persistence and zero historical runs.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

from . import DEVELOPMENT_CUTOFF_UTC, HoldoutBoundaryViolation, UTC

SPEC_ID = "H5_INTERNAL_SYNTHETIC_CANDLE_STOP_V1"
SIMULATOR_VERSION = "h5-candidate-sim-1.2.0"
FIVE_MIN_BAR_DURATION = timedelta(minutes=5)
EXCHANGE_LOCAL_TIMEZONE_NAMES: Mapping[str, str] = {
    "XNAS": "America/New_York",
    "XNYS": "America/New_York",
}

NON_EXECUTABLE_SYNTHETIC_OUTCOME_NOTICE = (
    "NON-EXECUTABLE SYNTHETIC OUTCOME NOTICE: Metrics derived under "
    "H5_INTERNAL_SYNTHETIC_CANDLE_STOP_V1 represent deterministic synthetic "
    "historical research conventions evaluated on consolidated 5m RAW OHLCV bars "
    "(CANDLE_TOUCH_PROXY). They DO NOT represent Alpaca or broker stop orders, "
    "validated stop-market/stop-limit execution, consolidated tape trade election "
    "proof, NBBO quotes, order-book queue depth, realized slippage, market impact, "
    "or executable live/paper trading returns."
)


class SyntheticContractValidationError(ValueError):
    """Raised when an H5 synthetic execution input or invariant fails closed."""


class QuarantineCategory(str, Enum):
    UNVERIFIED_TICK_POLICY = "UNVERIFIED_TICK_POLICY"
    DATA_COVERAGE_GAP = "DATA_COVERAGE_GAP"
    CORPORATE_ACTION_UNVERIFIED = "CORPORATE_ACTION_UNVERIFIED"
    STOP_OBSERVATION_INCOMPLETE = "STOP_OBSERVATION_INCOMPLETE"
    UNSUPPORTED_INSTRUMENT = "UNSUPPORTED_INSTRUMENT"


class ExecutionState(str, Enum):
    EXITED = "EXITED"
    EXCLUDED = "EXCLUDED"
    QUARANTINED = "QUARANTINED"
    STOP_OBSERVATION_INCOMPLETE = "STOP_OBSERVATION_INCOMPLETE"


class ExitReason(str, Enum):
    STOP_GAP = "STOP_GAP"
    STOP = "STOP"
    TIMEOUT = "TIMEOUT"


class CostComponentStatus(str, Enum):
    EMPIRICALLY_OBSERVED = "Empirically observed"
    CONTRACTUALLY_KNOWN = "Contractually known"
    SYNTHETIC_PARAMETER = "Synthetic parameter"
    UNAVAILABLE = "Unavailable"


def require_exact_decimal(value: Any, field_name: str, *, allow_zero: bool = False) -> Decimal:
    """Parse finite exact Decimal while explicitly rejecting float, bool, NaN, and Inf."""
    if isinstance(value, bool):
        raise SyntheticContractValidationError(f"{field_name}: boolean cannot be converted to Decimal")
    if isinstance(value, float):
        raise SyntheticContractValidationError(f"{field_name}: binary float is prohibited; pass Decimal or str")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (str, int)):
        if isinstance(value, str) and not value.strip():
            raise SyntheticContractValidationError(f"{field_name}: empty string cannot be converted to Decimal")
        try:
            dec = Decimal(value)
        except Exception as exc:
            raise SyntheticContractValidationError(f"{field_name}: invalid decimal {value!r}") from exc
    else:
        raise SyntheticContractValidationError(f"{field_name}: unsupported numeric type {type(value).__name__}")
    if not dec.is_finite():
        raise SyntheticContractValidationError(f"{field_name}: non-finite Decimal {dec!r}")
    if allow_zero:
        if dec < Decimal("0"):
            raise SyntheticContractValidationError(f"{field_name}: negative value {dec} is prohibited")
    else:
        if dec <= Decimal("0"):
            raise SyntheticContractValidationError(f"{field_name}: value {dec} must be strictly positive")
    return dec


def ensure_utc_before_holdout(ts: datetime, field_name: str) -> datetime:
    """Normalize aware datetime to UTC and fail closed if ts reaches sealed 2026+ boundary."""
    if not isinstance(ts, datetime) or ts.tzinfo is None or ts.utcoffset() is None:
        raise SyntheticContractValidationError(f"{field_name}: timezone-aware UTC datetime required")
    utc_ts = ts.astimezone(UTC)
    if utc_ts >= DEVELOPMENT_CUTOFF_UTC:
        raise HoldoutBoundaryViolation(f"{field_name}: timestamp {utc_ts.isoformat()} enters 2026+ sealed partition")
    return utc_ts


def ensure_date_before_holdout(val: date, field_name: str) -> date:
    """Validate calendar date and fail closed if val reaches sealed 2026+ boundary."""
    if not isinstance(val, date) or isinstance(val, datetime):
        raise SyntheticContractValidationError(f"{field_name}: valid date instance required")
    if val >= DEVELOPMENT_CUTOFF_UTC.date():
        raise HoldoutBoundaryViolation(f"{field_name}: date {val.isoformat()} enters 2026+ sealed partition")
    return val


def exchange_local_date(ts: datetime, exchange: str, field_name: str = "ts") -> Optional[date]:
    """Convert aware timestamp into verified exchange-local calendar date when timezone is known."""
    utc_ts = ensure_utc_before_holdout(ts, field_name)
    tz_name = EXCHANGE_LOCAL_TIMEZONE_NAMES.get(exchange.strip().upper())
    if tz_name is None:
        return None
    return utc_ts.astimezone(ZoneInfo(tz_name)).date()


def sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def fmt_decimal(value: Decimal) -> str:
    return format(value, "f")


@dataclass(frozen=True, slots=True)
class PricePolicyContext:
    policy_id: str
    historical_scope: str
    rule612_threshold: Decimal
    grid_tick_unit: Decimal
    rounding_mode: str
    is_broker_equivalent: bool = False

    def __post_init__(self) -> None:
        if self.is_broker_equivalent:
            raise SyntheticContractValidationError("H5 price policy must never assert broker equivalence")
        require_exact_decimal(self.rule612_threshold, "rule612_threshold")
        require_exact_decimal(self.grid_tick_unit, "grid_tick_unit")
        if self.rounding_mode not in ("ROUND_FLOOR", "ROUND_CEILING"):
            raise SyntheticContractValidationError(f"unsupported rounding_mode {self.rounding_mode!r}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "historical_scope": self.historical_scope,
            "rule612_threshold": fmt_decimal(self.rule612_threshold),
            "grid_tick_unit": fmt_decimal(self.grid_tick_unit),
            "rounding_mode": self.rounding_mode,
            "is_broker_equivalent": self.is_broker_equivalent,
        }


@dataclass(frozen=True, slots=True)
class ThreeStageStopPrices:
    raw_protected_swing_price: Decimal
    buffer_adjusted_unrounded_stop: Decimal
    quantized_synthetic_stop: Decimal
    grid_tick_unit: Decimal
    rounding_mode: str

    def __post_init__(self) -> None:
        require_exact_decimal(self.raw_protected_swing_price, "raw_protected_swing_price")
        require_exact_decimal(self.buffer_adjusted_unrounded_stop, "buffer_adjusted_unrounded_stop")
        require_exact_decimal(self.quantized_synthetic_stop, "quantized_synthetic_stop")
        require_exact_decimal(self.grid_tick_unit, "grid_tick_unit")

    def to_dict(self) -> Dict[str, str]:
        return {
            "raw_protected_swing_price": fmt_decimal(self.raw_protected_swing_price),
            "buffer_adjusted_unrounded_stop": fmt_decimal(self.buffer_adjusted_unrounded_stop),
            "quantized_synthetic_stop": fmt_decimal(self.quantized_synthetic_stop),
            "grid_tick_unit": fmt_decimal(self.grid_tick_unit),
            "rounding_mode": self.rounding_mode,
        }


@dataclass(frozen=True, slots=True)
class SyntheticBarInput:
    start: datetime
    end: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    trading_date: date
    exchange: str
    instrument_id: str
    source_record_id: str

    def __post_init__(self) -> None:
        start_utc = ensure_utc_before_holdout(self.start, "bar.start")
        end_utc = ensure_utc_before_holdout(self.end, "bar.end")
        ensure_date_before_holdout(self.trading_date, "bar.trading_date")
        if not isinstance(self.exchange, str) or not self.exchange.strip():
            raise SyntheticContractValidationError("bar.exchange must be non-empty")
        if not isinstance(self.instrument_id, str) or not self.instrument_id.strip():
            raise SyntheticContractValidationError("bar.instrument_id must be non-empty")
        if not isinstance(self.source_record_id, str) or not self.source_record_id.strip():
            raise SyntheticContractValidationError("bar.source_record_id must be non-empty")
        if start_utc >= end_utc:
            raise SyntheticContractValidationError("bar.start must precede bar.end")
        if (end_utc - start_utc) != FIVE_MIN_BAR_DURATION:
            raise SyntheticContractValidationError(
                f"bar duration must equal exact 5m, got {(end_utc - start_utc)}"
            )
        local_start_date = exchange_local_date(start_utc, self.exchange, "bar.start")
        local_end_date = exchange_local_date(end_utc - timedelta(microseconds=1), self.exchange, "bar.end")
        if local_start_date is not None and (
            local_start_date != self.trading_date or local_end_date != self.trading_date
        ):
            raise SyntheticContractValidationError(
                f"bar timestamps ({start_utc.isoformat()}..{end_utc.isoformat()}) do not match "
                f"exchange-local trading_date {self.trading_date.isoformat()} for {self.exchange}"
            )
        object.__setattr__(self, "start", start_utc)
        object.__setattr__(self, "end", end_utc)
        o = require_exact_decimal(self.open, "bar.open")
        h = require_exact_decimal(self.high, "bar.high")
        l = require_exact_decimal(self.low, "bar.low")
        c = require_exact_decimal(self.close, "bar.close")
        require_exact_decimal(self.volume, "bar.volume", allow_zero=True)
        if h < l or h < o or h < c or l > o or l > c:
            raise SyntheticContractValidationError("bar violates OHLC envelope constraints")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "start": self.start.astimezone(UTC).isoformat(),
            "end": self.end.astimezone(UTC).isoformat(),
            "open": fmt_decimal(self.open),
            "high": fmt_decimal(self.high),
            "low": fmt_decimal(self.low),
            "close": fmt_decimal(self.close),
            "volume": fmt_decimal(self.volume),
            "trading_date": self.trading_date.isoformat(),
            "exchange": self.exchange,
            "instrument_id": self.instrument_id,
            "source_record_id": self.source_record_id,
        }


@dataclass(frozen=True, slots=True)
class SyntheticTriggerAndFill:
    exit_idx: int
    exit_ts_utc: datetime
    exit_reason: ExitReason
    base_synthetic_exit_fill: Decimal
    entry_bar_stop_touch: bool
    stop_and_flat_same_bar: bool
    stop_exact_touch_tie: bool
    bars_held: int

    def __post_init__(self) -> None:
        ensure_utc_before_holdout(self.exit_ts_utc, "exit_ts_utc")
        require_exact_decimal(self.base_synthetic_exit_fill, "base_synthetic_exit_fill")
        if self.exit_idx < 0 or self.bars_held < 1:
            raise SyntheticContractValidationError("invalid exit_idx or bars_held")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "exit_idx": self.exit_idx,
            "exit_ts_utc": self.exit_ts_utc.astimezone(UTC).isoformat(),
            "exit_reason": self.exit_reason.value,
            "base_synthetic_exit_fill": fmt_decimal(self.base_synthetic_exit_fill),
            "entry_bar_stop_touch": self.entry_bar_stop_touch,
            "stop_and_flat_same_bar": self.stop_and_flat_same_bar,
            "stop_exact_touch_tie": self.stop_exact_touch_tie,
            "bars_held": self.bars_held,
        }


@dataclass(frozen=True, slots=True)
class RiskAccountingResult:
    initial_stop: Decimal
    actual_entry_price: Decimal
    r_initial_per_share: Decimal
    base_exit_fill: Decimal
    gross_pnl_per_share: Decimal
    gross_r: Decimal

    def __post_init__(self) -> None:
        require_exact_decimal(self.initial_stop, "initial_stop")
        require_exact_decimal(self.actual_entry_price, "actual_entry_price")
        r_val = require_exact_decimal(self.r_initial_per_share, "r_initial_per_share")
        if r_val <= Decimal("0"):
            raise SyntheticContractValidationError("r_initial_per_share must be strictly positive")
        require_exact_decimal(self.base_exit_fill, "base_exit_fill")

    def to_dict(self) -> Dict[str, str]:
        return {
            "initial_stop": fmt_decimal(self.initial_stop),
            "actual_entry_price": fmt_decimal(self.actual_entry_price),
            "r_initial_per_share": fmt_decimal(self.r_initial_per_share),
            "base_exit_fill": fmt_decimal(self.base_exit_fill),
            "gross_pnl_per_share": fmt_decimal(self.gross_pnl_per_share),
            "gross_r": fmt_decimal(self.gross_r),
        }


@dataclass(frozen=True, slots=True)
class SlippageSensitivityProfileSpec:
    profile_id: str
    validation_status: str
    component_statuses: Mapping[str, CostComponentStatus]
    commission_per_share: Optional[Decimal] = None
    regulatory_fee_bps: Optional[Decimal] = None
    exchange_fee_bps: Optional[Decimal] = None
    entry_half_spread_bps: Optional[Decimal] = None
    timeout_half_spread_bps: Optional[Decimal] = None
    stop_exit_extra_bps: Optional[Decimal] = None
    stop_gap_extra_bps: Optional[Decimal] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "validation_status": self.validation_status,
            "component_statuses": {k: v.value for k, v in sorted(self.component_statuses.items())},
            "commission_per_share": None if self.commission_per_share is None else fmt_decimal(self.commission_per_share),
            "regulatory_fee_bps": None if self.regulatory_fee_bps is None else fmt_decimal(self.regulatory_fee_bps),
            "exchange_fee_bps": None if self.exchange_fee_bps is None else fmt_decimal(self.exchange_fee_bps),
            "entry_half_spread_bps": None if self.entry_half_spread_bps is None else fmt_decimal(self.entry_half_spread_bps),
            "timeout_half_spread_bps": None if self.timeout_half_spread_bps is None else fmt_decimal(self.timeout_half_spread_bps),
            "stop_exit_extra_bps": None if self.stop_exit_extra_bps is None else fmt_decimal(self.stop_exit_extra_bps),
            "stop_gap_extra_bps": None if self.stop_gap_extra_bps is None else fmt_decimal(self.stop_gap_extra_bps),
        }


@dataclass(frozen=True, slots=True)
class H5SyntheticEvaluationResult:
    spec_id: str
    simulator_version: str
    candidate_id: str
    event_id: str
    outcome_id: str
    symbol: str
    instrument_id: str
    trading_date: date
    side: str
    execution_state: ExecutionState
    exclusion_reason: Optional[str] = None
    quarantine_decision: Optional[Dict[str, Any]] = None
    price_policy: Optional[PricePolicyContext] = None
    stop_prices: Optional[ThreeStageStopPrices] = None
    entry_idx: Optional[int] = None
    entry_ts_utc: Optional[datetime] = None
    actual_entry_price: Optional[Decimal] = None
    trigger_and_fill: Optional[SyntheticTriggerAndFill] = None
    risk_accounting: Optional[RiskAccountingResult] = None
    bars_day_sha256: str = ""
    input_snapshot_sha256: str = ""
    blocking_candidate_id: Optional[str] = None
    disclaimer_notice: str = NON_EXECUTABLE_SYNTHETIC_OUTCOME_NOTICE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "spec_id": self.spec_id,
            "simulator_version": self.simulator_version,
            "candidate_id": self.candidate_id,
            "event_id": self.event_id,
            "outcome_id": self.outcome_id,
            "symbol": self.symbol,
            "instrument_id": self.instrument_id,
            "trading_date": self.trading_date.isoformat(),
            "side": self.side,
            "execution_state": self.execution_state.value,
            "exclusion_reason": self.exclusion_reason,
            "quarantine_decision": dict(self.quarantine_decision) if self.quarantine_decision is not None else None,
            "price_policy": None if self.price_policy is None else self.price_policy.to_dict(),
            "stop_prices": None if self.stop_prices is None else self.stop_prices.to_dict(),
            "entry_idx": self.entry_idx,
            "entry_ts_utc": None if self.entry_ts_utc is None else self.entry_ts_utc.astimezone(UTC).isoformat(),
            "actual_entry_price": None if self.actual_entry_price is None else fmt_decimal(self.actual_entry_price),
            "trigger_and_fill": None if self.trigger_and_fill is None else self.trigger_and_fill.to_dict(),
            "risk_accounting": None if self.risk_accounting is None else self.risk_accounting.to_dict(),
            "bars_day_sha256": self.bars_day_sha256,
            "input_snapshot_sha256": self.input_snapshot_sha256,
            "blocking_candidate_id": self.blocking_candidate_id,
            "disclaimer_notice": self.disclaimer_notice,
        }


__all__ = [
    "CostComponentStatus",
    "EXCHANGE_LOCAL_TIMEZONE_NAMES",
    "ExecutionState",
    "ExitReason",
    "FIVE_MIN_BAR_DURATION",
    "H5SyntheticEvaluationResult",
    "HoldoutBoundaryViolation",
    "NON_EXECUTABLE_SYNTHETIC_OUTCOME_NOTICE",
    "PricePolicyContext",
    "QuarantineCategory",
    "RiskAccountingResult",
    "SIMULATOR_VERSION",
    "SPEC_ID",
    "SlippageSensitivityProfileSpec",
    "SyntheticBarInput",
    "SyntheticContractValidationError",
    "SyntheticTriggerAndFill",
    "ThreeStageStopPrices",
    "ensure_date_before_holdout",
    "ensure_utc_before_holdout",
    "exchange_local_date",
    "fmt_decimal",
    "require_exact_decimal",
    "sha256_canonical",
]
