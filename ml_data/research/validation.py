"""Workstream 4: Chronological Walk-Forward Validation, Leakage Audit, Holdout Governance, and Multi-Metric Acceptance."""
from __future__ import annotations

import sqlite3
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..charts.hashing import sha256_of_payload
from ..instruments.identity import normalize_decimal_str
from ..labels.models import LabelRecord
from ..labels.splits import LeakageError, validate_no_leakage
from .exceptions import ValidationProtocolError

VALIDATION_PROTOCOL_VERSION = "1.0.0"
DIRECTION_CLASSES: Tuple[int, ...] = (1, -1, 0)  # LONG (+1), SHORT (-1), NO_TRADE (0)
_ALLOWED_LABEL_STATUSES = frozenset({"COMPLETE", "AMBIGUOUS_BARRIER"})
HOLDOUT_POLICY_ACCESSIBLE = "ACCESSIBLE_HOLDOUT"
HOLDOUT_POLICY_SEALED_COUNT_ONLY = "SEALED_COUNT_ONLY"
_ALLOWED_HOLDOUT_POLICIES = frozenset({HOLDOUT_POLICY_ACCESSIBLE, HOLDOUT_POLICY_SEALED_COUNT_ONLY})


class SplitStrategy(str, Enum):
    WALK_FORWARD_EXPANDING = "WALK_FORWARD_EXPANDING"
    WALK_FORWARD_ROLLING = "WALK_FORWARD_ROLLING"
    CHRONOLOGICAL_HOLDOUT = "CHRONOLOGICAL_HOLDOUT"


def _check_decimal_range(
    val: Any,
    name: str,
    *,
    min_val: Optional[Decimal] = None,
    max_val: Optional[Decimal] = None,
    strict_min: bool = False,
) -> Decimal:
    if isinstance(val, (bool, float, int)) or not isinstance(val, Decimal) or not val.is_finite():
        raise ValidationProtocolError(f"{name} must be a finite Decimal")
    if min_val is not None:
        if strict_min and val <= min_val:
            raise ValidationProtocolError(f"{name} must be > {min_val} (got {val})")
        if not strict_min and val < min_val:
            raise ValidationProtocolError(f"{name} must be >= {min_val} (got {val})")
    if max_val is not None and val > max_val:
        raise ValidationProtocolError(f"{name} must be <= {max_val} (got {val})")
    return val


