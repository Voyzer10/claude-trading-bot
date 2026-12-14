"""Mandatory Training Readiness Validator, DatasetValidationArtifact, & Sample Eligibility Gate (P0-B)."""
from __future__ import annotations

import bisect
import gzip
import hashlib
import json
import os
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..calendars.us_equity import USEquityCalendarAdapter
from ..storage.canonical_schema import CanonicalCandle
from ..storage.manifests import DatasetManifest, compute_file_sha256, verify_manifest
from ..storage.parquet import win_long_path
from ..universes.security_master import SecurityMasterRecord
from .corporate_actions import AdjustmentMode
from .download_tracker import DownloadIntegrityTracker

UTC = timezone.utc
VALIDATION_ARTIFACT_SCHEMA_VERSION = "2.0.0"


class TrainingGateError(ValueError):
    """Raised when an unsafe, unvalidated, or blocked dataset/sample attempts to enter ML feature/training generation."""


class SampleEligibility(str, Enum):
    ELIGIBLE = "ELIGIBLE"
    EXCLUDED = "EXCLUDED"
    BLOCKED = "BLOCKED"


class SampleRejectionReason(str, Enum):
    PROVIDER_DATA_GAP_WINDOW = "PROVIDER_DATA_GAP_WINDOW"
    VERIFIED_HALT_WINDOW = "VERIFIED_HALT_WINDOW"
    UNVERIFIED_CALENDAR = "UNVERIFIED_CALENDAR"
    MISSING_REQUIRED_CONTEXT = "MISSING_REQUIRED_CONTEXT"
    UNRESOLVED_CORPORATE_ACTION = "UNRESOLVED_CORPORATE_ACTION"
    INSTRUMENT_LIFECYCLE_UNVERIFIED = "INSTRUMENT_LIFECYCLE_UNVERIFIED"
    INVALID_SOURCE_BAR = "INVALID_SOURCE_BAR"
    FEATURE_LEAKAGE_RISK = "FEATURE_LEAKAGE_RISK"
    UNRESOLVED_GAP_IN_WINDOW = "UNRESOLVED_GAP_IN_WINDOW"
    DATASET_NOT_VALIDATED = "DATASET_NOT_VALIDATED"
    INCOMPLETE_LABEL_HORIZON = "INCOMPLETE_LABEL_HORIZON"


@dataclass(frozen=True)
class SampleEligibilityRecord:
    instrument_id: str
    symbol: str
    as_of_utc: str
    candle_start_utc: str
    trading_date: str
    trading_session: str
    eligibility: SampleEligibility
    reasons: Tuple[str, ...]
    adjustment_mode: str
    calendar_version: str


