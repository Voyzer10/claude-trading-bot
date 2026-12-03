"""Workstream 8: Versioned Corporate Actions, Symbol Mappings, Exchange Transfers, and Anti-Double-Adjustment."""
from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..instruments.identity import normalize_decimal_str
from ..storage.canonical_schema import CanonicalCandle

CORPORATE_ACTION_POLICY_VERSION = "2.1.0"


class AdjustmentMode(str, Enum):
    RAW = "RAW"
    SPLIT_ADJUSTED = "SPLIT_ADJUSTED"
    DIVIDEND_ADJUSTED = "DIVIDEND_ADJUSTED"
    SPLIT_AND_DIVIDEND_ADJUSTED = "SPLIT_AND_DIVIDEND_ADJUSTED"
    FULLY_ADJUSTED = "FULLY_ADJUSTED"


class CorporateActionType(str, Enum):
    SPLIT = "SPLIT"
    FORWARD_SPLIT = "FORWARD_SPLIT"
    REVERSE_SPLIT = "REVERSE_SPLIT"
    UNIT_SPLIT = "UNIT_SPLIT"
    CASH_DIVIDEND = "CASH_DIVIDEND"
    STOCK_DIVIDEND = "STOCK_DIVIDEND"
    SPIN_OFF = "SPIN_OFF"
    SYMBOL_CHANGE = "SYMBOL_CHANGE"
    NAME_CHANGE = "NAME_CHANGE"
    EXCHANGE_TRANSFER = "EXCHANGE_TRANSFER"
    DELISTING = "DELISTING"
    MERGER = "MERGER"
    CASH_MERGER = "CASH_MERGER"
    STOCK_MERGER = "STOCK_MERGER"
    STOCK_AND_CASH_MERGER = "STOCK_AND_CASH_MERGER"
    REDEMPTION = "REDEMPTION"
    WORTHLESS_REMOVAL = "WORTHLESS_REMOVAL"
    RIGHTS_DISTRIBUTION = "RIGHTS_DISTRIBUTION"


ALLOWED_EVENT_STATUSES = frozenset({
    "PROCESSED",
    "FINALIZED",
    "CONFIRMED",
    "UPDATED",
    "ANNOUNCED",
    "PRELIMINARY",
    "CANCELLED",
    "DELETED",
    "UNSPECIFIED",
})

_CONFIRMED_EVENT_STATUSES = frozenset({"PROCESSED", "FINALIZED", "CONFIRMED", "UPDATED", "UNSPECIFIED"})
_SPLIT_LIKE_TYPES = frozenset({CorporateActionType.SPLIT, CorporateActionType.FORWARD_SPLIT, CorporateActionType.REVERSE_SPLIT})
_UNRESOLVED_VALUATION_TYPES = frozenset({
    CorporateActionType.UNIT_SPLIT,
    CorporateActionType.SPIN_OFF,
    CorporateActionType.CASH_MERGER,
    CorporateActionType.STOCK_MERGER,
    CorporateActionType.STOCK_AND_CASH_MERGER,
    CorporateActionType.REDEMPTION,
    CorporateActionType.WORTHLESS_REMOVAL,
    CorporateActionType.RIGHTS_DISTRIBUTION,
    CorporateActionType.DELISTING,
    CorporateActionType.MERGER,
})


