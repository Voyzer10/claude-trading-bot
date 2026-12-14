"""Point-in-time FeatureSnapshot builder & Parquet persistence with content hashing and validity masks."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import pyarrow as pa
import pyarrow.parquet as pq

from ..calendars.base import ExchangeCalendar
from ..instruments.identity import normalize_decimal_str
from ..storage.canonical_schema import CanonicalCandle
from ..storage.parquet import win_long_path
from .indicators import (
    FEATURE_MASK_CONTRACT_VERSION,
    FEATURE_NAMES,
    FEATURE_SCHEMA_VERSION,
    compute_point_in_time_feature_rows,
)

_ZERO_D = Decimal("0")


def _infer_symbol(c: CanonicalCandle, symbol_map: Optional[Dict[str, str]] = None) -> str:
    if symbol_map and c.instrument_id in symbol_map:
        return symbol_map[c.instrument_id]
    parts = str(c.source_record_id or "").split(":")
    if len(parts) >= 2 and parts[1]:
        return parts[1]
    return c.instrument_id


@dataclass(frozen=True)
class FeatureSnapshot:
    feature_snapshot_id: str
    instrument_id: str
    as_of_utc: datetime
    source_candle_end_utc: datetime
    feature_schema_version: str
    feature_names: Tuple[str, ...]
    values: Tuple[Decimal, ...]
    content_sha256: str
    symbol: str = ""
    decision_timestamp_utc: Optional[datetime] = None
    timeframe: str = "5m"
    trading_session: str = "REGULAR"
    session_id: str = ""
    source_dataset_id: str = ""
    source_dataset_version: str = ""
    source_manifest_id: str = ""
    # Deterministic warm-up & CA validity contract (zero silent zero substitution in masked_values)
    masked_values: Tuple[Optional[Decimal], ...] = ()
    valid_mask: Tuple[bool, ...] = ()
    warmup_valid: bool = True
    all_features_valid: bool = True
    invalid_reasons: Tuple[str, ...] = ()

    def as_dict(self) -> Dict[str, Decimal]:
        return dict(zip(self.feature_names, self.values))

    def as_masked_dict(self) -> Dict[str, Optional[Decimal]]:
        """Return feature dict with explicit None wherever a feature is invalid or in warm-up."""
        if self.masked_values:
            return dict(zip(self.feature_names, self.masked_values))
        if self.valid_mask:
            return {
                name: (val if ok else None)
                for name, val, ok in zip(self.feature_names, self.values, self.valid_mask)
            }
        return dict(zip(self.feature_names, self.values))

    def is_feature_valid(self, feature_name: str) -> bool:
        if not self.valid_mask:
            return self.warmup_valid
        try:
            idx = self.feature_names.index(feature_name)
        except ValueError:
            return False
        return bool(self.valid_mask[idx])

    def sample_key(self) -> Tuple[str, datetime]:
        return (self.instrument_id, self.as_of_utc)


def filter_valid_feature_snapshots(
    snapshots: Sequence[FeatureSnapshot],
    *,
    require_all_features: bool = False,
) -> Tuple[FeatureSnapshot, ...]:
    """Filter snapshots to rows that have cleared warm-up and CA validity checks."""
    out: List[FeatureSnapshot] = []
    for s in snapshots:
        if require_all_features:
            if s.all_features_valid and (not s.valid_mask or all(s.valid_mask)):
                out.append(s)
        else:
            if s.warmup_valid and not s.unresolved_ca_invalid():
                out.append(s)
    return tuple(out)


def _has_unresolved_ca(invalid_reasons: Sequence[str]) -> bool:
    return "UNRESOLVED_CORPORATE_ACTION" in invalid_reasons


# Attach small helper cleanly without breaking dataclass signature
def _snapshot_unresolved_ca(self: FeatureSnapshot) -> bool:
    return _has_unresolved_ca(self.invalid_reasons)


FeatureSnapshot.unresolved_ca_invalid = _snapshot_unresolved_ca  # type: ignore[attr-defined]


def build_point_in_time_features(
    candles_5m: Sequence[CanonicalCandle],
    *,
    candles_15m: Sequence[CanonicalCandle] = (),
    candles_1h: Sequence[CanonicalCandle] = (),
    as_of_utc: Optional[datetime] = None,
    readiness_report: Optional[object] = None,
    validation_artifact: Optional[object] = None,
    require_validated_gate: bool = True,
    unsafe_diagnostic_bypass: bool = False,
    symbol_by_instrument_id: Optional[Dict[str, str]] = None,
    source_dataset_id: str = "",
    source_manifest_id: str = "",
    calendar: Optional[ExchangeCalendar] = None,
    verify_calendar: bool = True,
    filter_regular_only: bool = True,
    corporate_action_events: Sequence[Any] = (),
    split_reset_dates: Optional[Mapping[str, Sequence[date]]] = None,
    unresolved_ca_dates: Optional[Mapping[str, Sequence[date]]] = None,
    adjustment_restricted_instruments: Sequence[str] = (),
    fail_closed_unresolved_ca: bool = True,
    require_warmup_valid: bool = False,
    require_all_features_valid: bool = False,
) -> Tuple[FeatureSnapshot, ...]:
    """Build deterministic, instrument-isolated, leakage-free FeatureSnapshots for all eligible REGULAR 5m bars <= as_of_utc.

    Production path is fail-closed (`require_validated_gate=True`) and requires a cryptographically
    verified `TrainingReadinessReport` (`artifact_verified=True`) or `DatasetValidationArtifact`.
    `unsafe_diagnostic_bypass=True` is restricted strictly to non-production diagnostics.
    """
    eligible_keys = None
    if unsafe_diagnostic_bypass and readiness_report is None and validation_artifact is None:
        pass
    elif require_validated_gate or readiness_report is not None or validation_artifact is not None:
        from ..pipeline.training_gate import SampleEligibility, TrainingGateError, verify_dataset_validation_artifact

        if validation_artifact is not None and readiness_report is None:
            verify_dataset_validation_artifact(validation_artifact)
        elif readiness_report is None:
            raise TrainingGateError(
                "Production feature builder failed closed: missing verified TrainingReadinessReport or DatasetValidationArtifact"
            )
        else:
            if validation_artifact is not None:
                verified_art = verify_dataset_validation_artifact(validation_artifact)
                rep_art_sha = getattr(readiness_report, "validation_artifact_sha256", None)
                if rep_art_sha is not None and rep_art_sha != verified_art.artifact_sha256:
                    raise TrainingGateError("TrainingReadinessReport validation_artifact_sha256 mismatch")
            if not getattr(readiness_report, "dataset_validated", False) or not getattr(
                readiness_report, "artifact_verified", False
            ):
                raise TrainingGateError(
                    "Training gate refused features: readiness_report lacks cryptographic dataset/artifact verification"
                )
            if getattr(readiness_report, "unsafe_diagnostic_mode", False):
                raise TrainingGateError("Training gate refused features: UNSAFE_DIAGNOSTIC_ONLY readiness report")
            if getattr(readiness_report, "readiness_status", None) == "TRAINING_BLOCKED" or not getattr(
                readiness_report, "gate_passed", False
            ):
                raise TrainingGateError(
                    f"Training gate blocked feature generation (status={getattr(readiness_report, 'readiness_status', None)}, "
                    f"blocked_samples={getattr(readiness_report, 'blocked_samples', None)})"
                )
            recs = getattr(readiness_report, "records", ())
            if recs:
                eligible_keys = {
                    (r.instrument_id, datetime.fromisoformat(r.as_of_utc).astimezone(timezone.utc))
                    for r in recs
                    if getattr(r, "eligibility", None) == SampleEligibility.ELIGIBLE
                }
            elif unsafe_diagnostic_bypass:
                eligible_keys = {
                    ts.astimezone(timezone.utc) for ts in getattr(readiness_report, "eligible_as_of_timestamps", ())
                }
            else:
                raise TrainingGateError(
                    "TrainingReadinessReport lacks instrument-scoped eligibility records"
                )

    if not candles_5m:
        return ()
    if as_of_utc is not None:
        if as_of_utc.tzinfo is None or as_of_utc.utcoffset() is None:
            raise ValueError("as_of_utc must be timezone-aware UTC")
        scoped_5m = [c for c in candles_5m if c.timestamp_end_utc <= as_of_utc]
        scoped_15m = [c for c in candles_15m if c.timestamp_end_utc <= as_of_utc]
        scoped_1h = [c for c in candles_1h if c.timestamp_end_utc <= as_of_utc]
    else:
        scoped_5m = list(candles_5m)
        scoped_15m = list(candles_15m)
        scoped_1h = list(candles_1h)

    if not scoped_5m:
        return ()
    computed_pairs = compute_point_in_time_feature_rows(
        scoped_5m,
        candles_15m=scoped_15m,
        candles_1h=scoped_1h,
        calendar=calendar,
        verify_calendar=verify_calendar,
        filter_regular_only=filter_regular_only,
        corporate_action_events=corporate_action_events,
        split_reset_dates=split_reset_dates,
        unresolved_ca_dates=unresolved_ca_dates,
        adjustment_restricted_instruments=adjustment_restricted_instruments,
        fail_closed_unresolved_ca=fail_closed_unresolved_ca,
    )

    snapshots: List[FeatureSnapshot] = []
    for c, row in computed_pairs:
        c_end = c.timestamp_end_utc.astimezone(timezone.utc)
        if eligible_keys is not None:
            if (c.instrument_id, c_end) not in eligible_keys and c_end not in eligible_keys:
                continue
        if require_all_features_valid and not row.all_features_valid:
            continue
        if require_warmup_valid and not row.warmup_valid:
            continue

        masked_vals = tuple(row.values[name] for name in FEATURE_NAMES)
        mask_tuple = tuple(bool(row.valid_mask[name]) for name in FEATURE_NAMES)
        # Preserve finite Decimal values tuple strictly for downstream linear/Parquet consumers while keeping
        # explicit validity mask and None in masked_values (never representing masked entries as valid).
        numeric_vals = tuple((v if v is not None else _ZERO_D) for v in masked_vals)

        payload = {
            "instrument_id": c.instrument_id,
            "as_of_utc": c_end.isoformat(),
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "feature_mask_contract_version": FEATURE_MASK_CONTRACT_VERSION,
            "features": {
                name: (normalize_decimal_str(val) if val is not None else None)
                for name, val in zip(FEATURE_NAMES, masked_vals)
            },
            "valid_mask": list(mask_tuple),
            "warmup_valid": row.warmup_valid,
            "all_features_valid": row.all_features_valid,
        }
        sha = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        snapshots.append(
            FeatureSnapshot(
                feature_snapshot_id=f"fs_{sha[:16]}",
                instrument_id=c.instrument_id,
                as_of_utc=c_end,
                source_candle_end_utc=c_end,
                feature_schema_version=FEATURE_SCHEMA_VERSION,
                feature_names=FEATURE_NAMES,
                values=numeric_vals,
                content_sha256=sha,
                symbol=_infer_symbol(c, symbol_by_instrument_id),
                decision_timestamp_utc=c_end,
                timeframe=c.timeframe,
                trading_session=c.trading_session,
                session_id=c.session_id,
                source_dataset_id=source_dataset_id,
                source_dataset_version=c.dataset_version,
                source_manifest_id=source_manifest_id,
                masked_values=masked_vals,
                valid_mask=mask_tuple,
                warmup_valid=row.warmup_valid,
                all_features_valid=row.all_features_valid,
                invalid_reasons=row.invalid_reasons,
            )
        )
    return tuple(snapshots)


def build_validated_point_in_time_features(
    candles_5m: Sequence[CanonicalCandle],
    *,
    readiness_report: object,
    candles_15m: Sequence[CanonicalCandle] = (),
    candles_1h: Sequence[CanonicalCandle] = (),
    as_of_utc: Optional[datetime] = None,
    symbol_by_instrument_id: Optional[Dict[str, str]] = None,
    source_dataset_id: str = "",
    source_manifest_id: str = "",
    calendar: Optional[ExchangeCalendar] = None,
    verify_calendar: bool = True,
    filter_regular_only: bool = True,
    corporate_action_events: Sequence[Any] = (),
    split_reset_dates: Optional[Mapping[str, Sequence[date]]] = None,
    unresolved_ca_dates: Optional[Mapping[str, Sequence[date]]] = None,
    adjustment_restricted_instruments: Sequence[str] = (),
    fail_closed_unresolved_ca: bool = True,
    require_warmup_valid: bool = False,
    require_all_features_valid: bool = False,
) -> Tuple[FeatureSnapshot, ...]:
    """Hard-gated PIT feature builder requiring a passed TrainingReadinessReport."""
    return build_point_in_time_features(
        candles_5m,
        candles_15m=candles_15m,
        candles_1h=candles_1h,
        as_of_utc=as_of_utc,
        readiness_report=readiness_report,
        require_validated_gate=True,
        symbol_by_instrument_id=symbol_by_instrument_id,
        source_dataset_id=source_dataset_id,
        source_manifest_id=source_manifest_id,
        calendar=calendar,
        verify_calendar=verify_calendar,
        filter_regular_only=filter_regular_only,
        corporate_action_events=corporate_action_events,
        split_reset_dates=split_reset_dates,
        unresolved_ca_dates=unresolved_ca_dates,
        adjustment_restricted_instruments=adjustment_restricted_instruments,
        fail_closed_unresolved_ca=fail_closed_unresolved_ca,
        require_warmup_valid=require_warmup_valid,
        require_all_features_valid=require_all_features_valid,
    )


def write_feature_snapshots_parquet(snapshots: Sequence[FeatureSnapshot], path: str) -> str:
    wpath = win_long_path(path)
    os.makedirs(os.path.dirname(wpath), exist_ok=True)
    rows = [
        {
            "feature_snapshot_id": s.feature_snapshot_id,
            "instrument_id": s.instrument_id,
            "as_of_utc": s.as_of_utc.isoformat(),
            "source_candle_end_utc": s.source_candle_end_utc.isoformat(),
            "feature_schema_version": s.feature_schema_version,
            "feature_names": list(s.feature_names),
            "values": [normalize_decimal_str(v) for v in s.values],
            "content_sha256": s.content_sha256,
            "symbol": s.symbol,
            "decision_timestamp_utc": (s.decision_timestamp_utc or s.as_of_utc).isoformat(),
            "timeframe": s.timeframe,
            "trading_session": s.trading_session,
            "session_id": s.session_id,
            "source_dataset_id": s.source_dataset_id,
            "source_dataset_version": s.source_dataset_version,
            "source_manifest_id": s.source_manifest_id,
            "masked_values": [
                (normalize_decimal_str(v) if v is not None else None)
                for v in (s.masked_values if s.masked_values else s.values)
            ],
            "valid_mask": list(s.valid_mask if s.valid_mask else ([True] * len(s.feature_names))),
            "warmup_valid": bool(s.warmup_valid),
            "all_features_valid": bool(s.all_features_valid),
            "invalid_reasons": list(s.invalid_reasons),
        }
        for s in snapshots
    ]
    schema = pa.schema([
        ("feature_snapshot_id", pa.string()),
        ("instrument_id", pa.string()),
        ("as_of_utc", pa.string()),
        ("source_candle_end_utc", pa.string()),
        ("feature_schema_version", pa.string()),
        ("feature_names", pa.list_(pa.string())),
        ("values", pa.list_(pa.string())),
        ("content_sha256", pa.string()),
        ("symbol", pa.string()),
        ("decision_timestamp_utc", pa.string()),
        ("timeframe", pa.string()),
        ("trading_session", pa.string()),
        ("session_id", pa.string()),
        ("source_dataset_id", pa.string()),
        ("source_dataset_version", pa.string()),
        ("source_manifest_id", pa.string()),
        ("masked_values", pa.list_(pa.string())),
        ("valid_mask", pa.list_(pa.bool_())),
        ("warmup_valid", pa.bool_()),
        ("all_features_valid", pa.bool_()),
        ("invalid_reasons", pa.list_(pa.string())),
    ])
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), wpath, compression="zstd")
    return path


def read_feature_snapshots_parquet(path: str) -> Tuple[FeatureSnapshot, ...]:
    rows = pq.read_table(win_long_path(path)).to_pylist()
    out: List[FeatureSnapshot] = []
    for r in rows:
        as_of_dt = datetime.fromisoformat(r["as_of_utc"]).astimezone(timezone.utc)
        dec_raw = r.get("decision_timestamp_utc")
        dec_dt = datetime.fromisoformat(dec_raw).astimezone(timezone.utc) if dec_raw else as_of_dt
        vals = tuple(Decimal(v) for v in r["values"])
        raw_masked = r.get("masked_values")
        if raw_masked is not None:
            masked_vals = tuple(Decimal(v) if v is not None else None for v in raw_masked)
        else:
            masked_vals = vals
        raw_mask = r.get("valid_mask")
        mask_tuple = tuple(bool(b) for b in raw_mask) if raw_mask is not None else tuple(True for _ in vals)
        out.append(
            FeatureSnapshot(
                feature_snapshot_id=r["feature_snapshot_id"],
                instrument_id=r["instrument_id"],
                as_of_utc=as_of_dt,
                source_candle_end_utc=datetime.fromisoformat(r["source_candle_end_utc"]).astimezone(timezone.utc),
                feature_schema_version=r["feature_schema_version"],
                feature_names=tuple(r["feature_names"]),
                values=vals,
                content_sha256=r["content_sha256"],
                symbol=str(r.get("symbol") or ""),
                decision_timestamp_utc=dec_dt,
                timeframe=str(r.get("timeframe") or "5m"),
                trading_session=str(r.get("trading_session") or "REGULAR"),
                session_id=str(r.get("session_id") or ""),
                source_dataset_id=str(r.get("source_dataset_id") or ""),
                source_dataset_version=str(r.get("source_dataset_version") or ""),
                source_manifest_id=str(r.get("source_manifest_id") or ""),
                masked_values=masked_vals,
                valid_mask=mask_tuple,
                warmup_valid=bool(r.get("warmup_valid", True)),
                all_features_valid=bool(r.get("all_features_valid", True)),
                invalid_reasons=tuple(r.get("invalid_reasons") or ()),
            )
        )
    return tuple(out)