@dataclass(frozen=True)
class ValidationProtocolConfig:
    """Versioned validation protocol configuration (numerical windows/counts are PROPOSED / NEEDS MANUAL APPROVAL)."""

    protocol_version: str
    split_strategy: SplitStrategy
    train_window: timedelta
    val_window: timedelta
    test_window: timedelta
    step_size: timedelta
    embargo_delta: timedelta
    min_train_samples: int
    min_val_samples: int
    min_test_samples: int
    min_trades_for_eval: int
    final_holdout_start_utc: datetime
    holdout_policy: str = HOLDOUT_POLICY_ACCESSIBLE

    def __post_init__(self) -> None:
        if self.protocol_version != VALIDATION_PROTOCOL_VERSION:
            raise ValidationProtocolError(f"Unsupported protocol_version {self.protocol_version!r}")
        if not isinstance(self.split_strategy, SplitStrategy):
            raise ValidationProtocolError("split_strategy must be a SplitStrategy enum value")
        for name in ("train_window", "val_window", "test_window", "step_size", "embargo_delta"):
            if not isinstance(getattr(self, name), timedelta):
                raise ValidationProtocolError(f"{name} must be a datetime.timedelta")
        for name in ("train_window", "val_window", "test_window", "step_size"):
            if getattr(self, name) <= timedelta(0):
                raise ValidationProtocolError(f"{name} must be > 0")
        if self.split_strategy is not SplitStrategy.CHRONOLOGICAL_HOLDOUT and self.step_size < self.test_window:
            raise ValidationProtocolError("step_size must be >= test_window to prevent overlapping OOS test windows")
        if self.embargo_delta < timedelta(0):
            raise ValidationProtocolError("embargo_delta must be >= 0")
        for name in ("min_train_samples", "min_val_samples", "min_test_samples", "min_trades_for_eval"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise ValidationProtocolError(f"{name} must be a positive int")
        if (
            self.final_holdout_start_utc.tzinfo is None
            or self.final_holdout_start_utc.utcoffset() is None
            or self.final_holdout_start_utc.utcoffset() != timedelta(0)
        ):
            raise ValidationProtocolError("final_holdout_start_utc must be normalized to UTC (+00:00)")
        if not isinstance(self.holdout_policy, str) or self.holdout_policy not in _ALLOWED_HOLDOUT_POLICIES:
            raise ValidationProtocolError(
                f"Unsupported holdout_policy {self.holdout_policy!r}; expected one of {sorted(_ALLOWED_HOLDOUT_POLICIES)}"
            )


@dataclass(frozen=True)
class WalkForwardFold:
    fold_index: int
    train_start_utc: datetime
    train_end_utc: datetime
    val_start_utc: datetime
    val_end_utc: datetime
    test_start_utc: datetime
    test_end_utc: datetime
    train_records: Tuple[LabelRecord, ...]
    val_records: Tuple[LabelRecord, ...]
    test_records: Tuple[LabelRecord, ...]
    purged_count: int
    embargoed_count: int


@dataclass(frozen=True)
class WalkForwardPlan:
    """Chronological walk-forward folds paired with an isolated, untouched final holdout partition."""

    folds: Tuple[WalkForwardFold, ...]
    final_holdout_start_utc: datetime
    final_holdout_records: Tuple[LabelRecord, ...]
    plan_sha256: str
    holdout_policy: str = HOLDOUT_POLICY_ACCESSIBLE
    sealed_holdout_count: Optional[int] = None


def _hash_records(records: Sequence[LabelRecord]) -> str:
    """Hash the complete label identity, temporal, outcome, and provenance payload."""
    return sha256_of_payload(
        [
            {
                "instrument_id": r.instrument_id,
                "market": r.market,
                "exchange": r.exchange,
                "asset_class": r.asset_class,
                "timeframe": r.timeframe,
                "horizon_bars": r.horizon_bars,
                "label_method": r.label_method,
                "config_version": r.config_version,
                "decision_ts_utc": r.decision_ts_utc.isoformat(),
                "feature_cutoff_utc": r.feature_cutoff_utc.isoformat(),
                "earliest_executable_utc": r.earliest_executable_utc.isoformat() if r.earliest_executable_utc else None,
                "label_start_ts_utc": r.label_start_ts_utc.isoformat() if r.label_start_ts_utc else None,
                "label_end_ts_utc": r.label_end_ts_utc.isoformat() if r.label_end_ts_utc else None,
                "label_available_ts_utc": r.label_available_ts_utc.isoformat() if r.label_available_ts_utc else None,
                "gross_return": normalize_decimal_str(r.gross_return) if r.gross_return is not None else None,
                "net_return": normalize_decimal_str(r.net_return) if r.net_return is not None else None,
                "direction": r.direction,
                "mfe": normalize_decimal_str(r.mfe) if r.mfe is not None else None,
                "mae": normalize_decimal_str(r.mae) if r.mae is not None else None,
                "bars_to_exit": r.bars_to_exit,
                "completion_status": r.completion_status,
                "event_outcome": r.event_outcome,
                "dataset_id": r.dataset_id,
                "dataset_version": r.dataset_version,
                "manifest_sha256": r.manifest_sha256,
                "spec_version_id": r.spec_version_id,
                "quality_flags": list(r.quality_flags),
            }
            for r in records
        ]
    )


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _filter_complete_records(records: Sequence[LabelRecord], *, reject_incomplete: bool) -> List[LabelRecord]:
    out: List[LabelRecord] = []
    for r in records:
        required_times = (
            r.decision_ts_utc,
            r.feature_cutoff_utc,
            r.earliest_executable_utc,
            r.label_start_ts_utc,
            r.label_end_ts_utc,
            r.label_available_ts_utc,
        )
        complete = (
            r.completion_status in _ALLOWED_LABEL_STATUSES
            and r.gross_return is not None
            and r.net_return is not None
            and r.direction in (-1, 0, 1)
            and all(ts is not None and ts.tzinfo is not None and ts.utcoffset() is not None for ts in required_times)
            and r.bars_to_exit is not None
            and 0 < r.bars_to_exit <= r.horizon_bars
        )
        if not complete:
            if reject_incomplete:
                raise ValidationProtocolError(
                    f"Incomplete LabelRecord rejected: {r.instrument_id}@{r.decision_ts_utc.isoformat()} ({r.completion_status})"
                )
            continue
        out.append(r)
    return out


def check_timestamp_integrity(records: Sequence[LabelRecord]) -> None:
    """Require complete UTC timestamps and strictly causal entry/label availability order."""
    for r in records:
        fields = {
            "decision_ts_utc": r.decision_ts_utc,
            "feature_cutoff_utc": r.feature_cutoff_utc,
            "earliest_executable_utc": r.earliest_executable_utc,
            "label_start_ts_utc": r.label_start_ts_utc,
            "label_end_ts_utc": r.label_end_ts_utc,
            "label_available_ts_utc": r.label_available_ts_utc,
        }
        for name, ts in fields.items():
            if ts is None or ts.tzinfo is None or ts.utcoffset() is None:
                raise ValidationProtocolError(f"{name} must be present and timezone-aware for a completed label")
        if r.feature_cutoff_utc > r.decision_ts_utc:
            raise LeakageError("feature_cutoff_utc exceeds decision_ts_utc")
        if r.earliest_executable_utc < r.decision_ts_utc:
            raise LeakageError("earliest_executable_utc precedes decision_ts_utc")
        if r.label_start_ts_utc < r.earliest_executable_utc:
            raise LeakageError("label_start_ts_utc precedes earliest_executable_utc")
        if r.label_end_ts_utc < r.label_start_ts_utc:
            raise LeakageError("label_end_ts_utc precedes label_start_ts_utc")
        if r.label_available_ts_utc < r.label_end_ts_utc:
            raise LeakageError("label_available_ts_utc precedes label_end_ts_utc")


def check_feature_leakage(records: Sequence[LabelRecord], feature_timestamps_utc: Sequence[datetime]) -> None:
    """Verify every feature observation timestamp is <= its corresponding decision_ts_utc."""
    if len(records) != len(feature_timestamps_utc):
        raise ValidationProtocolError("records and feature_timestamps_utc must have identical length")
    for r, fts in zip(records, feature_timestamps_utc):
        if fts.tzinfo is None or fts.utcoffset() is None or fts.utcoffset() != timedelta(0):
            raise ValidationProtocolError("feature timestamp must be normalized to UTC (+00:00)")
        if fts > r.decision_ts_utc:
            raise LeakageError(
                f"Feature leakage detected for {r.instrument_id}: feature_ts {fts.isoformat()} > decision_ts {r.decision_ts_utc.isoformat()}"
            )


def check_label_leakage(
    train: Sequence[LabelRecord],
    test: Sequence[LabelRecord],
    *,
    embargo_delta: timedelta = timedelta(0),
) -> None:
    """Delegate to Phase 2B validate_no_leakage to enforce zero label overlap and embargo compliance."""
    validate_no_leakage(train, test, embargo_delta=embargo_delta)


def check_preprocessing_leakage(*, fitted_until_utc: datetime, train_end_utc: datetime) -> None:
    """Verify scalers/encoders/calibrators were fitted strictly on <= train_end_utc."""
    if any(
        ts.tzinfo is None or ts.utcoffset() is None or ts.utcoffset() != timedelta(0)
        for ts in (fitted_until_utc, train_end_utc)
    ):
        raise ValidationProtocolError("Preprocessing/train timestamps must be normalized to UTC (+00:00)")
    if fitted_until_utc > train_end_utc:
        raise LeakageError(
            f"Preprocessing/calibration leakage: fitted_until {fitted_until_utc.isoformat()} > train_end {train_end_utc.isoformat()}"
        )


def _td_seconds_canonical(td: timedelta) -> Any:
    if td.microseconds == 0:
        return td.days * 86400 + td.seconds
    return str(Decimal(td.days * 86400 + td.seconds) + Decimal(td.microseconds) / Decimal(1_000_000))


def build_walk_forward_folds(
    records: Sequence[LabelRecord],
    config: ValidationProtocolConfig,
    *,
    reject_incomplete: bool = True,
    sealed_holdout_count: Optional[int] = None,
) -> WalkForwardPlan:
    """Build non-overlapping half-open [start, end) chronological walk-forward folds before final_holdout_start_utc."""
    if not records:
        raise ValidationProtocolError("Cannot build walk-forward folds from empty records")
    complete_records = _filter_complete_records(records, reject_incomplete=reject_incomplete)
    if not complete_records:
        raise ValidationProtocolError("No complete LabelRecords remain after filtering")
    check_timestamp_integrity(complete_records)
    ordered = sorted(complete_records, key=lambda r: (r.decision_ts_utc, r.instrument_id, r.horizon_bars))

    holdout_records = tuple(r for r in ordered if r.decision_ts_utc >= config.final_holdout_start_utc)
    if config.holdout_policy == HOLDOUT_POLICY_SEALED_COUNT_ONLY:
        if holdout_records:
            raise ValidationProtocolError(
                "SEALED_COUNT_ONLY forbids loading or passing accessible holdout LabelRecords at/after final_holdout_start_utc"
            )
        if sealed_holdout_count is None or isinstance(sealed_holdout_count, bool) or not isinstance(sealed_holdout_count, int) or sealed_holdout_count < 0:
            raise ValidationProtocolError(
                "SEALED_COUNT_ONLY requires an explicit non-negative integer sealed_holdout_count"
            )
    else:
        if sealed_holdout_count is not None:
            raise ValidationProtocolError(
                "sealed_holdout_count may only be provided when holdout_policy == 'SEALED_COUNT_ONLY'"
            )
        if not holdout_records:
            raise ValidationProtocolError("Final holdout partition [final_holdout_start_utc, ...) is empty")
    dev_records = [
        r for r in ordered
        if r.decision_ts_utc < config.final_holdout_start_utc
        and (r.label_available_ts_utc or r.decision_ts_utc) < config.final_holdout_start_utc
    ]
    if not dev_records:
        raise ValidationProtocolError("No development records strictly preceding final_holdout_start_utc")

    min_ts = dev_records[0].decision_ts_utc
    folds: List[WalkForwardFold] = []
    cursor_train_end = min_ts + config.train_window
    fold_idx = 0

    while True:
        val_start = cursor_train_end + config.embargo_delta
        val_end = val_start + config.val_window
        test_start = val_end + config.embargo_delta
        test_end = test_start + config.test_window
        if test_end > config.final_holdout_start_utc:
            break

        train_start = min_ts if config.split_strategy is SplitStrategy.WALK_FORWARD_EXPANDING else (cursor_train_end - config.train_window)
        train_candidates = [r for r in dev_records if train_start <= r.decision_ts_utc < cursor_train_end]
        val_candidates = [r for r in dev_records if val_start <= r.decision_ts_utc < val_end]
        test_candidates = [r for r in dev_records if test_start <= r.decision_ts_utc < test_end]

        train_rec = [r for r in train_candidates if (r.label_available_ts_utc or r.decision_ts_utc) < val_start]
        val_rec = [r for r in val_candidates if (r.label_available_ts_utc or r.decision_ts_utc) < test_start]
        test_rec = [r for r in test_candidates if (r.label_available_ts_utc or r.decision_ts_utc) < config.final_holdout_start_utc]

        validate_no_leakage(train_rec, val_rec, embargo_delta=config.embargo_delta)
        validate_no_leakage(train_rec + val_rec, test_rec, embargo_delta=config.embargo_delta)
        validate_no_leakage(train_rec + val_rec + test_rec, holdout_records, embargo_delta=timedelta(0))

        purged_cnt = (len(train_candidates) - len(train_rec)) + (len(val_candidates) - len(val_rec))
        embargoed_cnt = sum(
            1 for r in dev_records
            if (cursor_train_end <= r.decision_ts_utc < val_start) or (val_end <= r.decision_ts_utc < test_start)
        )

        if (
            len(train_rec) >= config.min_train_samples
            and len(val_rec) >= config.min_val_samples
            and len(test_rec) >= config.min_test_samples
        ):
            folds.append(
                WalkForwardFold(
                    fold_index=fold_idx,
                    train_start_utc=train_start,
                    train_end_utc=cursor_train_end,
                    val_start_utc=val_start,
                    val_end_utc=val_end,
                    test_start_utc=test_start,
                    test_end_utc=test_end,
                    train_records=tuple(train_rec),
                    val_records=tuple(val_rec),
                    test_records=tuple(test_rec),
                    purged_count=purged_cnt,
                    embargoed_count=embargoed_cnt,
                )
            )
            fold_idx += 1

        if config.split_strategy is SplitStrategy.CHRONOLOGICAL_HOLDOUT:
            break
        cursor_train_end = cursor_train_end + config.step_size

    if not folds:
        raise ValidationProtocolError("No walk-forward folds met minimum sample requirements")

    plan_payload: Dict[str, Any] = {
        "protocol": {
            "protocol_version": config.protocol_version,
            "split_strategy": config.split_strategy.value,
            "train_window_seconds": _td_seconds_canonical(config.train_window),
            "val_window_seconds": _td_seconds_canonical(config.val_window),
            "test_window_seconds": _td_seconds_canonical(config.test_window),
            "step_size_seconds": _td_seconds_canonical(config.step_size),
            "embargo_delta_seconds": _td_seconds_canonical(config.embargo_delta),
            "min_train_samples": config.min_train_samples,
            "min_val_samples": config.min_val_samples,
            "min_test_samples": config.min_test_samples,
            "min_trades_for_eval": config.min_trades_for_eval,
        },
        "final_holdout_start_utc": config.final_holdout_start_utc.isoformat(),
        "holdout_hash": (
            sha256_of_payload({"holdout_policy": HOLDOUT_POLICY_SEALED_COUNT_ONLY, "sealed_holdout_count": sealed_holdout_count})
            if config.holdout_policy == HOLDOUT_POLICY_SEALED_COUNT_ONLY
            else _hash_records(holdout_records)
        ),
        "folds": [
            {
                "fold_index": f.fold_index,
                "train": _hash_records(f.train_records),
                "val": _hash_records(f.val_records),
                "test": _hash_records(f.test_records),
            }
            for f in folds
        ],
    }
    if config.holdout_policy != HOLDOUT_POLICY_ACCESSIBLE:
        plan_payload["holdout_policy"] = config.holdout_policy
        plan_payload["sealed_holdout_count"] = sealed_holdout_count
    plan_sha = sha256_of_payload(plan_payload)
    return WalkForwardPlan(
        folds=tuple(folds),
        final_holdout_start_utc=config.final_holdout_start_utc,
        final_holdout_records=holdout_records,
        plan_sha256=plan_sha,
        holdout_policy=config.holdout_policy,
        sealed_holdout_count=sealed_holdout_count if config.holdout_policy == HOLDOUT_POLICY_SEALED_COUNT_ONLY else None,
    )


@dataclass(frozen=True)
class LeakageAuditReport:
    """Typed, verifiable leakage audit bound to dataset, split plan, feature provenance, and preprocessing."""

    dataset_id: str
    run_id: str
    dataset_sha256: str
    plan_sha256: str
    feature_provenance_sha256: str
    preprocessing_artifacts_sha256: str
    timestamp_integrity_ok: bool
    feature_leakage_ok: bool
    label_leakage_ok: bool
    preprocessing_leakage_ok: bool
    holdout_isolated_ok: bool
    audit_sha256: str
    issues: Tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        expected = sha256_of_payload(
            {
                "dataset_id": self.dataset_id,
                "run_id": self.run_id,
                "dataset_sha256": self.dataset_sha256,
                "plan_sha256": self.plan_sha256,
                "feature_provenance_sha256": self.feature_provenance_sha256,
                "preprocessing_artifacts_sha256": self.preprocessing_artifacts_sha256,
                "timestamp_integrity_ok": self.timestamp_integrity_ok,
                "feature_leakage_ok": self.feature_leakage_ok,
                "label_leakage_ok": self.label_leakage_ok,
                "preprocessing_leakage_ok": self.preprocessing_leakage_ok,
                "holdout_isolated_ok": self.holdout_isolated_ok,
            }
        )
        return (
            not self.issues
            and self.audit_sha256 == expected
            and self.timestamp_integrity_ok
            and self.feature_leakage_ok
            and self.label_leakage_ok
            and self.preprocessing_leakage_ok
            and self.holdout_isolated_ok
        )


def run_leakage_audit(
    *,
    dataset_id: str,
    run_id: str,
    plan: WalkForwardPlan,
    feature_timestamps_by_fold: Optional[Mapping[int, Sequence[datetime]]],
    fitted_until_by_fold: Optional[Mapping[int, datetime]],
    feature_payload_sha256_by_fold: Optional[Mapping[int, str]] = None,
    preprocessing_artifact_sha256_by_fold: Optional[Mapping[int, str]] = None,
    preprocessing_fit_dataset_sha256_by_fold: Optional[Mapping[int, str]] = None,
    embargo_delta: timedelta = timedelta(0),
) -> LeakageAuditReport:
    """Execute complete leakage checks across every fold. Missing evidence fails closed (passed=False)."""
    if not dataset_id or not run_id:
        raise ValidationProtocolError("dataset_id and run_id must be non-empty")

    all_records = [r for f in plan.folds for r in (f.train_records + f.val_records + f.test_records)] + list(plan.final_holdout_records)
    dataset_sha = _hash_records(all_records)
    issues: List[str] = []

    ts_ok = True
    try:
        check_timestamp_integrity(all_records)
        _filter_complete_records(all_records, reject_incomplete=True)
    except (LeakageError, ValidationProtocolError) as exc:
        ts_ok = False
        issues.append(f"TIMESTAMP_OR_COMPLETENESS_FAILED:{exc}")

    label_ok = True
    holdout_ok = True
    feat_ok = True
    prep_ok = True

    if feature_timestamps_by_fold is None:
        feat_ok = False
        issues.append("MISSING_FEATURE_TIMESTAMPS_BY_FOLD")
    if fitted_until_by_fold is None:
        prep_ok = False
        issues.append("MISSING_PREPROCESSING_FITTED_UNTIL_BY_FOLD")
    expected_fold_ids = {f.fold_index for f in plan.folds}
    for name, mapping in (
        ("FEATURE_TIMESTAMPS", feature_timestamps_by_fold),
        ("PREPROCESSING_FIT_TIMESTAMPS", fitted_until_by_fold),
    ):
        if mapping is None or set(mapping.keys()) != expected_fold_ids:
            if name == "FEATURE_TIMESTAMPS":
                feat_ok = False
            else:
                prep_ok = False
            issues.append(f"MISSING_OR_EXTRA_{name}_FOLD_IDS")
    for name, mapping, flag in (
        ("FEATURE_PAYLOAD_HASHES", feature_payload_sha256_by_fold, "feature"),
        ("PREPROCESSING_ARTIFACT_HASHES", preprocessing_artifact_sha256_by_fold, "preprocessing"),
        ("PREPROCESSING_FIT_DATASET_HASHES", preprocessing_fit_dataset_sha256_by_fold, "preprocessing"),
    ):
        if mapping is None or set(mapping.keys()) != expected_fold_ids or any(not _is_sha256(v) for v in mapping.values()):
            if flag == "feature":
                feat_ok = False
            else:
                prep_ok = False
            issues.append(f"MISSING_OR_INVALID_{name}")

    for f in plan.folds:
        try:
            check_label_leakage(f.train_records, f.val_records, embargo_delta=embargo_delta)
            check_label_leakage(f.train_records + f.val_records, f.test_records, embargo_delta=embargo_delta)
            check_label_leakage(f.train_records + f.val_records + f.test_records, plan.final_holdout_records, embargo_delta=timedelta(0))
        except LeakageError as exc:
            label_ok = False
            issues.append(f"LABEL_LEAKAGE_FOLD_{f.fold_index}:{exc}")

        if any(
            r.decision_ts_utc >= plan.final_holdout_start_utc
            or (r.label_available_ts_utc or r.decision_ts_utc) >= plan.final_holdout_start_utc
            for r in (f.train_records + f.val_records + f.test_records)
        ):
            holdout_ok = False
            issues.append(f"HOLDOUT_LEAK_FOLD_{f.fold_index}")
    if plan.holdout_policy == HOLDOUT_POLICY_SEALED_COUNT_ONLY and (
        plan.final_holdout_records or plan.sealed_holdout_count is None or plan.sealed_holdout_count < 0
    ):
        holdout_ok = False
        issues.append("INVALID_SEALED_HOLDOUT_STATE")

    for f in plan.folds:

        if feature_timestamps_by_fold is not None:
            if f.fold_index not in feature_timestamps_by_fold:
                feat_ok = False
                issues.append(f"MISSING_FEATURE_TIMESTAMPS_FOLD_{f.fold_index}")
            else:
                try:
                    fold_recs = list(f.train_records + f.val_records + f.test_records)
                    check_feature_leakage(fold_recs, feature_timestamps_by_fold[f.fold_index])
                except (LeakageError, ValidationProtocolError) as exc:
                    feat_ok = False
                    issues.append(f"FEATURE_LEAKAGE_FOLD_{f.fold_index}:{exc}")

        if fitted_until_by_fold is not None:
            if f.fold_index not in fitted_until_by_fold:
                prep_ok = False
                issues.append(f"MISSING_PREPROCESSING_FOLD_{f.fold_index}")
            else:
                try:
                    check_preprocessing_leakage(fitted_until_utc=fitted_until_by_fold[f.fold_index], train_end_utc=f.train_end_utc)
                    if preprocessing_fit_dataset_sha256_by_fold is None or preprocessing_fit_dataset_sha256_by_fold.get(f.fold_index) != _hash_records(f.train_records):
                        raise LeakageError("preprocessing fitted dataset digest does not match this fold's exact train partition")
                except (LeakageError, ValidationProtocolError) as exc:
                    prep_ok = False
                    issues.append(f"PREPROCESSING_LEAKAGE_FOLD_{f.fold_index}:{exc}")

    feat_sha = sha256_of_payload(
        {
            "feature_timestamps_by_fold": {str(k): [dt.isoformat() for dt in v] for k, v in sorted((feature_timestamps_by_fold or {}).items())},
            "feature_payload_sha256_by_fold": {str(k): v for k, v in sorted((feature_payload_sha256_by_fold or {}).items())},
        }
    )
    prep_sha = sha256_of_payload(
        {
            "fitted_until_by_fold": {str(k): dt.isoformat() for k, dt in sorted((fitted_until_by_fold or {}).items())},
            "preprocessing_artifact_sha256_by_fold": {str(k): v for k, v in sorted((preprocessing_artifact_sha256_by_fold or {}).items())},
            "preprocessing_fit_dataset_sha256_by_fold": {str(k): v for k, v in sorted((preprocessing_fit_dataset_sha256_by_fold or {}).items())},
        }
    )
    payload = {
        "dataset_id": dataset_id,
        "run_id": run_id,
        "dataset_sha256": dataset_sha,
        "plan_sha256": plan.plan_sha256,
        "feature_provenance_sha256": feat_sha,
        "preprocessing_artifacts_sha256": prep_sha,
        "timestamp_integrity_ok": ts_ok,
        "feature_leakage_ok": feat_ok,
        "label_leakage_ok": label_ok,
        "preprocessing_leakage_ok": prep_ok,
        "holdout_isolated_ok": holdout_ok,
    }
    return LeakageAuditReport(
        dataset_id=dataset_id,
        run_id=run_id,
        dataset_sha256=dataset_sha,
        plan_sha256=plan.plan_sha256,
        feature_provenance_sha256=feat_sha,
        preprocessing_artifacts_sha256=prep_sha,
        timestamp_integrity_ok=ts_ok,
        feature_leakage_ok=feat_ok,
        label_leakage_ok=label_ok,
        preprocessing_leakage_ok=prep_ok,
        holdout_isolated_ok=holdout_ok,
        audit_sha256=sha256_of_payload(payload),
        issues=tuple(issues),
    )


@dataclass(frozen=True)
class PredictionOutcomeSample:
    predicted_direction: int  # +1, -1, 0
    actual_direction: int     # +1, -1, 0
    predicted_prob: Decimal   # probability assigned to predicted_direction in [0, 1]
    net_r: Decimal            # realized net R after costs (0 for NO_TRADE)
    regime: str
    fold_index: int
    event_ts_utc: datetime
    instrument_id: str
    decision_ts_utc: datetime
    horizon_bars: int
    split_role: str  # "OOS_TEST" | "FINAL_HOLDOUT"
    class_probs: Tuple[Decimal, Decimal, Decimal]  # (p_long, p_short, p_no_trade), required for proper calibration metrics
    label_record_sha256: str
    actual_net_return: Decimal
    risk_unit_return: Decimal

    def __post_init__(self) -> None:
        if self.predicted_direction not in DIRECTION_CLASSES or self.actual_direction not in DIRECTION_CLASSES:
            raise ValidationProtocolError("Directions must be in (+1, -1, 0)")
        _check_decimal_range(self.predicted_prob, "predicted_prob", min_val=Decimal("0"), max_val=Decimal("1"))
        _check_decimal_range(self.net_r, "net_r")
        if self.event_ts_utc.tzinfo is None or self.decision_ts_utc.tzinfo is None:
            raise ValidationProtocolError("Timestamps on PredictionOutcomeSample must be timezone-aware UTC")
        if self.split_role not in ("OOS_TEST", "FINAL_HOLDOUT"):
            raise ValidationProtocolError(
                f"PredictionOutcomeSample.split_role must be 'OOS_TEST' or 'FINAL_HOLDOUT' (got {self.split_role!r})"
            )
        if len(self.class_probs) != 3:
            raise ValidationProtocolError("class_probs must be a 3-tuple (p_long, p_short, p_no_trade)")
        total = Decimal("0")
        for p in self.class_probs:
            total += _check_decimal_range(p, "class_probs", min_val=Decimal("0"), max_val=Decimal("1"))
        if total != Decimal("1"):
            raise ValidationProtocolError(f"class_probs must sum to 1 (got {total})")
        if not _is_sha256(self.label_record_sha256):
            raise ValidationProtocolError("label_record_sha256 must be a canonical lowercase SHA-256")
        _check_decimal_range(self.actual_net_return, "actual_net_return")
        _check_decimal_range(self.risk_unit_return, "risk_unit_return", min_val=Decimal("0"), strict_min=True)
        expected_prob = self.class_probs[DIRECTION_CLASSES.index(self.predicted_direction)]
        if self.predicted_prob != expected_prob:
            raise ValidationProtocolError("predicted_prob must equal class_probs entry for predicted_direction")
        if self.event_ts_utc != self.event_ts_utc.astimezone(timezone.utc) or self.decision_ts_utc != self.decision_ts_utc.astimezone(timezone.utc):
            raise ValidationProtocolError("PredictionOutcomeSample timestamps must be normalized to UTC")
        if not self.regime or not self.regime.strip():
            raise ValidationProtocolError("regime must be non-empty")
        if (
            not isinstance(self.instrument_id, str) or not self.instrument_id.strip()
            or isinstance(self.horizon_bars, bool) or not isinstance(self.horizon_bars, int) or self.horizon_bars <= 0
            or isinstance(self.fold_index, bool) or not isinstance(self.fold_index, int) or self.fold_index < -1
        ):
            raise ValidationProtocolError("sample instrument_id must be non-empty, horizon_bars positive int and fold_index >= -1")
        if self.predicted_direction == 0:
            if self.net_r != Decimal("0"):
                raise ValidationProtocolError("NO_TRADE predictions (predicted_direction == 0) must have net_r == 0")
        else:
            expected_r = self.actual_net_return / self.risk_unit_return
            if self.net_r != expected_r:
                raise ValidationProtocolError("net_r must equal actual_net_return / risk_unit_return")


@dataclass(frozen=True)
class SampleBindingReport:
    """Content-addressed proof that evaluated samples exactly cover one plan partition."""

    plan_sha256: str
    split_role: str
    expected_record_count: int
    bound_sample_count: int
    sample_set_sha256: str
    report_sha256: str

    @property
    def passed(self) -> bool:
        expected = sha256_of_payload({
            "plan_sha256": self.plan_sha256,
            "split_role": self.split_role,
            "expected_record_count": self.expected_record_count,
            "bound_sample_count": self.bound_sample_count,
            "sample_set_sha256": self.sample_set_sha256,
        })
        return (
            _is_sha256(self.plan_sha256)
            and _is_sha256(self.sample_set_sha256)
            and self.split_role in ("OOS_TEST", "FINAL_HOLDOUT")
            and self.expected_record_count > 0
            and self.bound_sample_count == self.expected_record_count
            and self.report_sha256 == expected
        )


@dataclass(frozen=True)
class ClassMetrics:
    direction: int
    precision: Decimal
    recall: Decimal
    f1: Decimal
    support: int


@dataclass(frozen=True)
class ConfusionMatrix:
    """Full 3x3 confusion matrix over classes (LONG=+1, SHORT=-1, NO_TRADE=0)."""

    classes: Tuple[int, int, int]
    matrix: Tuple[Tuple[int, int, int], Tuple[int, int, int], Tuple[int, int, int]]
    per_class: Mapping[int, ClassMetrics]


@dataclass(frozen=True)
class RegimeMetrics:
    regime: str
    sample_count: int
    net_expectancy_r: Decimal
    profit_factor: Decimal
    max_drawdown_r: Decimal


@dataclass(frozen=True)
class ValidationMetrics:
    precision: Decimal
    recall: Decimal
    f1: Decimal
    directional_accuracy: Decimal
    confusion_matrix: ConfusionMatrix
    brier_score: Decimal
    ece: Decimal
    oos_positive_folds_ratio: Decimal
    net_expectancy_r: Decimal
    profit_factor: Decimal
    max_drawdown_r: Decimal
    trade_count: int
    regime_metrics: Tuple[RegimeMetrics, ...]
    sample_binding_report: Optional[SampleBindingReport] = None


@dataclass(frozen=True)
class ModelAcceptanceThresholds:
    """All numerical acceptance thresholds are PROPOSED / NEEDS MANUAL APPROVAL."""

    min_precision: Decimal
    min_recall: Decimal
    min_f1: Decimal
    max_brier_score: Decimal
    max_ece: Decimal
    min_oos_positive_folds_ratio: Decimal
    min_net_expectancy_r: Decimal
    min_profit_factor: Decimal
    max_drawdown_r: Decimal
    min_regimes_profitable: int
    min_trades: int
    allow_accuracy_only: bool = False

    def __post_init__(self) -> None:
        if self.allow_accuracy_only:
            raise ValidationProtocolError("allow_accuracy_only=True is forbidden; never accept a model on accuracy alone")
        for name in ("min_precision", "min_recall", "min_f1", "max_brier_score", "max_ece", "min_oos_positive_folds_ratio"):
            _check_decimal_range(getattr(self, name), name, min_val=Decimal("0"), max_val=Decimal("1"))
        _check_decimal_range(self.min_net_expectancy_r, "min_net_expectancy_r", min_val=Decimal("0"), strict_min=True)
        _check_decimal_range(self.min_profit_factor, "min_profit_factor", min_val=Decimal("1"))
        _check_decimal_range(self.max_drawdown_r, "max_drawdown_r", min_val=Decimal("0"), strict_min=True)
        for iname in ("min_regimes_profitable", "min_trades"):
            v = getattr(self, iname)
            if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                raise ValidationProtocolError(f"{iname} must be a positive int")


@dataclass(frozen=True)
class AcceptanceDecision:
    accepted: bool
    failed_criteria: Tuple[str, ...]
    candidate_model_id: str
    candidate_version: str
    candidate_artifact_sha256: str
    base_model_version: str
    validation_run_id: str
    leakage_audit_sha256: str
    sample_binding_sha256: str
    decision_sha256: str

    @property
    def integrity_valid(self) -> bool:
        expected = sha256_of_payload({
            "accepted": self.accepted,
            "failed_criteria": list(self.failed_criteria),
            "candidate_model_id": self.candidate_model_id,
            "candidate_version": self.candidate_version,
            "candidate_artifact_sha256": self.candidate_artifact_sha256,
            "base_model_version": self.base_model_version,
            "validation_run_id": self.validation_run_id,
            "leakage_audit_sha256": self.leakage_audit_sha256,
            "sample_binding_sha256": self.sample_binding_sha256,
        })
        return self.decision_sha256 == expected


def _compute_drawdown_r(net_rs: Iterable[Decimal]) -> Decimal:
    equity = Decimal("0")
    peak = Decimal("0")
    max_dd = Decimal("0")
    for r in net_rs:
        equity += r
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
    return max_dd


def _compute_profit_factor(net_rs: Iterable[Decimal]) -> Decimal:
    gains = sum((r for r in net_rs if r > 0), Decimal("0"))
    losses = sum((-r for r in net_rs if r < 0), Decimal("0"))
    if losses == 0:
        return Decimal("999") if gains > 0 else Decimal("0")
    return gains / losses


def _bind_samples_to_records(
    samples: Sequence[PredictionOutcomeSample],
    expected: Mapping[Tuple[str, datetime, int], Tuple[int, LabelRecord]],
    *,
    plan: WalkForwardPlan,
    split_role: str,
) -> SampleBindingReport:
    if not expected:
        raise ValidationProtocolError(f"Cannot bind empty {split_role} partition")
    seen: set[Tuple[str, datetime, int]] = set()
    sample_payload = []
    for sample in samples:
        if sample.split_role != split_role:
            raise ValidationProtocolError(f"Sample split_role must be {split_role}")
        key = (sample.instrument_id, sample.decision_ts_utc, sample.horizon_bars)
        target = expected.get(key)
        if target is None:
            raise ValidationProtocolError(f"Sample {key} is not in the requested {split_role} partition")
        expected_fold, record = target
        if key in seen:
            raise ValidationProtocolError(f"Duplicate sample {key}")
        seen.add(key)
        required_fold = expected_fold if split_role == "OOS_TEST" else -1
        if sample.fold_index != required_fold:
            raise ValidationProtocolError(f"Sample {key} has fold_index={sample.fold_index}; expected {required_fold}")
        if sample.event_ts_utc != record.label_available_ts_utc:
            raise ValidationProtocolError(f"Sample {key} event_ts_utc does not equal actual label_available_ts_utc")
        if sample.actual_direction != record.direction:
            raise ValidationProtocolError(f"Sample {key} actual_direction does not match the bound LabelRecord")
        if sample.label_record_sha256 != _hash_records((record,)):
            raise ValidationProtocolError(f"Sample {key} label_record_sha256 does not match the bound LabelRecord")
        if sample.actual_net_return != record.net_return:
            raise ValidationProtocolError(f"Sample {key} actual_net_return does not match the bound LabelRecord")
        sample_payload.append({
            "key": [sample.instrument_id, sample.decision_ts_utc.isoformat(), sample.horizon_bars],
            "event_ts_utc": sample.event_ts_utc.isoformat(),
            "fold_index": sample.fold_index,
            "split_role": sample.split_role,
            "label_record_sha256": sample.label_record_sha256,
            "predicted_direction": sample.predicted_direction,
            "actual_direction": sample.actual_direction,
            "predicted_prob": normalize_decimal_str(sample.predicted_prob),
            "class_probs": [normalize_decimal_str(x) for x in sample.class_probs],
            "regime": sample.regime,
            "actual_net_return": normalize_decimal_str(sample.actual_net_return),
            "risk_unit_return": normalize_decimal_str(sample.risk_unit_return),
            "net_r": normalize_decimal_str(sample.net_r),
        })
    expected_keys = set(expected)
    if seen != expected_keys:
        missing = len(expected_keys - seen)
        raise ValidationProtocolError(f"{split_role} sample coverage incomplete: missing {missing} of {len(expected_keys)} records")
    set_sha = sha256_of_payload(sorted(sample_payload, key=lambda x: (x["key"][1], x["key"][0], x["key"][2])))
    base = {
        "plan_sha256": plan.plan_sha256,
        "split_role": split_role,
        "expected_record_count": len(expected),
        "bound_sample_count": len(samples),
        "sample_set_sha256": set_sha,
    }
    return SampleBindingReport(**base, report_sha256=sha256_of_payload(base))


def bind_oos_samples_to_plan(samples: Sequence[PredictionOutcomeSample], plan: WalkForwardPlan) -> SampleBindingReport:
    """Require exact, complete, fold-correct OOS coverage and bind every sample to its full LabelRecord."""
    expected: Dict[Tuple[str, datetime, int], Tuple[int, LabelRecord]] = {}
    for fold in plan.folds:
        for record in fold.test_records:
            key = (record.instrument_id, record.decision_ts_utc, record.horizon_bars)
            if key in expected:
                raise ValidationProtocolError(f"A label record appears in multiple OOS test folds: {key}")
            expected[key] = (fold.fold_index, record)
    return _bind_samples_to_records(samples, expected, plan=plan, split_role="OOS_TEST")


def bind_holdout_samples_to_plan(samples: Sequence[PredictionOutcomeSample], plan: WalkForwardPlan) -> SampleBindingReport:
    """Require exact, complete final-holdout coverage and bind every sample to its full LabelRecord."""
    if plan.holdout_policy == HOLDOUT_POLICY_SEALED_COUNT_ONLY or not plan.final_holdout_records:
        raise ValidationProtocolError(
            "Final holdout evaluation is unavailable under SEALED_COUNT_ONLY or empty final_holdout_records"
        )
    expected = {
        (record.instrument_id, record.decision_ts_utc, record.horizon_bars): (-1, record)
        for record in plan.final_holdout_records
    }
    return _bind_samples_to_records(samples, expected, plan=plan, split_role="FINAL_HOLDOUT")


def compute_validation_metrics(
    samples: Sequence[PredictionOutcomeSample],
    *,
    binding_report: Optional[SampleBindingReport] = None,
) -> ValidationMetrics:
    """Compute metrics only with required multiclass probabilities and retain exact partition-binding evidence."""
    if not samples:
        raise ValidationProtocolError("Cannot compute validation metrics on empty samples")
    if binding_report is not None:
        if not binding_report.passed:
            raise ValidationProtocolError("SampleBindingReport failed integrity or coverage validation")
        expected_payload = []
        for sample in samples:
            expected_payload.append({
                "key": [sample.instrument_id, sample.decision_ts_utc.isoformat(), sample.horizon_bars],
                "event_ts_utc": sample.event_ts_utc.isoformat(),
                "fold_index": sample.fold_index,
                "split_role": sample.split_role,
                "label_record_sha256": sample.label_record_sha256,
                "predicted_direction": sample.predicted_direction,
                "actual_direction": sample.actual_direction,
                "predicted_prob": normalize_decimal_str(sample.predicted_prob),
                "class_probs": [normalize_decimal_str(x) for x in sample.class_probs],
                "regime": sample.regime,
                "actual_net_return": normalize_decimal_str(sample.actual_net_return),
                "risk_unit_return": normalize_decimal_str(sample.risk_unit_return),
                "net_r": normalize_decimal_str(sample.net_r),
            })
        actual_sample_sha = sha256_of_payload(
            sorted(expected_payload, key=lambda x: (x["key"][1], x["key"][0], x["key"][2]))
        )
        if actual_sample_sha != binding_report.sample_set_sha256 or len(samples) != binding_report.bound_sample_count:
            raise ValidationProtocolError("SampleBindingReport does not bind the exact samples supplied to metric calculation")

    ordered_samples = sorted(samples, key=lambda s: (s.event_ts_utc, s.instrument_id, s.decision_ts_utc, s.horizon_bars))
    idx = {c: i for i, c in enumerate(DIRECTION_CLASSES)}
    counts = [[0, 0, 0], [0, 0, 0], [0, 0, 0]]
    for s in ordered_samples:
        counts[idx[s.actual_direction]][idx[s.predicted_direction]] += 1

    per_class: Dict[int, ClassMetrics] = {}
    all_classes: List[ClassMetrics] = []
    for c in DIRECTION_CLASSES:
        i = idx[c]
        tp_c = counts[i][i]
        fp_c = sum(counts[r][i] for r in range(3) if r != i)
        fn_c = sum(counts[i][col] for col in range(3) if col != i)
        support_c = sum(counts[i])
        p_c = Decimal(tp_c) / Decimal(tp_c + fp_c) if (tp_c + fp_c) > 0 else Decimal("0")
        r_c = Decimal(tp_c) / Decimal(tp_c + fn_c) if (tp_c + fn_c) > 0 else Decimal("0")
        f1_c = (Decimal("2") * p_c * r_c / (p_c + r_c)) if (p_c + r_c) > 0 else Decimal("0")
        cm_c = ClassMetrics(direction=c, precision=p_c, recall=r_c, f1=f1_c, support=support_c)
        per_class[c] = cm_c
        all_classes.append(cm_c)

    n_classes = Decimal(len(DIRECTION_CLASSES))
    precision = sum((m.precision for m in all_classes), Decimal("0")) / n_classes
    recall = sum((m.recall for m in all_classes), Decimal("0")) / n_classes
    f1 = sum((m.f1 for m in all_classes), Decimal("0")) / n_classes
    directional_accuracy = Decimal(sum(counts[i][i] for i in range(3))) / Decimal(len(ordered_samples))

    cm = ConfusionMatrix(
        classes=DIRECTION_CLASSES,
        matrix=(tuple(counts[0]), tuple(counts[1]), tuple(counts[2])),  # type: ignore[arg-type]
        per_class=per_class,
    )

    brier_sum = Decimal("0")
    for sample in ordered_samples:
        for c_idx, c_val in enumerate(DIRECTION_CLASSES):
            y_c = Decimal("1") if sample.actual_direction == c_val else Decimal("0")
            brier_sum += (sample.class_probs[c_idx] - y_c) ** 2
    # Standard normalized multiclass Brier score in [0, 1] for three classes.
    brier_score = brier_sum / (Decimal(len(ordered_samples)) * Decimal(len(DIRECTION_CLASSES)))


    ece = Decimal("0")
    for b in range(5):
        lo = Decimal(b) / Decimal("5")
        hi = Decimal(b + 1) / Decimal("5")
        bucket = [s for s in ordered_samples if (lo <= s.predicted_prob < hi) or (b == 4 and s.predicted_prob == hi)]
        if bucket:
            avg_conf = sum((s.predicted_prob for s in bucket), Decimal("0")) / Decimal(len(bucket))
            avg_acc = Decimal(sum(1 for s in bucket if s.predicted_direction == s.actual_direction)) / Decimal(len(bucket))
            ece += (Decimal(len(bucket)) / Decimal(len(ordered_samples))) * abs(avg_conf - avg_acc)

    trades = [s for s in ordered_samples if s.predicted_direction != 0]
    trade_rs = [s.net_r for s in trades]
    net_expectancy_r = (sum(trade_rs, Decimal("0")) / Decimal(len(trades))) if trades else Decimal("0")
    profit_factor = _compute_profit_factor(trade_rs)
    max_drawdown_r = _compute_drawdown_r(trade_rs)

    by_fold: Dict[int, List[Decimal]] = {}
    by_regime: Dict[str, List[Decimal]] = {}
    for s in trades:
        by_fold.setdefault(s.fold_index, []).append(s.net_r)
        by_regime.setdefault(s.regime, []).append(s.net_r)

    pos_folds = sum(1 for rs in by_fold.values() if sum(rs, Decimal("0")) > 0)
    oos_positive_folds_ratio = (Decimal(pos_folds) / Decimal(len(by_fold))) if by_fold else Decimal("0")

    reg_metrics = tuple(
        RegimeMetrics(
            regime=reg,
            sample_count=len(rs),
            net_expectancy_r=sum(rs, Decimal("0")) / Decimal(len(rs)),
            profit_factor=_compute_profit_factor(rs),
            max_drawdown_r=_compute_drawdown_r(rs),
        )
        for reg, rs in sorted(by_regime.items())
    )

    return ValidationMetrics(
        precision=precision,
        recall=recall,
        f1=f1,
        directional_accuracy=directional_accuracy,
        confusion_matrix=cm,
        brier_score=brier_score,
        ece=ece,
        oos_positive_folds_ratio=oos_positive_folds_ratio,
        net_expectancy_r=net_expectancy_r,
        profit_factor=profit_factor,
        max_drawdown_r=max_drawdown_r,
        trade_count=len(trades),
        regime_metrics=reg_metrics,
        sample_binding_report=binding_report,
    )


def evaluate_model_acceptance(
    metrics: ValidationMetrics,
    thresholds: ModelAcceptanceThresholds,
    *,
    leakage_audit: LeakageAuditReport,
    candidate_model_id: str,
    candidate_version: str,
    candidate_artifact_sha256: str,
    base_model_version: str,
    protocol_config: Optional[ValidationProtocolConfig] = None,
    allow_final_holdout: bool = False,
) -> AcceptanceDecision:
    """Evaluate multi-metric model acceptance bound to candidate identity and content-addressed LeakageAuditReport."""
    if not isinstance(leakage_audit, LeakageAuditReport):
        raise ValidationProtocolError("leakage_audit must be a LeakageAuditReport")
    binding = metrics.sample_binding_report
    if not isinstance(binding, SampleBindingReport) or not binding.passed:
        raise ValidationProtocolError("Model acceptance requires a passing exact SampleBindingReport")
    if binding.plan_sha256 != leakage_audit.plan_sha256:
        raise ValidationProtocolError("SampleBindingReport plan does not match LeakageAuditReport plan")
    if binding.split_role == "FINAL_HOLDOUT" and not allow_final_holdout:
        raise ValidationProtocolError("Final holdout may only be evaluated through HoldoutEvaluationLedger")
    if not candidate_model_id or not candidate_version or not candidate_artifact_sha256 or not base_model_version:
        raise ValidationProtocolError("Candidate identity and base_model_version are required")

    failed: List[str] = []
    if not leakage_audit.passed:
        failed.append("LEAKAGE_CHECKS_FAILED")
    required_trades = thresholds.min_trades
    if protocol_config is not None:
        required_trades = max(thresholds.min_trades, protocol_config.min_trades_for_eval)
    if metrics.trade_count < required_trades:
        failed.append("INSUFFICIENT_TRADE_COUNT")
    if metrics.precision < thresholds.min_precision:
        failed.append("PRECISION_BELOW_THRESHOLD")
    if metrics.recall < thresholds.min_recall:
        failed.append("RECALL_BELOW_THRESHOLD")
    if metrics.f1 < thresholds.min_f1:
        failed.append("F1_BELOW_THRESHOLD")
    if metrics.brier_score > thresholds.max_brier_score:
        failed.append("BRIER_SCORE_ABOVE_THRESHOLD")
    if metrics.ece > thresholds.max_ece:
        failed.append("ECE_ABOVE_THRESHOLD")
    if metrics.oos_positive_folds_ratio < thresholds.min_oos_positive_folds_ratio:
        failed.append("OOS_CONSISTENCY_BELOW_THRESHOLD")
    if metrics.net_expectancy_r <= 0 or metrics.net_expectancy_r < thresholds.min_net_expectancy_r:
        failed.append("NET_EXPECTANCY_BELOW_THRESHOLD")
    if metrics.profit_factor < Decimal("1") or metrics.profit_factor < thresholds.min_profit_factor:
        failed.append("PROFIT_FACTOR_BELOW_THRESHOLD")
    if metrics.max_drawdown_r > thresholds.max_drawdown_r:
        failed.append("MAX_DRAWDOWN_ABOVE_THRESHOLD")
    profitable_regimes = sum(1 for rm in metrics.regime_metrics if rm.net_expectancy_r > 0)
    if profitable_regimes < thresholds.min_regimes_profitable:
        failed.append("PROFITABLE_REGIMES_BELOW_THRESHOLD")

    accepted = not failed
    dec_sha = sha256_of_payload(
        {
            "accepted": accepted,
            "failed_criteria": failed,
            "candidate_model_id": candidate_model_id,
            "candidate_version": candidate_version,
            "candidate_artifact_sha256": candidate_artifact_sha256,
            "base_model_version": base_model_version,
            "validation_run_id": leakage_audit.run_id,
            "leakage_audit_sha256": leakage_audit.audit_sha256,
            "sample_binding_sha256": binding.report_sha256,
        }
    )
    return AcceptanceDecision(
        accepted=accepted,
        failed_criteria=tuple(failed),
        candidate_model_id=candidate_model_id,
        candidate_version=candidate_version,
        candidate_artifact_sha256=candidate_artifact_sha256,
        base_model_version=base_model_version,
        validation_run_id=leakage_audit.run_id,
        leakage_audit_sha256=leakage_audit.audit_sha256,
        sample_binding_sha256=binding.report_sha256,
        decision_sha256=dec_sha,
    )


class HoldoutEvaluationLedger:
    """Cross-process durable SQLite ledger: a final holdout plan is consumable only once.

    The primary key is the split-plan hash, deliberately not the candidate hash. This prevents
    repeatedly tuning different candidates against the same final holdout. Keep one canonical
    ledger file for the repository/project; changing or deleting that file is an explicit
    governance reset and invalidates the holdout's untouched status.
    """

    def __init__(self, ledger_path: Path) -> None:
        if ledger_path is None:
            raise ValidationProtocolError("HoldoutEvaluationLedger requires a persistent SQLite ledger_path")
        self._ledger_path = Path(ledger_path)
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self._ledger_path, timeout=30.0) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS holdout_evaluations_v2 ("
                "plan_sha256 TEXT PRIMARY KEY NOT NULL, candidate_artifact_sha256 TEXT NOT NULL, "
                "evaluated_at_utc TEXT NOT NULL, decision_sha256 TEXT NOT NULL, accepted INTEGER NOT NULL)"
            )
            # Migrate prior per-candidate entries to the stronger one-evaluation-per-plan ledger.
            old_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='holdout_evaluations'"
            ).fetchone()
            if old_exists:
                db.execute(
                    "INSERT OR IGNORE INTO holdout_evaluations_v2 "
                    "(plan_sha256, candidate_artifact_sha256, evaluated_at_utc, decision_sha256, accepted) "
                    "SELECT plan_sha256, MIN(candidate_artifact_sha256), MIN(evaluated_at_utc), "
                    "MIN(decision_sha256), MIN(accepted) FROM holdout_evaluations GROUP BY plan_sha256"
                )

    def is_evaluated(self, plan_sha256: str, candidate_artifact_sha256: Optional[str] = None) -> bool:
        # candidate_artifact_sha256 remains accepted for source compatibility but does not scope reuse.
        with sqlite3.connect(self._ledger_path, timeout=30.0) as db:
            row = db.execute(
                "SELECT 1 FROM holdout_evaluations_v2 WHERE plan_sha256=?", (plan_sha256,)
            ).fetchone()
        return row is not None

    def evaluate_once(
        self,
        *,
        plan: WalkForwardPlan,
        holdout_samples: Sequence[PredictionOutcomeSample],
        thresholds: ModelAcceptanceThresholds,
        leakage_audit: LeakageAuditReport,
        protocol_config: ValidationProtocolConfig,
        candidate_model_id: str,
        candidate_version: str,
        candidate_artifact_sha256: str,
        base_model_version: str,
    ) -> AcceptanceDecision:
        binding = bind_holdout_samples_to_plan(holdout_samples, plan)
        if not leakage_audit.passed or leakage_audit.plan_sha256 != plan.plan_sha256:
            raise ValidationProtocolError("Final holdout requires a passing leakage audit bound to the same split plan")
        metrics = compute_validation_metrics(holdout_samples, binding_report=binding)
        with sqlite3.connect(self._ledger_path, timeout=30.0, isolation_level=None) as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT 1 FROM holdout_evaluations_v2 WHERE plan_sha256=?", (plan.plan_sha256,)
            ).fetchone()
            if existing is not None:
                db.execute("ROLLBACK")
                raise ValidationProtocolError(
                    "Final holdout partition already evaluated for this split plan; evaluating another candidate is forbidden"
                )
            decision = evaluate_model_acceptance(
                metrics,
                thresholds,
                leakage_audit=leakage_audit,
                candidate_model_id=candidate_model_id,
                candidate_version=candidate_version,
                candidate_artifact_sha256=candidate_artifact_sha256,
                base_model_version=base_model_version,
                protocol_config=protocol_config,
                allow_final_holdout=True,
            )
            db.execute(
                "INSERT INTO holdout_evaluations_v2 "
                "(plan_sha256, candidate_artifact_sha256, evaluated_at_utc, decision_sha256, accepted) "
                "VALUES (?, ?, ?, ?, ?)",
                (plan.plan_sha256, candidate_artifact_sha256, datetime.now(timezone.utc).isoformat(),
                 decision.decision_sha256, int(decision.accepted)),
            )
            db.execute("COMMIT")
        return decision