@dataclass(frozen=True)
class DatasetValidationArtifact:
    validation_schema_version: str
    dataset_id: str
    dataset_version: str
    security_master_version: str
    security_master_sha256: str
    calendar_ids: Tuple[str, ...]
    calendar_versions: Tuple[str, ...]
    canonical_manifest_paths: Tuple[str, ...]
    canonical_manifest_sha256s: Dict[str, str]
    corporate_action_source: str
    corporate_action_version: str
    corporate_action_sha256: str
    quality_report_sha256s: Dict[str, str]
    download_tracker_db_path: Optional[str]
    download_tracker_summary_sha256: str
    ecl_ledger_index_path: Optional[str]
    ecl_ledger_sha256: str
    sample_eligibility_report_path: Optional[str]
    sample_eligibility_sha256: str
    adjustment_mode: str
    readiness_status: str
    allow_declared_scope: bool
    unresolved_gap_count: int
    validated_at_utc: str
    artifact_sha256: str

    def semantic_payload(self) -> Dict[str, Any]:
        return {
            "validation_schema_version": self.validation_schema_version,
            "dataset_id": self.dataset_id,
            "dataset_version": self.dataset_version,
            "security_master_version": self.security_master_version,
            "security_master_sha256": self.security_master_sha256,
            "calendar_ids": list(self.calendar_ids),
            "calendar_versions": list(self.calendar_versions),
            "canonical_manifest_paths": list(self.canonical_manifest_paths),
            "canonical_manifest_sha256s": dict(sorted(self.canonical_manifest_sha256s.items())),
            "corporate_action_source": self.corporate_action_source,
            "corporate_action_version": self.corporate_action_version,
            "corporate_action_sha256": self.corporate_action_sha256,
            "quality_report_sha256s": dict(sorted(self.quality_report_sha256s.items())),
            "download_tracker_db_path": self.download_tracker_db_path,
            "download_tracker_summary_sha256": self.download_tracker_summary_sha256,
            "ecl_ledger_index_path": self.ecl_ledger_index_path,
            "ecl_ledger_sha256": self.ecl_ledger_sha256,
            "sample_eligibility_report_path": self.sample_eligibility_report_path,
            "sample_eligibility_sha256": self.sample_eligibility_sha256,
            "adjustment_mode": self.adjustment_mode,
            "readiness_status": self.readiness_status,
            "allow_declared_scope": self.allow_declared_scope,
            "unresolved_gap_count": self.unresolved_gap_count,
            "validated_at_utc": self.validated_at_utc,
        }


@dataclass(frozen=True)
class TrainingReadinessReport:
    gate_version: str
    generated_at_utc: str
    dataset_validated: bool
    artifact_verified: bool
    readiness_status: str  # TRAINING_READY | TRAINING_READY_WITH_EXCLUSIONS | TRAINING_BLOCKED | UNSAFE_DIAGNOSTIC_ONLY
    gate_passed: bool
    candidate_samples: int
    eligible_samples: int
    excluded_samples: int
    blocked_samples: int
    usable_coverage_pct: float
    exclusion_reason_counts: Dict[str, int]
    eligible_as_of_timestamps: Tuple[datetime, ...]
    records: Tuple[SampleEligibilityRecord, ...]
    report_sha256: str
    validation_artifact_sha256: Optional[str] = None
    unsafe_diagnostic_mode: bool = False


