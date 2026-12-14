"""Workstream 1: Versioned Label & Execution-Assumption Contract (reuses Phase 0 Step 3 & Phase 2A/2B)."""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from enum import Enum
import re
from typing import Dict, Optional, Sequence, Tuple

from ..charts.hashing import sha256_of_payload
from ..instruments import InstrumentRegistry
from ..instruments.identity import normalize_decimal_str
from ..labels.config import LabelConfig
from ..labels.engine import LabelEngine
from ..labels.models import LabelRecord
from ..predictions.prediction import Direction, EntryAssumption, applicable_costs
from ..predictions.provenance import (
    DEFAULT_DYNAMIC_COST_MAX_AGE_SECONDS,
    DynamicCostEvidenceRecord,
    DynamicCostEvidenceResolver,
    compute_cost_profile_sha256,
    compute_dynamic_cost_evidence_sha256,
    derive_round_trip_costs_from_profile,
)
from ..simulator.config import CostProfile
from ..simulator.costs import TransactionCostModel
from ..simulator.specs import EffectiveSpecResolver
from ..simulator.models import OrderSide
from ..storage.canonical_schema import CanonicalCandle
from .exceptions import ExecutionAssumptionError

LABEL_EXECUTION_CONTRACT_VERSION = "1.0.0"
_BPS = Decimal("10000")
_COST_RETURN_TOL = Decimal("1e-9")
_ALLOWED_COMPLETION_STATUSES = frozenset({"COMPLETE", "AMBIGUOUS_BARRIER"})
_DYNAMIC_SPREAD_MARKER_PREFIX = "dynamic_spread_applied_sha256:"


class RuleClassification(str, Enum):
    """Governance classification required for every Step 4 rule/threshold."""

    VERIFIED = "VERIFIED"
    PROPOSED = "PROPOSED"
    NEEDS_MANUAL_APPROVAL = "NEEDS MANUAL APPROVAL"


class MakerTakerRole(str, Enum):
    """Conservative fill role assumption for commission schedule selection."""

    TAKER = "TAKER"
    MAKER = "MAKER"


