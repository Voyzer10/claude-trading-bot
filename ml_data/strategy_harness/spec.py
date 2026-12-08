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
HARNESS_VERSION = "strategy-harness-1.3.0"
COST_MODEL_VERSION = "harness-cost-bps-components-1.0.0"
# V2 (execution remediation F-01..F-06): tick-validated stops, minimum stop distance, no fills on zero-volume bars,
# decision-time slot reservation and unresolved exposure held to the session-flat bound.
# V3 (execution remediation V2: F-07, F-08, F-09, F-11, M-01..M-03): frozen flat-time, stop/target fill, fill-quantity,
# signal-exit, timed-exit and tie-break policies; target limit fills without price improvement; per-candidate records.
EXECUTION_MODEL_ID = "HARNESS_NEXT_OPEN_STOP_TARGET_TIMEOUT_FLAT_V3"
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
        if self.session_flat_local.tzinfo is not None or self.session_flat_local.microsecond != 0:
            # F-07 / R1-11: the cutoff is a naive New York wall-clock time in whole seconds, so the recorded flat
            # delay (whole seconds) is exact
            raise SpecValidationError("exit.session_flat_local must be a naive time with whole seconds")
        if self.same_bar_stop_and_target != "STOP_FIRST":
            raise SpecValidationError("exit.same_bar_stop_and_target must be STOP_FIRST")


@dataclass(frozen=True)
class RiskRule:
    max_open_positions_per_symbol: int   # only 1 is implemented
    risk_unit: str                       # only R (outcomes in multiples of initial risk)
    max_concurrent_positions: Optional[int] = None   # portfolio-wide cap across symbols; None = no cap

    def validate(self) -> None:
        if self.max_open_positions_per_symbol != 1 or self.risk_unit != "R":
            raise SpecValidationError("risk: max_open_positions_per_symbol=1 and risk_unit='R' are required")
        m = self.max_concurrent_positions
        if m is not None and (isinstance(m, bool) or not isinstance(m, int) or m < 1):
            raise SpecValidationError("risk.max_concurrent_positions must be a positive int or None")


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
    """Per-fill cost components in basis points of the fill price (cost model COST_MODEL_VERSION).

    entry fill: commission + fees + half_spread + entry_slippage
    exit fill:  commission + fees + half_spread + exit_slippage (+ stop_exit_extra_slippage on STOP/STOP_GAP exits)
    Fills themselves stay at model prices, so gross R is cost-free and net R = gross R - cost R (reported separately).
    """
    profile_id: str
    commission_bps_per_fill: Decimal
    fees_bps_per_fill: Decimal
    half_spread_bps_per_fill: Decimal
    entry_slippage_bps: Decimal
    exit_slippage_bps: Decimal
    stop_exit_extra_slippage_bps: Decimal
    classification: CostClassification
    rationale: str

    _COMPONENTS = ("commission_bps_per_fill", "fees_bps_per_fill", "half_spread_bps_per_fill", "entry_slippage_bps",
                   "exit_slippage_bps", "stop_exit_extra_slippage_bps")

    def validate(self) -> None:
        _txt(self.profile_id, "cost.profile_id")
        for n in self._COMPONENTS:
            _dec(getattr(self, n), f"cost.{n}", min_value=Decimal(0))
        if not isinstance(self.classification, CostClassification):
            raise SpecValidationError("cost.classification must be a CostClassification")
        _txt(self.rationale, "cost.rationale")

    def entry_bps(self) -> Decimal:
        return self.commission_bps_per_fill + self.fees_bps_per_fill + self.half_spread_bps_per_fill + self.entry_slippage_bps

    def exit_bps(self, *, stop_exit: bool) -> Decimal:
        x = self.commission_bps_per_fill + self.fees_bps_per_fill + self.half_spread_bps_per_fill + self.exit_slippage_bps
        return x + (self.stop_exit_extra_slippage_bps if stop_exit else Decimal(0))


