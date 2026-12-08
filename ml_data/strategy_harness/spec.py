"""Versioned, frozen strategy hypothesis specification (B4).

A hypothesis must declare every entry, exit, stop, risk, sizing, session, cost, data, split and acceptance
assumption explicitly. ``freeze_spec`` validates it and binds its SHA-256; runs accept only a frozen record whose
hash still matches, so thresholds cannot change after outcomes are seen.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date, datetime, time as dt_time, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Tuple

UTC = timezone.utc
HARNESS_VERSION = "strategy-harness-1.0.0"
EXECUTION_MODEL_ID = "HARNESS_NEXT_OPEN_STOP_TARGET_TIMEOUT_FLAT_V1"
DEVELOPMENT_CUTOFF_UTC = datetime(2026, 1, 1, tzinfo=UTC)

# Hypotheses whose tested specification is closed; the harness refuses to run them again.
CLOSED_HYPOTHESES: Mapping[str, str] = {
    "H5_CONTINUATION_BOS": "CLOSED - REJECTED (Gate 2C D1, owner_resolution_v3_10, 2026-12-08)",
}


class SpecValidationError(ValueError):
    """The strategy specification is incomplete, inconsistent or not frozen."""


class CostClassification(str, Enum):
    SYNTHETIC_PARAMETER = "SYNTHETIC_PARAMETER"
    EMPIRICAL = "EMPIRICAL"


def _dec(v: Any, name: str, *, min_value: Optional[Decimal] = None, allow_none: bool = False) -> Optional[Decimal]:
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, Decimal) or not v.is_finite():
        raise SpecValidationError(f"{name} must be a finite Decimal")
    if min_value is not None and v < min_value:
        raise SpecValidationError(f"{name} must be >= {min_value}")
    return v


def _txt(v: Any, name: str) -> str:
    if not isinstance(v, str) or not v.strip():
        raise SpecValidationError(f"{name} must be a non-empty string")
    return v


@dataclass(frozen=True)
class EntryRule:
    order_type: str                 # only NEXT_BAR_OPEN is implemented
    signal_definition: str          # human-readable, frozen
    max_adverse_gap_r: Optional[Decimal]
    exclude_first_bar_of_session: bool

    def validate(self) -> None:
        if self.order_type != "NEXT_BAR_OPEN":
            raise SpecValidationError(f"unsupported entry order_type {self.order_type!r}")
        _txt(self.signal_definition, "entry.signal_definition")
        _dec(self.max_adverse_gap_r, "entry.max_adverse_gap_r", min_value=Decimal(0), allow_none=True)


@dataclass(frozen=True)
class StopRule:
    definition: str                 # how the strategy computes the initial stop it returns per candidate
    trigger: str                    # only CANDLE_TOUCH is implemented
    gap_fill: str                   # only GAP_AWARE_OPEN is implemented

    def validate(self) -> None:
        _txt(self.definition, "stop.definition")
        if self.trigger != "CANDLE_TOUCH" or self.gap_fill != "GAP_AWARE_OPEN":
            raise SpecValidationError("stop must be trigger=CANDLE_TOUCH, gap_fill=GAP_AWARE_OPEN")


@dataclass(frozen=True)
class ExitRule:
    target_r: Optional[Decimal]     # None = no target
    timeout_bars: Optional[int]     # None = hold until stop/flat
    session_flat_local: dt_time     # forced flat: min(this NY time, regular close)
    same_bar_stop_and_target: str   # only STOP_FIRST is implemented (conservative)

    def validate(self) -> None:
        _dec(self.target_r, "exit.target_r", min_value=Decimal("0.01"), allow_none=True)
        if self.timeout_bars is not None and (isinstance(self.timeout_bars, bool) or not isinstance(self.timeout_bars, int) or self.timeout_bars < 1):
            raise SpecValidationError("exit.timeout_bars must be a positive int or None")
        if not isinstance(self.session_flat_local, dt_time):
            raise SpecValidationError("exit.session_flat_local must be a datetime.time")
        if self.same_bar_stop_and_target != "STOP_FIRST":
            raise SpecValidationError("exit.same_bar_stop_and_target must be STOP_FIRST")


@dataclass(frozen=True)
class RiskRule:
    max_open_positions_per_symbol: int   # only 1 is implemented
    risk_unit: str                       # only R (outcomes in multiples of initial risk)

    def validate(self) -> None:
        if self.max_open_positions_per_symbol != 1 or self.risk_unit != "R":
            raise SpecValidationError("risk: max_open_positions_per_symbol=1 and risk_unit='R' are required")


@dataclass(frozen=True)
class SizingRule:
    method: str                          # only FIXED_FRACTIONAL_R (1R per trade) is implemented
    risk_per_trade_fraction: Decimal     # documented for later portfolio use; outcomes are reported in R

    def validate(self) -> None:
        if self.method != "FIXED_FRACTIONAL_R":
            raise SpecValidationError("sizing.method must be FIXED_FRACTIONAL_R")
        _dec(self.risk_per_trade_fraction, "sizing.risk_per_trade_fraction", min_value=Decimal("0.0001"))
        if self.risk_per_trade_fraction > Decimal("0.05"):
            raise SpecValidationError("sizing.risk_per_trade_fraction above 5% is not allowed")


@dataclass(frozen=True)
class SessionRule:
    exchanges: Tuple[str, ...]           # XNAS / XNYS; verified calendars required
    regular_session_only: bool

    def validate(self) -> None:
        if not self.exchanges or any(e not in ("XNAS", "XNYS") for e in self.exchanges):
            raise SpecValidationError("session.exchanges must be a non-empty subset of XNAS/XNYS")
        if self.regular_session_only is not True:
            raise SpecValidationError("only regular-session research is implemented")


@dataclass(frozen=True)
class CostAssumption:
    profile_id: str
    bps_per_fill: Decimal
    stop_exit_extra_bps: Decimal
    classification: CostClassification
    rationale: str

    def validate(self) -> None:
        _txt(self.profile_id, "cost.profile_id")
        _dec(self.bps_per_fill, "cost.bps_per_fill", min_value=Decimal(0))
        _dec(self.stop_exit_extra_bps, "cost.stop_exit_extra_bps", min_value=Decimal(0))
        if not isinstance(self.classification, CostClassification):
            raise SpecValidationError("cost.classification must be a CostClassification")
        _txt(self.rationale, "cost.rationale")


@dataclass(frozen=True)
class DataRequirements:
    timeframe: str                       # canonical, e.g. 5m
    adjustment: str                      # raw / split / ...
    min_history_bars: int

    def validate(self) -> None:
        if self.timeframe not in ("1m", "5m", "15m", "1h"):
            raise SpecValidationError("data.timeframe must be an intraday canonical timeframe")
        _txt(self.adjustment, "data.adjustment")
        if isinstance(self.min_history_bars, bool) or not isinstance(self.min_history_bars, int) or self.min_history_bars < 1:
            raise SpecValidationError("data.min_history_bars must be a positive int")


@dataclass(frozen=True)
class SplitPlan:
    evaluation_start: date
    evaluation_end: date                 # inclusive; must be before the sealed 2026+ partition
    train_days: int
    val_days: int
    test_days: int
    step_days: int
    embargo_days: int

    def validate(self) -> None:
        if not (isinstance(self.evaluation_start, date) and isinstance(self.evaluation_end, date)):
            raise SpecValidationError("split dates must be dates")
        if self.evaluation_start > self.evaluation_end:
            raise SpecValidationError("evaluation_start after evaluation_end")
        if self.evaluation_end >= DEVELOPMENT_CUTOFF_UTC.date():
            raise SpecValidationError("evaluation window enters the sealed 2026+ partition")
        for n in ("train_days", "val_days", "test_days", "step_days"):
            if getattr(self, n) < 1:
                raise SpecValidationError(f"split.{n} must be >= 1")
        if self.embargo_days < 0:
            raise SpecValidationError("split.embargo_days must be >= 0")


@dataclass(frozen=True)
class AcceptanceRule:
    primary_cost_profile: str
    stress_cost_profile: str
    min_trades: int
    min_mean_net_r_primary: Decimal
    min_mean_net_r_stress: Decimal       # strict: mean(net_R) under stress must be > this
    require_day_ci_lo_positive: bool
    require_symbol_ci_lo_positive: bool
    ci_z: Decimal
    fold_min_trades: int
    fold_min_eligible: int
    fold_positive_numerator: int         # positive folds >= ceil(num/den * eligible)
    fold_positive_denominator: int

    def validate(self, cost_ids: Tuple[str, ...]) -> None:
        for p in (self.primary_cost_profile, self.stress_cost_profile):
            if p not in cost_ids:
                raise SpecValidationError(f"acceptance refers to unknown cost profile {p!r}")
        if self.min_trades < 1 or self.fold_min_trades < 1 or self.fold_min_eligible < 1:
            raise SpecValidationError("acceptance counts must be >= 1")
        _dec(self.min_mean_net_r_primary, "acceptance.min_mean_net_r_primary")
        _dec(self.min_mean_net_r_stress, "acceptance.min_mean_net_r_stress")
        _dec(self.ci_z, "acceptance.ci_z", min_value=Decimal("1"))
        if not (0 < self.fold_positive_numerator <= self.fold_positive_denominator):
            raise SpecValidationError("acceptance fold fraction must be in (0, 1]")


@dataclass(frozen=True)
class StrategySpec:
    strategy_id: str
    version: str
    hypothesis: str
    entry: EntryRule
    stop: StopRule
    exit: ExitRule
    risk: RiskRule
    sizing: SizingRule
    session: SessionRule
    costs: Tuple[CostAssumption, ...]
    data: DataRequirements
    splits: SplitPlan
    acceptance: AcceptanceRule
    execution_model_id: str
    parameters: Tuple[Tuple[str, str], ...] = field(default_factory=tuple)   # frozen strategy parameters (strings)

    def validate(self) -> None:
        _txt(self.strategy_id, "strategy_id")
        _txt(self.version, "version")
        _txt(self.hypothesis, "hypothesis")
        if self.strategy_id in CLOSED_HYPOTHESES:
            raise SpecValidationError(f"{self.strategy_id} is {CLOSED_HYPOTHESES[self.strategy_id]}; a new hypothesis needs a new id")
        if self.execution_model_id != EXECUTION_MODEL_ID:
            raise SpecValidationError(f"execution_model_id must declare {EXECUTION_MODEL_ID!r}")
        for part in (self.entry, self.stop, self.exit, self.risk, self.sizing, self.session, self.data, self.splits):
            part.validate()
        if not self.costs:
            raise SpecValidationError("at least one cost assumption is required")
        for c in self.costs:
            c.validate()
        ids = tuple(c.profile_id for c in self.costs)
        if len(set(ids)) != len(ids):
            raise SpecValidationError("duplicate cost profile ids")
        self.acceptance.validate(ids)
        keys = [k for k, _ in self.parameters]
        if len(set(keys)) != len(keys) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in self.parameters):
            raise SpecValidationError("parameters must be unique (str, str) pairs")

    def param(self, key: str) -> str:
        for k, v in self.parameters:
            if k == key:
                return v
        raise SpecValidationError(f"parameter {key!r} not declared in the frozen spec")

    def canonical_dict(self) -> Dict[str, Any]:
        return _canon(self)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(json.dumps(self.canonical_dict(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _canon(o: Any) -> Any:
    if is_dataclass(o):
        return {f.name: _canon(getattr(o, f.name)) for f in fields(o)}
    if isinstance(o, Enum):
        return o.value
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, (date, dt_time)):
        return o.isoformat()
    if isinstance(o, (tuple, list)):
        return [_canon(x) for x in o]
    return o


@dataclass(frozen=True)
class FrozenSpec:
    spec: StrategySpec
    sha256: str
    frozen_by: str

    def verify(self) -> None:
        self.spec.validate()
        if self.spec.sha256 != self.sha256:
            raise SpecValidationError("frozen spec hash mismatch: the specification changed after freezing")


def freeze_spec(spec: StrategySpec, *, frozen_by: str) -> FrozenSpec:
    spec.validate()
    _txt(frozen_by, "frozen_by")
    return FrozenSpec(spec=spec, sha256=spec.sha256, frozen_by=frozen_by)