@dataclass(frozen=True)
class MakerTakerSchedule:
    """Versioned maker/taker commission rates in bps (PROPOSED extension over CostProfile.fee_bps)."""

    schedule_id: str
    schedule_version: str
    maker_fee_bps: Decimal
    taker_fee_bps: Decimal
    assumed_fill_role: MakerTakerRole = MakerTakerRole.TAKER
    source_reference: str = ""
    source_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.schedule_id or not self.schedule_version:
            raise ExecutionAssumptionError("MakerTakerSchedule requires non-empty schedule_id and schedule_version")
        if not isinstance(self.assumed_fill_role, MakerTakerRole):
            raise ExecutionAssumptionError("MakerTakerSchedule.assumed_fill_role must be MakerTakerRole")
        if (
            not isinstance(self.source_reference, str)
            or not self.source_reference.strip()
            or not isinstance(self.source_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", self.source_sha256)
        ):
            raise ExecutionAssumptionError(
                "MakerTakerSchedule requires a source_reference and lowercase SHA-256 of the source fee schedule"
            )
        for name in ("maker_fee_bps", "taker_fee_bps"):
            val = getattr(self, name)
            if isinstance(val, (bool, float, int)) or not isinstance(val, Decimal) or not val.is_finite() or val < 0:
                raise ExecutionAssumptionError(f"MakerTakerSchedule.{name} must be a non-negative finite Decimal")

    @property
    def effective_fee_bps(self) -> Decimal:
        return self.taker_fee_bps if self.assumed_fill_role is MakerTakerRole.TAKER else self.maker_fee_bps


def _has_nonzero_cost(profile: CostProfile) -> bool:
    return any(
        getattr(profile, f) > 0
        for f in ("fee_bps", "fixed_fee_per_order", "per_contract_fee", "slippage_bps", "spread_half_bps", "tax_bps")
    )


@dataclass(frozen=True)
class ExecutionAssumptionContract:
    """Versioned, deterministic label-generation and execution-assumption contract."""

    contract_version: str
    label_config: LabelConfig
    cost_profile: CostProfile
    cost_profile_sha256: str
    entry_assumption: EntryAssumption = EntryAssumption.NEXT_BAR_OPEN
    maker_taker_schedule: Optional[MakerTakerSchedule] = None
    ambiguous_intrabar_rule: str = "ADVERSE"
    require_same_session: bool = True
    require_dynamic_spread_when_zero: bool = True
    allow_unverified_zero_cost: bool = False
    assumed_order_quantity: Optional[Decimal] = None

    def __post_init__(self) -> None:
        if self.contract_version != LABEL_EXECUTION_CONTRACT_VERSION:
            raise ExecutionAssumptionError(f"Unsupported contract_version {self.contract_version!r}")
        if not isinstance(self.label_config, LabelConfig):
            raise ExecutionAssumptionError("label_config must be a Phase 2B LabelConfig")
        if not isinstance(self.cost_profile, CostProfile):
            raise ExecutionAssumptionError("cost_profile must be a Phase 1 CostProfile")
        if not isinstance(self.entry_assumption, EntryAssumption):
            raise ExecutionAssumptionError("entry_assumption must be an EntryAssumption enum value")
        if self.entry_assumption is not EntryAssumption.NEXT_BAR_OPEN:
            raise ExecutionAssumptionError(
                f"Current LabelEngine only implements EntryAssumption.NEXT_BAR_OPEN (got {self.entry_assumption.value})"
            )
        expected_sha = compute_cost_profile_sha256(self.cost_profile)
        if self.cost_profile_sha256 != expected_sha:
            raise ExecutionAssumptionError("cost_profile_sha256 does not match compute_cost_profile_sha256(cost_profile)")
        if self.label_config.cost_profile is None:
            raise ExecutionAssumptionError(
                "label_config.cost_profile must be explicit; an absent profile cannot silently produce gross==net labels"
            )
        if self.label_config.cost_profile != self.cost_profile:
            raise ExecutionAssumptionError("label_config.cost_profile must match ExecutionAssumptionContract.cost_profile")
        if not isinstance(self.require_same_session, bool) or not isinstance(self.require_dynamic_spread_when_zero, bool):
            raise ExecutionAssumptionError("require_same_session and require_dynamic_spread_when_zero must be bools")
        if not self.require_dynamic_spread_when_zero and self.cost_profile.spread_half_bps == 0:
            raise ExecutionAssumptionError(
                "Version 1 forbids an unverified zero-spread assumption; dynamic spread evidence is mandatory when static spread is zero"
            )
        if self.ambiguous_intrabar_rule != "ADVERSE":
            raise ExecutionAssumptionError("ambiguous_intrabar_rule must be 'ADVERSE' (conservative SL priority)")
        if self.allow_unverified_zero_cost:
            raise ExecutionAssumptionError("allow_unverified_zero_cost=True is forbidden; zero costs require evidence")
        if self.label_config.require_same_session != self.require_same_session:
            raise ExecutionAssumptionError("require_same_session must match label_config.require_same_session")
        if self.assumed_order_quantity is not None and (
            isinstance(self.assumed_order_quantity, (bool, float, int))
            or not isinstance(self.assumed_order_quantity, Decimal)
            or not self.assumed_order_quantity.is_finite()
            or self.assumed_order_quantity <= 0
        ):
            raise ExecutionAssumptionError("assumed_order_quantity must be a positive finite Decimal when supplied")
        if (self.cost_profile.fixed_fee_per_order > 0 or self.cost_profile.per_contract_fee > 0) and self.assumed_order_quantity is None:
            raise ExecutionAssumptionError(
                "assumed_order_quantity > 0 is required when CostProfile has fixed_fee_per_order or per_contract_fee"
            )
        if self.maker_taker_schedule is not None and self.cost_profile.fee_bps != self.maker_taker_schedule.effective_fee_bps:
            raise ExecutionAssumptionError(
                "cost_profile.fee_bps must equal maker_taker_schedule.effective_fee_bps; the schedule is the commission source of truth"
            )

    def assumptions_sha256(self) -> str:
        return sha256_of_payload(
            {
                "contract_version": self.contract_version,
                "label_config_id": self.label_config.config_id,
                "label_config_version": self.label_config.config_version,
                "label_method": self.label_config.method,
                "side": self.label_config.side,
                "horizons_bars": list(self.label_config.horizons_bars),
                "cost_profile_sha256": self.cost_profile_sha256,
                "maker_taker_schedule": (
                    {
                        "schedule_id": self.maker_taker_schedule.schedule_id,
                        "schedule_version": self.maker_taker_schedule.schedule_version,
                        "maker_fee_bps": normalize_decimal_str(self.maker_taker_schedule.maker_fee_bps),
                        "taker_fee_bps": normalize_decimal_str(self.maker_taker_schedule.taker_fee_bps),
                        "assumed_fill_role": self.maker_taker_schedule.assumed_fill_role.value,
                        "source_reference": self.maker_taker_schedule.source_reference,
                        "source_sha256": self.maker_taker_schedule.source_sha256,
                    }
                    if self.maker_taker_schedule is not None else None
                ),
                "entry_assumption": self.entry_assumption.value,
                "ambiguous_intrabar_rule": self.ambiguous_intrabar_rule,
                "require_same_session": self.require_same_session,
                "require_dynamic_spread_when_zero": self.require_dynamic_spread_when_zero,
                "assumed_order_quantity": normalize_decimal_str(self.assumed_order_quantity)
                if self.assumed_order_quantity is not None
                else None,
            }
        )


@dataclass(frozen=True)
class ContractBoundLabel:
    """LabelRecord bound to its exact ExecutionAssumptionContract, entry price, and cost provenance."""

    record: LabelRecord
    segment: str
    currency: str
    expected_entry_price: Decimal
    cost_profile_sha256: str
    applied_assumptions_sha256: str
    contract_multiplier: Decimal = Decimal("1")
    dynamic_spread_evidence_sha256: Optional[str] = None
    dynamic_spread_applied: bool = False


def _verify_dynamic_spread_record(
    spread_evidence: DynamicCostEvidenceRecord,
    *,
    instrument_id: str,
    currency: str,
    decision_ts_utc,
    max_age_seconds: int,
) -> None:
    if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, int) or max_age_seconds <= 0:
        raise ExecutionAssumptionError("spread_max_age_seconds must be a positive integer")
    if not isinstance(spread_evidence, DynamicCostEvidenceRecord):
        raise ExecutionAssumptionError("spread_evidence must be a DynamicCostEvidenceRecord")
    if spread_evidence.cost_field != "spread_cost_per_unit":
        raise ExecutionAssumptionError(
            f"spread_evidence.cost_field must be 'spread_cost_per_unit' (got {spread_evidence.cost_field!r})"
        )
    if spread_evidence.instrument_id != instrument_id:
        raise ExecutionAssumptionError(
            f"spread_evidence.instrument_id {spread_evidence.instrument_id!r} != record.instrument_id {instrument_id!r}"
        )
    if spread_evidence.currency != currency or spread_evidence.units != f"{currency}_PER_UNIT":
        raise ExecutionAssumptionError(
            f"spread_evidence currency/units ({spread_evidence.currency}, {spread_evidence.units}) mismatch expected {currency}"
        )
    if (
        isinstance(spread_evidence.value_per_unit, (bool, float, int))
        or not isinstance(spread_evidence.value_per_unit, Decimal)
        or not spread_evidence.value_per_unit.is_finite()
        or spread_evidence.value_per_unit < 0
    ):
        raise ExecutionAssumptionError("spread_evidence.value_per_unit must be a finite non-negative Decimal")
    if (
        spread_evidence.observed_at_utc.tzinfo is None
        or spread_evidence.observed_at_utc.utcoffset() is None
        or spread_evidence.observed_at_utc.utcoffset().total_seconds() != 0
    ):
        raise ExecutionAssumptionError("spread_evidence.observed_at_utc must be normalized to UTC (+00:00)")
    if not spread_evidence.source or not spread_evidence.evidence_id or not spread_evidence.evidence_version:
        raise ExecutionAssumptionError("spread_evidence source and identity fields must be non-empty")
    expected_sha = compute_dynamic_cost_evidence_sha256(
        evidence_id=spread_evidence.evidence_id,
        evidence_version=spread_evidence.evidence_version,
        instrument_id=spread_evidence.instrument_id,
        cost_field=spread_evidence.cost_field,
        source=spread_evidence.source,
        observed_at_utc=spread_evidence.observed_at_utc,
        currency=spread_evidence.currency,
        units=spread_evidence.units,
        value_per_unit=spread_evidence.value_per_unit,
        source_payload=spread_evidence.source_payload,
    )
    if spread_evidence.evidence_sha256 != expected_sha:
        raise ExecutionAssumptionError("spread_evidence.evidence_sha256 failed canonical digest verification")
    if spread_evidence.observed_at_utc > decision_ts_utc:
        raise ExecutionAssumptionError("spread_evidence.observed_at_utc exceeds decision_ts_utc")
    if (decision_ts_utc - spread_evidence.observed_at_utc).total_seconds() > max_age_seconds:
        raise ExecutionAssumptionError(f"spread_evidence is stale (older than {max_age_seconds}s)")