@dataclass(frozen=True)
class DataRequirements:
    timeframe: str                       # canonical, e.g. 5m (1h: see the session-flat grid limit in run.py, R2-04)
    adjustment: str                      # raw / split / ...
    min_history_bars: int
    max_missing_bar_fraction: Decimal    # per series, vs the verified calendar; above it the run fails closed
    accepted_quality_statuses: Tuple[str, ...]   # provenance quality statuses the run accepts (e.g. VERIFIED)
    allow_synthetic: bool                # must be False for any real research run

    def validate(self) -> None:
        if self.timeframe not in ("1m", "5m", "15m", "1h"):
            raise SpecValidationError("data.timeframe must be an intraday canonical timeframe")
        _txt(self.adjustment, "data.adjustment")
        if isinstance(self.min_history_bars, bool) or not isinstance(self.min_history_bars, int) or self.min_history_bars < 1:
            raise SpecValidationError("data.min_history_bars must be a positive int")
        _dec(self.max_missing_bar_fraction, "data.max_missing_bar_fraction", min_value=Decimal(0))
        if self.max_missing_bar_fraction > 1:
            raise SpecValidationError("data.max_missing_bar_fraction must be <= 1")
        if not self.accepted_quality_statuses or any(not isinstance(q, str) or not q for q in self.accepted_quality_statuses):
            raise SpecValidationError("data.accepted_quality_statuses must list at least one status")
        if not isinstance(self.allow_synthetic, bool):
            raise SpecValidationError("data.allow_synthetic must be a bool")


@dataclass(frozen=True)
class UniverseMember:
    symbol: str
    start: date                          # first session the symbol is eligible
    end: Optional[date]                  # last eligible session (inclusive); None = through the evaluation end


@dataclass(frozen=True)
class UniverseSpec:
    universe_id: str
    version: str
    members: Tuple[UniverseMember, ...]
    source: str                          # where membership comes from (e.g. a frozen security-master snapshot id)

    def validate(self) -> None:
        _txt(self.universe_id, "universe.universe_id")
        _txt(self.version, "universe.version")
        _txt(self.source, "universe.source")
        if not self.members:
            raise SpecValidationError("universe.members must not be empty")
        syms = [m.symbol for m in self.members]
        if len(set(syms)) != len(syms):
            raise SpecValidationError("universe members must be unique (one eligibility interval per symbol)")
        for m in self.members:
            _txt(m.symbol, "universe member symbol")
            if not isinstance(m.start, date) or (m.end is not None and (not isinstance(m.end, date) or m.end < m.start)):
                raise SpecValidationError(f"invalid eligibility interval for {m.symbol}")

    def member(self, symbol: str) -> Optional[UniverseMember]:
        for m in self.members:
            if m.symbol == symbol:
                return m
        return None

    def is_member(self, symbol: str, day: date) -> bool:
        m = self.member(symbol)
        return m is not None and m.start <= day and (m.end is None or day <= m.end)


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
    rule_version: str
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
    # F-05 / OD-2: maximum share of reserved outcomes whose result is unknown, in [0, 1]:
    #   (entry-unresolved + unresolved-after-entry) / (initiated + entry-unresolved), over the OOS test windows.
    # Mandatory in every frozen spec (R1-02): no default; None or an invalid value is refused at validate/freeze.
    # (acceptance.evaluate still fails closed on None as defence in depth for unvalidated callers.)
    max_incomplete_outcome_rate: Decimal

    def validate(self, cost_ids: Tuple[str, ...]) -> None:
        _txt(self.rule_version, "acceptance.rule_version")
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
        if self.max_incomplete_outcome_rate is None:
            raise SpecValidationError("acceptance.max_incomplete_outcome_rate is mandatory in a frozen spec (OD-2); "
                                      "no default exists")
        r = _dec(self.max_incomplete_outcome_rate, "acceptance.max_incomplete_outcome_rate", min_value=Decimal(0))
        if r is not None and r > 1:
            raise SpecValidationError("acceptance.max_incomplete_outcome_rate must be <= 1")