def _sha256_json(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def build_and_persist_dataset_validation_artifact(
    *,
    dataset_id: str,
    dataset_version: str,
    security_master_version: str,
    security_master_sha256: str,
    calendar_ids: Sequence[str],
    calendar_versions: Sequence[str],
    canonical_manifest_paths: Sequence[str],
    corporate_action_source: str,
    corporate_action_version: str,
    corporate_action_sha256: str,
    adjustment_mode: str,
    readiness_status: str,
    allow_declared_scope: bool,
    unresolved_gap_count: int,
    output_path: Optional[str] = None,
    download_tracker: Optional[DownloadIntegrityTracker] = None,
    download_tracker_db_path: Optional[str] = None,
    ecl_ledger_index_path: Optional[str] = None,
    ecl_ledger_sha256: str = "",
    sample_eligibility_report_path: Optional[str] = None,
    sample_eligibility_sha256: str = "",
) -> DatasetValidationArtifact:
    """Create and optionally persist a cryptographically hashed DatasetValidationArtifact."""
    if readiness_status not in ("TRAINING_READY", "TRAINING_READY_WITH_EXCLUSIONS"):
        raise TrainingGateError(
            f"Cannot mint DatasetValidationArtifact with non-ready status {readiness_status!r}"
        )
    if unresolved_gap_count != 0:
        raise TrainingGateError(f"Cannot mint DatasetValidationArtifact with unresolved_gap_count={unresolved_gap_count}")
    if not canonical_manifest_paths:
        raise TrainingGateError("DatasetValidationArtifact requires at least one verified canonical manifest")

    man_shas: Dict[str, str] = {}
    qr_shas: Dict[str, str] = {}
    norm_paths: List[str] = []
    for mp in sorted(canonical_manifest_paths):
        man: DatasetManifest = verify_manifest(mp)
        norm_p = mp.replace("\\", "/")
        norm_paths.append(norm_p)
        man_shas[norm_p] = compute_file_sha256(mp)
        qr = (man.quality_summary or {}).get("quality_report_sha256")
        if qr:
            qr_shas[norm_p] = str(qr)

    dt_sha = ""
    dt_path = download_tracker_db_path
    if download_tracker is not None:
        dt_sum = download_tracker.summarize_all_chunks()
        if dt_sum["chunks_total"] == 0 or dt_sum["pagination_exhaustion_pct"] != 100.0:
            raise TrainingGateError(f"DownloadIntegrityTracker incomplete: {dt_sum}")
        dt_sha = _sha256_json(dt_sum)
        dt_path = str(download_tracker.db_path).replace("\\", "/")
    elif not man_shas:
        raise TrainingGateError("No download tracker or verified manifest hashes supplied")
    else:
        dt_sha = _sha256_json({"verified_manifests": man_shas})

    if ecl_ledger_index_path and not ecl_ledger_sha256:
        ecl_ledger_sha256 = compute_file_sha256(ecl_ledger_index_path)
    if sample_eligibility_report_path and not sample_eligibility_sha256:
        sample_eligibility_sha256 = compute_file_sha256(sample_eligibility_report_path)

    validated_at = datetime.now(tz=UTC).isoformat()
    draft = DatasetValidationArtifact(
        validation_schema_version=VALIDATION_ARTIFACT_SCHEMA_VERSION,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        security_master_version=security_master_version,
        security_master_sha256=security_master_sha256,
        calendar_ids=tuple(sorted(set(calendar_ids))),
        calendar_versions=tuple(sorted(set(calendar_versions))),
        canonical_manifest_paths=tuple(norm_paths),
        canonical_manifest_sha256s=man_shas,
        corporate_action_source=corporate_action_source,
        corporate_action_version=corporate_action_version,
        corporate_action_sha256=corporate_action_sha256,
        quality_report_sha256s=qr_shas,
        download_tracker_db_path=dt_path,
        download_tracker_summary_sha256=dt_sha,
        ecl_ledger_index_path=ecl_ledger_index_path.replace("\\", "/") if ecl_ledger_index_path else None,
        ecl_ledger_sha256=ecl_ledger_sha256,
        sample_eligibility_report_path=sample_eligibility_report_path.replace("\\", "/") if sample_eligibility_report_path else None,
        sample_eligibility_sha256=sample_eligibility_sha256,
        adjustment_mode=adjustment_mode,
        readiness_status=readiness_status,
        allow_declared_scope=allow_declared_scope,
        unresolved_gap_count=unresolved_gap_count,
        validated_at_utc=validated_at,
        artifact_sha256="",
    )
    art_sha = _sha256_json(draft.semantic_payload())
    art = DatasetValidationArtifact(**{**asdict(draft), "artifact_sha256": art_sha})

    if output_path is not None:
        out_p = Path(win_long_path(output_path))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(asdict(art), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return art


def load_dataset_validation_artifact(path: str) -> DatasetValidationArtifact:
    raw = json.loads(Path(win_long_path(path)).read_text(encoding="utf-8"))
    return DatasetValidationArtifact(
        validation_schema_version=str(raw["validation_schema_version"]),
        dataset_id=str(raw["dataset_id"]),
        dataset_version=str(raw["dataset_version"]),
        security_master_version=str(raw["security_master_version"]),
        security_master_sha256=str(raw["security_master_sha256"]),
        calendar_ids=tuple(raw["calendar_ids"]),
        calendar_versions=tuple(raw["calendar_versions"]),
        canonical_manifest_paths=tuple(raw["canonical_manifest_paths"]),
        canonical_manifest_sha256s=dict(raw["canonical_manifest_sha256s"]),
        corporate_action_source=str(raw["corporate_action_source"]),
        corporate_action_version=str(raw["corporate_action_version"]),
        corporate_action_sha256=str(raw["corporate_action_sha256"]),
        quality_report_sha256s=dict(raw["quality_report_sha256s"]),
        download_tracker_db_path=raw.get("download_tracker_db_path"),
        download_tracker_summary_sha256=str(raw["download_tracker_summary_sha256"]),
        ecl_ledger_index_path=raw.get("ecl_ledger_index_path"),
        ecl_ledger_sha256=str(raw["ecl_ledger_sha256"]),
        sample_eligibility_report_path=raw.get("sample_eligibility_report_path"),
        sample_eligibility_sha256=str(raw["sample_eligibility_sha256"]),
        adjustment_mode=str(raw["adjustment_mode"]),
        readiness_status=str(raw["readiness_status"]),
        allow_declared_scope=bool(raw["allow_declared_scope"]),
        unresolved_gap_count=int(raw["unresolved_gap_count"]),
        validated_at_utc=str(raw["validated_at_utc"]),
        artifact_sha256=str(raw["artifact_sha256"]),
    )


def verify_dataset_validation_artifact(
    artifact: DatasetValidationArtifact | str,
    *,
    expected_dataset_id: Optional[str] = None,
    expected_adjustment_mode: Optional[str] = None,
    expected_manifest_paths: Optional[Sequence[str]] = None,
    max_age_seconds: Optional[float] = None,
    now_utc: Optional[datetime] = None,
) -> DatasetValidationArtifact:
    """Strictly verify DatasetValidationArtifact SHA-256, manifest hashes, freshness, and readiness invariants."""
    art = load_dataset_validation_artifact(artifact) if isinstance(artifact, str) else artifact
    if not isinstance(art, DatasetValidationArtifact):
        raise TrainingGateError("Invalid DatasetValidationArtifact object")
    if art.validation_schema_version != VALIDATION_ARTIFACT_SCHEMA_VERSION:
        raise TrainingGateError(f"Unsupported validation schema {art.validation_schema_version!r}")
    if _sha256_json(art.semantic_payload()) != art.artifact_sha256:
        raise TrainingGateError("DatasetValidationArtifact SHA-256 mismatch (artifact tampered)")
    if art.readiness_status not in ("TRAINING_READY", "TRAINING_READY_WITH_EXCLUSIONS"):
        raise TrainingGateError(f"DatasetValidationArtifact readiness blocked: {art.readiness_status}")
    if art.unresolved_gap_count != 0:
        raise TrainingGateError(f"DatasetValidationArtifact has unresolved_gap_count={art.unresolved_gap_count}")
    if expected_dataset_id is not None and art.dataset_id != expected_dataset_id:
        raise TrainingGateError(f"Dataset ID mismatch: expected {expected_dataset_id!r}, got {art.dataset_id!r}")
    if expected_adjustment_mode is not None and art.adjustment_mode.upper() != expected_adjustment_mode.upper():
        raise TrainingGateError(
            f"Adjustment mode mismatch: expected {expected_adjustment_mode!r}, got {art.adjustment_mode!r}"
        )
    if not art.canonical_manifest_paths:
        raise TrainingGateError("DatasetValidationArtifact contains zero canonical manifests")

    for mp in art.canonical_manifest_paths:
        if not os.path.isfile(win_long_path(mp)):
            raise TrainingGateError(f"Referenced canonical manifest missing: {mp}")
        actual_sha = compute_file_sha256(mp)
        expected_sha = art.canonical_manifest_sha256s.get(mp)
        if not expected_sha or actual_sha != expected_sha:
            raise TrainingGateError(f"Manifest SHA-256 mismatch for {mp}: {actual_sha} != {expected_sha}")
        verify_manifest(mp)

    if expected_manifest_paths is not None:
        exp_set = {p.replace("\\", "/") for p in expected_manifest_paths}
        if not exp_set.issubset(set(art.canonical_manifest_paths)):
            raise TrainingGateError("Expected canonical manifests absent from DatasetValidationArtifact")

    if art.ecl_ledger_index_path and art.ecl_ledger_sha256:
        if not os.path.isfile(win_long_path(art.ecl_ledger_index_path)):
            raise TrainingGateError(f"ECL index missing: {art.ecl_ledger_index_path}")
        if compute_file_sha256(art.ecl_ledger_index_path) != art.ecl_ledger_sha256:
            raise TrainingGateError("ECL ledger index SHA-256 mismatch")

    if art.sample_eligibility_report_path and art.sample_eligibility_sha256:
        if not os.path.isfile(win_long_path(art.sample_eligibility_report_path)):
            raise TrainingGateError(f"Sample eligibility ledger missing: {art.sample_eligibility_report_path}")
        if compute_file_sha256(art.sample_eligibility_report_path) != art.sample_eligibility_sha256:
            raise TrainingGateError("Sample eligibility ledger SHA-256 mismatch")

    if max_age_seconds is not None:
        ref_now = (now_utc or datetime.now(tz=UTC)).astimezone(UTC)
        val_dt = datetime.fromisoformat(art.validated_at_utc).astimezone(UTC)
        age = (ref_now - val_dt).total_seconds()
        if age > max_age_seconds or age < -60.0:
            raise TrainingGateError(f"Stale DatasetValidationArtifact (age={age:.1f}s > {max_age_seconds}s)")
    return art


def _candle_is_valid(c: CanonicalCandle) -> bool:
    if c.timestamp_start_utc >= c.timestamp_end_utc:
        return False
    if c.timestamp_start_utc.tzinfo is None or c.timestamp_end_utc.tzinfo is None:
        return False
    if not (c.open.is_finite() and c.high.is_finite() and c.low.is_finite() and c.close.is_finite()):
        return False
    if c.low <= Decimal("0") or c.high < max(c.open, c.close, c.low) or c.low > min(c.open, c.close, c.high):
        return False
    if c.volume < 0:
        return False
    return True


def _overlaps_sorted_intervals(w0: datetime, w1: datetime, sorted_intervals: Sequence[Tuple[datetime, datetime]], ends_prefix_max: Optional[Sequence[datetime]] = None) -> bool:
    """Fast overlap check against start-sorted [start, end) intervals."""
    if not sorted_intervals:
        return False
    # Linear fallback only for small lists; bisect upper bound for larger lists
    n = len(sorted_intervals)
    if n <= 32:
        for a, b in sorted_intervals:
            if a >= w1:
                break
            if b > w0:
                return True
        return False
    starts = [x[0] for x in sorted_intervals]
    hi = bisect.bisect_left(starts, w1)
    for k in range(hi - 1, -1, -1):
        a, b = sorted_intervals[k]
        if b > w0:
            return True
        # Optimization if max gap width is <= 24h
        if (w0 - a).total_seconds() > 86400:
            break
    return False


def validate_training_readiness(
    candles_5m: Sequence[CanonicalCandle],
    *,
    security: SecurityMasterRecord,
    calendar: USEquityCalendarAdapter,
    candles_15m: Sequence[CanonicalCandle] = (),
    candles_1h: Sequence[CanonicalCandle] = (),
    provider_gap_windows: Sequence[Tuple[datetime, datetime]] = (),
    verified_halt_windows: Sequence[Tuple[datetime, datetime]] = (),
    unresolved_gap_windows: Sequence[Tuple[datetime, datetime]] = (),
    unresolved_corporate_action_dates: Sequence[datetime] = (),
    expected_adjustment_mode: str = "RAW",
    point_in_time_mode: bool = True,
    lookback_window: timedelta = timedelta(hours=1),
    label_horizon: timedelta = timedelta(minutes=15),
    validation_artifact: Optional[DatasetValidationArtifact | str] = None,
    canonical_manifest_paths: Sequence[str] = (),
    unsafe_diagnostic_mode: bool = False,
    allow_declared_scope_lifecycle: bool = False,
    require_context_timeframes: bool = True,
    max_as_of_utc: Optional[datetime] = None,
    max_artifact_age_seconds: Optional[float] = None,
) -> TrainingReadinessReport:
    """Mandatory per-sample gate requiring cryptographic dataset validation proof (no boolean bypass)."""
    verified_art: Optional[DatasetValidationArtifact] = None
    artifact_verified = False

    if validation_artifact is not None:
        verified_art = verify_dataset_validation_artifact(
            validation_artifact,
            expected_adjustment_mode=expected_adjustment_mode,
            expected_manifest_paths=canonical_manifest_paths or None,
            max_age_seconds=max_artifact_age_seconds,
        )
        artifact_verified = True
    elif canonical_manifest_paths:
        for mp in canonical_manifest_paths:
            verify_manifest(mp)
        artifact_verified = True
    elif not unsafe_diagnostic_mode:
        raise TrainingGateError(
            "validate_training_readiness requires verified validation_artifact or verified canonical_manifest_paths "
            "(boolean bypass forbidden)"
        )

    ordered_5m = sorted(candles_5m, key=lambda c: c.timestamp_start_utc)
    ordered_15m = sorted(candles_15m, key=lambda c: c.timestamp_start_utc)
    ordered_1h = sorted(candles_1h, key=lambda c: c.timestamp_start_utc)

    # Pre-check cross-symbol/cross-exchange contamination on context timeframes cleanly in O(N)
    bad_ctx_cross_all = any(
        x.instrument_id != security.instrument_id or x.exchange != security.exchange_mic
        for x in list(ordered_15m) + list(ordered_1h)
    )
    # Build per-session closed end timestamps for O(log N) MTF check
    ends_15_by_sess: Dict[str, List[datetime]] = {}
    for x in ordered_15m:
        if x.instrument_id == security.instrument_id:
            ends_15_by_sess.setdefault(x.trading_session, []).append(x.timestamp_end_utc.astimezone(UTC))
    ends_1h_by_sess: Dict[str, List[datetime]] = {}
    for x in ordered_1h:
        if x.instrument_id == security.instrument_id:
            ends_1h_by_sess.setdefault(x.trading_session, []).append(x.timestamp_end_utc.astimezone(UTC))
    for v in ends_15_by_sess.values():
        v.sort()
    for v in ends_1h_by_sess.values():
        v.sort()

    pg_sorted = sorted(provider_gap_windows, key=lambda x: x[0])
    vh_sorted = sorted(verified_halt_windows, key=lambda x: x[0])
    ug_sorted = sorted(unresolved_gap_windows, key=lambda x: x[0])
    ca_unres_utc = [d.astimezone(UTC) for d in unresolved_corporate_action_dates]

    reason_counts: Counter[str] = Counter()
    records: List[SampleEligibilityRecord] = []
    eligible_as_ofs: List[datetime] = []
    cal_day_cache: Dict[Any, Tuple[bool, Optional[Tuple[datetime, datetime]]]] = {}

    eligible_cnt = 0
    excluded_cnt = 0
    blocked_cnt = 0

    for idx, c in enumerate(ordered_5m):
        as_of = c.timestamp_end_utc.astimezone(UTC)
        t_start = c.timestamp_start_utc.astimezone(UTC)
        w0 = t_start - lookback_window
        w1 = as_of + label_horizon
        reasons: List[str] = []
        is_blocked = False

        if c.instrument_id != security.instrument_id or c.exchange != security.exchange_mic or not _candle_is_valid(c):
            is_blocked = True
            reasons.append(SampleRejectionReason.INVALID_SOURCE_BAR.value)

        if max_as_of_utc is not None and as_of > max_as_of_utc.astimezone(UTC):
            is_blocked = True
            reasons.append(SampleRejectionReason.FEATURE_LEAKAGE_RISK.value)

        yr = c.trading_date.year
        if c.trading_date not in cal_day_cache:
            if yr in calendar.inner.verified_years and calendar.is_trading_day(c.trading_date, require_verified=True):
                cal_day_cache[c.trading_date] = (True, calendar.inner.session_bounds(c.trading_date, require_verified=True))
            else:
                cal_day_cache[c.trading_date] = (False, None)
        day_ok, _bounds = cal_day_cache[c.trading_date]
        if not day_ok:
            is_blocked = True
            reasons.append(SampleRejectionReason.UNVERIFIED_CALENDAR.value)
        else:
            exp_sess = calendar.inner.classify_session(t_start)
            if exp_sess != c.trading_session or c.trading_session == "CLOSED":
                is_blocked = True
                reasons.append(SampleRejectionReason.UNVERIFIED_CALENDAR.value)

        if t_start < security.listing_effective_utc or (
            security.delisting_effective_utc is not None and as_of > security.delisting_effective_utc
        ):
            is_blocked = True
            reasons.append(SampleRejectionReason.INSTRUMENT_LIFECYCLE_UNVERIFIED.value)
        elif not security.source_verified and not allow_declared_scope_lifecycle:
            is_blocked = True
            reasons.append(SampleRejectionReason.INSTRUMENT_LIFECYCLE_UNVERIFIED.value)

        if c.adjustment_mode.upper() != expected_adjustment_mode.upper():
            is_blocked = True
            reasons.append(SampleRejectionReason.UNRESOLVED_CORPORATE_ACTION.value)
        if not point_in_time_mode and c.adjustment_mode.upper() != AdjustmentMode.RAW.value:
            is_blocked = True
            reasons.append(SampleRejectionReason.FEATURE_LEAKAGE_RISK.value)
        for ca_dt in ca_unres_utc:
            if abs((as_of - ca_dt).total_seconds()) <= 86400:
                is_blocked = True
                reasons.append(SampleRejectionReason.UNRESOLVED_CORPORATE_ACTION.value)
                break

        if require_context_timeframes:
            if bad_ctx_cross_all:
                is_blocked = True
                reasons.append(SampleRejectionReason.FEATURE_LEAKAGE_RISK.value)
            else:
                s15 = ends_15_by_sess.get(c.trading_session, ())
                s1h = ends_1h_by_sess.get(c.trading_session, ())
                has_15 = bool(s15 and bisect.bisect_right(s15, as_of) > 0)
                has_1h = bool(s1h and bisect.bisect_right(s1h, as_of) > 0)
                if not (has_15 and has_1h):
                    reasons.append(SampleRejectionReason.MISSING_REQUIRED_CONTEXT.value)

        if _overlaps_sorted_intervals(w0, w1, ug_sorted):
            is_blocked = True
            reasons.append(SampleRejectionReason.UNRESOLVED_GAP_IN_WINDOW.value)
        if _overlaps_sorted_intervals(w0, w1, pg_sorted):
            reasons.append(SampleRejectionReason.PROVIDER_DATA_GAP_WINDOW.value)
        if _overlaps_sorted_intervals(w0, w1, vh_sorted):
            reasons.append(SampleRejectionReason.VERIFIED_HALT_WINDOW.value)

        dedup_reasons = tuple(dict.fromkeys(reasons))
        if is_blocked:
            elig = SampleEligibility.BLOCKED
            blocked_cnt += 1
        elif dedup_reasons:
            elig = SampleEligibility.EXCLUDED
            excluded_cnt += 1
        else:
            elig = SampleEligibility.ELIGIBLE
            eligible_cnt += 1
            eligible_as_ofs.append(as_of)

        for rname in dedup_reasons:
            reason_counts[rname] += 1

        records.append(
            SampleEligibilityRecord(
                instrument_id=c.instrument_id,
                symbol=security.current_ticker,
                as_of_utc=as_of.isoformat(),
                candle_start_utc=t_start.isoformat(),
                trading_date=c.trading_date.isoformat(),
                trading_session=c.trading_session,
                eligibility=elig,
                reasons=dedup_reasons,
                adjustment_mode=c.adjustment_mode,
                calendar_version=c.calendar_version,
            )
        )

    total = len(ordered_5m)
    if blocked_cnt > 0 or eligible_cnt == 0:
        status = "TRAINING_BLOCKED"
        gate_passed = False
    elif unsafe_diagnostic_mode and not artifact_verified:
        status = "UNSAFE_DIAGNOSTIC_ONLY"
        gate_passed = False
    elif excluded_cnt > 0:
        status = "TRAINING_READY_WITH_EXCLUSIONS"
        gate_passed = True
    else:
        status = "TRAINING_READY"
        gate_passed = True

    usable_pct = round((eligible_cnt / total) * 100.0, 4) if total else 0.0
    sha = _sha256_json(
        {
            "instrument_id": security.instrument_id,
            "status": status,
            "artifact_verified": artifact_verified,
            "candidate": total,
            "eligible": eligible_cnt,
            "excluded": excluded_cnt,
            "blocked": blocked_cnt,
            "reasons": dict(sorted(reason_counts.items())),
        }
    )
    return TrainingReadinessReport(
        gate_version="training-gate-v2.0.0",
        generated_at_utc=datetime.now(tz=UTC).isoformat(),
        dataset_validated=artifact_verified,
        artifact_verified=artifact_verified,
        readiness_status=status,
        gate_passed=gate_passed,
        candidate_samples=total,
        eligible_samples=eligible_cnt,
        excluded_samples=excluded_cnt,
        blocked_samples=blocked_cnt,
        usable_coverage_pct=usable_pct,
        exclusion_reason_counts=dict(sorted(reason_counts.items())),
        eligible_as_of_timestamps=tuple(eligible_as_ofs),
        records=tuple(records),
        report_sha256=sha,
        validation_artifact_sha256=verified_art.artifact_sha256 if verified_art else None,
        unsafe_diagnostic_mode=unsafe_diagnostic_mode and not artifact_verified,
    )


def evaluate_chunk_samples_with_ecl(
    *,
    candles_5m: Sequence[CanonicalCandle],
    candles_15m: Sequence[CanonicalCandle],
    candles_1h: Sequence[CanonicalCandle],
    security: SecurityMasterRecord,
    calendar: USEquityCalendarAdapter,
    provider_gap_windows: Sequence[Tuple[datetime, datetime]],
    verified_halt_windows: Sequence[Tuple[datetime, datetime]],
    unresolved_gap_windows: Sequence[Tuple[datetime, datetime]],
    canonical_manifest_paths: Sequence[str],
    allow_declared_scope_lifecycle: bool = True,
) -> TrainingReadinessReport:
    """Evaluate actual per-sample eligibility over regular-session candles of a verified chunk (zero heuristics)."""
    reg_5m = [c for c in candles_5m if c.trading_session == "REGULAR"]
    reg_15m = [c for c in candles_15m if c.trading_session == "REGULAR"]
    reg_1h = [c for c in candles_1h if c.trading_session == "REGULAR"]
    return validate_training_readiness(
        reg_5m,
        security=security,
        calendar=calendar,
        candles_15m=reg_15m,
        candles_1h=reg_1h,
        provider_gap_windows=provider_gap_windows,
        verified_halt_windows=verified_halt_windows,
        unresolved_gap_windows=unresolved_gap_windows,
        canonical_manifest_paths=canonical_manifest_paths,
        allow_declared_scope_lifecycle=allow_declared_scope_lifecycle,
        require_context_timeframes=True,
    )