def apply_dynamic_spread_to_label_record(
    record: LabelRecord,
    contract: ExecutionAssumptionContract,
    *,
    expected_entry_price: Decimal,
    currency: str,
    spread_evidence: DynamicCostEvidenceRecord,
    contract_multiplier: Decimal = Decimal("1"),
    already_applied: bool = False,
    spread_max_age_seconds: int = DEFAULT_DYNAMIC_COST_MAX_AGE_SECONDS["spread_cost_per_unit"],
) -> LabelRecord:
    """Incorporate verified DynamicCostEvidenceRecord spread into a completed LabelRecord exactly once."""
    if already_applied:
        raise ExecutionAssumptionError("Dynamic spread cannot be applied more than once to a LabelRecord")
    if (
        isinstance(expected_entry_price, (bool, float, int))
        or not isinstance(expected_entry_price, Decimal)
        or not expected_entry_price.is_finite()
        or expected_entry_price <= 0
        or isinstance(contract_multiplier, (bool, float, int))
        or not isinstance(contract_multiplier, Decimal)
        or not contract_multiplier.is_finite()
        or contract_multiplier <= 0
    ):
        raise ExecutionAssumptionError("expected_entry_price and contract_multiplier must be positive finite Decimals")
    if contract.cost_profile.spread_half_bps != 0:
        raise ExecutionAssumptionError("Dynamic spread evidence cannot be added when static spread is already configured")
    _verify_dynamic_spread_record(
        spread_evidence,
        instrument_id=record.instrument_id,
        currency=currency,
        decision_ts_utc=record.decision_ts_utc,
        max_age_seconds=spread_max_age_seconds,
    )
    if record.gross_return is None or record.net_return is None or record.direction not in (-1, 0, 1):
        raise ExecutionAssumptionError("Dynamic spread can only be applied to a completed directional LabelRecord")
    # Step 3 cost evidence is price-currency per one instrument quantity unit.
    # The Prediction Contract defines per-unit costs in price units; the contract
    # multiplier is not applied to this per-unit cost a second time.
    marker = f"{_DYNAMIC_SPREAD_MARKER_PREFIX}{spread_evidence.evidence_sha256}"
    existing_markers = [flag for flag in record.quality_flags if flag.startswith(_DYNAMIC_SPREAD_MARKER_PREFIX)]
    if existing_markers:
        raise ExecutionAssumptionError("Dynamic spread evidence is already applied to this LabelRecord")
    extra_spread_ret = spread_evidence.value_per_unit / expected_entry_price
    new_net = record.net_return - extra_spread_ret
    thresh = contract.label_config.neutral_threshold_bps / _BPS
    if new_net > thresh:
        new_dir = 1
    elif new_net < -thresh:
        new_dir = -1
    else:
        new_dir = 0
    return replace(
        record,
        net_return=new_net,
        direction=new_dir,
        quality_flags=tuple(record.quality_flags) + (marker,),
    )


