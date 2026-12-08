"""Five-state quarantine taxonomy & deterministic precedence for H5 Gate 2B.

Keeps regulatory tick uncertainty (UNVERIFIED_TICK_POLICY) strictly distinct from
historical OHLC coverage drops (DATA_COVERAGE_GAP), CA uncertainty, stop-path
censoring, and unsupported/pre-IPO instrument ranges. Zero candidate scans or I/O.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from ..phase2 import quality_restrictions as QR
from . import DEFAULT_RTX_CUTOFF_DATE, UTC
from .models import (
    HoldoutBoundaryViolation,
    QuarantineCategory,
    SyntheticContractValidationError,
    require_exact_decimal,
)

SUPPORTED_EXCHANGES = frozenset({"XNAS", "XNYS"})
HISTORICAL_START_DATE = date(2020, 1, 2)
HISTORICAL_END_DATE = date(2025, 12, 31)
VALID_ELIGIBLE_QUALITY_STATES = frozenset({QR.COMPLETE, QR.VERIFIED_MARKET_EVENT})
RULE612_THRESHOLD = Decimal("1.00")

QUARANTINE_PRECEDENCE: Tuple[QuarantineCategory, ...] = (
    QuarantineCategory.UNSUPPORTED_INSTRUMENT,
    QuarantineCategory.CORPORATE_ACTION_UNVERIFIED,
    QuarantineCategory.UNVERIFIED_TICK_POLICY,
    QuarantineCategory.DATA_COVERAGE_GAP,
    QuarantineCategory.STOP_OBSERVATION_INCOMPLETE,
)


@dataclass(frozen=True, slots=True)
class QuarantineDecision:
    category: QuarantineCategory
    scope: str  # "INSTRUMENT" | "SYMBOL_DATE_INTERVAL" | "CANDIDATE" | "RIGHT_CENSORED"
    reason: str
    secondary_categories: Tuple[QuarantineCategory, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "category": self.category.value,
            "scope": self.scope,
            "reason": self.reason,
            "secondary_categories": [c.value for c in self.secondary_categories],
            "details": dict(self.details),
        }


def classify_instrument_eligibility(
    *,
    symbol: str,
    instrument_id: str,
    trading_date: date,
    eligible_symbols: Optional[FrozenSet[str]] = None,
    listing_start_date: Optional[date] = None,
) -> Optional[QuarantineDecision]:
    """Identify ineligible universe members (INSTRUMENT) or pre-IPO spans (SYMBOL_DATE_INTERVAL)."""
    sym = symbol.upper().strip()
    if not sym or not instrument_id or not instrument_id.startswith("US:"):
        return QuarantineDecision(
            category=QuarantineCategory.UNSUPPORTED_INSTRUMENT,
            scope="INSTRUMENT",
            reason=f"invalid or unverified security identity ({symbol!r}, {instrument_id!r})",
            details={"symbol": symbol, "instrument_id": instrument_id},
        )
    if eligible_symbols is not None and sym not in eligible_symbols:
        return QuarantineDecision(
            category=QuarantineCategory.UNSUPPORTED_INSTRUMENT,
            scope="INSTRUMENT",
            reason=f"{sym} excluded from authorized WATCHLIST_LIMITED H5 universe",
            details={"symbol": sym},
        )
    if listing_start_date is not None and trading_date < listing_start_date:
        return QuarantineDecision(
            category=QuarantineCategory.UNSUPPORTED_INSTRUMENT,
            scope="SYMBOL_DATE_INTERVAL",
            reason=f"{sym} trading_date {trading_date.isoformat()} precedes verified listing_start_date {listing_start_date.isoformat()}",
            details={"symbol": sym, "trading_date": trading_date.isoformat(), "listing_start_date": listing_start_date.isoformat()},
        )
    return None


def classify_window_and_ca_quarantine(
    *,
    symbol: str,
    trading_date: date,
    quality_restriction_state: str,
    input_window_missing_bars: Optional[Mapping[str, int]] = None,
    unsupported_ca_in_window: Sequence[str] = (),
    min_clean_window_start_date: Optional[date] = None,
) -> List[QuarantineDecision]:
    """Separate CA interval defects from lookback DATA_COVERAGE_GAP (never conflated with tick policy)."""
    found: List[QuarantineDecision] = []
    sym = symbol.upper().strip()
    ca_cutoff = min_clean_window_start_date
    if ca_cutoff is None and sym == "RTX":
        ca_cutoff = DEFAULT_RTX_CUTOFF_DATE
    if (ca_cutoff is not None and trading_date < ca_cutoff) or bool(unsupported_ca_in_window):
        found.append(
            QuarantineDecision(
                category=QuarantineCategory.CORPORATE_ACTION_UNVERIFIED,
                scope="SYMBOL_DATE_INTERVAL",
                reason=f"{sym} trading_date {trading_date.isoformat()} intersects unverified corporate-action interval",
                details={
                    "min_clean_window_start_date": None if ca_cutoff is None else ca_cutoff.isoformat(),
                    "unsupported_ca_in_window": list(unsupported_ca_in_window),
                },
            )
        )

    if input_window_missing_bars is not None and not isinstance(input_window_missing_bars, Mapping):
        raise SyntheticContractValidationError("input_window_missing_bars must be a Mapping when provided")
    counts: Dict[str, int] = {}
    for k, v in (input_window_missing_bars or {}).items():
        if isinstance(v, bool) or not isinstance(v, int):
            raise SyntheticContractValidationError(f"invalid missing-bar count type for {k!r}: {v!r}")
        if v < 0:
            raise SyntheticContractValidationError(f"negative missing-bar count for {k!r}: {v}")
        if v > 0:
            counts[str(k)] = int(v)

    non_market = {k: v for k, v in counts.items() if k not in QR.VERIFIED_MARKET_CLASSES}
    q_state = quality_restriction_state.strip() if isinstance(quality_restriction_state, str) else ""

    if q_state == QR.QUARANTINED or non_market:
        found.append(
            QuarantineDecision(
                category=QuarantineCategory.DATA_COVERAGE_GAP,
                scope="SYMBOL_DATE_INTERVAL",
                reason="missing regular 5m bars in causal lookback window (historical data gap, not tick uncertainty)",
                details={
                    "quality_restriction_state": quality_restriction_state,
                    "input_window_missing_bars": dict(sorted(counts.items())),
                },
            )
        )
    elif q_state not in VALID_ELIGIBLE_QUALITY_STATES:
        found.append(
            QuarantineDecision(
                category=QuarantineCategory.DATA_COVERAGE_GAP,
                scope="SYMBOL_DATE_INTERVAL",
                reason=f"missing, empty, or unrecognized quality_restriction_state {quality_restriction_state!r}",
                details={"quality_restriction_state": quality_restriction_state},
            )
        )
    elif q_state == QR.COMPLETE and counts:
        found.append(
            QuarantineDecision(
                category=QuarantineCategory.DATA_COVERAGE_GAP,
                scope="SYMBOL_DATE_INTERVAL",
                reason="contradictory COMPLETE_INPUT_WINDOW with non-empty missing-bar counts",
                details={
                    "quality_restriction_state": q_state,
                    "input_window_missing_bars": dict(sorted(counts.items())),
                },
            )
        )
    elif q_state == QR.VERIFIED_MARKET_EVENT and not counts:
        found.append(
            QuarantineDecision(
                category=QuarantineCategory.DATA_COVERAGE_GAP,
                scope="SYMBOL_DATE_INTERVAL",
                reason="contradictory VERIFIED_MARKET_EVENT without verified missing-bar evidence",
                details={"quality_restriction_state": q_state},
            )
        )
    return found


def classify_tick_policy_eligibility(
    *,
    trading_date: date,
    exchange: str,
    raw_price: Optional[Decimal] = None,
    crossed_price: Optional[Decimal] = None,
    tier_crossover: bool = False,
) -> Optional[QuarantineDecision]:
    """Validate strictly regulatory/price-tier verification (independent of missing OHLC bars)."""
    if trading_date >= date(2026, 1, 1):
        raise HoldoutBoundaryViolation(f"trading_date {trading_date.isoformat()} breaches 2026+ sealed holdout")

    raw_dec = require_exact_decimal(raw_price, "raw_price", allow_zero=False) if raw_price is not None else None
    crossed_dec = (
        require_exact_decimal(crossed_price, "crossed_price", allow_zero=False)
        if crossed_price is not None
        else None
    )
    if tier_crossover and raw_dec is None:
        raise SyntheticContractValidationError("tier_crossover=True requires an exact raw_price")
    if crossed_dec is not None and raw_dec is None:
        raise SyntheticContractValidationError("crossed_price requires raw_price")
    if raw_dec is not None and crossed_dec is not None:
        crossed_boundary = (raw_dec >= RULE612_THRESHOLD) != (crossed_dec >= RULE612_THRESHOLD)
        if tier_crossover and not crossed_boundary:
            raise SyntheticContractValidationError(
                f"inconsistent tier_crossover=True: raw_price {raw_dec} and crossed_price {crossed_dec} are on same side of $1.00"
            )
        if not tier_crossover and crossed_boundary:
            raise SyntheticContractValidationError(
                f"inconsistent tier_crossover=False: raw_price {raw_dec} and crossed_price {crossed_dec} cross $1.00 boundary"
            )

    if trading_date < HISTORICAL_START_DATE or trading_date > HISTORICAL_END_DATE:
        return QuarantineDecision(
            category=QuarantineCategory.UNVERIFIED_TICK_POLICY,
            scope="SYMBOL_DATE_INTERVAL",
            reason=f"trading_date {trading_date.isoformat()} outside approved 2020-2025 Rule 612 historical window",
            details={"trading_date": trading_date.isoformat()},
        )
    if exchange not in SUPPORTED_EXCHANGES:
        return QuarantineDecision(
            category=QuarantineCategory.UNVERIFIED_TICK_POLICY,
            scope="INSTRUMENT",
            reason=f"exchange {exchange!r} lacks verified US NMS Rule 612 H5 coverage",
            details={"exchange": exchange},
        )
    if tier_crossover:
        return QuarantineDecision(
            category=QuarantineCategory.UNVERIFIED_TICK_POLICY,
            scope="CANDIDATE",
            reason="two-tick buffer or quantization crosses $1.00 statutory Rule 612 increment tier boundary",
            details={
                "raw_price": format(raw_dec, "f"),
                "crossed_price": None if crossed_dec is None else format(crossed_dec, "f"),
            },
        )
    return None


def classify_stop_observation_gap(
    *,
    reason: str,
    at_data_end: bool = False,
    missing_from_utc: Optional[datetime] = None,
    missing_to_utc: Optional[datetime] = None,
    gap_classes: Sequence[str] = (),
) -> QuarantineDecision:
    """Classify post-signal missing entry/holding bars or unverified session calendar."""
    scope = "RIGHT_CENSORED" if at_data_end else "CANDIDATE"
    return QuarantineDecision(
        category=QuarantineCategory.STOP_OBSERVATION_INCOMPLETE,
        scope=scope,
        reason=reason,
        details={
            "at_data_end": at_data_end,
            "missing_from_utc": None if missing_from_utc is None else missing_from_utc.astimezone(UTC).isoformat(),
            "missing_to_utc": None if missing_to_utc is None else missing_to_utc.astimezone(UTC).isoformat(),
            "gap_classes": list(gap_classes),
        },
    )


def resolve_quarantine_precedence(decisions: Sequence[QuarantineDecision]) -> Optional[QuarantineDecision]:
    """Select deterministic highest-priority quarantine decision while retaining secondary flags."""
    if not decisions:
        return None
    rank = {cat: idx for idx, cat in enumerate(QUARANTINE_PRECEDENCE)}
    ordered = sorted(decisions, key=lambda d: rank[d.category])
    primary = ordered[0]
    seen = {primary.category}
    secondary: List[QuarantineCategory] = []
    for d in ordered[1:]:
        if d.category not in seen:
            seen.add(d.category)
            secondary.append(d.category)
    return QuarantineDecision(
        category=primary.category,
        scope=primary.scope,
        reason=primary.reason,
        secondary_categories=tuple(secondary),
        details=primary.details,
    )


__all__ = [
    "HISTORICAL_END_DATE",
    "HISTORICAL_START_DATE",
    "QUARANTINE_PRECEDENCE",
    "QuarantineDecision",
    "RULE612_THRESHOLD",
    "SUPPORTED_EXCHANGES",
    "VALID_ELIGIBLE_QUALITY_STATES",
    "classify_instrument_eligibility",
    "classify_stop_observation_gap",
    "classify_tick_policy_eligibility",
    "classify_window_and_ca_quarantine",
    "resolve_quarantine_precedence",
]