STOP_ROUNDING_POLICIES = ("REJECT_OFF_TICK", "ROUND_AWAY_FROM_ENTRY")
ZERO_VOLUME_POLICIES = ("NO_FILL_ON_ZERO_VOLUME",)
UNRESOLVED_RELEASE_POLICIES = ("LATEST_POSSIBLE_SESSION_EXIT",)
# execution model V3 policies (each is the only implemented value; anything else is refused, never approximated)
TIE_BREAK_POLICIES = ("SYMBOL_ASCENDING",)
FLAT_TIME_POLICIES = ("FIRST_BAR_CLOSE_AT_OR_AFTER_CUTOFF",)
STOP_FILL_POLICIES = ("STOP_MARKET_ADVERSE_GAP_AT_OPEN_ELSE_AT_STOP",)
TARGET_FILL_POLICIES = ("LIMIT_AT_TARGET_NO_PRICE_IMPROVEMENT",)
FILL_QUANTITY_POLICIES = ("ALL_OR_NONE_SIMPLIFIED_NO_PARTIAL_FILLS",)
SIGNAL_EXIT_POLICIES = ("NOT_SUPPORTED",)
TIMED_EXIT_POLICIES = ("CLOSE_OF_PREDETERMINED_BAR",)
WILDCARD_SYMBOL = "*"
TICK_VERIFIED = "VERIFIED_PRIMARY_SOURCE"
TICK_VERIFICATION_STATUSES = (TICK_VERIFIED, "UNVERIFIED", "SYNTHETIC_TEST")
TICK_SCOPES = ("ORDERS_AND_QUOTATIONS",)
MAX_GRID_ITERATIONS_FLOOR = 2
# OD-1 / R1-08: a minimum increment below $0.01 for prices >= $1.00 (e.g. the amended $0.005 regime) may not be
# effective on any session before this date (owner brief: "never activate the $0.005 regime before November 2027").
# This is a structural guard taken from the owner's instruction, not a verified compliance date; a schedule that
# needs a sub-penny band at >= $1 must start on or after it.
SUB_PENNY_AT_OR_ABOVE_ONE_DOLLAR_NOT_BEFORE = date(2027, 11, 1)
ONE_CENT = Decimal("0.01")


@dataclass(frozen=True)
class TickSource:
    """Provenance of tick-size rules (OD-1). Only a VERIFIED_PRIMARY_SOURCE source with an evidence hash can support a
    real-data (non-synthetic) run."""
    source_id: str
    organization: str
    document: str                        # primary-source URL or document identifier
    publication_date: Optional[date]
    effective_date_evidence: str
    evidence_sha256: str                 # sha256 of the archived primary-source document ("" if not archived)
    verification_status: str
    limitations: str

    def validate(self) -> None:
        for n in ("source_id", "organization", "document", "effective_date_evidence", "limitations"):
            _txt(getattr(self, n), f"tick source {n}")
        if self.verification_status not in TICK_VERIFICATION_STATUSES:
            raise SpecValidationError(f"tick source verification_status must be one of {TICK_VERIFICATION_STATUSES}")
        if self.publication_date is not None and not isinstance(self.publication_date, date):
            raise SpecValidationError("tick source publication_date must be a date or None")
        if self.verification_status == TICK_VERIFIED:
            h = self.evidence_sha256
            if self.publication_date is None or not isinstance(h, str) or len(h) != 64 or any(c not in "0123456789abcdef" for c in h):
                raise SpecValidationError("a verified tick source needs a publication date and a 64-hex evidence_sha256")


@dataclass(frozen=True)
class TickBand:
    """Tick size ``tick`` applies to prices >= ``min_price`` (up to the next band's ``min_price``)."""
    min_price: Decimal
    tick: Decimal


@dataclass(frozen=True)
class TickSizeRule:
    """Tick bands for ``symbols`` (explicit symbols, or exactly ("*",) for every symbol) on sessions start..end
    (inclusive; end None = open-ended). An explicit symbol rule takes precedence over a "*" rule."""
    symbols: Tuple[str, ...]
    start: date
    end: Optional[date]
    bands: Tuple[TickBand, ...]
    # OD-1 provenance and scope. The defaults describe an unsourced rule; a real-data run refuses unsourced rules.
    primary_venues: Tuple[str, ...] = ()           # empty = any listing venue; else the rule applies only to these
    instrument_class: str = "NMS_STOCK"
    scope: str = "ORDERS_AND_QUOTATIONS"          # minimum order/quotation increment, NOT trade-print precision
    source_id: Optional[str] = None
    exclusions: str = ""

    def covers(self, symbol: str, day: date, venue: Optional[str] = None) -> bool:
        return (symbol in self.symbols or self.symbols == (WILDCARD_SYMBOL,)) and self.start <= day and (
            self.end is None or day <= self.end) and (not self.primary_venues or venue in self.primary_venues)