def generate_contract_bound_labels(
    candles: Sequence[CanonicalCandle],
    contract: ExecutionAssumptionContract,
    *,
    segment: str,
    currency: str,
    dynamic_cost_resolver: Optional[DynamicCostEvidenceResolver] = None,
    spread_evidence_sha_by_decision: Optional[Dict[Tuple[str, object], str]] = None,
    registry: Optional[InstrumentRegistry] = None,
    spread_max_age_seconds: int = DEFAULT_DYNAMIC_COST_MAX_AGE_SECONDS["spread_cost_per_unit"],
) -> Tuple[ContractBoundLabel, ...]:
    """Generate labels via LabelEngine bound to ExecutionAssumptionContract and authoritative dynamic-cost evidence."""
    by_inst: Dict[str, Sequence[CanonicalCandle]] = {}
    grouped: Dict[str, list[CanonicalCandle]] = {}
    for c in candles:
        grouped.setdefault(c.instrument_id, []).append(c)
    entry_px_map: Dict[Tuple[str, object], Decimal] = {}
    for iid, bars in grouped.items():
        ordered = sorted(bars, key=lambda x: x.timestamp_start_utc)
        by_inst[iid] = ordered
        for i in range(len(ordered) - 1):
            entry_px_map[(iid, ordered[i].timestamp_end_utc)] = ordered[i + 1].open

    order_quantity = contract.assumed_order_quantity or Decimal("1")
    raw_records = LabelEngine(
        config=contract.label_config,
        registry=registry,
        assumed_order_quantity=order_quantity,
    ).generate(candles)
    spec_resolver = EffectiveSpecResolver(registry) if registry is not None else None
    if registry is None and segment not in {"US_EQUITY", "CRYPTO_SPOT"}:
        raise ExecutionAssumptionError(
            f"InstrumentRegistry is required for {segment}; contract multipliers, currency and effective specs must be resolved"
        )
    assump_sha = contract.assumptions_sha256()
    out: list[ContractBoundLabel] = []

    for rec in raw_records:
        if rec.completion_status not in _ALLOWED_COMPLETION_STATUSES:
            continue
        entry_px = entry_px_map.get((rec.instrument_id, rec.decision_ts_utc))
        if entry_px is None or entry_px <= 0:
            # Incomplete horizon at end of dataset; skip binding if no entry bar exists
            continue
        dyn_sha: Optional[str] = None
        dyn_applied = False
        final_rec = rec
        spec = spec_resolver.resolve(rec.instrument_id, rec.decision_ts_utc) if spec_resolver is not None else None
        if registry is not None:
            inst = registry.get(rec.instrument_id)
            if inst is None or spec is None:
                raise ExecutionAssumptionError(f"Instrument/spec registry cannot resolve {rec.instrument_id}")
            inst_segment = inst.segment.value if hasattr(inst.segment, "value") else str(inst.segment)
            if inst_segment != segment:
                raise ExecutionAssumptionError(f"Instrument {rec.instrument_id} segment {inst_segment} != contract segment {segment}")
            if inst.price_currency != currency:
                raise ExecutionAssumptionError(
                    f"Instrument {rec.instrument_id} price currency {inst.price_currency} != contract currency {currency}"
                )
        contract_multiplier = spec.contract_multiplier if spec is not None else Decimal("1")
        if contract.cost_profile.spread_half_bps == 0 and contract.require_dynamic_spread_when_zero:
            if not isinstance(dynamic_cost_resolver, DynamicCostEvidenceResolver):
                raise ExecutionAssumptionError(
                    "Authoritative DynamicCostEvidenceResolver is required when spread_half_bps == 0"
                )
            req_sha = (spread_evidence_sha_by_decision or {}).get((rec.instrument_id, rec.decision_ts_utc))
            if not req_sha:
                raise ExecutionAssumptionError(
                    f"Missing spread evidence_sha256 for {rec.instrument_id}@{rec.decision_ts_utc}"
                )
            ev = dynamic_cost_resolver.resolve_dynamic_cost_evidence(
                instrument_id=rec.instrument_id,
                cost_field="spread_cost_per_unit",
                evidence_sha256=req_sha,
            )
            if ev is None:
                raise ExecutionAssumptionError(f"Unresolved dynamic spread evidence {req_sha}")
            final_rec = apply_dynamic_spread_to_label_record(
                rec,
                contract,
                expected_entry_price=entry_px,
                currency=currency,
                spread_evidence=ev,
                contract_multiplier=contract_multiplier,
                already_applied=False,
                spread_max_age_seconds=spread_max_age_seconds,
            )
            dyn_sha = ev.evidence_sha256
            dyn_applied = True
            verify_label_record_assumptions(
                final_rec,
                contract,
                expected_entry_price=entry_px,
                segment=segment,
                currency=currency,
                contract_multiplier=contract_multiplier,
                spread_evidence=ev,
                spread_max_age_seconds=spread_max_age_seconds,
            )
        else:
            verify_label_record_assumptions(
                final_rec,
                contract,
                expected_entry_price=entry_px,
                segment=segment,
                currency=currency,
                contract_multiplier=contract_multiplier,
            )

        out.append(
            ContractBoundLabel(
                record=final_rec,
                segment=segment,
                currency=currency,
                expected_entry_price=entry_px,
                cost_profile_sha256=contract.cost_profile_sha256,
                applied_assumptions_sha256=assump_sha,
                contract_multiplier=contract_multiplier,
                dynamic_spread_evidence_sha256=dyn_sha,
                dynamic_spread_applied=dyn_applied,
            )
        )
    return tuple(out)


