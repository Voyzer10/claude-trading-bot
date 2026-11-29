"""Workstream 8: Versioned Corporate Actions, Symbol Mappings, Exchange Transfers, and Anti-Double-Adjustment."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..instruments.identity import normalize_decimal_str
from ..storage.canonical_schema import CanonicalCandle

CORPORATE_ACTION_POLICY_VERSION = "2.0.0"


class AdjustmentMode(str, Enum):
    RAW = "RAW"
    SPLIT_ADJUSTED = "SPLIT_ADJUSTED"
    DIVIDEND_ADJUSTED = "DIVIDEND_ADJUSTED"
    FULLY_ADJUSTED = "FULLY_ADJUSTED"


class CorporateActionType(str, Enum):
    SPLIT = "SPLIT"
    REVERSE_SPLIT = "REVERSE_SPLIT"
    CASH_DIVIDEND = "CASH_DIVIDEND"
    SYMBOL_CHANGE = "SYMBOL_CHANGE"
    EXCHANGE_TRANSFER = "EXCHANGE_TRANSFER"
    DELISTING = "DELISTING"
    MERGER = "MERGER"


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
    verification_status: str = "VERIFIED"  # VERIFIED | UNVERIFIED
    content_sha256: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.action_id or not self.instrument_id:
            raise ValueError("action_id and instrument_id are required")
        if self.effective_ts_utc.tzinfo is None or self.effective_ts_utc.utcoffset() is None:
            raise ValueError("effective_ts_utc must be timezone-aware UTC")
        if self.announcement_date_utc is not None:
            if self.announcement_date_utc.tzinfo is None or self.announcement_date_utc.utcoffset() is None:
                raise ValueError("announcement_date_utc must be timezone-aware UTC")
        if self.action_type in (CorporateActionType.SPLIT, CorporateActionType.REVERSE_SPLIT):
            if self.ratio is None or self.ratio <= 0:
                raise ValueError("Split/reverse-split requires positive ratio")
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
        payload = {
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
) -> CorporateActionResult:
    """Apply split/dividend/symbol/transfer adjustments without mutating raw candles or double-adjusting."""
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
        )

    if as_of_utc is None:
        raise ValueError("apply_corporate_actions requires explicit as_of_utc for point-in-time enforcement")
    if as_of_utc.tzinfo is None or as_of_utc.utcoffset() is None:
        raise ValueError("as_of_utc must be timezone-aware UTC")
    if coverage_evidence is not None:
        if not coverage_evidence.verified_complete:
            raise ValueError(f"CorporateActionCoverageEvidence {coverage_evidence.evidence_id} is not verified_complete")
        if coverage_evidence.as_of_utc < as_of_utc:
            raise ValueError("CorporateActionCoverageEvidence.as_of_utc precedes apply_corporate_actions as_of_utc")
        candle_iids = {c.instrument_id for c in raw_candles}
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

    # Point-in-time & verification filter: never apply unverified or future corporate actions
    eligible: List[CorporateActionEvent] = []
    for a in actions:
        if a.verification_status != "VERIFIED":
            raise ValueError(f"Refusing unverified corporate action {a.action_id} (status={a.verification_status!r})")
        if as_of_utc is not None:
            if a.effective_ts_utc > as_of_utc:
                continue
            if a.announcement_date_utc is not None and a.announcement_date_utc > as_of_utc:
                continue
        eligible.append(a)
    eligible.sort(key=lambda a: a.effective_ts_utc)

    ordered = sorted(raw_candles, key=lambda c: (c.instrument_id, c.timestamp_start_utc))

    # Pre-compute deterministic ex-dividend reference factors from the last verified close before effective_ts_utc
    dividend_factors: Dict[str, Decimal] = {}
    for a in eligible:
        if a.action_type is CorporateActionType.CASH_DIVIDEND and adjustment_mode in (
            AdjustmentMode.DIVIDEND_ADJUSTED, AdjustmentMode.FULLY_ADJUSTED
        ):
            assert a.cash_amount is not None
            prior = [c for c in ordered if c.instrument_id == a.instrument_id and c.timestamp_start_utc < a.effective_ts_utc]
            if not prior:
                raise ValueError(f"Missing verified reference price before cash dividend {a.action_id}")
            ref_close = prior[-1].close
            if ref_close <= 0 or a.cash_amount >= ref_close:
                raise ValueError(f"Invalid cash dividend {a.cash_amount} vs reference close {ref_close} for {a.action_id}")
            dividend_factors[a.action_id] = (ref_close - a.cash_amount) / ref_close

    adjusted: List[CanonicalCandle] = []
    applied_ids: set[str] = set()
    adjustment_records: Dict[str, CorporateActionAdjustmentRecord] = {}
    jump_flags: List[str] = []

    for idx, c in enumerate(ordered):
        price_factor = Decimal("1")
        vol_factor = Decimal("1")
        sym = c.provider_symbol
        candle_action_flags: List[str] = []

        for a in eligible:
            if a.instrument_id != c.instrument_id:
                continue
            if c.timestamp_start_utc < a.effective_ts_utc:
                if a.action_type in (CorporateActionType.SPLIT, CorporateActionType.REVERSE_SPLIT) and adjustment_mode in (
                    AdjustmentMode.SPLIT_ADJUSTED, AdjustmentMode.FULLY_ADJUSTED
                ):
                    assert a.ratio is not None
                    step_f = Decimal("1") / a.ratio
                    price_factor *= step_f
                    vol_factor *= a.ratio
                    applied_ids.add(a.action_id)
                    candle_action_flags.append(f"ca_action:{a.action_id}")
                    adjustment_records.setdefault(
                        a.action_id,
                        CorporateActionAdjustmentRecord(
                            action_id=a.action_id,
                            instrument_id=a.instrument_id,
                            action_type=a.action_type.value,
                            announcement_date_utc=a.announcement_date_utc.isoformat() if a.announcement_date_utc else None,
                            effective_ts_utc=a.effective_ts_utc.isoformat(),
                            verification_status=a.verification_status,
                            adjustment_factor=normalize_decimal_str(step_f),
                            source_sha256=a.content_sha256 or a.compute_content_sha256(),
                            dataset_version=dataset_version,
                        ),
                    )
                elif a.action_type is CorporateActionType.CASH_DIVIDEND and adjustment_mode in (
                    AdjustmentMode.DIVIDEND_ADJUSTED, AdjustmentMode.FULLY_ADJUSTED
                ):
                    step_f = dividend_factors[a.action_id]
                    price_factor *= step_f
                    applied_ids.add(a.action_id)
                    candle_action_flags.append(f"ca_action:{a.action_id}")
                    adjustment_records.setdefault(
                        a.action_id,
                        CorporateActionAdjustmentRecord(
                            action_id=a.action_id,
                            instrument_id=a.instrument_id,
                            action_type=a.action_type.value,
                            announcement_date_utc=a.announcement_date_utc.isoformat() if a.announcement_date_utc else None,
                            effective_ts_utc=a.effective_ts_utc.isoformat(),
                            verification_status=a.verification_status,
                            adjustment_factor=normalize_decimal_str(step_f),
                            source_sha256=a.content_sha256 or a.compute_content_sha256(),
                            dataset_version=dataset_version,
                        ),
                    )
                elif a.action_type is CorporateActionType.SYMBOL_CHANGE and a.old_symbol:
                    sym = a.old_symbol
                    applied_ids.add(a.action_id)
                    candle_action_flags.append(f"ca_action:{a.action_id}")
                    adjustment_records.setdefault(
                        a.action_id,
                        CorporateActionAdjustmentRecord(
                            action_id=a.action_id,
                            instrument_id=a.instrument_id,
                            action_type=a.action_type.value,
                            announcement_date_utc=a.announcement_date_utc.isoformat() if a.announcement_date_utc else None,
                            effective_ts_utc=a.effective_ts_utc.isoformat(),
                            verification_status=a.verification_status,
                            adjustment_factor="1",
                            source_sha256=a.content_sha256 or a.compute_content_sha256(),
                            dataset_version=dataset_version,
                        ),
                    )
                elif a.action_type in (CorporateActionType.EXCHANGE_TRANSFER, CorporateActionType.DELISTING, CorporateActionType.MERGER):
                    applied_ids.add(a.action_id)
                    candle_action_flags.append(f"ca_action:{a.action_id}")
                    adjustment_records.setdefault(
                        a.action_id,
                        CorporateActionAdjustmentRecord(
                            action_id=a.action_id,
                            instrument_id=a.instrument_id,
                            action_type=a.action_type.value,
                            announcement_date_utc=a.announcement_date_utc.isoformat() if a.announcement_date_utc else None,
                            effective_ts_utc=a.effective_ts_utc.isoformat(),
                            verification_status=a.verification_status,
                            adjustment_factor="1",
                            source_sha256=a.content_sha256 or a.compute_content_sha256(),
                            dataset_version=dataset_version,
                        ),
                    )

        if idx > 0 and ordered[idx - 1].instrument_id == c.instrument_id:
            prev_c = ordered[idx - 1].close
            if prev_c > 0 and abs(c.open - prev_c) / prev_c > Decimal("0.40"):
                has_split = any(
                    a.instrument_id == c.instrument_id
                    and a.action_type in (CorporateActionType.SPLIT, CorporateActionType.REVERSE_SPLIT)
                    and ordered[idx - 1].timestamp_start_utc < a.effective_ts_utc <= c.timestamp_start_utc
                    for a in eligible
                )
                if not has_split:
                    jump_flags.append(f"UNEXPLAINED_PRICE_JUMP:{c.instrument_id}@{c.timestamp_start_utc.isoformat()}")

        new_flags = tuple(dict.fromkeys(list(c.quality_flags) + [f"ca_applied:{adjustment_mode.value}"] + candle_action_flags))
        adjusted.append(
            replace(
                c,
                provider_symbol=sym,
                open=c.open * price_factor,
                high=c.high * price_factor,
                low=c.low * price_factor,
                close=c.close * price_factor,
                volume=c.volume * vol_factor,
                adjustment_mode=adjustment_mode.value,
                quality_flags=new_flags,
            )
        )

    adj_tuple = tuple(adjustment_records[k] for k in sorted(adjustment_records))
    res_sha = hashlib.sha256(
        json.dumps(
            {
                "mode": adjustment_mode.value,
                "policy_version": CORPORATE_ACTION_POLICY_VERSION,
                "mapping_version": mapping_version,
                "applied_action_ids": sorted(applied_ids),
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
    )