@dataclass(frozen=True)
class TickSizeSchedule:
    """Versioned instrument tick-size schedule. The harness ships no default: the frozen spec must declare one with
    its source; any (symbol, session, price) it does not cover is TICK_SIZE_UNKNOWN (fail closed)."""
    schedule_id: str
    version: str
    source: str
    rules: Tuple[TickSizeRule, ...]
    sources: Tuple[TickSource, ...] = ()
    verification_status: str = "UNVERIFIED"      # fail-closed default: a real-data run refuses an unverified schedule

    def validate(self) -> None:
        _txt(self.schedule_id, "tick_schedule.schedule_id")
        _txt(self.version, "tick_schedule.version")
        _txt(self.source, "tick_schedule.source")
        if self.verification_status not in TICK_VERIFICATION_STATUSES:
            raise SpecValidationError(f"tick_schedule.verification_status must be one of {TICK_VERIFICATION_STATUSES}")
        if not self.rules:
            raise SpecValidationError("tick_schedule.rules must not be empty")
        src_ids = [x.source_id for x in self.sources]
        if len(set(src_ids)) != len(src_ids):
            raise SpecValidationError("duplicate tick source ids")
        for x in self.sources:
            x.validate()
        for r in self.rules:
            if r.scope not in TICK_SCOPES:
                raise SpecValidationError(f"tick rule scope must be one of {TICK_SCOPES}")
            _txt(r.instrument_class, "tick rule instrument_class")
            if any(not isinstance(v, str) or not v.strip() for v in r.primary_venues):
                raise SpecValidationError("tick rule primary_venues must be non-empty strings")
            if r.source_id is not None and r.source_id not in src_ids:
                raise SpecValidationError(f"tick rule refers to unknown source {r.source_id!r}")
            if not r.symbols or any(not isinstance(x, str) or not x.strip() for x in r.symbols):
                raise SpecValidationError("tick rule symbols must be non-empty strings")
            if WILDCARD_SYMBOL in r.symbols and r.symbols != (WILDCARD_SYMBOL,):
                raise SpecValidationError('a wildcard tick rule must have symbols == ("*",)')
            if not isinstance(r.start, date) or (r.end is not None and (not isinstance(r.end, date) or r.end < r.start)):
                raise SpecValidationError("invalid tick rule date interval")
            if not r.bands:
                raise SpecValidationError("tick rule needs at least one band")
            prev = None
            for b in r.bands:
                _dec(b.min_price, "tick band min_price", min_value=Decimal(0))
                _dec(b.tick, "tick band tick")
                if b.tick <= 0:
                    raise SpecValidationError("tick must be > 0")
                if prev is not None and b.min_price <= prev:
                    raise SpecValidationError("tick bands must have strictly increasing min_price")
                prev = b.min_price
            for k, b in enumerate(r.bands):   # R1-08: no sub-penny increment at >= $1 before the guard date
                upper = r.bands[k + 1].min_price if k + 1 < len(r.bands) else None
                if b.tick < ONE_CENT and (upper is None or upper > 1) and r.start < SUB_PENNY_AT_OR_ABOVE_ONE_DOLLAR_NOT_BEFORE:
                    raise SpecValidationError(
                        f"tick rule starting {r.start.isoformat()} has a sub-penny increment {b.tick} for prices >= $1; "
                        f"not allowed before {SUB_PENNY_AT_OR_ABOVE_ONE_DOLLAR_NOT_BEFORE.isoformat()}")
        # rules of the same specificity may not overlap for any symbol and venue (no ambiguous tick). R1-09: keyed per
        # individual venue, so ("XNAS", "XNYS") and ("XNYS", "XNAS") rules overlapping in time are refused here.
        keyed: Dict[Tuple[str, Optional[str]], list] = {}
        for r in self.rules:
            for sym in r.symbols:
                for v in (r.primary_venues or (None,)):
                    keyed.setdefault((sym, v), []).append(r)
        for (sym, v), rs in keyed.items():
            rs = sorted(rs, key=lambda r: r.start)
            for a, b in zip(rs, rs[1:]):
                if a.end is None or a.end >= b.start:
                    raise SpecValidationError(f"overlapping tick rules for {sym!r} on venue {v or 'any'}")

    def is_verified_for_real_data(self) -> bool:
        """True only if the schedule and every rule are backed by a verified primary source (OD-1)."""
        if self.verification_status != TICK_VERIFIED:
            return False
        ok = {x.source_id for x in self.sources if x.verification_status == TICK_VERIFIED}
        return all(r.source_id in ok for r in self.rules)

    def rule_for(self, symbol: str, day: date, venue: Optional[str] = None) -> Optional[TickSizeRule]:
        """Resolution by security identity, venue and effective date (never by today's rule). Precedence: explicit
        symbol before wildcard; within each, a venue-specific rule before a venue-agnostic one. Two matches at the
        same precedence level are ambiguous -> None (fail closed)."""
        for explicit in (True, False):
            for venue_specific in (True, False):
                m = [r for r in self.rules
                     if (symbol in r.symbols if explicit else r.symbols == (WILDCARD_SYMBOL,))
                     and bool(r.primary_venues) == venue_specific and r.covers(symbol, day, venue)]
                if len(m) == 1:
                    return m[0]
                if len(m) > 1:
                    return None
        return None

    def tick_for(self, symbol: str, day: date, price: Decimal, venue: Optional[str] = None) -> Optional[Decimal]:
        """Tick at ``price`` for ``symbol`` on session ``day``; None when unknown (caller fails closed)."""
        r = self.rule_for(symbol, day, venue)
        if r is None or not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
            return None
        tick = None
        for b in r.bands:
            if price >= b.min_price:
                tick = b.tick
        return tick