def verify_label_record_assumptions(
    record: LabelRecord,
    contract: ExecutionAssumptionContract,
    *,
    expected_entry_price: Decimal,
    segment: str,
    currency: str = "USD",
    contract_multiplier: Decimal = Decimal("1"),
    spread_evidence: Optional[DynamicCostEvidenceRecord] = None,
    spread_max_age_seconds: int = DEFAULT_DYNAMIC_COST_MAX_AGE_SECONDS["spread_cost_per_unit"],
) -> None:
    """Verify a LabelRecord against ExecutionAssumptionContract (anti-lookahead, cost bounds, and completion)."""
    if record.config_version != contract.label_config.config_version:
        raise ExecutionAssumptionError("LabelRecord.config_version does not match contract.label_config.config_version")
    if record.label_method != contract.label_config.method:
        raise ExecutionAssumptionError("LabelRecord.label_method does not match contract.label_config.method")
    if record.horizon_bars not in contract.label_config.horizons_bars:
        raise ExecutionAssumptionError("LabelRecord.horizon_bars is not in contract.label_config.horizons_bars")
    if record.feature_cutoff_utc > record.decision_ts_utc:
        raise ExecutionAssumptionError("feature_cutoff_utc cannot exceed decision_ts_utc")
    if record.earliest_executable_utc is not None and record.earliest_executable_utc != record.decision_ts_utc:
        raise ExecutionAssumptionError(
            "NEXT_BAR_OPEN requires a contiguous next bar whose start equals decision_ts_utc; gaps are not executable labels"
        )
    if record.label_start_ts_utc is not None and record.earliest_executable_utc is not None:
        if record.label_start_ts_utc != record.earliest_executable_utc:
            raise ExecutionAssumptionError("label_start_ts_utc must equal earliest_executable_utc")
    if record.label_end_ts_utc is not None and record.label_available_ts_utc is not None:
        if record.label_available_ts_utc < record.label_end_ts_utc:
            raise ExecutionAssumptionError("label_available_ts_utc cannot precede label_end_ts_utc")

    if contract.cost_profile.spread_half_bps == 0 and contract.require_dynamic_spread_when_zero:
        if spread_evidence is None:
            raise ExecutionAssumptionError(
                "spread_half_bps == 0 requires verified DynamicCostEvidenceRecord for spread_cost_per_unit"
            )
        _verify_dynamic_spread_record(
            spread_evidence,
            instrument_id=record.instrument_id,
            currency=currency,
            decision_ts_utc=record.decision_ts_utc,
            max_age_seconds=spread_max_age_seconds,
        )
        expected_marker = f"{_DYNAMIC_SPREAD_MARKER_PREFIX}{spread_evidence.evidence_sha256}"
        markers = [flag for flag in record.quality_flags if flag.startswith(_DYNAMIC_SPREAD_MARKER_PREFIX)]
        if markers != [expected_marker]:
            raise ExecutionAssumptionError("LabelRecord is not marked with exactly this dynamic-spread evidence SHA")
    elif spread_evidence is not None:
        raise ExecutionAssumptionError(
            "Dynamic spread evidence cannot be combined with a non-zero static spread; choose one authoritative spread source"
        )

    derived = derive_round_trip_costs_from_profile(
        contract.cost_profile,
        expected_entry_price=expected_entry_price,
        segment=segment,
        contract_multiplier=contract_multiplier,
        assumed_order_quantity=contract.assumed_order_quantity,
    )
    direction = Direction.LONG if contract.label_config.side == "LONG" else Direction.SHORT
    needed = applicable_costs(segment, direction)
    if "fee_cost_per_unit" in needed and derived["fee_cost_per_unit"] is None:
        raise ExecutionAssumptionError("Derived fee_cost_per_unit cannot be None")

    if record.completion_status in _ALLOWED_COMPLETION_STATUSES:
        if record.gross_return is None or record.net_return is None or record.direction not in (-1, 0, 1):
            raise ExecutionAssumptionError("Completed label must carry gross_return, net_return, and direction in {-1, 0, 1}")
        if record.net_return > record.gross_return:
            raise ExecutionAssumptionError("net_return cannot exceed gross_return under non-negative cost schedule")
        tcm = TransactionCostModel(contract.cost_profile)
        entry_side = OrderSide.BUY if contract.label_config.side == "LONG" else OrderSide.SELL
        exit_side = OrderSide.SELL if contract.label_config.side == "LONG" else OrderSide.BUY
        order_quantity = contract.assumed_order_quantity or Decimal("1")
        exit_px = (
            expected_entry_price * (Decimal("1") + record.gross_return)
            if contract.label_config.side == "LONG"
            else expected_entry_price * (Decimal("1") - record.gross_return)
        )
        c1 = tcm.compute(
            side=entry_side, raw_price=expected_entry_price,
            quantity=order_quantity, multiplier=contract_multiplier,
        )
        c2 = tcm.compute(
            side=exit_side, raw_price=max(Decimal("0"), exit_px),
            quantity=order_quantity, multiplier=contract_multiplier,
        )
        static_cost_per_unit = c1.total_cost + c2.total_cost
        dyn_spread = (
            spread_evidence.value_per_unit
            if (contract.cost_profile.spread_half_bps == 0 and spread_evidence is not None)
            else Decimal("0")
        )
        order_quantity = contract.assumed_order_quantity or Decimal("1")
        static_cost_return = static_cost_per_unit / (expected_entry_price * contract_multiplier * order_quantity)
        dynamic_spread_return = dyn_spread / expected_entry_price
        expected_cost_return = static_cost_return + dynamic_spread_return
        actual_cost_return = record.gross_return - record.net_return
        if actual_cost_return + _COST_RETURN_TOL < expected_cost_return:
            raise ExecutionAssumptionError(
                f"LabelRecord cost return {actual_cost_return} is understated vs expected {expected_cost_return}"
            )
        if actual_cost_return > expected_cost_return + _COST_RETURN_TOL:
            raise ExecutionAssumptionError(
                f"LabelRecord cost return {actual_cost_return} is artificially inflated vs expected {expected_cost_return}"
            )
        if record.bars_to_exit is None or record.bars_to_exit <= 0 or record.bars_to_exit > record.horizon_bars:
            raise ExecutionAssumptionError("bars_to_exit must be in [1, horizon_bars]")
        neutral = contract.label_config.neutral_threshold_bps / _BPS
        expected_direction = 1 if record.net_return > neutral else -1 if record.net_return < -neutral else 0
        if record.direction != expected_direction:
            raise ExecutionAssumptionError(
                f"LabelRecord.direction {record.direction} does not match net_return {record.net_return} and neutral threshold {neutral}"
            )