@dataclass(frozen=True)
class CorporateActionEvent:
    action_id: str
    instrument_id: str
    action_type: CorporateActionType
    effective_ts_utc: datetime
    announcement_date_utc: Optional[datetime] = None
    ratio: Optional[Decimal] = None
    cash_amount: Optional[Decimal] = None
    old_symbol: Optional[str] = None
    new_symbol: Optional[str] = None
    old_exchange_mic: Optional[str] = None
    new_exchange_mic: Optional[str] = None
    source: str = "alpaca_corporate_actions"
    verification_status: str = "VERIFIED"  # VERIFIED | UNVERIFIED | AMBIGUOUS | UNMAPPED
    content_sha256: Optional[str] = None
    symbol: Optional[str] = None
    cusip: Optional[str] = None
    isin: Optional[str] = None
    declaration_date: Optional[str] = None
    ex_date: Optional[str] = None
    record_date: Optional[str] = None
    payable_date: Optional[str] = None
    process_date: Optional[str] = None
    old_rate: Optional[Decimal] = None
    new_rate: Optional[Decimal] = None
    stock_dividend_rate: Optional[Decimal] = None
    currency: str = "USD"
    is_special: bool = False
    is_foreign: bool = False
    event_status: str = "PROCESSED"
    provider_event_group: Optional[str] = None
    raw_payload_sha256: Optional[str] = None
    retrieval_execution_id: Optional[str] = None
    extra_metadata: Tuple[Tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.action_id or not self.instrument_id:
            raise ValueError("action_id and instrument_id are required")
        if self.effective_ts_utc.tzinfo is None or self.effective_ts_utc.utcoffset() is None:
            raise ValueError("effective_ts_utc must be timezone-aware UTC")
        if self.announcement_date_utc is not None:
            if self.announcement_date_utc.tzinfo is None or self.announcement_date_utc.utcoffset() is None:
                raise ValueError("announcement_date_utc must be timezone-aware UTC")
        if self.event_status not in ALLOWED_EVENT_STATUSES:
            raise ValueError(f"Unsupported event_status: {self.event_status!r}")
        if self.action_type in _SPLIT_LIKE_TYPES:
            if self.ratio is None or self.ratio <= 0:
                raise ValueError("Split/reverse-split requires positive ratio")
        if self.action_type is CorporateActionType.STOCK_DIVIDEND:
            if self.stock_dividend_rate is None and self.ratio is None:
                raise ValueError("Stock dividend requires stock_dividend_rate or ratio")
            if self.stock_dividend_rate is not None and self.stock_dividend_rate <= 0:
                raise ValueError("Stock dividend stock_dividend_rate must be positive")
            if self.ratio is not None and self.ratio <= 1:
                raise ValueError("Stock dividend ratio (1 + stock_dividend_rate) must be > 1")
        if self.action_type is CorporateActionType.CASH_DIVIDEND:
            if self.cash_amount is None or self.cash_amount < 0:
                raise ValueError("Cash dividend requires non-negative cash_amount")
        if self.action_type is CorporateActionType.SYMBOL_CHANGE:
            if not self.old_symbol or not self.new_symbol:
                raise ValueError("Symbol change requires old_symbol and new_symbol")
        if self.action_type is CorporateActionType.EXCHANGE_TRANSFER:
            if not self.old_exchange_mic or not self.new_exchange_mic:
                raise ValueError("Exchange transfer requires old_exchange_mic and new_exchange_mic")
        computed = self.compute_content_sha256()
        if self.content_sha256 is None:
            object.__setattr__(self, "content_sha256", computed)
        elif self.content_sha256 != computed:
            raise ValueError("CorporateActionEvent.content_sha256 does not match canonical content")

    def compute_content_sha256(self) -> str:
        payload: Dict[str, Any] = {
            "action_id": self.action_id,
            "instrument_id": self.instrument_id,
            "action_type": self.action_type.value,
            "effective_ts_utc": self.effective_ts_utc.isoformat(),
            "announcement_date_utc": self.announcement_date_utc.isoformat() if self.announcement_date_utc else None,
            "ratio": normalize_decimal_str(self.ratio) if self.ratio is not None else None,
            "cash_amount": normalize_decimal_str(self.cash_amount) if self.cash_amount is not None else None,
            "old_symbol": self.old_symbol,
            "new_symbol": self.new_symbol,
            "old_exchange_mic": self.old_exchange_mic,
            "new_exchange_mic": self.new_exchange_mic,
            "source": self.source,
            "verification_status": self.verification_status,
        }
        for k, v in (
            ("symbol", self.symbol),
            ("cusip", self.cusip),
            ("isin", self.isin),
            ("declaration_date", self.declaration_date),
            ("ex_date", self.ex_date),
            ("record_date", self.record_date),
            ("payable_date", self.payable_date),
            ("process_date", self.process_date),
            ("old_rate", normalize_decimal_str(self.old_rate) if self.old_rate is not None else None),
            ("new_rate", normalize_decimal_str(self.new_rate) if self.new_rate is not None else None),
            ("stock_dividend_rate", normalize_decimal_str(self.stock_dividend_rate) if self.stock_dividend_rate is not None else None),
            ("currency", self.currency if self.currency != "USD" else None),
            ("is_special", True if self.is_special else None),
            ("is_foreign", True if self.is_foreign else None),
            ("event_status", self.event_status if self.event_status != "PROCESSED" else None),
            ("provider_event_group", self.provider_event_group),
            ("raw_payload_sha256", self.raw_payload_sha256),
            ("retrieval_execution_id", self.retrieval_execution_id),
            ("extra_metadata", [list(x) for x in self.extra_metadata] if self.extra_metadata else None),
        ):
            if v is not None:
                payload[k] = v
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CorporateActionCoverageEvidence:
    evidence_id: str
    source_id: str
    as_of_utc: datetime
    instrument_ids: Tuple[str, ...]
    event_count: int
    verified_complete: bool
    evidence_sha256: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.evidence_id or not self.source_id:
            raise ValueError("evidence_id and source_id are required")
        if self.as_of_utc.tzinfo is None or self.as_of_utc.utcoffset() is None:
            raise ValueError("CorporateActionCoverageEvidence.as_of_utc must be timezone-aware UTC")
        computed = self.compute_evidence_sha256()
        if self.evidence_sha256 is None:
            object.__setattr__(self, "evidence_sha256", computed)
        elif self.evidence_sha256 != computed:
            raise ValueError("CorporateActionCoverageEvidence.evidence_sha256 mismatch")

    def compute_evidence_sha256(self) -> str:
        payload = {
            "evidence_id": self.evidence_id,
            "source_id": self.source_id,
            "as_of_utc": self.as_of_utc.isoformat(),
            "instrument_ids": sorted(self.instrument_ids),
            "event_count": self.event_count,
            "verified_complete": self.verified_complete,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CorporateActionAdjustmentRecord:
    action_id: str
    instrument_id: str
    action_type: str
    announcement_date_utc: Optional[str]
    effective_ts_utc: str
    verification_status: str
    adjustment_factor: str
    source_sha256: str
    dataset_version: str


@dataclass(frozen=True)
class CorporateActionResult:
    candles: Tuple[CanonicalCandle, ...]
    applied_action_ids: Tuple[str, ...]
    unexplained_jump_flags: Tuple[str, ...]
    adjustment_mode: AdjustmentMode
    policy_version: str
    mapping_version: str
    adjustments: Tuple[CorporateActionAdjustmentRecord, ...] = ()
    result_sha256: str = ""
    unresolved_action_ids: Tuple[str, ...] = ()
    skipped_action_ids: Tuple[str, ...] = ()
    pit_availability_mode: str = "RESEARCH"
    # Cash dividends whose effective_ts_utc is at or before the instrument's first bar: no bar precedes them, so they
    # adjust nothing; they are reported here (never given a fabricated factor) instead of being silently dropped.
    no_prior_bar_action_ids: Tuple[str, ...] = ()


def apply_corporate_actions(
    raw_candles: Sequence[CanonicalCandle],
    actions: Sequence[CorporateActionEvent],
    *,
    adjustment_mode: AdjustmentMode = AdjustmentMode.RAW,
    as_of_utc: Optional[datetime] = None,
    mapping_version: str = "2.0.0",
    dataset_version: str = "v1",
    has_complete_event_coverage: Optional[bool] = None,
    coverage_evidence: Optional[CorporateActionCoverageEvidence] = None,
    pit_availability_mode: str = "RESEARCH",
) -> CorporateActionResult:
    """Apply split/dividend/symbol/transfer adjustments without mutating raw candles or double-adjusting."""
    if pit_availability_mode not in ("RESEARCH", "POINT_IN_TIME"):
        raise ValueError(f"Unsupported pit_availability_mode={pit_availability_mode!r}")

    for c in raw_candles:
        if any(f.startswith("ca_applied:") or f.startswith("ca_action:") for f in c.quality_flags) or c.adjustment_mode != "RAW":
            if adjustment_mode is not AdjustmentMode.RAW:
                raise ValueError(
                    f"Refusing double adjustment on already-adjusted candle {c.instrument_id}@{c.timestamp_start_utc.isoformat()}"
                )

    if adjustment_mode is AdjustmentMode.RAW:
        return CorporateActionResult(
            candles=tuple(raw_candles),
            applied_action_ids=(),
            unexplained_jump_flags=(),
            adjustment_mode=adjustment_mode,
            policy_version=CORPORATE_ACTION_POLICY_VERSION,
            mapping_version=mapping_version,
            adjustments=(),
            result_sha256=hashlib.sha256(b"RAW").hexdigest(),
            unresolved_action_ids=(),
            skipped_action_ids=(),
            pit_availability_mode=pit_availability_mode,
        )

    if as_of_utc is None:
        raise ValueError("apply_corporate_actions requires explicit as_of_utc for point-in-time enforcement")
    if as_of_utc.tzinfo is None or as_of_utc.utcoffset() is None:
        raise ValueError("as_of_utc must be timezone-aware UTC")
    candle_iids = {c.instrument_id for c in raw_candles}
    if coverage_evidence is not None:
        if not coverage_evidence.verified_complete:
            raise ValueError(f"CorporateActionCoverageEvidence {coverage_evidence.evidence_id} is not verified_complete")
        if coverage_evidence.as_of_utc < as_of_utc:
            raise ValueError("CorporateActionCoverageEvidence.as_of_utc precedes apply_corporate_actions as_of_utc")
        missing_iids = candle_iids - set(coverage_evidence.instrument_ids)
        if missing_iids:
            raise ValueError(f"CorporateActionCoverageEvidence missing instrument(s): {sorted(missing_iids)}")
        coverage_ok = True
    else:
        coverage_ok = bool(actions) if has_complete_event_coverage is None else bool(has_complete_event_coverage)
    if not coverage_ok:
        raise ValueError(
            f"Refusing adjusted mode {adjustment_mode.value} without complete verified corporate-action event coverage"
        )

    # Point-in-time, lifecycle, and verification filter: never apply unverified, cancelled, or future actions.
    eligible: List[CorporateActionEvent] = []
    skipped_ids: set[str] = set()
    for a in actions:
        if a.verification_status != "VERIFIED":
            raise ValueError(f"Refusing unverified corporate action {a.action_id} (status={a.verification_status!r})")
        ev_status = a.event_status.upper()
        if ev_status not in ALLOWED_EVENT_STATUSES:
            raise ValueError(f"Unsupported event_status={a.event_status!r} on corporate action {a.action_id}")
        if ev_status not in _CONFIRMED_EVENT_STATUSES:
            skipped_ids.add(a.action_id)
            continue
        if a.effective_ts_utc > as_of_utc:
            skipped_ids.add(a.action_id)
            continue
        if a.announcement_date_utc is not None and a.announcement_date_utc > as_of_utc:
            skipped_ids.add(a.action_id)
            continue
        if pit_availability_mode == "POINT_IN_TIME" and a.announcement_date_utc is None:
            if a.process_date is not None and date.fromisoformat(a.process_date) > as_of_utc.date():
                skipped_ids.add(a.action_id)
                continue
        eligible.append(a)
    eligible.sort(key=lambda a: (a.effective_ts_utc, a.action_type.value, a.action_id))

    # Identify unresolved valuation events targeting instruments in raw_candles.
    unresolved_ids: set[str] = set()
    for a in eligible:
        if a.instrument_id not in candle_iids:
            continue
        if a.action_type in _SPLIT_LIKE_TYPES:
            has_ratio = (a.ratio is not None and a.ratio > 0) or (
                a.old_rate is not None and a.new_rate is not None and a.old_rate > 0 and a.new_rate > 0
            )
            if not has_ratio:
                unresolved_ids.add(a.action_id)
        elif a.action_type is CorporateActionType.STOCK_DIVIDEND:
            has_sd = (a.ratio is not None and a.ratio > 0) or (
                a.stock_dividend_rate is not None and a.stock_dividend_rate > 0
            )
            if not has_sd:
                unresolved_ids.add(a.action_id)
        elif a.action_type in _UNRESOLVED_VALUATION_TYPES:
            if a.action_type is CorporateActionType.SPIN_OFF and a.ratio is not None and a.ratio > 0:
                continue
            unresolved_ids.add(a.action_id)

    if adjustment_mode is AdjustmentMode.FULLY_ADJUSTED and unresolved_ids:
        raise ValueError(
            "Refusing FULLY_ADJUSTED mode with unresolved valuation corporate actions: "
            + ", ".join(sorted(unresolved_ids))
        )

    ordered = sorted(raw_candles, key=lambda c: (c.instrument_id, c.timestamp_start_utc))
    inst_candles_map: Dict[str, List[CanonicalCandle]] = {}
    for c in ordered:
        inst_candles_map.setdefault(c.instrument_id, []).append(c)
    inst_ts_map: Dict[str, List[datetime]] = {
        iid: [c.timestamp_start_utc for c in cs] for iid, cs in inst_candles_map.items()
    }
    inst_eligible_map: Dict[str, List[CorporateActionEvent]] = {}
    for a in eligible:
        inst_eligible_map.setdefault(a.instrument_id, []).append(a)

    # Pre-compute deterministic ex-dividend reference factors from the last verified REGULAR close before effective_ts_utc.
    # Multiple cash dividends sharing (instrument_id, effective_ts_utc) telescope off the same pre-ex reference close.
    dividend_factors: Dict[str, Decimal] = {}
    no_prior_bar_ids: set[str] = set()
    if adjustment_mode in (
        AdjustmentMode.DIVIDEND_ADJUSTED,
        AdjustmentMode.SPLIT_AND_DIVIDEND_ADJUSTED,
        AdjustmentMode.FULLY_ADJUSTED,
    ):
        grouped_divs: Dict[Tuple[str, datetime], List[CorporateActionEvent]] = {}
        for a in eligible:
            if a.action_type is CorporateActionType.CASH_DIVIDEND:
                grouped_divs.setdefault((a.instrument_id, a.effective_ts_utc), []).append(a)
        for (iid, eff_ts), group in grouped_divs.items():
            inst_cs = inst_candles_map.get(iid, [])
            cut = bisect_left(inst_ts_map.get(iid, []), eff_ts)
            if cut == 0:
                if not inst_cs:
                    raise ValueError(f"Missing verified reference price before cash dividend {group[0].action_id}")
                # Every bar of this instrument is at/after the ex-date: the dividend cannot adjust any bar.
                no_prior_bar_ids.update(a.action_id for a in group)
                continue
            ref_candle = inst_cs[cut - 1]
            for back_idx in range(cut - 1, -1, -1):
                if inst_cs[back_idx].trading_session == "REGULAR":
                    ref_candle = inst_cs[back_idx]
                    break
            ref_close = ref_candle.close
            if ref_close <= 0:
                raise ValueError(f"Invalid non-positive reference close {ref_close} for {group[0].action_id}")
            running_ref = ref_close
            for a in group:
                assert a.cash_amount is not None
                if a.cash_amount >= running_ref:
                    raise ValueError(
                        f"Invalid cash dividend {a.cash_amount} vs reference close {running_ref} for {a.action_id}"
                    )
                next_ref = running_ref - a.cash_amount
                dividend_factors[a.action_id] = next_ref / running_ref
                running_ref = next_ref

    adjusted: List[CanonicalCandle] = []
    applied_ids: set[str] = set()
    adjustment_records: Dict[str, CorporateActionAdjustmentRecord] = {}
    jump_flags: List[str] = []

    def _record_adjustment(a: CorporateActionEvent, factor_str: str) -> None:
        applied_ids.add(a.action_id)
        adjustment_records.setdefault(
            a.action_id,
            CorporateActionAdjustmentRecord(
                action_id=a.action_id,
                instrument_id=a.instrument_id,
                action_type=a.action_type.value,
                announcement_date_utc=a.announcement_date_utc.isoformat() if a.announcement_date_utc else None,
                effective_ts_utc=a.effective_ts_utc.isoformat(),
                verification_status=a.verification_status,
                adjustment_factor=factor_str,
                source_sha256=a.content_sha256 or a.compute_content_sha256(),
                dataset_version=dataset_version,
            ),
        )

    split_modes = (
        AdjustmentMode.SPLIT_ADJUSTED,
        AdjustmentMode.SPLIT_AND_DIVIDEND_ADJUSTED,
        AdjustmentMode.FULLY_ADJUSTED,
    )
    dividend_modes = (
        AdjustmentMode.DIVIDEND_ADJUSTED,
        AdjustmentMode.SPLIT_AND_DIVIDEND_ADJUSTED,
        AdjustmentMode.FULLY_ADJUSTED,
    )

    mode_flag = f"ca_applied:{adjustment_mode.value}"
    for iid in sorted(inst_candles_map):
        inst_cs = inst_candles_map[iid]
        inst_ts = inst_ts_map[iid]
        inst_elig = [a for a in inst_eligible_map.get(iid, ()) if a.action_id not in unresolved_ids
                     and a.action_id not in no_prior_bar_ids]
        split_eff_times = [
            a.effective_ts_utc
            for a in inst_eligible_map.get(iid, ())
            if a.action_type in (_SPLIT_LIKE_TYPES | {CorporateActionType.STOCK_DIVIDEND})
        ]

        # Pre-compute constant-factor segments partitioned by effective_ts_utc boundaries.
        action_steps: List[Tuple[datetime, Decimal, Decimal, Optional[str], CorporateActionEvent, str]] = []
        for a in inst_elig:
            if a.action_type in _SPLIT_LIKE_TYPES and adjustment_mode in split_modes:
                eff_ratio = a.ratio if a.ratio is not None else (a.new_rate / a.old_rate)  # type: ignore[operator]
                step_f = Decimal("1") / eff_ratio
                action_steps.append((a.effective_ts_utc, step_f, eff_ratio, None, a, normalize_decimal_str(step_f)))
            elif a.action_type is CorporateActionType.STOCK_DIVIDEND and adjustment_mode in split_modes:
                eff_ratio = a.ratio if a.ratio is not None else (Decimal("1") + a.stock_dividend_rate)  # type: ignore[operator]
                step_f = Decimal("1") / eff_ratio
                action_steps.append((a.effective_ts_utc, step_f, eff_ratio, None, a, normalize_decimal_str(step_f)))
            elif a.action_type is CorporateActionType.CASH_DIVIDEND and adjustment_mode in dividend_modes:
                step_f = dividend_factors[a.action_id]
                action_steps.append((a.effective_ts_utc, step_f, Decimal("1"), None, a, normalize_decimal_str(step_f)))
            elif a.action_type is CorporateActionType.SPIN_OFF and a.ratio is not None and adjustment_mode in (
                AdjustmentMode.SPLIT_AND_DIVIDEND_ADJUSTED,
                AdjustmentMode.FULLY_ADJUSTED,
            ):
                step_f = Decimal("1") / a.ratio
                action_steps.append((a.effective_ts_utc, step_f, Decimal("1"), None, a, normalize_decimal_str(step_f)))
            elif a.action_type in (CorporateActionType.SYMBOL_CHANGE, CorporateActionType.NAME_CHANGE):
                old_sym = a.old_symbol if (a.action_type is CorporateActionType.SYMBOL_CHANGE and a.old_symbol) else None
                action_steps.append((a.effective_ts_utc, Decimal("1"), Decimal("1"), old_sym, a, "1"))
            elif a.action_type in (CorporateActionType.EXCHANGE_TRANSFER, CorporateActionType.DELISTING, CorporateActionType.MERGER):
                action_steps.append((a.effective_ts_utc, Decimal("1"), Decimal("1"), None, a, "1"))

        boundaries = sorted({step[0] for step in action_steps})
        cut_indices = [0]
        for b_ts in boundaries:
            idx_cut = bisect_left(inst_ts, b_ts)
            if idx_cut > cut_indices[-1]:
                cut_indices.append(idx_cut)
        if cut_indices[-1] < len(inst_cs):
            cut_indices.append(len(inst_cs))

        for seg_pos in range(len(cut_indices) - 1):
            lo = cut_indices[seg_pos]
            hi = cut_indices[seg_pos + 1]
            if lo >= hi:
                continue
            seg_ts = inst_ts[lo]
            price_factor = Decimal("1")
            vol_factor = Decimal("1")
            sym_override: Optional[str] = None
            candle_action_flags: List[str] = []
            for eff_ts, p_step, v_step, old_sym, act, f_str in action_steps:
                if seg_ts < eff_ts:
                    price_factor *= p_step
                    vol_factor *= v_step
                    if old_sym is not None:
                        sym_override = old_sym
                    candle_action_flags.append(f"ca_action:{act.action_id}")
                    _record_adjustment(act, f_str)

            extra_flags = [mode_flag] + candle_action_flags
            identity_scale = price_factor == Decimal("1") and vol_factor == Decimal("1")
            for k in range(lo, hi):
                c = inst_cs[k]
                if k > 0:
                    prev_c_bar = inst_cs[k - 1]
                    if prev_c_bar.close > 0 and abs(c.open - prev_c_bar.close) / prev_c_bar.close > Decimal("0.40"):
                        if not any(prev_c_bar.timestamp_start_utc < s_ts <= c.timestamp_start_utc for s_ts in split_eff_times):
                            jump_flags.append(f"UNEXPLAINED_PRICE_JUMP:{c.instrument_id}@{c.timestamp_start_utc.isoformat()}")
                new_flags = tuple(dict.fromkeys(list(c.quality_flags) + extra_flags))
                adjusted.append(
                    replace(
                        c,
                        provider_symbol=sym_override if sym_override is not None else c.provider_symbol,
                        open=c.open if identity_scale else c.open * price_factor,
                        high=c.high if identity_scale else c.high * price_factor,
                        low=c.low if identity_scale else c.low * price_factor,
                        close=c.close if identity_scale else c.close * price_factor,
                        volume=c.volume if identity_scale else c.volume * vol_factor,
                        adjustment_mode=adjustment_mode.value,
                        quality_flags=new_flags,
                    )
                )

    adj_tuple = tuple(adjustment_records[k] for k in sorted(adjustment_records))
    res_sha = hashlib.sha256(
        json.dumps(
            {
                "mode": adjustment_mode.value,
                "pit_availability_mode": pit_availability_mode,
                "policy_version": CORPORATE_ACTION_POLICY_VERSION,
                "mapping_version": mapping_version,
                "applied_action_ids": sorted(applied_ids),
                "unresolved_action_ids": sorted(unresolved_ids),
                "adjustments": [
                    {
                        "action_id": r.action_id,
                        "factor": r.adjustment_factor,
                        "source_sha256": r.source_sha256,
                    }
                    for r in adj_tuple
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    return CorporateActionResult(
        candles=tuple(adjusted),
        applied_action_ids=tuple(sorted(applied_ids)),
        unexplained_jump_flags=tuple(jump_flags),
        adjustment_mode=adjustment_mode,
        policy_version=CORPORATE_ACTION_POLICY_VERSION,
        mapping_version=mapping_version,
        adjustments=adj_tuple,
        result_sha256=res_sha,
        unresolved_action_ids=tuple(sorted(unresolved_ids)),
        skipped_action_ids=tuple(sorted(skipped_ids)),
        pit_availability_mode=pit_availability_mode,
        no_prior_bar_action_ids=tuple(sorted(no_prior_bar_ids)),
    )