@dataclass(frozen=True)
class ExecutionConstraints:
    """Frozen execution constraints of execution models V2 (remediation F-04 and F-06) and V3 (F-07..F-09).

    * ``tick_schedule``: authoritative/versioned tick sizes; unknown -> fail closed.
    * minimum stop distance = max(min_stop_distance_ticks * tick at the reference price, min_stop_distance_price);
      checked at the signal (reference = signal close) and at the fill (reference = entry price).
    * ``stop_rounding``: REJECT_OFF_TICK excludes a stop that is not on the tick grid; ROUND_AWAY_FROM_ENTRY rounds
      it away from the entry (long: down, short: up), so the rounded risk is never smaller than requested.
    * ``zero_volume_policy``: NO_FILL_ON_ZERO_VOLUME is the only implemented policy (no fills on zero-volume bars).
    * ``unresolved_exposure_release``: LATEST_POSSIBLE_SESSION_EXIT is the only implemented policy.
    """
    tick_schedule: TickSizeSchedule
    min_stop_distance_ticks: int
    min_stop_distance_price: Optional[Decimal]
    stop_rounding: str
    zero_volume_policy: str
    unresolved_exposure_release: str
    # execution model V3 (all mandatory, no defaults)
    tie_break_policy: str                # F-09: order of same-timestamp candidates for reservation
    flat_time_policy: str                # F-07
    stop_fill_policy: str                # F-08 A
    target_fill_policy: str              # F-08 B
    fill_quantity_policy: str            # F-08 C
    partial_fills_required: bool         # F-08 C: True is refused (the model cannot simulate partial fills)
    signal_exit_policy: str              # F-08 D: strategy signal exits are not supported
    timed_exit_fill_policy: str          # F-08 D: TIMEOUT fills at the close of the bar fixed at entry

    def validate(self) -> None:
        if not isinstance(self.tick_schedule, TickSizeSchedule):
            raise SpecValidationError("execution.tick_schedule must be a TickSizeSchedule")
        self.tick_schedule.validate()
        m = self.min_stop_distance_ticks
        if isinstance(m, bool) or not isinstance(m, int) or m < 1:
            raise SpecValidationError("execution.min_stop_distance_ticks must be an int >= 1")
        p = _dec(self.min_stop_distance_price, "execution.min_stop_distance_price", min_value=Decimal(0), allow_none=True)
        if p is not None and p <= 0:
            raise SpecValidationError("execution.min_stop_distance_price must be > 0 when declared")
        if self.stop_rounding not in STOP_ROUNDING_POLICIES:
            raise SpecValidationError(f"execution.stop_rounding must be one of {STOP_ROUNDING_POLICIES}")
        if self.zero_volume_policy not in ZERO_VOLUME_POLICIES:
            raise SpecValidationError(f"execution.zero_volume_policy must be one of {ZERO_VOLUME_POLICIES}")
        if self.unresolved_exposure_release not in UNRESOLVED_RELEASE_POLICIES:
            raise SpecValidationError(f"execution.unresolved_exposure_release must be one of {UNRESOLVED_RELEASE_POLICIES}")
        for name, allowed in (("tie_break_policy", TIE_BREAK_POLICIES), ("flat_time_policy", FLAT_TIME_POLICIES),
                              ("stop_fill_policy", STOP_FILL_POLICIES), ("target_fill_policy", TARGET_FILL_POLICIES),
                              ("fill_quantity_policy", FILL_QUANTITY_POLICIES), ("signal_exit_policy", SIGNAL_EXIT_POLICIES),
                              ("timed_exit_fill_policy", TIMED_EXIT_POLICIES)):
            if getattr(self, name) not in allowed:
                raise SpecValidationError(f"execution.{name} must be one of {allowed}")
        if self.partial_fills_required is not False:
            raise SpecValidationError("execution.partial_fills_required: partial fills cannot be simulated by this model "
                                      "(no order-book / queue model); a spec requiring them is refused")

    def disclosure(self) -> Dict[str, str]:
        """Exact execution assumptions, recorded in every run report (F-08)."""
        return {
            "fill_quantity": "ALL_OR_NONE simplified: a fill, when modelled, is for the whole position; partial fills "
                             "are not simulated; bar volume is not proof of queue priority or full execution",
            "stop": "stop-market: adverse opening gap -> fill at the open; intrabar touch -> fill at the stop price; "
                    "same-bar stop and target -> stop first",
            "exit_precedence": "per bar, in this order: adverse opening gap through the stop (STOP_GAP); intrabar stop "
                               "touch (STOP); opening gap through the target (TARGET_GAP); intrabar target touch "
                               "(TARGET); TIMEOUT; SESSION_FLAT. A bar that opens through the target and also trades "
                               "through the stop is booked as STOP at the stop price (STOP_FIRST), although the open "
                               "printed first: a deliberately conservative choice that can understate results",
            "target": "resting limit at the target: fill at the limit price only, never at a better gapped open",
            "timed_exit": "TIMEOUT fills at the close of the bar fixed at entry (no information from that bar decides it)",
            "session_flat": "the first bar whose close is at or after the requested cutoff; exit recorded at that bar's "
                            "close with the delay disclosed",
            "zero_volume": "no fill on a zero-volume bar (entry cancelled; exit unresolved)",
            "signal_exits": "not supported",
            "tie_break": self.tie_break_policy,
        }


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
    universe: UniverseSpec
    splits: SplitPlan
    acceptance: AcceptanceRule
    execution_model_id: str
    execution: ExecutionConstraints
    parameters: Tuple[Tuple[str, str], ...] = field(default_factory=tuple)   # frozen strategy parameters (strings)

    def validate(self) -> None:
        _txt(self.strategy_id, "strategy_id")
        _txt(self.version, "version")
        _txt(self.hypothesis, "hypothesis")
        if self.strategy_id in CLOSED_HYPOTHESES:
            raise SpecValidationError(f"{self.strategy_id} is {CLOSED_HYPOTHESES[self.strategy_id]}; a new hypothesis needs a new id")
        if self.execution_model_id != EXECUTION_MODEL_ID:
            raise SpecValidationError(f"execution_model_id must declare {EXECUTION_MODEL_ID!r}")
        if not isinstance(self.execution, ExecutionConstraints):
            raise SpecValidationError("execution constraints (tick schedule, minimum stop distance) are required")
        for part in (self.entry, self.stop, self.exit, self.risk, self.sizing, self.session, self.data, self.universe,
                     self.splits, self.execution):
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