def validate_training_label_dataset(
    items: Sequence[ContractBoundLabel],
    contract: ExecutionAssumptionContract,
    *,
    dynamic_cost_resolver: Optional[DynamicCostEvidenceResolver] = None,
    spread_max_age_seconds: int = DEFAULT_DYNAMIC_COST_MAX_AGE_SECONDS["spread_cost_per_unit"],
) -> Tuple[ContractBoundLabel, ...]:
    """Validate a dataset of ContractBoundLabels for training, rejecting any incomplete or invalid label."""
    if not items:
        raise ExecutionAssumptionError("Training label dataset cannot be empty")
    expected_assump_sha = contract.assumptions_sha256()
    for item in items:
        rec = item.record
        if rec.completion_status not in _ALLOWED_COMPLETION_STATUSES:
            raise ExecutionAssumptionError(
                f"Incomplete or unsupported completion_status {rec.completion_status!r} rejected from training dataset"
            )
        if not item.segment or not item.currency:
            raise ExecutionAssumptionError("ContractBoundLabel must bind a non-empty segment and currency")
        if item.cost_profile_sha256 != contract.cost_profile_sha256:
            raise ExecutionAssumptionError("ContractBoundLabel.cost_profile_sha256 mismatch")
        if item.record.earliest_executable_utc != item.record.decision_ts_utc:
            raise ExecutionAssumptionError("ContractBoundLabel does not satisfy contiguous NEXT_BAR_OPEN timing")
        if item.applied_assumptions_sha256 != expected_assump_sha:
            raise ExecutionAssumptionError("ContractBoundLabel.applied_assumptions_sha256 mismatch")
        ev: Optional[DynamicCostEvidenceRecord] = None
        if contract.cost_profile.spread_half_bps == 0 and contract.require_dynamic_spread_when_zero:
            if not item.dynamic_spread_applied or not item.dynamic_spread_evidence_sha256:
                raise ExecutionAssumptionError("Missing dynamic spread provenance on ContractBoundLabel")
            expected_marker = f"{_DYNAMIC_SPREAD_MARKER_PREFIX}{item.dynamic_spread_evidence_sha256}"
            markers = [flag for flag in rec.quality_flags if flag.startswith(_DYNAMIC_SPREAD_MARKER_PREFIX)]
            if markers != [expected_marker]:
                raise ExecutionAssumptionError("Embedded dynamic-spread marker does not match ContractBoundLabel evidence SHA")
            if not isinstance(dynamic_cost_resolver, DynamicCostEvidenceResolver):
                raise ExecutionAssumptionError("DynamicCostEvidenceResolver required to validate dynamic spread labels")
            ev = dynamic_cost_resolver.resolve_dynamic_cost_evidence(
                instrument_id=rec.instrument_id,
                cost_field="spread_cost_per_unit",
                evidence_sha256=item.dynamic_spread_evidence_sha256,
            )
            if ev is None:
                raise ExecutionAssumptionError("Unresolved dynamic spread evidence on ContractBoundLabel")
        if (
            isinstance(item.contract_multiplier, (bool, float, int))
            or not isinstance(item.contract_multiplier, Decimal)
            or not item.contract_multiplier.is_finite()
            or item.contract_multiplier <= 0
        ):
            raise ExecutionAssumptionError("ContractBoundLabel.contract_multiplier must be a positive finite Decimal")
        verify_label_record_assumptions(
            rec,
            contract,
            expected_entry_price=item.expected_entry_price,
            segment=item.segment,
            currency=item.currency,
            contract_multiplier=item.contract_multiplier,
            spread_evidence=ev,
            spread_max_age_seconds=spread_max_age_seconds,
        )
    return tuple(items)
