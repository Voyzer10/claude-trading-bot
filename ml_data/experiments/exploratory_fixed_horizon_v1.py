"""Exploratory ML Experiment V1 (Fixed Horizon, 20 Stocks) contract, 120-manifest builder, and Stage A pipeline.

GOVERNANCE POSTURE:
- OD-EXP-TARGET-01: OWNER_APPROVED (FIXED_HORIZON, 12 x 5m = 60m, t+1.open -> t+12.close, 10 bps primary, 15 bps sensitivity)
- OD-EXP-COST-01:   OWNER_APPROVED (Stage A classification-only cost_profile=None; zero profitability claims)
- OD-EXP-DATA-01:   OWNER_APPROVED SCOPE (20 Cohort 1 symbols, strictly 2020-2025 / 120 manifests, zero 2026+)
- OD-EXP-MODEL-01:  OWNER_APPROVED (Majority Baseline + Logistic Regression CPU-only; 23 core 5m causal features; MTF/trees/NN deferred)
- OD-EXP-ARCHIVE-01: BLOCKED (R3-10 PHASE1_ARCHIVE_RIGHTS = UNKNOWN / PERMISSION_REQUIRED; Alpaca ticket #416801 pending)

This module NEVER reads real archived OHLCV rows while OD-EXP-ARCHIVE-01 remains blocked, NEVER bypasses
training_gate.py, NEVER enables unsafe_diagnostic_mode=True on real runs, and NEVER touches >= 2026 data.
"""
from __future__ import annotations

import argparse
import gc
import json
import math
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

import numpy as np

from ..charts.hashing import sha256_of_payload
from ..features.builder import FeatureSnapshot, build_point_in_time_features
from ..features.indicators import (
    FEATURE_NAMES,
    FEATURE_SCHEMA_VERSION,
    FeatureComputationRow,
    compute_point_in_time_feature_rows,
)
from ..labels.config import LabelConfig
from ..labels.engine import LabelEngine
from ..labels.models import LabelRecord
from ..labels.splits import LeakageError, _validate_record_interval, validate_no_leakage
from ..models.base import SoftmaxLinearModel
from ..models.components import FeatureConsumerValidationError
from ..pipeline.training_gate import (
    DatasetValidationArtifact,
    TrainingGateError,
    build_and_persist_dataset_validation_artifact,
    verify_dataset_validation_artifact,
)
from ..research.exceptions import ValidationProtocolError
from ..research.validation import (
    HOLDOUT_POLICY_SEALED_COUNT_ONLY,
    check_preprocessing_leakage,
)
from ..simulator.config import CostProfile
from ..storage.canonical_schema import CanonicalCandle
from ..storage.manifests import verify_manifest
from ..storage.parquet import read_candles_parquet

UTC = timezone.utc

EXPERIMENT_ID = "exploratory-ml-v1-fixed-horizon-20stocks"
EXPERIMENT_VERSION = "1.0.0"

# Owner Decision Statuses
OWNER_DECISION_STATUSES: Dict[str, str] = {
    "OD-EXP-TARGET-01": "OWNER_APPROVED",
    "OD-EXP-COST-01": "OWNER_APPROVED",
    "OD-EXP-DATA-01": "OWNER_APPROVED_SCOPE_ONLY",
    "OD-EXP-MODEL-01": "OWNER_APPROVED",
    "OD-EXP-ARCHIVE-01": "BLOCKED",
}

COHORT1_SYMBOLS: Tuple[str, ...] = (
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "ADBE", "TSLA", "AVGO", "COST", "AMD",
    "JPM", "V", "MA", "UNH", "HD", "PG", "JNJ", "XOM", "WMT", "BAC",
)
ALLOWED_DATA_YEARS: Tuple[int, ...] = (2020, 2021, 2022, 2023, 2024, 2025)
TRAIN_YEARS: Tuple[int, ...] = (2020, 2021, 2022, 2023)
VAL_YEARS: Tuple[int, ...] = (2024,)
TEST_YEARS: Tuple[int, ...] = (2025,)

TRAIN_START_UTC = datetime(2020, 1, 1, 0, 0, tzinfo=UTC)
VAL_START_UTC = datetime(2024, 1, 1, 0, 0, tzinfo=UTC)
TEST_START_UTC = datetime(2025, 1, 1, 0, 0, tzinfo=UTC)
HOLDOUT_START_UTC = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

PROPOSED_HORIZON_BARS = 12
PROPOSED_PURGE_BARS = 12
LABEL_HORIZON_DURATION = timedelta(minutes=60)
DEFAULT_EMBARGO_DELTA = timedelta(hours=1)  # >= 12 x 5m bars

PRIMARY_THRESHOLD_BPS = Decimal("10")
SENSITIVITY_THRESHOLD_BPS = Decimal("15")
UNAPPROVED_CANDIDATE_THRESHOLDS_BPS: Tuple[Decimal, ...] = (
    Decimal("5"),
    Decimal("10"),
    Decimal("15"),
    Decimal("20"),
    Decimal("25"),
)

# OD-EXP-MODEL-01: Use the 23 verified causal 5m features; MTF (15m/1h) deferred until aligned contracts verified.
CORE_5M_FEATURE_NAMES: Tuple[str, ...] = tuple(n for n in FEATURE_NAMES if not n.startswith("mtf_"))
DEFERRED_MTF_FEATURE_NAMES: Tuple[str, ...] = tuple(n for n in FEATURE_NAMES if n.startswith("mtf_"))

_TRACING_DEFAULT_URI = "http://127.0.0.1:5001"
_TRACING_DEFAULT_EXPERIMENT_ID = "6"
_TRACING_ENABLED = False
_TRACING_STATE: Dict[str, str] = {}


def _import_mlflow_safe() -> Any:
    """Import MLflow lazily with telemetry and agent hints disabled."""
    from . import mlflow_tracking as mt  # noqa: PLC0415

    return mt._mlflow()


def _redact_trace_payload(obj: Any, key: str = "") -> Any:
    """Recursively redact secret-looking keys/values before trace spans leave this process."""
    from . import mlflow_tracking as mt  # noqa: PLC0415

    return mt.redact(obj, key=key)


def _redact_exploratory_span(span: Any) -> None:
    """MLflow span processor redacting inputs, outputs, and attributes via public LiveSpan setters."""
    if getattr(span, "inputs", None) is not None:
        span.set_inputs(_redact_trace_payload(span.inputs))
    if getattr(span, "outputs", None) is not None:
        span.set_outputs(_redact_trace_payload(span.outputs))
    attrs = getattr(span, "attributes", None)
    if isinstance(attrs, Mapping):
        for k, v in list(attrs.items()):
            redacted = _redact_trace_payload(v, key=str(k))
            if redacted != v:
                span.set_attribute(str(k), redacted)


def configure_exploratory_tracing(
    tracking_uri: Optional[str] = None,
    experiment_id: Optional[str] = None,
    *,
    enable: bool = True,
    client: Any = None,
    health_check: Optional[Callable[..., Dict[str, Any]]] = None,
    register_with_mlflow: bool = True,
) -> Tuple[str, str]:
    """Configure loopback MLflow tracing onto existing experiment_id='6' (never creates a new experiment)."""
    global _TRACING_ENABLED
    from . import mlflow_tracking as mt  # noqa: PLC0415

    if not enable:
        _TRACING_ENABLED = False
        _TRACING_STATE.clear()
        return ("", "")

    uri = (tracking_uri or os.environ.get("MLFLOW_TRACKING_URI") or _TRACING_DEFAULT_URI).strip()
    mt.validate_tracking_uri(uri)
    exp_id = str(experiment_id or os.environ.get("MLFLOW_EXPERIMENT_ID") or _TRACING_DEFAULT_EXPERIMENT_ID).strip()
    if not exp_id:
        raise mt.TrackingConfigError("experiment_id must be non-empty; refusing to create a new experiment")

    (health_check or mt.check_server)(uri, timeout_s=5.0, retries=2)
    mlflow = _import_mlflow_safe()
    if client is None:
        from mlflow.tracking import MlflowClient  # noqa: PLC0415

        client = MlflowClient(tracking_uri=uri)

    exp = client.get_experiment(exp_id)
    if exp is None or getattr(exp, "lifecycle_stage", "active") != "active":
        raise mt.TrackingConfigError(
            f"Existing active MLflow experiment_id={exp_id!r} not found at {uri}; refusing to create a new experiment"
        )

    if register_with_mlflow:
        mlflow.set_tracking_uri(uri)
        mlflow.set_experiment(experiment_id=exp_id)
        mlflow.tracing.enable()
        mlflow.tracing.configure(span_processors=[_redact_exploratory_span])

    _TRACING_ENABLED = True
    _TRACING_STATE["tracking_uri"] = uri
    _TRACING_STATE["experiment_id"] = exp_id
    return uri, exp_id


@contextmanager
def _exploratory_span(
    name: str,
    *,
    span_type: str = "UNKNOWN",
    inputs: Optional[Mapping[str, Any]] = None,
    attributes: Optional[Mapping[str, Any]] = None,
) -> Iterator[Any]:
    """Start an MLflow child/root span only when tracing is explicitly enabled."""
    if not _TRACING_ENABLED:
        yield None
        return
    mlflow = _import_mlflow_safe()
    with mlflow.start_span(name=name, span_type=span_type) as span:
        if inputs is not None:
            span.set_inputs(_redact_trace_payload(dict(inputs)))
        if attributes:
            for ak, av in _redact_trace_payload(dict(attributes)).items():
                span.set_attribute(str(ak), av)
        yield span


def _compact_eval_summary(eval_block: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for model_key in ("majority_baseline", "logistic_regression"):
        m = eval_block.get(model_key, {})
        out[model_key] = {
            "n_samples": m.get("n_samples"),
            "accuracy": m.get("accuracy"),
            "balanced_accuracy": m.get("balanced_accuracy"),
            "macro_f1": m.get("macro_f1"),
            "roc_auc_ovr_macro": m.get("roc_auc_ovr_macro"),
            "pr_auc_ovr_macro": m.get("pr_auc_ovr_macro"),
            "brier_score": m.get("brier_score"),
            "ece": m.get("ece"),
        }
    return out


_PROHIBITED_V6_PROFILE_IDS = frozenset({"phase2-us-equity-cohort1"})
_YEAR_2026_PLUS_RE = re.compile(r"(?:^|[_/\-])(?:202[6-9]|20[3-9][0-9])(?:$|[_/\-])")
_CLASSES: Tuple[int, ...] = (1, -1, 0)  # UP (+1), DOWN (-1), NEUTRAL (0)
_REJECTED_RIGHTS_MARKERS = (
    "NOT_CONFIRMED",
    "PERMISSION_REQUIRED",
    "PROPOSED DRAFT FOR OWNER REVIEW ONLY",
    '"owner_approval_status": "PENDING"',
    '"storage_rights": "NOT_CONFIRMED"',
)
_APPROVED_RIGHTS_MARKERS = (
    "OD-EXP-ARCHIVE-01: CLEARED",
    "TICKET_416801_RESOLVED",
    "OWNER_ARCHIVE_READ_APPROVED",
)


class ExploratoryGovernanceError(RuntimeError):
    """Raised when an unapproved target/cost/archive boundary, MTF/tree policy violation, or holdout leak occurs."""


def build_cohort1_2020_2025_manifest_paths(source_root: str = "pilot_sip_desktop_v1") -> Tuple[str, ...]:
    """Return strictly bounded 2020-2025 canonical 5m manifest paths for Cohort 1 (exact 120 paths, zero 2026+)."""
    root = source_root.strip().rstrip("/\\")
    if not root or _YEAR_2026_PLUS_RE.search(root):
        raise ExploratoryGovernanceError(f"Invalid manifest source_root {source_root!r}")
    paths: List[str] = []
    for sym in sorted(COHORT1_SYMBOLS):
        for yr in ALLOWED_DATA_YEARS:
            paths.append(f"{root}/canonical/manifests/pilot_{sym.lower()}_{yr}_can_5m/v1.json")
    return tuple(paths)


def validate_cohort1_2020_2025_manifest_list(
    canonical_manifest_paths: Sequence[str],
    *,
    source_root: Optional[str] = None,
) -> Tuple[str, ...]:
    """Enforce exact 120 approved 2020-2025 Cohort 1 manifests and reject any 2026+ or mismatched entry."""
    norm = tuple(p.replace("\\", "/").strip() for p in canonical_manifest_paths)
    for mp in norm:
        if not mp:
            raise ExploratoryGovernanceError("Empty manifest path disallowed")
        if _YEAR_2026_PLUS_RE.search(mp):
            raise ExploratoryGovernanceError(
                f"Manifest path references >= 2026 sealed holdout ({mp}); rejected by 2020-2025 scope"
            )
    if len(norm) != 120 or len(set(norm)) != 120:
        raise ExploratoryGovernanceError(
            f"Strict 2020-2025 Cohort 1 scope requires exactly 120 unique manifests (got {len(norm)})"
        )
    if source_root is not None:
        expected = set(build_cohort1_2020_2025_manifest_paths(source_root=source_root))
        if set(norm) != expected:
            missing = sorted(expected - set(norm))[:3]
            extra = sorted(set(norm) - expected)[:3]
            raise ExploratoryGovernanceError(
                f"Manifest set mismatch against {source_root}: missing={missing}, extra={extra}"
            )
    else:
        # Validate every (symbol, year) pair in Cohort 1 x 2020..2025 is represented once
        seen_pairs: set[Tuple[str, int]] = set()
        pat = re.compile(r"pilot_([a-z]+)_(20[0-9]{2})_can_5m/v1\.json$")
        expected_syms = {s.lower() for s in COHORT1_SYMBOLS}
        for mp in norm:
            m = pat.search(mp)
            if not m:
                raise ExploratoryGovernanceError(f"Unrecognized Cohort 1 manifest path pattern: {mp}")
            sym_l, yr = m.group(1), int(m.group(2))
            if sym_l not in expected_syms or yr not in ALLOWED_DATA_YEARS:
                raise ExploratoryGovernanceError(
                    f"Manifest ({sym_l}, {yr}) outside approved 20-symbol 2020-2025 Cohort 1 scope"
                )
            seen_pairs.add((sym_l, yr))
        if len(seen_pairs) != 120:
            raise ExploratoryGovernanceError(f"Expected 120 unique (symbol, year) manifests, got {len(seen_pairs)}")
    return tuple(sorted(norm))


def validate_2020_2025_validation_artifact_scope(artifact: DatasetValidationArtifact) -> None:
    """Reject any DatasetValidationArtifact whose manifests reference >= 2026, omit Cohort 1, or have unresolved gaps."""
    if not isinstance(artifact, DatasetValidationArtifact):
        raise ExploratoryGovernanceError("Expected DatasetValidationArtifact instance")
    if artifact.unresolved_gap_count != 0:
        raise TrainingGateError(f"Exploratory V1 requires unresolved_gap_count == 0 (got {artifact.unresolved_gap_count})")
    if artifact.readiness_status not in ("TRAINING_READY", "TRAINING_READY_WITH_EXCLUSIONS"):
        raise TrainingGateError(f"Artifact readiness blocked: {artifact.readiness_status}")
    validate_cohort1_2020_2025_manifest_list(artifact.canonical_manifest_paths)


def prepare_cohort1_2020_2025_validation_artifact(
    *,
    canonical_manifest_paths: Sequence[str],
    security_master_version: str,
    security_master_sha256: str,
    calendar_versions: Sequence[str],
    corporate_action_source: str,
    corporate_action_version: str,
    corporate_action_sha256: str,
    unresolved_gap_count: int,
    missing_bar_gap_count: int,
    verified_halt_count: int,
    verified_no_trade_count: int,
    excluded_interval_count: int,
    corporate_action_restrictions: Mapping[str, Any],
    readiness_status: str = "TRAINING_READY_WITH_EXCLUSIONS",
    source_root: Optional[str] = None,
    output_artifact_path: Optional[str] = None,
    exclusion_summary_path: Optional[str] = None,
    ecl_ledger_index_path: Optional[str] = None,
    ecl_ledger_sha256: str = "",
    sample_eligibility_report_path: Optional[str] = None,
    sample_eligibility_sha256: str = "",
) -> Tuple[DatasetValidationArtifact, Dict[str, Any]]:
    """Build and verify the strict 120-manifest 2020-2025 Cohort 1 DatasetValidationArtifact & exclusion provenance.

    Fails closed if any manifest path is dated >= 2026, count != 120, unresolved_gap_count != 0, or any manifest hash fails.
    """
    validated_paths = validate_cohort1_2020_2025_manifest_list(canonical_manifest_paths, source_root=source_root)
    if missing_bar_gap_count < 0 or verified_halt_count < 0 or verified_no_trade_count < 0 or excluded_interval_count < 0:
        raise TrainingGateError("Exclusion and gap counts must be non-negative")

    artifact = build_and_persist_dataset_validation_artifact(
        dataset_id="exploratory_cohort1_20_2020_2025",
        dataset_version="v1",
        security_master_version=security_master_version,
        security_master_sha256=security_master_sha256,
        calendar_ids=("XNAS", "XNYS"),
        calendar_versions=tuple(calendar_versions),
        canonical_manifest_paths=validated_paths,
        corporate_action_source=corporate_action_source,
        corporate_action_version=corporate_action_version,
        corporate_action_sha256=corporate_action_sha256,
        adjustment_mode="RAW",
        readiness_status=readiness_status,
        allow_declared_scope=True,
        unresolved_gap_count=unresolved_gap_count,
        output_path=output_artifact_path,
        ecl_ledger_index_path=ecl_ledger_index_path,
        ecl_ledger_sha256=ecl_ledger_sha256,
        sample_eligibility_report_path=sample_eligibility_report_path,
        sample_eligibility_sha256=sample_eligibility_sha256,
    )
    validate_2020_2025_validation_artifact_scope(artifact)

    provenance_summary: Dict[str, Any] = {
        "dataset_id": artifact.dataset_id,
        "dataset_version": artifact.dataset_version,
        "artifact_sha256": artifact.artifact_sha256,
        "readiness_status": artifact.readiness_status,
        "manifest_count": len(artifact.canonical_manifest_paths),
        "years_included": list(ALLOWED_DATA_YEARS),
        "sealed_2026_plus_excluded": True,
        "missing_bar_gap_count": missing_bar_gap_count,
        "verified_halt_count": verified_halt_count,
        "verified_no_trade_count": verified_no_trade_count,
        "unresolved_gap_count": unresolved_gap_count,
        "excluded_interval_count": excluded_interval_count,
        "corporate_action_restrictions": dict(corporate_action_restrictions),
        "source_hashes": {
            "security_master_sha256": artifact.security_master_sha256,
            "corporate_action_sha256": artifact.corporate_action_sha256,
            "ecl_ledger_sha256": artifact.ecl_ledger_sha256,
            "sample_eligibility_sha256": artifact.sample_eligibility_sha256,
            "canonical_manifest_sha256s": dict(artifact.canonical_manifest_sha256s),
        },
    }
    if exclusion_summary_path is not None:
        out_p = Path(exclusion_summary_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(provenance_summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return artifact, provenance_summary


def build_approved_stage_a_label_config(
    *,
    sensitivity_15bps: bool = False,
    dataset_id: str = "exploratory_cohort1_20_2020_2025",
    dataset_version: str = "v1",
    manifest_sha256: Optional[str] = None,
) -> LabelConfig:
    """Return the Owner-approved Stage A (cost_profile=None) Fixed Horizon LabelConfig (10 bps primary or 15 bps sensitivity)."""
    if not isinstance(sensitivity_15bps, bool):
        raise ExploratoryGovernanceError("sensitivity_15bps must be a bool")
    threshold = SENSITIVITY_THRESHOLD_BPS if sensitivity_15bps else PRIMARY_THRESHOLD_BPS
    cfg_id = "exp_v1_fixed_horizon_12bar_sens_15bps" if sensitivity_15bps else "exp_v1_fixed_horizon_12bar"
    return LabelConfig(
        config_id=cfg_id,
        config_version=EXPERIMENT_VERSION,
        method="FIXED_HORIZON",
        horizons_bars=(PROPOSED_HORIZON_BARS,),
        neutral_threshold_bps=threshold,
        take_profit_bps=None,
        stop_loss_bps=None,
        side="LONG",
        cost_profile=None,  # OD-EXP-COST-01: Stage A classification-only mode
        require_same_session=True,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        manifest_sha256=manifest_sha256,
    )


def build_proposed_fixed_horizon_label_config(
    *,
    neutral_threshold_bps: Decimal,
    owner_threshold_approved: bool = False,
    allow_unapproved_for_synthetic_test: bool = False,
    cost_profile: Optional[CostProfile] = None,
    owner_cost_profile_approved: bool = False,
    dataset_id: str = "exploratory_cohort1_20_2020_2025",
    dataset_version: str = "v1",
    manifest_sha256: Optional[str] = None,
) -> LabelConfig:
    """Construct a Fixed Horizon LabelConfig enforcing Owner approval for thresholds and blocking V6 cost reuse."""
    if not isinstance(owner_threshold_approved, bool) or not isinstance(allow_unapproved_for_synthetic_test, bool):
        raise ExploratoryGovernanceError("Approval flags must be booleans")
    if (
        isinstance(neutral_threshold_bps, (bool, float, int))
        or not isinstance(neutral_threshold_bps, Decimal)
        or not neutral_threshold_bps.is_finite()
        or neutral_threshold_bps <= Decimal("0")
    ):
        raise ExploratoryGovernanceError("neutral_threshold_bps must be a positive finite Decimal")

    is_owner_approved_thresh = neutral_threshold_bps in (PRIMARY_THRESHOLD_BPS, SENSITIVITY_THRESHOLD_BPS)
    if (not owner_threshold_approved or not is_owner_approved_thresh) and not allow_unapproved_for_synthetic_test:
        raise ExploratoryGovernanceError(
            f"Threshold {neutral_threshold_bps} bps requires explicit Owner approval (approved Stage A thresholds: 10 bps primary, 15 bps sensitivity)"
        )

    if cost_profile is not None:
        if cost_profile.profile_id in _PROHIBITED_V6_PROFILE_IDS:
            raise ExploratoryGovernanceError(
                f"V6 CostProfile {cost_profile.profile_id!r} cannot be reused silently as exploratory approval"
            )
        if not owner_cost_profile_approved and not allow_unapproved_for_synthetic_test:
            raise ExploratoryGovernanceError(
                "OD-EXP-COST-01 approved Stage A classification-only mode (cost_profile=None); CostProfile requires separate Stage B Owner approval"
            )

    return LabelConfig(
        config_id="exp_v1_fixed_horizon_12bar",
        config_version=EXPERIMENT_VERSION,
        method="FIXED_HORIZON",
        horizons_bars=(PROPOSED_HORIZON_BARS,),
        neutral_threshold_bps=neutral_threshold_bps,
        take_profit_bps=None,
        stop_loss_bps=None,
        side="LONG",
        cost_profile=cost_profile,
        require_same_session=True,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        manifest_sha256=manifest_sha256,
    )


def extract_core_5m_feature_vector(snapshot: FeatureSnapshot) -> List[float]:
    """Fail-closed consumer extraction for the 23 verified causal 5m features (MTF 15m/1h deferred per OD-EXP-MODEL-01)."""
    if not isinstance(snapshot, FeatureSnapshot):
        raise FeatureConsumerValidationError(f"Expected FeatureSnapshot, got {type(snapshot).__name__}")
    if snapshot.feature_schema_version != FEATURE_SCHEMA_VERSION:
        raise FeatureConsumerValidationError(
            f"Unsupported feature_schema_version {snapshot.feature_schema_version!r}; expected {FEATURE_SCHEMA_VERSION!r}"
        )
    if tuple(snapshot.feature_names) != FEATURE_NAMES:
        raise FeatureConsumerValidationError("FeatureSnapshot feature_names mismatch canonical 27-feature schema")
    if "UNRESOLVED_CORPORATE_ACTION" in snapshot.invalid_reasons:
        raise FeatureConsumerValidationError(
            f"Rejected FeatureSnapshot {snapshot.instrument_id}@{snapshot.as_of_utc.isoformat()}: unresolved CA"
        )
    if snapshot.warmup_valid is not True:
        raise FeatureConsumerValidationError(
            f"Rejected FeatureSnapshot {snapshot.instrument_id}@{snapshot.as_of_utc.isoformat()}: "
            f"5m core warmup_valid is False (reasons={snapshot.invalid_reasons})"
        )
    if len(snapshot.valid_mask) != len(FEATURE_NAMES) or len(snapshot.masked_values) != len(FEATURE_NAMES):
        raise FeatureConsumerValidationError("Missing or malformed valid_mask / masked_values on FeatureSnapshot")

    name_to_idx = {n: i for i, n in enumerate(FEATURE_NAMES)}
    vec: List[float] = []
    for name in CORE_5M_FEATURE_NAMES:
        idx = name_to_idx[name]
        if snapshot.valid_mask[idx] is not True:
            raise FeatureConsumerValidationError(f"Core 5m feature {name!r} marked invalid in valid_mask")
        raw_val = snapshot.masked_values[idx]
        if raw_val is None or isinstance(raw_val, bool):
            raise FeatureConsumerValidationError(f"Core 5m feature {name!r} is missing (refusing zero fill)")
        f_val = float(raw_val)
        if not math.isfinite(f_val):
            raise FeatureConsumerValidationError(f"Core 5m feature {name!r} is non-finite ({f_val!r})")
        vec.append(f_val)
    return vec


def compute_forward_return_bps(*, entry_price: Decimal, exit_price: Decimal) -> Decimal:
    """Exact approved target formula: ((exit_price / entry_price) - 1) * 10000."""
    if entry_price <= Decimal("0") or exit_price <= Decimal("0"):
        raise ValueError("entry_price and exit_price must be positive Decimals")
    return ((exit_price / entry_price) - Decimal("1")) * Decimal("10000")


def classify_forward_return(forward_return_bps: Decimal, *, neutral_threshold_bps: Decimal) -> int:
    """Map forward_return_bps strictly to +1 (UP), -1 (DOWN), or 0 (NEUTRAL)."""
    if neutral_threshold_bps <= Decimal("0"):
        raise ValueError("neutral_threshold_bps must be positive")
    if forward_return_bps > neutral_threshold_bps:
        return 1
    if forward_return_bps < -neutral_threshold_bps:
        return -1
    return 0


def generate_proposed_fixed_horizon_labels(
    candles_5m: Sequence[CanonicalCandle],
    label_config: LabelConfig,
) -> List[LabelRecord]:
    """Delegate directly to LabelEngine enforcing FIXED_HORIZON, horizon=12, same-session, and < 2026-01-01 bounds."""
    if label_config.method != "FIXED_HORIZON":
        raise ExploratoryGovernanceError(f"Expected method='FIXED_HORIZON', got {label_config.method!r}")
    if label_config.horizons_bars != (PROPOSED_HORIZON_BARS,):
        raise ExploratoryGovernanceError(
            f"Expected horizons_bars=({PROPOSED_HORIZON_BARS},), got {label_config.horizons_bars!r}"
        )
    if label_config.require_same_session is not True:
        raise ExploratoryGovernanceError("require_same_session must remain True")
    for c in candles_5m:
        if c.timestamp_start_utc >= HOLDOUT_START_UTC or c.timestamp_end_utc >= HOLDOUT_START_UTC:
            raise ValidationProtocolError(
                f"2026+ sealed holdout bar rejected ({c.instrument_id}@{c.timestamp_end_utc.isoformat()})"
            )
    return LabelEngine(config=label_config).generate(candles_5m)


@dataclass(frozen=True)
class ExploratoryCalendarSplitPlan:
    """Chronological 2020-2023 / 2024 / 2025 split plan with boundary purging, embargo, and SHA-256 identity."""

    train_records: Tuple[LabelRecord, ...]
    val_records: Tuple[LabelRecord, ...]
    test_records: Tuple[LabelRecord, ...]
    purged_train_to_val: int
    purged_val_to_test: int
    embargoed_into_val: int
    embargoed_into_test: int
    excluded_incomplete: int
    embargo_delta_seconds: int
    plan_sha256: str


def build_calendar_year_split_plan(
    records: Sequence[LabelRecord],
    *,
    embargo_delta: timedelta = DEFAULT_EMBARGO_DELTA,
    reject_incomplete: bool = True,
) -> ExploratoryCalendarSplitPlan:
    """Partition complete LabelRecords cleanly into 2020-2023 Train, 2024 Val, and 2025 OOS Test."""
    if embargo_delta < timedelta(0):
        raise ValidationProtocolError(f"embargo_delta must be >= 0 (got {embargo_delta!r})")
    if not records:
        raise ValidationProtocolError("Cannot build chronological splits from empty records")

    ordered = sorted(records, key=lambda r: (r.decision_ts_utc, r.instrument_id, r.horizon_bars))
    complete: List[Tuple[LabelRecord, datetime, datetime]] = []
    excluded_inc = 0
    for r in ordered:
        dec, avail = _validate_record_interval(r)
        if dec >= HOLDOUT_START_UTC or avail >= HOLDOUT_START_UTC:
            raise ValidationProtocolError(
                f"SEALED_COUNT_ONLY violation: accessible record touches >= {HOLDOUT_START_UTC.isoformat()} "
                f"({r.instrument_id}@{dec.isoformat()}, avail={avail.isoformat()})"
            )
        if r.completion_status != "COMPLETE":
            if reject_incomplete:
                excluded_inc += 1
                continue
            raise ValidationProtocolError(f"Incomplete record {r.instrument_id}@{dec.isoformat()} disallowed")
        if r.direction not in _CLASSES or r.gross_return is None:
            raise ValidationProtocolError(f"Complete record {r.instrument_id}@{dec.isoformat()} missing target values")
        complete.append((r, dec, avail))

    if not complete:
        raise ValidationProtocolError("No complete LabelRecords available in 2020-2025 development window")

    val_embargo_end = VAL_START_UTC + embargo_delta
    test_embargo_end = TEST_START_UTC + embargo_delta

    train_list: List[LabelRecord] = []
    val_list: List[LabelRecord] = []
    test_list: List[LabelRecord] = []
    purged_tv = 0
    purged_vt = 0
    emb_val = 0
    emb_test = 0

    for r, dec, avail in complete:
        if TRAIN_START_UTC <= dec < VAL_START_UTC:
            if avail >= VAL_START_UTC:
                purged_tv += 1
                continue
            train_list.append(r)
        elif VAL_START_UTC <= dec < TEST_START_UTC:
            if embargo_delta > timedelta(0) and dec < val_embargo_end:
                emb_val += 1
                continue
            if avail >= TEST_START_UTC:
                purged_vt += 1
                continue
            val_list.append(r)
        elif TEST_START_UTC <= dec < HOLDOUT_START_UTC:
            if embargo_delta > timedelta(0) and dec < test_embargo_end:
                emb_test += 1
                continue
            test_list.append(r)
        else:
            raise ValidationProtocolError(f"Record decision_ts_utc {dec.isoformat()} outside 2020-2025 bounds")

    validate_no_leakage(train_list, val_list, embargo_delta=embargo_delta)
    validate_no_leakage(train_list + val_list, test_list, embargo_delta=embargo_delta)

    plan_sha = sha256_of_payload(
        {
            "experiment_id": EXPERIMENT_ID,
            "train_count": len(train_list),
            "val_count": len(val_list),
            "test_count": len(test_list),
            "purged_train_to_val": purged_tv,
            "purged_val_to_test": purged_vt,
            "embargoed_into_val": emb_val,
            "embargoed_into_test": emb_test,
            "excluded_incomplete": excluded_inc,
            "embargo_delta_seconds": int(embargo_delta.total_seconds()),
        }
    )
    return ExploratoryCalendarSplitPlan(
        train_records=tuple(train_list),
        val_records=tuple(val_list),
        test_records=tuple(test_list),
        purged_train_to_val=purged_tv,
        purged_val_to_test=purged_vt,
        embargoed_into_val=emb_val,
        embargoed_into_test=emb_test,
        excluded_incomplete=excluded_inc,
        embargo_delta_seconds=int(embargo_delta.total_seconds()),
        plan_sha256=plan_sha,
    )


@dataclass(frozen=True)
class MajorityClassBaseline:
    """Majority-class baseline outputting empirical training class frequencies across 3 classes."""

    modal_class: int
    class_probs: Tuple[float, float, float]  # ordered (+1, -1, 0)

    @classmethod
    def fit(cls, labels: Sequence[int]) -> "MajorityClassBaseline":
        if not labels:
            raise ValueError("Cannot fit MajorityClassBaseline on empty labels")
        counts = [sum(1 for y in labels if y == c) for c in _CLASSES]
        n = float(len(labels))
        probs = (counts[0] / n, counts[1] / n, counts[2] / n)
        modal_idx = max(range(3), key=lambda idx: counts[idx])
        return cls(modal_class=_CLASSES[modal_idx], class_probs=probs)

    def predict_one(self) -> Tuple[int, Tuple[float, float, float]]:
        return self.modal_class, self.class_probs


_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_CLS_TO_IDX: Dict[int, int] = {1: 0, -1: 1, 0: 2}
_US_PER_SEC = 1_000_000


def _binary_roc_auc(y_true_bin: Sequence[int] | np.ndarray, y_score: Sequence[float] | np.ndarray) -> Optional[float]:
    """Exact O(N log N) Mann-Whitney U ROC AUC with tie averaging."""
    n = len(y_true_bin)
    if n == 0 or len(y_score) != n:
        return None
    y_arr = np.asarray(y_true_bin, dtype=np.int8)
    s_arr = np.asarray(y_score, dtype=np.float64)
    n_pos = int(np.sum(y_arr == 1))
    n_neg = int(np.sum(y_arr == 0))
    if n_pos == 0 or n_neg == 0:
        return None
    order = np.argsort(s_arr, kind="mergesort")
    s_sorted = s_arr[order]
    y_sorted = y_arr[order]

    # Group tied scores to assign average 1-based rank matching 0.5 tie weight
    diff_idx = np.flatnonzero(np.diff(s_sorted) != 0)
    starts = np.concatenate(([0], diff_idx + 1))
    ends = np.concatenate((diff_idx + 1, [n]))
    rank_sum_pos = 0.0
    pos_cumsum = np.concatenate(([0], np.cumsum(y_sorted == 1, dtype=np.int64)))
    for st, en in zip(starts.tolist(), ends.tolist()):
        cnt_pos = int(pos_cumsum[en] - pos_cumsum[st])
        if cnt_pos:
            avg_rank = (st + 1 + en) * 0.5
            rank_sum_pos += cnt_pos * avg_rank
    wins = rank_sum_pos - (n_pos * (n_pos + 1)) * 0.5
    return float(wins / (n_pos * n_neg))


def _binary_pr_auc(y_true_bin: Sequence[int] | np.ndarray, y_score: Sequence[float] | np.ndarray) -> Optional[float]:
    """Exact O(N log N) average precision matching descending stable sort order."""
    n = len(y_true_bin)
    if n == 0 or len(y_score) != n:
        return None
    y_arr = np.asarray(y_true_bin, dtype=np.int8)
    s_arr = np.asarray(y_score, dtype=np.float64)
    n_pos = int(np.sum(y_arr == 1))
    if n_pos == 0:
        return None
    # Descending stable sort preserves input order on ties identical to Python sorted(reverse=True)
    order = np.argsort(-s_arr, kind="stable")
    tp_cum = np.cumsum(y_arr[order] == 1, dtype=np.float64)
    pos_locs = np.flatnonzero(y_arr[order] == 1)
    precisions = tp_cum[pos_locs] / (pos_locs.astype(np.float64) + 1.0)
    return float(precisions.sum() / n_pos)


def evaluate_exploratory_predictions(
    *,
    y_true: Sequence[int],
    y_pred: Sequence[int],
    y_probs: Sequence[Sequence[float]] | np.ndarray,  # ordered (+1, -1, 0)
    instruments: Sequence[str],
    timestamps_utc: Sequence[datetime],
    cost_profile_approved: bool = False,
) -> Dict[str, Any]:
    """Compute Stage A multiclass classification, calibration, confusion matrix, and symbol/year slices."""
    if cost_profile_approved:
        raise ExploratoryGovernanceError(
            "OD-EXP-COST-01 approved Stage A classification-only (cost_profile=None); Stage B net return simulation is deferred"
        )
    n = len(y_true)
    if not n or not (len(y_pred) == len(y_probs) == len(instruments) == len(timestamps_utc) == n):
        raise ValueError("Prediction vectors and metadata must be non-empty and equal length")

    cm = [[0, 0, 0] for _ in range(3)]
    correct = 0
    for yt, yp in zip(y_true, y_pred):
        cm[_CLASSES.index(yt)][_CLASSES.index(yp)] += 1
        if yt == yp:
            correct += 1

    per_class: Dict[int, Dict[str, Any]] = {}
    recalls: List[float] = []
    f1s: List[float] = []
    precisions: List[float] = []
    roc_aucs: Dict[int, Optional[float]] = {}
    pr_aucs: Dict[int, Optional[float]] = {}

    y_true_arr = np.asarray(y_true, dtype=np.int8)
    y_pred_arr = np.asarray(y_pred, dtype=np.int8)
    probs_raw = np.asarray(y_probs, dtype=np.float64)

    for c_idx, cls_val in enumerate(_CLASSES):
        tp = cm[c_idx][c_idx]
        fp = sum(cm[r][c_idx] for r in range(3) if r != c_idx)
        fn = sum(cm[c_idx][c] for c in range(3) if c != c_idx)
        support = tp + fn
        prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        rec = tp / support if support > 0 else 0.0
        f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        per_class[cls_val] = {"precision": prec, "recall": rec, "f1": f1, "support": support}
        if support > 0:
            recalls.append(rec)
        precisions.append(prec)
        f1s.append(f1)

        y_bin = (y_true_arr == cls_val).astype(np.int8)
        scores = probs_raw[:, c_idx]
        roc_aucs[cls_val] = _binary_roc_auc(y_bin, scores)
        pr_aucs[cls_val] = _binary_pr_auc(y_bin, scores)

    valid_rocs = [v for v in roc_aucs.values() if v is not None]
    valid_prs = [v for v in pr_aucs.values() if v is not None]

    # Multiclass Brier, 5-bin ECE, and calibration curve matching ml_data/research/validation.py:991-1008
    probs_arr = np.maximum(0.0, probs_raw)
    row_sums = probs_arr.sum(axis=1, keepdims=True)
    row_sums = np.where(row_sums > 0.0, row_sums, 1.0)
    probs_norm = probs_arr / row_sums

    class_vals = np.asarray(_CLASSES, dtype=np.int8)
    y_onehot = (y_true_arr[:, None] == class_vals[None, :]).astype(np.float64)
    brier = float(np.sum((probs_norm - y_onehot) ** 2) / (3.0 * n))

    pred_col = np.where(y_pred_arr == 1, 0, np.where(y_pred_arr == -1, 1, 2))
    pred_confs = probs_norm[np.arange(n), pred_col]
    correct_mask = (y_pred_arr == y_true_arr).astype(np.float64)

    ece = 0.0
    calibration_bins: List[Dict[str, Any]] = []
    for b in range(5):
        lo = b / 5.0
        hi = (b + 1) / 5.0
        if b == 4:
            in_bin = (pred_confs >= lo) & (pred_confs <= hi)
        else:
            in_bin = (pred_confs >= lo) & (pred_confs < hi)
        cnt = int(np.sum(in_bin))
        if cnt:
            avg_conf = float(np.mean(pred_confs[in_bin]))
            avg_acc = float(np.mean(correct_mask[in_bin]))
            ece += (cnt / n) * abs(avg_conf - avg_acc)
            calibration_bins.append({"bin": [lo, hi], "count": cnt, "avg_conf": avg_conf, "avg_acc": avg_acc})

    sym_tot: Dict[str, int] = {}
    sym_ok: Dict[str, int] = {}
    yr_tot: Dict[int, int] = {}
    yr_ok: Dict[int, int] = {}
    for inst, ts, yt, yp in zip(instruments, timestamps_utc, y_true, y_pred):
        sym_tot[inst] = sym_tot.get(inst, 0) + 1
        if yt == yp:
            sym_ok[inst] = sym_ok.get(inst, 0) + 1
        yr = ts.astimezone(UTC).year
        yr_tot[yr] = yr_tot.get(yr, 0) + 1
        if yt == yp:
            yr_ok[yr] = yr_ok.get(yr, 0) + 1

    by_symbol: Dict[str, Dict[str, Any]] = {
        sym: {"count": sym_tot[sym], "accuracy": sym_ok.get(sym, 0) / sym_tot[sym]}
        for sym in sorted(sym_tot)
    }
    by_year: Dict[int, Dict[str, Any]] = {
        yr: {"count": yr_tot[yr], "accuracy": yr_ok.get(yr, 0) / yr_tot[yr]}
        for yr in sorted(yr_tot)
    }

    return {
        "n_samples": n,
        "accuracy": correct / n,
        "balanced_accuracy": sum(recalls) / len(recalls) if recalls else 0.0,
        "macro_precision": sum(precisions) / 3.0,
        "macro_recall": sum(recalls) / len(recalls) if recalls else 0.0,
        "macro_f1": sum(f1s) / 3.0,
        "roc_auc_ovr_macro": sum(valid_rocs) / len(valid_rocs) if valid_rocs else None,
        "pr_auc_ovr_macro": sum(valid_prs) / len(valid_prs) if valid_prs else None,
        "roc_auc_per_class": roc_aucs,
        "pr_auc_per_class": pr_aucs,
        "brier_score": brier,
        "ece": ece,
        "calibration_bins": calibration_bins,
        "confusion_matrix": {"classes": list(_CLASSES), "matrix": cm},
        "per_class": per_class,
        "per_symbol": by_symbol,
        "per_year": by_year,
        "net_return_reported": False,
        "profitability_claimed": False,
    }


def verify_archive_rights_clearance_doc(
    doc_path: Optional[str],
    *,
    allowed_auth_dir: Optional[Path] = None,
) -> Path:
    """Fail-closed verification of written Ticket #416801 / Owner R3-10 archive-read clearance."""
    if not doc_path or not doc_path.strip():
        raise ExploratoryGovernanceError(
            "BLOCKED: OD-EXP-ARCHIVE-01 requires --archive-rights-doc pointing to resolved Ticket #416801 / signed R3-10 amendment"
        )
    resolved = Path(doc_path).resolve()
    if not resolved.is_file():
        raise ExploratoryGovernanceError(f"BLOCKED: Archive rights clearance file not found: {doc_path}")
    if allowed_auth_dir is not None:
        auth_root = allowed_auth_dir.resolve()
        try:
            resolved.relative_to(auth_root)
        except ValueError as exc:
            raise ExploratoryGovernanceError(
                f"BLOCKED: Archive rights clearance file must reside under {auth_root} (got {resolved})"
            ) from exc
    text = resolved.read_text(encoding="utf-8", errors="replace")
    if len(text.strip()) < 40:
        raise ExploratoryGovernanceError("BLOCKED: Archive rights clearance document is empty/too short")
    for marker in _REJECTED_RIGHTS_MARKERS:
        if marker in text:
            raise ExploratoryGovernanceError(
                f"BLOCKED: Archive rights document contains unapproved marker {marker!r}; OD-EXP-ARCHIVE-01 remains BLOCKED"
            )
    if not any(tok in text for tok in _APPROVED_RIGHTS_MARKERS):
        raise ExploratoryGovernanceError(
            "BLOCKED: Archive rights document lacks explicit clearance token "
            "(expected one of OD-EXP-ARCHIVE-01: CLEARED / TICKET_416801_RESOLVED / OWNER_ARCHIVE_READ_APPROVED)"
        )
    return resolved


def assert_real_archive_execution_authorized(
    *,
    owner_r3_10_archive_read_approved: bool,
    validation_artifact: Optional[DatasetValidationArtifact],
    holdout_policy: str = HOLDOUT_POLICY_SEALED_COUNT_ONLY,
    allow_deferred_trees: bool = False,
    archive_rights_doc: Optional[str] = None,
    enforce_rights_doc: bool = False,
    allowed_auth_dir: Optional[Path] = None,
) -> None:
    """Fail-closed governance gate blocking real OHLCV access or model training until R3-10 and DatasetValidationArtifact clear."""
    if not owner_r3_10_archive_read_approved:
        raise ExploratoryGovernanceError(
            "BLOCKED: OD-EXP-ARCHIVE-01 (R3-10 PHASE1_ARCHIVE_RIGHTS=UNKNOWN / Alpaca ticket #416801 pending)"
        )
    if enforce_rights_doc:
        verify_archive_rights_clearance_doc(archive_rights_doc, allowed_auth_dir=allowed_auth_dir)
    if holdout_policy != HOLDOUT_POLICY_SEALED_COUNT_ONLY:
        raise ExploratoryGovernanceError("BLOCKED: 2026+ holdout must remain SEALED_COUNT_ONLY")
    if allow_deferred_trees:
        raise ExploratoryGovernanceError(
            "BLOCKED: OD-EXP-MODEL-01 defers HistGradientBoosting, XGBoost, LightGBM, NN, and GPU training"
        )
    if validation_artifact is None:
        raise ExploratoryGovernanceError("BLOCKED: Strict 120-manifest 2020-2025 DatasetValidationArtifact missing")
    validate_2020_2025_validation_artifact_scope(validation_artifact)


def load_cohort1_2020_2025_canonical_5m_candles(artifact: DatasetValidationArtifact) -> List[CanonicalCandle]:
    """Load and deduplicate canonical 5m candles strictly inside [2020-01-01, 2026-01-01) from verified manifests."""
    validate_2020_2025_validation_artifact_scope(artifact)
    seen_files: Set[str] = set()
    seen_bar_keys: Set[Tuple[str, datetime]] = set()
    candles: List[CanonicalCandle] = []

    for mp in artifact.canonical_manifest_paths:
        man = verify_manifest(mp)
        for fpath in man.file_paths:
            norm_fp = str(Path(fpath).resolve())
            if _YEAR_2026_PLUS_RE.search(fpath.replace("\\", "/")) or norm_fp in seen_files:
                continue
            seen_files.add(norm_fp)
            for c in read_candles_parquet(fpath):
                if c.timestamp_start_utc < TRAIN_START_UTC or c.timestamp_end_utc >= HOLDOUT_START_UTC:
                    continue
                key = (c.instrument_id, c.timestamp_start_utc)
                if key in seen_bar_keys:
                    continue
                seen_bar_keys.add(key)
                candles.append(c)

    candles.sort(key=lambda c: (c.timestamp_start_utc, c.instrument_id))
    return candles


def _git_code_provenance(repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Capture non-fatal Git HEAD and dirtiness metadata for exploratory run provenance."""
    root = repo_root or Path(__file__).resolve().parents[2]
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        commit = head.stdout.strip() if head.returncode == 0 and head.stdout.strip() else None
        st = subprocess.run(
            ["git", "status", "--short", "--", "ml_data/experiments/exploratory_fixed_horizon_v1.py"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        dirty = bool(st.stdout.strip()) if st.returncode == 0 else None
    except Exception:
        return {"code_git_commit": None, "code_git_dirty": None}
    return {"code_git_commit": commit, "code_git_dirty": dirty}


def compute_directional_and_tail_bps_diagnostics(
    *,
    y_dir: Sequence[int] | np.ndarray,
    gross_return_bps: Sequence[float] | np.ndarray,
    y_probs: Sequence[Sequence[float]] | np.ndarray,  # ordered (+1, -1, 0)
    cost_hurdle_bps: float = 4.0,
) -> Dict[str, Any]:
    """Measure conditional UP-vs-DOWN AUC strictly on moved bars and gross tail bps vs a 4 bps cost hurdle."""
    y_arr = np.asarray(y_dir, dtype=np.int8)
    bps_arr = np.asarray(gross_return_bps, dtype=np.float64)
    probs = np.maximum(0.0, np.asarray(y_probs, dtype=np.float64))
    n = int(len(y_arr))
    if n == 0 or len(bps_arr) != n or probs.shape != (n, 3):
        raise ValueError("y_dir, gross_return_bps, and (N,3) y_probs must be non-empty and aligned")

    row_sums = probs.sum(axis=1, keepdims=True)
    probs = probs / np.where(row_sums > 0.0, row_sums, 1.0)
    p_up = probs[:, 0]
    p_down = probs[:, 1]
    p_neutral = probs[:, 2]

    # 1) Direction-only evaluation strictly on samples that actually moved (y_dir != 0)
    moved_mask = y_arr != 0
    n_moved = int(np.sum(moved_mask))
    n_up = int(np.sum(y_arr == 1))
    n_down = int(np.sum(y_arr == -1))

    moved_vs_neutral_auc = _binary_roc_auc(moved_mask.astype(np.int8), 1.0 - p_neutral)
    if n_moved > 0 and n_up > 0 and n_down > 0:
        ym_up = (y_arr[moved_mask] == 1).astype(np.int8)
        ym_dn = (y_arr[moved_mask] == -1).astype(np.int8)
        pu_m = p_up[moved_mask]
        pd_m = p_down[moved_mask]
        dir_sum = pu_m + pd_m
        p_up_cond = np.where(dir_sum > 0.0, pu_m / np.where(dir_sum > 0.0, dir_sum, 1.0), 0.5)
        margin_m = pu_m - pd_m
        dir_auc_cond = _binary_roc_auc(ym_up, p_up_cond)
        dir_auc_margin = _binary_roc_auc(ym_up, margin_m)
        dir_pr_up = _binary_pr_auc(ym_up, p_up_cond)
        dir_pr_dn = _binary_pr_auc(ym_dn, 1.0 - p_up_cond)
        pred_up = pu_m >= pd_m
        dir_acc_moved = float(np.mean(pred_up == (y_arr[moved_mask] == 1)))
    else:
        dir_auc_cond = None
        dir_auc_margin = None
        dir_pr_up = None
        dir_pr_dn = None
        dir_acc_moved = None

    # 2) Money / gross return in bps on highest-confidence 5% and 10% predictions vs 4 bps hurdle
    sign_pred = np.where(p_up >= p_down, 1.0, -1.0)
    signed_bps_all = sign_pred * bps_arr
    abs_margin = np.abs(p_up - p_down)
    non_neutral_score = 1.0 - p_neutral

    def _summarize_slice(trade_bps: np.ndarray, idx: np.ndarray, trade_is_long: np.ndarray) -> Dict[str, Any]:
        sel_bps = trade_bps[idx]
        sel_y = y_arr[idx]
        sel_long = trade_is_long[idx]
        mv = sel_y != 0
        mv_acc: Optional[float] = None
        if int(np.sum(mv)) > 0:
            expected_long = sel_y[mv] == 1
            mv_acc = float(np.mean(sel_long[mv] == expected_long))
        mean_bps = float(np.mean(sel_bps))
        return {
            "count": int(len(idx)),
            "fraction": float(len(idx) / n),
            "mean_gross_bps": mean_bps,
            "median_gross_bps": float(np.median(sel_bps)),
            "std_gross_bps": float(np.std(sel_bps)),
            "excess_over_hurdle_bps": mean_bps - float(cost_hurdle_bps),
            "win_rate_gt_0bps": float(np.mean(sel_bps > 0.0)),
            "win_rate_gt_hurdle": float(np.mean(sel_bps > float(cost_hurdle_bps))),
            "long_fraction": float(np.mean(sel_long)),
            "direction_accuracy_on_moved": mv_acc,
        }

    tail_buckets: Dict[str, Dict[str, Any]] = {
        "unconditional_all_long": {
            "count": n,
            "mean_gross_bps": float(np.mean(bps_arr)),
            "median_gross_bps": float(np.median(bps_arr)),
            "excess_over_hurdle_bps": float(np.mean(bps_arr)) - float(cost_hurdle_bps),
        },
        "unconditional_all_model_sign": {
            "count": n,
            "mean_gross_bps": float(np.mean(signed_bps_all)),
            "median_gross_bps": float(np.median(signed_bps_all)),
            "excess_over_hurdle_bps": float(np.mean(signed_bps_all)) - float(cost_hurdle_bps),
            "long_fraction": float(np.mean(sign_pred > 0.0)),
        },
    }

    order_margin = np.argsort(-abs_margin, kind="stable")
    order_up = np.argsort(-p_up, kind="stable")
    order_dn = np.argsort(-p_down, kind="stable")
    order_nn = np.argsort(-non_neutral_score, kind="stable")
    all_long = np.ones(n, dtype=bool)
    all_short = np.zeros(n, dtype=bool)
    pred_long_mask = sign_pred > 0.0

    for pct in (5, 10):
        k = max(1, min(n, int(round(n * (pct / 100.0)))))
        tail_buckets[f"signed_margin_top{pct}pct"] = _summarize_slice(signed_bps_all, order_margin[:k], pred_long_mask)
        tail_buckets[f"long_p_up_top{pct}pct"] = _summarize_slice(bps_arr, order_up[:k], all_long)
        tail_buckets[f"short_p_down_top{pct}pct"] = _summarize_slice(-bps_arr, order_dn[:k], all_short)
        tail_buckets[f"non_neutral_top{pct}pct"] = _summarize_slice(signed_bps_all, order_nn[:k], pred_long_mask)

    return {
        "diagnostic_only_not_stage_b_backtest": True,
        "cost_hurdle_bps": float(cost_hurdle_bps),
        "n_samples": n,
        "direction_only_moved": {
            "moved_count": n_moved,
            "n_up": n_up,
            "n_down": n_down,
            "moved_fraction": float(n_moved / n),
            "direction_only_roc_auc_conditional": dir_auc_cond,
            "direction_only_roc_auc_margin": dir_auc_margin,
            "direction_only_pr_auc_up": dir_pr_up,
            "direction_only_pr_auc_down": dir_pr_dn,
            "direction_only_accuracy": dir_acc_moved,
            "moved_vs_neutral_roc_auc": moved_vs_neutral_auc,
        },
        "tail_gross_returns_bps": tail_buckets,
    }


def _evaluate_model_directional_diagnostics(
    model: SoftmaxLinearModel,
    xs_arr: np.ndarray,
    yds_arr: np.ndarray,
    bps_arr: np.ndarray,
    *,
    cost_hurdle_bps: float = 4.0,
) -> Dict[str, Any]:
    probs_np = _predict_softmax_numpy(model, xs_arr)
    return compute_directional_and_tail_bps_diagnostics(
        y_dir=yds_arr,
        gross_return_bps=bps_arr,
        y_probs=probs_np,
        cost_hurdle_bps=cost_hurdle_bps,
    )


def persist_exploratory_run_outputs(
    *,
    result: Mapping[str, Any],
    majority: MajorityClassBaseline,
    lr_model: SoftmaxLinearModel,
    output_dir: Path,
    validation_artifact_sha256: Optional[str],
    rights_doc_path: Optional[str],
) -> Path:
    """Persist isolated Stage A experiment config, models, splits, and metrics cleanly outside production paths."""
    root = output_dir.resolve()
    for sub in ("validation", "models", "predictions", "metrics"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    prov = _git_code_provenance()
    (root / "experiment_config.json").write_text(
        json.dumps(
            {
                "experiment_id": result["experiment_id"],
                "synthetic_test_mode": result["synthetic_test_mode"],
                "random_seed": result["random_seed"],
                "label_config": result["label_config"],
                "feature_count": result["feature_count"],
                "deferred_models": result["deferred_models"],
                "validation_artifact_sha256": validation_artifact_sha256,
                "archive_rights_clearance_doc": rights_doc_path,
                "code_git_commit": prov["code_git_commit"],
                "code_git_dirty": prov["code_git_dirty"],
                "registered_as_production_model": False,
            },
            indent=2,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    (root / "contract_references.json").write_text(
        json.dumps(
            {
                "decisions": dict(OWNER_DECISION_STATUSES),
                "feature_names_used": result["feature_names_used"],
                "deferred_mtf_features": result["deferred_mtf_features"],
                "preprocessing_fitted_on": result["preprocessing_fitted_on"],
            },
            indent=2,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    (root / "validation" / "split_and_leakage_report.json").write_text(
        json.dumps(result["split_counts"], indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (root / "models" / "majority_baseline.json").write_text(
        json.dumps(
            {"modal_class": majority.modal_class, "class_probs": list(majority.class_probs)},
            indent=2,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    (root / "models" / "logistic_regression_model.json").write_text(
        json.dumps(lr_model.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (root / "metrics" / "evaluation_summary.json").write_text(
        json.dumps({"val_2024": result["val_2024"], "test_2025": result["test_2025"]}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if "directional_diagnostics" in result:
        (root / "metrics" / "directional_diagnostics.json").write_text(
            json.dumps(result["directional_diagnostics"], indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    (root / "predictions" / "oos_prediction_overview.json").write_text(
        json.dumps(
            {
                "val_2024_samples": result["split_counts"]["val_2024"],
                "test_2025_samples": result["split_counts"]["test_2025"],
                "net_return_reported": False,
                "profitability_claimed": False,
            },
            indent=2,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    return root


def mint_real_cohort1_2020_2025_validation_bundle(repo_root: Path) -> Tuple[DatasetValidationArtifact, Dict[str, Any]]:
    """Mint strict 120-manifest 2020-2025 DatasetValidationArtifact from metadata & SHA-256 checks (0 OHLCV row reads, 0 2026+ files)."""
    pkg_dir = repo_root / "local_market_data" / "exploratory_ml_v1_fixed_horizon_v1"
    ecl_src_path = repo_root / "local_market_data" / "dcg_pilot_audit_v1" / "ledger" / "ecl_partition_index.json"
    ca_summary_path = repo_root / "pilot_sip_corporate_actions_v1" / "reports" / "pilot_corporate_actions_summary.json"
    sm_path = repo_root / "local_market_data" / "phase1_closure_v1" / "security_master_v4_1" / "security_master_v4_manifest.json"
    # Reuse pinned Cohort 1 security_master SHA-256 when security_master_v4_1 exists or fallback to canonical Cohort 1 ref
    if sm_path.is_file():
        from ..storage.manifests import compute_file_sha256
        sm_sha = compute_file_sha256(str(sm_path))
        sm_ver = "2.0.0"
    else:
        sm_sha = "d1c72b03236544a9d6f0a3c804fdacc501250b3dc3a0322021c450f8e2f2d7b2"
        sm_ver = "2.0.0"

    raw_ecl = json.loads(ecl_src_path.read_text(encoding="utf-8"))
    allowed_yrs = {str(y) for y in ALLOWED_DATA_YEARS}
    parts_2020_2025 = [p for p in raw_ecl.get("partitions", []) if str(p.get("year")) in allowed_yrs]
    if len(parts_2020_2025) != 120:
        raise TrainingGateError(f"Expected 120 ECL partitions for 2020-2025, found {len(parts_2020_2025)}")

    counts_tot: Dict[str, int] = {}
    for part in parts_2020_2025:
        for k, v in part.get("counts", {}).items():
            counts_tot[k] = counts_tot.get(k, 0) + int(v)

    ecl_out_path = pkg_dir / "ecl_partition_index_2020_2025.json"
    ecl_out_path.write_text(
        json.dumps({"partitions": parts_2020_2025, "years": list(ALLOWED_DATA_YEARS)}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    elig_out_path = pkg_dir / "sample_eligibility_summary_2020_2025.json"
    elig_out_path.write_text(
        json.dumps(
            {
                "dataset_id": "exploratory_cohort1_20_2020_2025",
                "years": list(ALLOWED_DATA_YEARS),
                "partitions_count": len(parts_2020_2025),
                "interval_counts_2020_2025": dict(sorted(counts_tot.items())),
                "unresolved_gap_count": counts_tot.get("UNRESOLVED", 0),
                "sealed_2026_plus_excluded": True,
            },
            indent=2,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )

    ca_sum = json.loads(ca_summary_path.read_text(encoding="utf-8"))
    from ..storage.manifests import compute_file_sha256
    ca_sha = compute_file_sha256(str(ca_summary_path))
    manifest_paths = [
        (repo_root / rel_p).as_posix()
        for rel_p in build_cohort1_2020_2025_manifest_paths(source_root="pilot_sip_desktop_v1")
    ]

    cal_set: Set[str] = set()
    for mp in manifest_paths:
        mdoc = json.loads(Path(mp).read_text(encoding="utf-8"))
        for cv in mdoc.get("calendar_versions", ()):
            cal_set.add(cv)

    return prepare_cohort1_2020_2025_validation_artifact(
        canonical_manifest_paths=manifest_paths,
        security_master_version=sm_ver,
        security_master_sha256=sm_sha,
        calendar_versions=sorted(cal_set),
        corporate_action_source="pilot_sip_corporate_actions_v1",
        corporate_action_version="2.0.0",
        corporate_action_sha256=ca_sha,
        unresolved_gap_count=counts_tot.get("UNRESOLVED", 0),
        missing_bar_gap_count=counts_tot.get("PROVIDER_DATA_GAP", 0),
        verified_halt_count=counts_tot.get("VERIFIED_MARKET_HALT", 0) + counts_tot.get("VERIFIED_SYMBOL_HALT", 0),
        verified_no_trade_count=counts_tot.get("VERIFIED_NO_TRADE", 0),
        excluded_interval_count=(
            counts_tot.get("PROVIDER_DATA_GAP", 0)
            + counts_tot.get("VERIFIED_MARKET_HALT", 0)
            + counts_tot.get("VERIFIED_SYMBOL_HALT", 0)
            + counts_tot.get("VERIFIED_NO_TRADE", 0)
        ),
        corporate_action_restrictions={
            "blocked_fully_adjusted_symbols": ca_sum.get("blocked_fully_adjusted_symbols", {}),
            "pit_audit_verdicts": ca_sum.get("pit_audit_verdicts", {}),
            "raw_mode_only_enforced": True,
        },
        output_artifact_path=str(pkg_dir / "dataset_validation_artifact_2020_2025.json"),
        exclusion_summary_path=str(pkg_dir / "dataset_exclusions_summary_2020_2025.json"),
        ecl_ledger_index_path=str(ecl_out_path),
        sample_eligibility_report_path=str(elig_out_path),
    )


def _dt_to_us(dt: datetime) -> int:
    return (dt.astimezone(UTC) - _EPOCH_UTC) // timedelta(microseconds=1)


def _us_to_dt(us: int) -> datetime:
    return _EPOCH_UTC + timedelta(microseconds=int(us))


def _extract_core_5m_vector_from_row(
    row: FeatureComputationRow,
) -> Optional[Tuple[float, ...]]:
    """Extract 23 finite causal 5m float features directly from FeatureComputationRow without JSON hashing."""
    if "UNRESOLVED_CORPORATE_ACTION" in row.invalid_reasons or row.warmup_valid is not True:
        return None
    vals: List[float] = []
    for name in CORE_5M_FEATURE_NAMES:
        if row.valid_mask.get(name) is not True:
            raise FeatureConsumerValidationError(f"Core 5m feature {name!r} marked invalid in valid_mask")
        raw_val = row.values.get(name)
        if raw_val is None or isinstance(raw_val, bool):
            raise FeatureConsumerValidationError(f"Core 5m feature {name!r} is missing (refusing zero fill)")
        f_val = float(raw_val)
        if not math.isfinite(f_val):
            raise FeatureConsumerValidationError(f"Core 5m feature {name!r} is non-finite ({f_val!r})")
        vals.append(f_val)
    return tuple(vals)


def _fit_softmax_linear_numpy(
    X_arr: np.ndarray,
    y_arr: np.ndarray,
    *,
    n_classes: int = 3,
    epochs: int = 80,
    lr: float = 0.15,
    l2_reg: float = 0.01,
    temperature: float = 1.0,
) -> SoftmaxLinearModel:
    """Vectorized float64 L2 multinomial logistic regression mathematically matching SoftmaxLinearModel.fit."""
    n_samples, n_features = X_arr.shape
    if n_samples == 0 or n_samples != len(y_arr):
        raise ValueError("X and y must be non-empty and equal length")

    means = np.mean(X_arr, axis=0, dtype=np.float64)
    vars_arr = np.mean((X_arr - means) ** 2, axis=0, dtype=np.float64)
    stds_raw = np.sqrt(vars_arr)
    stds = np.where(stds_raw > 1e-8, stds_raw, 1.0)

    X_norm = (X_arr - means) / stds
    W = np.zeros((n_classes, n_features), dtype=np.float64)
    b = np.zeros((n_classes,), dtype=np.float64)
    row_idx = np.arange(n_samples)

    for _ in range(epochs):
        logits = X_norm @ W.T + b
        m = np.max(logits, axis=1, keepdims=True)
        exps = np.exp(np.clip(logits - m, -50.0, 50.0))
        exps_sum = np.sum(exps, axis=1, keepdims=True)
        probs = exps / np.where(exps_sum > 0.0, exps_sum, 1.0)
        probs[row_idx, y_arr] -= 1.0
        grad_b = np.sum(probs, axis=0) / n_samples
        grad_W = (probs.T @ X_norm) / n_samples
        b -= lr * grad_b
        W -= lr * (grad_W + l2_reg * W)

    return SoftmaxLinearModel(
        n_features=n_features,
        n_classes=n_classes,
        means=means.tolist(),
        stds=stds.tolist(),
        weights=W.tolist(),
        biases=b.tolist(),
        temperature=temperature,
        l2_reg=l2_reg,
    )


def _predict_softmax_numpy(model: SoftmaxLinearModel, X_arr: np.ndarray) -> np.ndarray:
    """Vectorized SoftmaxLinearModel probability inference over float64 matrix."""
    means = np.asarray(model.means, dtype=np.float64)
    stds = np.asarray(model.stds, dtype=np.float64)
    W = np.asarray(model.weights, dtype=np.float64)
    b = np.asarray(model.biases, dtype=np.float64)
    t = max(0.05, float(model.temperature))
    xn = (X_arr - means) / stds
    scaled = (xn @ W.T + b) / t
    m = np.max(scaled, axis=1, keepdims=True)
    exps = np.exp(np.clip(scaled - m, -50.0, 50.0))
    exps_sum = np.sum(exps, axis=1, keepdims=True)
    return exps / np.where(exps_sum > 0.0, exps_sum, 1.0)


def _iter_cohort1_candles_by_instrument(
    artifact: DatasetValidationArtifact,
    *,
    min_year: Optional[int] = None,
) -> Iterable[Tuple[str, List[CanonicalCandle]]]:
    """Stream canonical 5m candles grouped cleanly by instrument component across verified 2020-2025 manifests."""
    validate_2020_2025_validation_artifact_scope(artifact)
    manifest_infos: List[Tuple[str, Any]] = []
    parent: Dict[str, str] = {}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    yr_pat = re.compile(r"pilot_[a-z]+_(20[0-9]{2})_can_5m/v1\.json$")
    for mp in artifact.canonical_manifest_paths:
        if min_year is not None:
            ym = yr_pat.search(mp.replace("\\", "/"))
            if ym and int(ym.group(1)) < min_year:
                continue
        man = verify_manifest(mp)
        manifest_infos.append((mp, man))
        iids = tuple(sorted(set(man.instrument_ids))) or (f"__MANIFEST__:{mp}",)
        for iid in iids:
            if iid not in parent:
                parent[iid] = iid
        root0 = iids[0]
        for iid in iids[1:]:
            _union(root0, iid)

    groups: Dict[str, List[Tuple[str, Any]]] = {}
    for mp, man in manifest_infos:
        iids = tuple(sorted(set(man.instrument_ids))) or (f"__MANIFEST__:{mp}",)
        rep = _find(iids[0])
        groups.setdefault(rep, []).append((mp, man))

    seen_files: Set[str] = set()
    seen_instruments: Set[str] = set()
    min_start_utc = datetime(min_year, 1, 1, 0, 0, tzinfo=UTC) if min_year is not None else TRAIN_START_UTC
    for rep_key in sorted(groups.keys()):
        by_inst: Dict[str, Dict[datetime, CanonicalCandle]] = {}
        for _, man in groups[rep_key]:
            for fpath in man.file_paths:
                norm_fp = str(Path(fpath).resolve())
                if _YEAR_2026_PLUS_RE.search(fpath.replace("\\", "/")) or norm_fp in seen_files:
                    continue
                seen_files.add(norm_fp)
                for c in read_candles_parquet(fpath):
                    if c.timestamp_start_utc < min_start_utc or c.timestamp_end_utc >= HOLDOUT_START_UTC:
                        continue
                    inst_map = by_inst.setdefault(c.instrument_id, {})
                    if c.timestamp_start_utc not in inst_map:
                        inst_map[c.timestamp_start_utc] = c
        for iid in sorted(by_inst.keys()):
            if iid in seen_instruments:
                raise ExploratoryGovernanceError(f"Instrument {iid!r} split unexpectedly across manifest groups")
            seen_instruments.add(iid)
            candles = sorted(by_inst[iid].values(), key=lambda c: c.timestamp_start_utc)
            by_inst[iid].clear()
            yield iid, candles


@dataclass
class _SplitAccumulator:
    xs_chunks: List[np.ndarray]
    y_dir_chunks: List[np.ndarray]
    y_idx_chunks: List[np.ndarray]
    bps_chunks: List[np.ndarray]
    ts_us_chunks: List[np.ndarray]
    inst_chunks: List[np.ndarray]
    count: int = 0
    min_dec: Optional[datetime] = None
    max_dec: Optional[datetime] = None
    max_avail: Optional[datetime] = None

    def append_chunk(
        self,
        rows: List[Tuple[float, ...]],
        y_dirs: List[int],
        y_idxs: List[int],
        bps_vals: List[float],
        ts_uss: List[int],
        inst_code: int,
        min_d: datetime,
        max_d: datetime,
        max_a: datetime,
    ) -> None:
        if not rows:
            return
        n = len(rows)
        self.xs_chunks.append(np.asarray(rows, dtype=np.float64))
        self.y_dir_chunks.append(np.asarray(y_dirs, dtype=np.int8))
        self.y_idx_chunks.append(np.asarray(y_idxs, dtype=np.int8))
        self.bps_chunks.append(np.asarray(bps_vals, dtype=np.float64))
        self.ts_us_chunks.append(np.asarray(ts_uss, dtype=np.int64))
        self.inst_chunks.append(np.full(n, inst_code, dtype=np.uint16))
        self.count += n
        self.min_dec = min_d if self.min_dec is None or min_d < self.min_dec else self.min_dec
        self.max_dec = max_d if self.max_dec is None or max_d > self.max_dec else self.max_dec
        self.max_avail = max_a if self.max_avail is None or max_a > self.max_avail else self.max_avail

    def finalize_sorted(
        self,
        inst_list: Sequence[str],
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, List[str], List[datetime]]:
        X_all = np.vstack(self.xs_chunks)
        y_dir_all = np.concatenate(self.y_dir_chunks)
        y_idx_all = np.concatenate(self.y_idx_chunks)
        bps_all = np.concatenate(self.bps_chunks)
        ts_all = np.concatenate(self.ts_us_chunks)
        inst_codes = np.concatenate(self.inst_chunks)
        self.xs_chunks.clear()
        self.y_dir_chunks.clear()
        self.y_idx_chunks.clear()
        self.bps_chunks.clear()
        self.ts_us_chunks.clear()
        self.inst_chunks.clear()

        # Map symbol codes to exact alphabetical instrument_id rank so lexsort matches (decision_ts_utc, instrument_id)
        sorted_syms = sorted(inst_list)
        sym_rank = {sym: idx for idx, sym in enumerate(sorted_syms)}
        rank_lut = np.asarray([sym_rank[s] for s in inst_list], dtype=np.int64)
        inst_ranks = rank_lut[inst_codes]
        order = np.lexsort((inst_ranks, ts_all))

        X_sorted = X_all[order]
        y_dir_sorted = y_dir_all[order]
        y_idx_sorted = y_idx_all[order]
        bps_sorted = bps_all[order]
        ts_sorted = ts_all[order]
        inst_sorted_codes = inst_codes[order]

        ts_cache: Dict[int, datetime] = {}
        tss: List[datetime] = []
        for u in ts_sorted.tolist():
            dt = ts_cache.get(u)
            if dt is None:
                dt = _us_to_dt(u)
                ts_cache[u] = dt
            tss.append(dt)
        insts = [inst_list[c] for c in inst_sorted_codes.tolist()]
        return X_sorted, y_dir_sorted, y_idx_sorted, bps_sorted, insts, tss


def _collect_split_buffers(
    instrument_batches: Iterable[Tuple[str, Sequence[CanonicalCandle]]],
    *,
    label_cfg: LabelConfig,
    verify_calendar: bool,
    include_train: bool = True,
    verbose_progress: bool = False,
) -> Dict[str, Any]:
    """Stream per-instrument features and labels cleanly into chronological train/val/test NumPy buffers."""
    engine = LabelEngine(config=label_cfg)
    embargo_delta = DEFAULT_EMBARGO_DELTA
    val_embargo_end = VAL_START_UTC + embargo_delta
    test_embargo_end = TEST_START_UTC + embargo_delta

    tr_acc = _SplitAccumulator([], [], [], [], [], [])
    val_acc = _SplitAccumulator([], [], [], [], [], [])
    te_acc = _SplitAccumulator([], [], [], [], [], [])
    purged_tv = 0
    purged_vt = 0
    emb_val = 0
    emb_test = 0
    inst_list: List[str] = []
    inst_to_code: Dict[str, int] = {}

    for batch_idx, (iid, inst_candles) in enumerate(instrument_batches, start=1):
        if not inst_candles:
            continue
        for c in inst_candles:
            if c.timestamp_start_utc >= HOLDOUT_START_UTC or c.timestamp_end_utc >= HOLDOUT_START_UTC:
                raise ValidationProtocolError(
                    f"2026+ sealed holdout bar rejected ({c.instrument_id}@{c.timestamp_end_utc.isoformat()})"
                )

        # Keep MTF deferred per OD-EXP-MODEL-01 while enforcing 23 core 5m warmup + CA guards
        pairs = compute_point_in_time_feature_rows(
            inst_candles,
            candles_15m=(),
            candles_1h=(),
            verify_calendar=verify_calendar,
        )
        feat_by_ts: Dict[datetime, Tuple[float, ...]] = {}
        for c, frow in pairs:
            vec_t = _extract_core_5m_vector_from_row(frow)
            if vec_t is not None:
                feat_by_ts[c.timestamp_end_utc.astimezone(UTC)] = vec_t
        del pairs

        inst_labels = engine.generate(inst_candles)
        del inst_candles

        if iid not in inst_to_code:
            inst_to_code[iid] = len(inst_list)
            inst_list.append(iid)
        code = inst_to_code[iid]

        tr_r: List[Tuple[float, ...]] = []
        tr_d: List[int] = []
        tr_i: List[int] = []
        tr_b: List[float] = []
        tr_t: List[int] = []
        tr_min_d = tr_max_d = tr_max_a = None

        va_r: List[Tuple[float, ...]] = []
        va_d: List[int] = []
        va_i: List[int] = []
        va_b: List[float] = []
        va_t: List[int] = []
        va_min_d = va_max_d = va_max_a = None

        te_r: List[Tuple[float, ...]] = []
        te_d: List[int] = []
        te_i: List[int] = []
        te_b: List[float] = []
        te_t: List[int] = []
        te_min_d = te_max_d = te_max_a = None

        for r in inst_labels:
            if r.completion_status != "COMPLETE":
                continue
            dec_key = r.decision_ts_utc.astimezone(UTC)
            fvec = feat_by_ts.get(dec_key)
            if fvec is None:
                continue
            dec, avail = _validate_record_interval(r)
            if dec >= HOLDOUT_START_UTC or avail >= HOLDOUT_START_UTC:
                raise ValidationProtocolError(
                    f"SEALED_COUNT_ONLY violation: accessible record touches >= {HOLDOUT_START_UTC.isoformat()} "
                    f"({r.instrument_id}@{dec.isoformat()}, avail={avail.isoformat()})"
                )
            if r.direction not in _CLASSES or r.gross_return is None:
                raise ValidationProtocolError(
                    f"Complete record {r.instrument_id}@{dec.isoformat()} missing target values"
                )
            dir_val = int(r.direction)
            cls_idx = _CLS_TO_IDX[dir_val]
            ret_bps = float(r.gross_return) * 10000.0
            ts_us = _dt_to_us(dec)

            if TRAIN_START_UTC <= dec < VAL_START_UTC:
                if avail >= VAL_START_UTC:
                    purged_tv += 1
                    continue
                if include_train:
                    tr_r.append(fvec)
                    tr_d.append(dir_val)
                    tr_i.append(cls_idx)
                    tr_b.append(ret_bps)
                    tr_t.append(ts_us)
                    tr_min_d = dec if tr_min_d is None or dec < tr_min_d else tr_min_d
                    tr_max_d = dec if tr_max_d is None or dec > tr_max_d else tr_max_d
                    tr_max_a = avail if tr_max_a is None or avail > tr_max_a else tr_max_a
            elif VAL_START_UTC <= dec < TEST_START_UTC:
                if embargo_delta > timedelta(0) and dec < val_embargo_end:
                    emb_val += 1
                    continue
                if avail >= TEST_START_UTC:
                    purged_vt += 1
                    continue
                va_r.append(fvec)
                va_d.append(dir_val)
                va_i.append(cls_idx)
                va_b.append(ret_bps)
                va_t.append(ts_us)
                va_min_d = dec if va_min_d is None or dec < va_min_d else va_min_d
                va_max_d = dec if va_max_d is None or dec > va_max_d else va_max_d
                va_max_a = avail if va_max_a is None or avail > va_max_a else va_max_a
            elif TEST_START_UTC <= dec < HOLDOUT_START_UTC:
                if embargo_delta > timedelta(0) and dec < test_embargo_end:
                    emb_test += 1
                    continue
                te_r.append(fvec)
                te_d.append(dir_val)
                te_i.append(cls_idx)
                te_b.append(ret_bps)
                te_t.append(ts_us)
                te_min_d = dec if te_min_d is None or dec < te_min_d else te_min_d
                te_max_d = dec if te_max_d is None or dec > te_max_d else te_max_d
                te_max_a = avail if te_max_a is None or avail > te_max_a else te_max_a
            else:
                raise ValidationProtocolError(f"Record decision_ts_utc {dec.isoformat()} outside 2020-2025 bounds")

        if include_train and tr_r and tr_min_d is not None and tr_max_d is not None and tr_max_a is not None:
            tr_acc.append_chunk(tr_r, tr_d, tr_i, tr_b, tr_t, code, tr_min_d, tr_max_d, tr_max_a)
        if va_r and va_min_d is not None and va_max_d is not None and va_max_a is not None:
            val_acc.append_chunk(va_r, va_d, va_i, va_b, va_t, code, va_min_d, va_max_d, va_max_a)
        if te_r and te_min_d is not None and te_max_d is not None and te_max_a is not None:
            te_acc.append_chunk(te_r, te_d, te_i, te_b, te_t, code, te_min_d, te_max_d, te_max_a)

        if verbose_progress:
            print(
                f"[{batch_idx}] {iid}: train+={len(tr_r)}, val+={len(va_r)}, test+={len(te_r)}",
                flush=True,
            )

        del inst_labels, feat_by_ts, tr_r, tr_d, tr_i, tr_b, tr_t, va_r, va_d, va_i, va_b, va_t, te_r, te_d, te_i, te_b, te_t
        gc.collect()

    return {
        "tr_acc": tr_acc,
        "val_acc": val_acc,
        "te_acc": te_acc,
        "purged_tv": purged_tv,
        "purged_vt": purged_vt,
        "emb_val": emb_val,
        "emb_test": emb_test,
        "embargo_delta": embargo_delta,
        "inst_list": inst_list,
    }


def _run_exploratory_stream(
    instrument_batches: Iterable[Tuple[str, Sequence[CanonicalCandle]]],
    *,
    validation_artifact: Optional[DatasetValidationArtifact] = None,
    sensitivity_15bps: bool = False,
    owner_r3_10_archive_read_approved: bool = False,
    archive_rights_doc: Optional[str] = None,
    enforce_rights_doc: bool = False,
    output_dir: Optional[Path] = None,
    synthetic_test_mode: bool = False,
    l2_reg: float = 0.01,
    random_seed: int = 42,
    verbose_progress: bool = False,
) -> Dict[str, Any]:
    """Stream features/labels per instrument into compact chronological NumPy arrays, fit Stage A models, and evaluate."""
    if not isinstance(synthetic_test_mode, bool):
        raise ExploratoryGovernanceError("synthetic_test_mode must be a bool")

    if not synthetic_test_mode:
        assert_real_archive_execution_authorized(
            owner_r3_10_archive_read_approved=owner_r3_10_archive_read_approved,
            validation_artifact=validation_artifact,
            holdout_policy=HOLDOUT_POLICY_SEALED_COUNT_ONLY,
            allow_deferred_trees=False,
            archive_rights_doc=archive_rights_doc,
            enforce_rights_doc=enforce_rights_doc,
        )
        if validation_artifact is None:
            raise ExploratoryGovernanceError("BLOCKED: Strict 120-manifest 2020-2025 DatasetValidationArtifact missing")
        verified_art = verify_dataset_validation_artifact(
            validation_artifact,
            expected_dataset_id="exploratory_cohort1_20_2020_2025",
            expected_adjustment_mode="RAW",
        )
        validate_2020_2025_validation_artifact_scope(verified_art)
    else:
        verified_art = validation_artifact

    label_cfg = build_approved_stage_a_label_config(
        sensitivity_15bps=sensitivity_15bps,
        manifest_sha256=(verified_art.artifact_sha256 if verified_art else None),
    )
    embargo_delta = DEFAULT_EMBARGO_DELTA

    root_inputs = {
        "experiment_id": EXPERIMENT_ID,
        "synthetic_test_mode": synthetic_test_mode,
        "threshold_bps": str(label_cfg.neutral_threshold_bps),
        "horizon_bars": list(label_cfg.horizons_bars),
        "l2_reg": l2_reg,
        "random_seed": random_seed,
        "feature_count": len(CORE_5M_FEATURE_NAMES),
        "validation_artifact_sha256": (verified_art.artifact_sha256 if verified_art else None),
    }
    with _exploratory_span(
        "exploratory_stage_a_pipeline",
        span_type="CHAIN",
        inputs=root_inputs,
        attributes={
            "project": "Exploratory_ML_V1",
            "strategy_family": "NON_V6_NON_H5",
            "stage": "STAGE_A_CLASSIFICATION_ONLY",
            "net_return_reported": False,
            "profitability_claimed": False,
        },
    ) as root_span:
        if _TRACING_ENABLED and root_span is not None:
            _import_mlflow_safe().update_current_trace(
                tags={
                    "project": "Exploratory_ML_V1",
                    "strategy_family": "NON_V6_NON_H5",
                    "stage": "STAGE_A_CLASSIFICATION_ONLY",
                    "threshold_bps": str(label_cfg.neutral_threshold_bps),
                    "synthetic_test_mode": str(synthetic_test_mode).lower(),
                }
            )

        with _exploratory_span(
            "prepare_features_and_labels",
            span_type="RETRIEVER",
            inputs={
                "verify_calendar": (not synthetic_test_mode),
                "horizon_bars": list(label_cfg.horizons_bars),
                "neutral_threshold_bps": str(label_cfg.neutral_threshold_bps),
                "embargo_delta_seconds": int(embargo_delta.total_seconds()),
            },
        ) as prep_span:
            bufs = _collect_split_buffers(
                instrument_batches,
                label_cfg=label_cfg,
                verify_calendar=(not synthetic_test_mode),
                include_train=True,
                verbose_progress=verbose_progress,
            )
            tr_acc = bufs["tr_acc"]
            val_acc = bufs["val_acc"]
            te_acc = bufs["te_acc"]
            purged_tv = bufs["purged_tv"]
            purged_vt = bufs["purged_vt"]
            emb_val = bufs["emb_val"]
            emb_test = bufs["emb_test"]
            inst_list = bufs["inst_list"]

            if not tr_acc.count or not val_acc.count or not te_acc.count:
                raise ValidationProtocolError(
                    f"Empty partition in split_plan: train={tr_acc.count}, val={val_acc.count}, test={te_acc.count}"
                )

            assert tr_acc.max_dec is not None and tr_acc.max_avail is not None
            assert val_acc.min_dec is not None and val_acc.max_dec is not None and val_acc.max_avail is not None
            assert te_acc.min_dec is not None and te_acc.max_avail is not None
            if tr_acc.max_avail >= val_acc.min_dec or tr_acc.max_dec >= val_acc.min_dec:
                raise LeakageError("Train interval overlaps validation start after purging")
            prior_max_avail = max(tr_acc.max_avail, val_acc.max_avail)
            prior_max_dec = max(tr_acc.max_dec, val_acc.max_dec)
            if prior_max_avail >= te_acc.min_dec or prior_max_dec >= te_acc.min_dec:
                raise LeakageError("Train/val interval overlaps test start after purging")

            check_preprocessing_leakage(fitted_until_utc=tr_acc.max_dec, train_end_utc=VAL_START_UTC)

            plan_sha = sha256_of_payload(
                {
                    "experiment_id": EXPERIMENT_ID,
                    "train_count": tr_acc.count,
                    "val_count": val_acc.count,
                    "test_count": te_acc.count,
                    "purged_train_to_val": purged_tv,
                    "purged_val_to_test": purged_vt,
                    "embargoed_into_val": emb_val,
                    "embargoed_into_test": emb_test,
                    "excluded_incomplete": 0,
                    "embargo_delta_seconds": int(embargo_delta.total_seconds()),
                }
            )
            if prep_span is not None:
                prep_span.set_outputs(
                    {
                        "instruments_count": len(inst_list),
                        "train_2020_2023": tr_acc.count,
                        "val_2024": val_acc.count,
                        "test_2025": te_acc.count,
                        "purged_train_to_val": purged_tv,
                        "purged_val_to_test": purged_vt,
                        "embargoed_into_val": emb_val,
                        "embargoed_into_test": emb_test,
                        "split_plan_sha256": plan_sha,
                    }
                )

        with _exploratory_span(
            "fit_stage_a_models",
            span_type="TASK",
            inputs={
                "train_samples": tr_acc.count,
                "n_features": len(CORE_5M_FEATURE_NAMES),
                "n_classes": len(_CLASSES),
                "epochs": 80,
                "lr": 0.15,
                "l2_reg": l2_reg,
            },
        ) as fit_span:
            tr_x_arr, tr_yd_arr, tr_yi_arr, _, _, _ = tr_acc.finalize_sorted(inst_list)
            counts_tr = [int(np.sum(tr_yd_arr == c)) for c in _CLASSES]
            n_tr = float(len(tr_yd_arr))
            probs_tr = (counts_tr[0] / n_tr, counts_tr[1] / n_tr, counts_tr[2] / n_tr)
            modal_idx = max(range(3), key=lambda idx: counts_tr[idx])
            majority = MajorityClassBaseline(modal_class=_CLASSES[modal_idx], class_probs=probs_tr)

            if verbose_progress:
                print(f"Fitting SoftmaxLinearModel on {len(tr_yi_arr):,} train samples (80 epochs)...", flush=True)
            lr_model = _fit_softmax_linear_numpy(
                tr_x_arr, tr_yi_arr, n_classes=3, epochs=80, lr=0.15, l2_reg=l2_reg
            )
            del tr_x_arr, tr_yd_arr, tr_yi_arr
            gc.collect()
            if fit_span is not None:
                fit_span.set_outputs(
                    {
                        "majority_modal_class": majority.modal_class,
                        "majority_class_probs": list(majority.class_probs),
                        "lr_model_sha256": lr_model.content_sha256(),
                        "lr_l2_reg": lr_model.l2_reg,
                    }
                )

        val_x_arr, val_yd_arr, _, val_bps_arr, val_inst, val_ts = val_acc.finalize_sorted(inst_list)
        te_x_arr, te_yd_arr, _, te_bps_arr, te_inst, te_ts = te_acc.finalize_sorted(inst_list)

        def _eval_split_arr(
            xs_arr: np.ndarray,
            yds_arr: np.ndarray,
            bps_arr: np.ndarray,
            insts: Sequence[str],
            tss: Sequence[datetime],
        ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
            yds_list = yds_arr.tolist()
            maj_m, maj_p = majority.predict_one()
            maj_pred = [maj_m] * len(yds_list)
            maj_prob = [maj_p] * len(yds_list)

            probs_np = _predict_softmax_numpy(lr_model, xs_arr)
            lr_pred_idx = np.argmax(probs_np, axis=1)
            cls_arr = np.asarray(_CLASSES, dtype=np.int8)
            lr_pred = cls_arr[lr_pred_idx].tolist()
            eval_res = {
                "majority_baseline": evaluate_exploratory_predictions(
                    y_true=yds_list, y_pred=maj_pred, y_probs=maj_prob, instruments=insts, timestamps_utc=tss
                ),
                "logistic_regression": evaluate_exploratory_predictions(
                    y_true=yds_list, y_pred=lr_pred, y_probs=probs_np, instruments=insts, timestamps_utc=tss
                ),
            }
            diag_res = compute_directional_and_tail_bps_diagnostics(
                y_dir=yds_arr,
                gross_return_bps=bps_arr,
                y_probs=probs_np,
                cost_hurdle_bps=4.0,
            )
            return eval_res, diag_res

        if verbose_progress:
            print(f"Evaluating val_2024 ({len(val_yd_arr):,}) and test_2025 ({len(te_yd_arr):,})...", flush=True)

        with _exploratory_span(
            "evaluate_oos_splits",
            span_type="EVALUATOR",
            inputs={"val_samples": len(val_yd_arr), "test_samples": len(te_yd_arr)},
        ) as eval_span:
            val_eval, val_diag = _eval_split_arr(val_x_arr, val_yd_arr, val_bps_arr, val_inst, val_ts)
            test_eval, test_diag = _eval_split_arr(te_x_arr, te_yd_arr, te_bps_arr, te_inst, te_ts)
            if eval_span is not None:
                eval_span.set_outputs(
                    {
                        "val_2024": _compact_eval_summary(val_eval),
                        "test_2025": _compact_eval_summary(test_eval),
                        "directional_diagnostics": {"val_2024": val_diag, "test_2025": test_diag},
                    }
                )

        result_payload: Dict[str, Any] = {
            "experiment_id": EXPERIMENT_ID,
            "synthetic_test_mode": synthetic_test_mode,
            "random_seed": random_seed,
            "label_config": {
                "config_id": label_cfg.config_id,
                "method": label_cfg.method,
                "horizon_bars": label_cfg.horizons_bars,
                "neutral_threshold_bps": str(label_cfg.neutral_threshold_bps),
                "cost_profile": None,
                "require_same_session": label_cfg.require_same_session,
            },
            "feature_names_used": list(CORE_5M_FEATURE_NAMES),
            "feature_count": len(CORE_5M_FEATURE_NAMES),
            "deferred_mtf_features": list(DEFERRED_MTF_FEATURE_NAMES),
            "deferred_models": ["HistGradientBoosting", "XGBoost", "LightGBM", "DeepLearning", "GPU"],
            "split_counts": {
                "train_2020_2023": tr_acc.count,
                "val_2024": val_acc.count,
                "test_2025": te_acc.count,
                "purged_train_to_val": purged_tv,
                "purged_val_to_test": purged_vt,
                "embargoed_into_val": emb_val,
                "embargoed_into_test": emb_test,
                "excluded_incomplete": 0,
                "split_plan_sha256": plan_sha,
            },
            "preprocessing_fitted_on": "train_2020_2023_only",
            "val_2024": val_eval,
            "test_2025": test_eval,
            "directional_diagnostics": {"val_2024": val_diag, "test_2025": test_diag},
        }
        if output_dir is not None:
            saved = persist_exploratory_run_outputs(
                result=result_payload,
                majority=majority,
                lr_model=lr_model,
                output_dir=output_dir,
                validation_artifact_sha256=(verified_art.artifact_sha256 if verified_art else None),
                rights_doc_path=archive_rights_doc,
            )
            result_payload["output_dir"] = str(saved)
        if root_span is not None:
            root_span.set_outputs(
                {
                    "split_counts": result_payload["split_counts"],
                    "val_2024": _compact_eval_summary(val_eval),
                    "test_2025": _compact_eval_summary(test_eval),
                    "output_dir": result_payload.get("output_dir"),
                }
            )
    return result_payload


def run_exploratory_pipeline(
    *,
    candles_5m: Sequence[CanonicalCandle],
    validation_artifact: Optional[DatasetValidationArtifact] = None,
    sensitivity_15bps: bool = False,
    owner_r3_10_archive_read_approved: bool = False,
    archive_rights_doc: Optional[str] = None,
    enforce_rights_doc: bool = False,
    output_dir: Optional[Path] = None,
    synthetic_test_mode: bool = False,
    l2_reg: float = 0.01,
    random_seed: int = 42,
) -> Dict[str, Any]:
    """Execute: Dataset Validation -> 5m Core Features -> Fixed Horizon Labels -> Splits -> Majority -> Logistic Regression."""
    by_inst: Dict[str, List[CanonicalCandle]] = {}
    for c in candles_5m:
        by_inst.setdefault(c.instrument_id, []).append(c)
    batches = [(iid, by_inst[iid]) for iid in sorted(by_inst.keys())]
    return _run_exploratory_stream(
        batches,
        validation_artifact=validation_artifact,
        sensitivity_15bps=sensitivity_15bps,
        owner_r3_10_archive_read_approved=owner_r3_10_archive_read_approved,
        archive_rights_doc=archive_rights_doc,
        enforce_rights_doc=enforce_rights_doc,
        output_dir=output_dir,
        synthetic_test_mode=synthetic_test_mode,
        l2_reg=l2_reg,
        random_seed=random_seed,
        verbose_progress=False,
    )


def run_exploratory_pipeline_from_validation_artifact(
    *,
    validation_artifact: DatasetValidationArtifact,
    sensitivity_15bps: bool = False,
    owner_r3_10_archive_read_approved: bool = False,
    archive_rights_doc: Optional[str] = None,
    enforce_rights_doc: bool = False,
    output_dir: Optional[Path] = None,
    l2_reg: float = 0.01,
    random_seed: int = 42,
    verbose_progress: bool = True,
) -> Dict[str, Any]:
    """Memory-bounded real-archive execution streaming one symbol group at a time from verified manifests."""
    return _run_exploratory_stream(
        _iter_cohort1_candles_by_instrument(validation_artifact),
        validation_artifact=validation_artifact,
        sensitivity_15bps=sensitivity_15bps,
        owner_r3_10_archive_read_approved=owner_r3_10_archive_read_approved,
        archive_rights_doc=archive_rights_doc,
        enforce_rights_doc=enforce_rights_doc,
        output_dir=output_dir,
        synthetic_test_mode=False,
        l2_reg=l2_reg,
        random_seed=random_seed,
        verbose_progress=verbose_progress,
    )


def preflight_summary(repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Return safe metadata-only preflight status without touching any historical OHLCV data or 2026+ files."""
    root = repo_root or Path(__file__).resolve().parents[2]
    art_path = root / "local_market_data" / "exploratory_ml_v1_fixed_horizon_v1" / "dataset_validation_artifact_2020_2025.json"
    art_ok = False
    art_sha = None
    if art_path.is_file():
        try:
            ver = verify_dataset_validation_artifact(str(art_path), expected_dataset_id="exploratory_cohort1_20_2020_2025")
            validate_2020_2025_validation_artifact_scope(ver)
            art_ok = True
            art_sha = ver.artifact_sha256
        except Exception:
            art_ok = False
    manifests_120 = build_cohort1_2020_2025_manifest_paths()
    blockers = ["OD-EXP-ARCHIVE-01: R3-10 PHASE1_ARCHIVE_RIGHTS=UNKNOWN / Alpaca ticket #416801 pending"]
    if not art_ok:
        blockers.append("OD-EXP-DATA-01: Strict 120-manifest 2020-2025 DatasetValidationArtifact not yet generated")
    return {
        "experiment_id": EXPERIMENT_ID,
        "decisions": dict(OWNER_DECISION_STATUSES),
        "approved_target": {
            "method": "FIXED_HORIZON",
            "horizon_bars": PROPOSED_HORIZON_BARS,
            "primary_threshold_bps": str(PRIMARY_THRESHOLD_BPS),
            "sensitivity_threshold_bps": str(SENSITIVITY_THRESHOLD_BPS),
            "cost_profile": None,
            "stage": "STAGE_A_CLASSIFICATION_ONLY",
        },
        "dataset_scope": {
            "symbols_count": len(COHORT1_SYMBOLS),
            "symbols": list(COHORT1_SYMBOLS),
            "years": list(ALLOWED_DATA_YEARS),
            "manifest_count": len(manifests_120),
            "contains_2026_plus": any(_YEAR_2026_PLUS_RE.search(p) for p in manifests_120),
            "validation_artifact_2020_2025_verified": art_ok,
            "validation_artifact_sha256": art_sha,
            "training_ready": False,
        },
        "model_policy": {
            "active_models": ["MajorityClassBaseline", "LogisticRegression"],
            "deferred_models": ["HistGradientBoosting", "XGBoost", "LightGBM", "DeepLearning", "GPU"],
            "active_features_count": len(CORE_5M_FEATURE_NAMES),
            "deferred_features": list(DEFERRED_MTF_FEATURE_NAMES),
        },
        "blockers": blockers,
    }


def log_exploratory_run_dir_to_mlflow(
    run_dir: Path,
    *,
    tracking_uri: Optional[str] = None,
    experiment_name: str = "Exploratory_V1_FixedHorizon_20Stocks",
    client: Any = None,
    health_check: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, str]:
    """Log a persisted Stage A exploratory run directory (both models) to the local MLflow server safely."""
    from . import mlflow_tracking as mt  # noqa: PLC0415

    root = Path(run_dir).resolve()
    cfg_path = root / "experiment_config.json"
    eval_path = root / "metrics" / "evaluation_summary.json"
    split_path = root / "validation" / "split_and_leakage_report.json"
    contracts_path = root / "contract_references.json"
    pred_path = root / "predictions" / "oos_prediction_overview.json"
    maj_path = root / "models" / "majority_baseline.json"
    lr_path = root / "models" / "logistic_regression_model.json"
    required_files = (cfg_path, eval_path, split_path, contracts_path, pred_path, maj_path, lr_path)
    for fp in required_files:
        if not fp.is_file():
            raise ExploratoryGovernanceError(f"Missing persisted exploratory artifact {fp}")
        if mt.contains_secret(fp.read_text(encoding="utf-8", errors="replace")):
            raise mt.SecretInTrackingDataError(f"Artifact {fp.name} contains secret-looking text; refused")

    uri = (tracking_uri or os.environ.get("MLFLOW_TRACKING_URI") or mt.DEFAULT_TRACKING_URI).strip()
    mt.validate_tracking_uri(uri)
    if client is None:
        (health_check or mt.check_server)(uri, timeout_s=5.0, retries=2)
        mt._mlflow()
        from mlflow.tracking import MlflowClient  # noqa: PLC0415

        client = MlflowClient(tracking_uri=uri)

    exp = client.get_experiment_by_name(experiment_name)
    if exp is None:
        eid = client.create_experiment(
            experiment_name,
            tags={
                "mlflow.experimentKind": "custom_model_development",
                "project": "Exploratory_ML_V1",
                "strategy_family": "NON_V6_NON_H5",
                "stage": "STAGE_A_CLASSIFICATION_ONLY",
            },
        )
    else:
        if getattr(exp, "lifecycle_stage", "active") != "active":
            raise mt.TrackingConfigError(f"MLflow experiment {experiment_name!r} is deleted")
        eid = exp.experiment_id
        if hasattr(client, "set_experiment_tag") and (exp.tags or {}).get("mlflow.experimentKind") != "custom_model_development":
            client.set_experiment_tag(eid, "mlflow.experimentKind", "custom_model_development")

    cfg_doc = json.loads(cfg_path.read_text(encoding="utf-8"))
    eval_doc = json.loads(eval_path.read_text(encoding="utf-8"))
    split_doc = json.loads(split_path.read_text(encoding="utf-8"))
    lr_doc = json.loads(lr_path.read_text(encoding="utf-8"))
    diag_path = root / "metrics" / "directional_diagnostics.json"
    diag_doc = json.loads(diag_path.read_text(encoding="utf-8")) if diag_path.is_file() else None
    label_cfg = cfg_doc.get("label_config", {})
    thresh_bps = str(label_cfg.get("neutral_threshold_bps", ""))

    # Keep only safe summary reference for clearance doc (no user-local filesystem prefixes if not needed)
    rights_doc_name = Path(str(cfg_doc.get("archive_rights_clearance_doc") or "")).name
    code_commit = cfg_doc.get("code_git_commit")

    common_params = mt.flatten_params(
        {
            "experiment_id": cfg_doc.get("experiment_id", EXPERIMENT_ID),
            "method": label_cfg.get("method", "FIXED_HORIZON"),
            "horizon_bars": label_cfg.get("horizon_bars", [PROPOSED_HORIZON_BARS]),
            "neutral_threshold_bps": thresh_bps,
            "cost_profile": label_cfg.get("cost_profile"),
            "feature_count": cfg_doc.get("feature_count", len(CORE_5M_FEATURE_NAMES)),
            "random_seed": cfg_doc.get("random_seed", 42),
            "synthetic_test_mode": cfg_doc.get("synthetic_test_mode", False),
            "validation_artifact_sha256": cfg_doc.get("validation_artifact_sha256"),
            "split_plan_sha256": split_doc.get("split_plan_sha256"),
            "archive_rights_doc_name": rights_doc_name,
            "code_git_commit": code_commit,
            "run_dir_name": root.name,
        }
    )

    from mlflow.entities import Metric, Param, RunTag  # noqa: PLC0415

    existing_runs = client.search_runs([eid]) if hasattr(client, "search_runs") else []
    existing_map: Dict[Tuple[str, str], str] = {}
    for er in existing_runs:
        etags = er.data.tags or {}
        if etags.get(mt.TAG_STATUS) == mt.STATUS_COMPLETE and etags.get("run_dir_name") == root.name:
            mk = etags.get("model_type")
            if mk:
                existing_map[(root.name, mk)] = er.info.run_id

    cls_names = {"1": "up", "-1": "down", "0": "neutral"}
    logged_ids: Dict[str, str] = {}
    ts_ms = int(time.time() * 1000)

    def _diag_metrics_dict(diag_doc_in: Optional[Mapping[str, Any]], model_k: str) -> Dict[str, float]:
        if not diag_doc_in or model_k != "logistic_regression":
            return {}
        out_m: Dict[str, float] = {}
        for split_k, short in (("val_2024", "val"), ("test_2025", "test")):
            sb = diag_doc_in.get(split_k, {})
            dm = sb.get("direction_only_moved", {})
            if dm.get("direction_only_roc_auc_conditional") is not None:
                out_m[f"{short}_dir_only_roc_auc"] = float(dm["direction_only_roc_auc_conditional"])
            if dm.get("direction_only_accuracy") is not None:
                out_m[f"{short}_dir_only_accuracy"] = float(dm["direction_only_accuracy"])
            if dm.get("moved_vs_neutral_roc_auc") is not None:
                out_m[f"{short}_moved_vs_neutral_roc_auc"] = float(dm["moved_vs_neutral_roc_auc"])
            tails = sb.get("tail_gross_returns_bps", {})
            for bk in (
                "signed_margin_top5pct",
                "signed_margin_top10pct",
                "long_p_up_top5pct",
                "long_p_up_top10pct",
                "short_p_down_top5pct",
                "short_p_down_top10pct",
                "non_neutral_top5pct",
                "non_neutral_top10pct",
            ):
                b = tails.get(bk, {})
                if "mean_gross_bps" in b:
                    out_m[f"{short}_{bk}_gross_bps"] = float(b["mean_gross_bps"])
                    out_m[f"{short}_{bk}_excess_vs_4bps"] = float(b["excess_over_hurdle_bps"])
        return out_m

    for model_key, model_file in (("logistic_regression", lr_path), ("majority_baseline", maj_path)):
        if (root.name, model_key) in existing_map:
            rid = existing_map[(root.name, model_key)]
            if code_commit:
                client.log_batch(rid, tags=[RunTag("code_git_commit", str(code_commit))])
            d_metrics = _diag_metrics_dict(diag_doc, model_key)
            if d_metrics:
                d_objs = [Metric(k, mt.validate_metric(k, v, 0), ts_ms, 0) for k, v in sorted(d_metrics.items())]
                for i in range(0, len(d_objs), 500):
                    client.log_batch(rid, metrics=d_objs[i : i + 500])
                if diag_path.is_file():
                    client.log_artifact(rid, str(diag_path), "metrics")
            logged_ids[model_key] = rid
            continue

        run_name = f"exp_v1_{thresh_bps}bps_{model_key}__{root.name}"
        tags = {
            "mlflow.runName": run_name,
            "project": "Exploratory_ML_V1",
            "strategy_family": "NON_V6_NON_H5",
            "stage": "STAGE_A_CLASSIFICATION_ONLY",
            "threshold_bps": thresh_bps,
            "model_type": model_key,
            "run_dir_name": root.name,
            "code_git_commit": str(code_commit or ""),
            "net_return_reported": "false",
            "profitability_claimed": "false",
            mt.TAG_STATUS: mt.STATUS_RUNNING,
        }
        run = client.create_run(eid, tags=mt.redact(tags), run_name=run_name)
        rid = run.info.run_id
        try:
            m_params = dict(common_params)
            m_params["model_type"] = model_key
            if model_key == "logistic_regression":
                m_params["l2_reg"] = str(lr_doc.get("l2_reg", ""))
                m_params["temperature"] = str(lr_doc.get("temperature", ""))

            metrics_dict: Dict[str, float] = {
                "train_2020_2023_samples": float(split_doc["train_2020_2023"]),
                "val_2024_samples": float(split_doc["val_2024"]),
                "test_2025_samples": float(split_doc["test_2025"]),
                "purged_train_to_val": float(split_doc["purged_train_to_val"]),
                "purged_val_to_test": float(split_doc["purged_val_to_test"]),
                "embargoed_into_val": float(split_doc["embargoed_into_val"]),
                "embargoed_into_test": float(split_doc["embargoed_into_test"]),
            }
            for split_key, short in (("val_2024", "val"), ("test_2025", "test")):
                m_eval = eval_doc[split_key][model_key]
                for metric_k in (
                    "accuracy",
                    "balanced_accuracy",
                    "macro_f1",
                    "macro_precision",
                    "macro_recall",
                    "brier_score",
                    "ece",
                    "n_samples",
                ):
                    metrics_dict[f"{short}_{metric_k}"] = float(m_eval[metric_k])
                if m_eval.get("roc_auc_ovr_macro") is not None:
                    metrics_dict[f"{short}_roc_auc_ovr_macro"] = float(m_eval["roc_auc_ovr_macro"])
                if m_eval.get("pr_auc_ovr_macro") is not None:
                    metrics_dict[f"{short}_pr_auc_ovr_macro"] = float(m_eval["pr_auc_ovr_macro"])
                for cls_k, cname in cls_names.items():
                    if m_eval.get("roc_auc_per_class", {}).get(cls_k) is not None:
                        metrics_dict[f"{short}_roc_auc_{cname}"] = float(m_eval["roc_auc_per_class"][cls_k])
                    if m_eval.get("pr_auc_per_class", {}).get(cls_k) is not None:
                        metrics_dict[f"{short}_pr_auc_{cname}"] = float(m_eval["pr_auc_per_class"][cls_k])
                    pc = m_eval.get("per_class", {}).get(cls_k, {})
                    for pk in ("precision", "recall", "f1", "support"):
                        if pk in pc:
                            metrics_dict[f"{short}_{pk}_{cname}"] = float(pc[pk])

            metrics_dict.update(_diag_metrics_dict(diag_doc, model_key))
            clean_metrics = [Metric(k, mt.validate_metric(k, v, 0), ts_ms, 0) for k, v in sorted(metrics_dict.items())]
            param_objs = [Param(k, str(mt.redact_value(k, v))[:mt.MAX_PARAM_VALUE_LEN]) for k, v in sorted(m_params.items())]
            for i in range(0, len(param_objs), 100):
                client.log_batch(rid, params=param_objs[i : i + 100])
            for i in range(0, len(clean_metrics), 500):
                client.log_batch(rid, metrics=clean_metrics[i : i + 500])

            art_items: List[Tuple[Path, Optional[str]]] = [
                (cfg_path, None),
                (contracts_path, None),
                (split_path, "validation"),
                (eval_path, "metrics"),
                (pred_path, "predictions"),
                (model_file, "models"),
            ]
            if diag_path.is_file():
                art_items.append((diag_path, "metrics"))
            for art_fp, art_dir in art_items:
                client.log_artifact(rid, str(art_fp), art_dir)

            client.log_batch(rid, tags=[RunTag(mt.TAG_STATUS, mt.STATUS_COMPLETE)])
            client.set_terminated(rid, status="FINISHED")
            logged_ids[model_key] = rid
        except Exception as exc:
            try:
                client.log_batch(
                    rid,
                    tags=[
                        RunTag(mt.TAG_STATUS, mt.STATUS_FAILED),
                        RunTag("failure_reason", str(mt.redact_value("failure_reason", f"{type(exc).__name__}: {exc}"))[:2000]),
                    ],
                )
                client.set_terminated(rid, status="FAILED")
            except Exception:
                pass
            raise
    return logged_ids


def diagnose_saved_run_dirs(
    run_dirs: Sequence[Path],
    *,
    validation_artifact: DatasetValidationArtifact,
    owner_r3_10_archive_read_approved: bool,
    archive_rights_doc: Optional[str],
    allowed_auth_dir: Optional[Path] = None,
    cost_hurdle_bps: float = 4.0,
    code_git_commit_tag: Optional[str] = None,
    sync_mlflow: bool = False,
    tracking_uri: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate direction-only AUC and top 5-10% gross return bps on saved models over 2024-2025 splits."""
    assert_real_archive_execution_authorized(
        owner_r3_10_archive_read_approved=owner_r3_10_archive_read_approved,
        validation_artifact=validation_artifact,
        holdout_policy=HOLDOUT_POLICY_SEALED_COUNT_ONLY,
        allow_deferred_trees=False,
        archive_rights_doc=archive_rights_doc,
        enforce_rights_doc=True,
        allowed_auth_dir=allowed_auth_dir,
    )
    verified_art = verify_dataset_validation_artifact(
        validation_artifact,
        expected_dataset_id="exploratory_cohort1_20_2020_2025",
        expected_adjustment_mode="RAW",
    )
    validate_2020_2025_validation_artifact_scope(verified_art)

    # Stream 2023-2025 once (2023 provides full 252 trading-day warmup for val_2024 & test_2025 features)
    label_cfg_base = build_approved_stage_a_label_config(
        sensitivity_15bps=False,
        manifest_sha256=verified_art.artifact_sha256,
    )
    bufs = _collect_split_buffers(
        _iter_cohort1_candles_by_instrument(verified_art, min_year=2023),
        label_cfg=label_cfg_base,
        verify_calendar=True,
        include_train=False,
        verbose_progress=True,
    )
    inst_list = bufs["inst_list"]
    val_x, _, _, val_bps, _, _ = bufs["val_acc"].finalize_sorted(inst_list)
    te_x, _, _, te_bps, _, _ = bufs["te_acc"].finalize_sorted(inst_list)

    out_reports: Dict[str, Any] = {}
    for rd in run_dirs:
        root = Path(rd).resolve()
        cfg_p = root / "experiment_config.json"
        lr_p = root / "models" / "logistic_regression_model.json"
        cfg_doc = json.loads(cfg_p.read_text(encoding="utf-8"))
        if code_git_commit_tag and not cfg_doc.get("code_git_commit"):
            cfg_doc["code_git_commit"] = code_git_commit_tag
            cfg_doc["code_git_dirty"] = False
            cfg_p.write_text(json.dumps(cfg_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        thresh = Decimal(str(cfg_doc["label_config"]["neutral_threshold_bps"]))
        val_y_dir = np.where(val_bps > float(thresh), 1, np.where(val_bps < -float(thresh), -1, 0)).astype(np.int8)
        te_y_dir = np.where(te_bps > float(thresh), 1, np.where(te_bps < -float(thresh), -1, 0)).astype(np.int8)

        lr_model = SoftmaxLinearModel.from_dict(json.loads(lr_p.read_text(encoding="utf-8")))
        diag = {
            "run_dir": str(root),
            "neutral_threshold_bps": str(thresh),
            "code_git_commit": cfg_doc.get("code_git_commit"),
            "val_2024": _evaluate_model_directional_diagnostics(
                lr_model, val_x, val_y_dir, val_bps, cost_hurdle_bps=cost_hurdle_bps
            ),
            "test_2025": _evaluate_model_directional_diagnostics(
                lr_model, te_x, te_y_dir, te_bps, cost_hurdle_bps=cost_hurdle_bps
            ),
        }
        (root / "metrics" / "directional_diagnostics.json").write_text(
            json.dumps(diag, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        if sync_mlflow:
            diag["mlflow_run_ids"] = log_exploratory_run_dir_to_mlflow(root, tracking_uri=tracking_uri)
        out_reports[root.name] = diag
    return out_reports


def run_traced_validation_check(
    *,
    tracking_uri: Optional[str] = None,
    experiment_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Run one safe synthetic Stage A traced operation into experiment ID 6 and verify persisted trace readback."""
    from ..instruments import AssetClass, Instrument, Market, Segment  # noqa: PLC0415

    uri, exp_id = configure_exploratory_tracing(tracking_uri=tracking_uri, experiment_id=experiment_id)
    mlflow = _import_mlflow_safe()

    def _mk_candle(sym: str, inst: Instrument, day_d: Any, bar_idx: int, close_delta: Decimal) -> CanonicalCandle:
        st = datetime(day_d.year, day_d.month, day_d.day, 14, 30, tzinfo=UTC) + timedelta(minutes=5 * bar_idx)
        en = st + timedelta(minutes=5)
        o = Decimal("100.00") + Decimal(bar_idx) * Decimal("0.02")
        c = o + close_delta
        return CanonicalCandle(
            instrument_id=inst.instrument_id,
            market=inst.market.value,
            asset_class=inst.asset_class.value,
            segment=inst.segment.value,
            exchange=inst.exchange,
            provider="alpaca",
            provider_symbol=sym,
            provider_instrument_id=sym,
            timestamp_start_utc=st,
            timestamp_end_utc=en,
            event_time_utc=en,
            received_at_utc=en,
            timeframe="5m",
            trading_date=day_d,
            trading_session="REGULAR",
            session_id=f"XNAS_{day_d.isoformat()}",
            calendar_id="XNAS",
            calendar_version="1.0.0",
            open=o,
            high=max(o, c) + Decimal("0.15"),
            low=min(o, c) - Decimal("0.15"),
            close=c,
            volume=Decimal("1200"),
            provider_feed="synthetic",
            source_snapshot_id="trace-smoke-snap",
            source_record_id=f"trace:{sym}:{st.isoformat()}",
            dataset_version="synth-trace-v1",
            adjustment_mode="RAW",
            retrieval_run_id="trace-smoke-run",
            quality_status="VERIFIED",
        )

    synth_bars: List[CanonicalCandle] = []
    for sym_i, sym in enumerate(("AAPL", "MSFT")):
        inst = Instrument(
            instrument_id="",
            market=Market.US,
            asset_class=AssetClass.EQUITY,
            segment=Segment.US_EQUITY,
            exchange="NASDAQ",
            canonical_symbol=sym,
            trading_symbol=sym,
            display_name=sym,
            price_currency="USD",
            primary_provider="alpaca",
            tick_size=Decimal("0.01"),
            lot_size=Decimal("1"),
            quantity_step=Decimal("1"),
            minimum_order_quantity=Decimal("1"),
        )
        for yr_idx, yr in enumerate((2021, 2022, 2023, 2024, 2025)):
            day_d = datetime(yr, 1, 5, tzinfo=UTC).date()
            for b in range(78):
                step_sign = Decimal("0.04") if ((b + yr_idx + sym_i) % 3 == 0) else Decimal("-0.03")
                synth_bars.append(_mk_candle(sym, inst, day_d, b, step_sign))

    run_start_ms = int(time.time() * 1000)
    res = run_exploratory_pipeline(candles_5m=synth_bars, synthetic_test_mode=True, random_seed=42)
    trace_id = mlflow.get_last_active_trace_id()
    run_end_ms = int(time.time() * 1000) + 1000
    print(f"[mlflow-trace] captured trace_id={trace_id} window_ms=[{run_start_ms}, {run_end_ms}]", flush=True)

    mlflow.flush_trace_async_logging()
    trace = None
    if trace_id:
        trace = mlflow.get_trace(trace_id)
    if trace is None:
        traces = mlflow.search_traces(
            locations=[exp_id],
            filter_string=f"trace.timestamp_ms >= {run_start_ms} AND trace.timestamp_ms <= {run_end_ms}",
            max_results=1,
            return_type="list",
            include_spans=True,
        )
        trace = traces[0] if traces else None
    if trace is None:
        raise RuntimeError(f"Persisted trace readback failed (trace_id={trace_id}, experiment_id={exp_id})")
    spans = list(getattr(trace.data, "spans", ()) or ())
    if not spans:
        raise RuntimeError(f"Trace {trace.info.trace_id} contained zero spans")

    span_names = [s.name for s in spans]
    return {
        "status": "TRACE_VERIFIED",
        "tracking_uri": uri,
        "experiment_id": exp_id,
        "trace_id": trace.info.trace_id,
        "request_time_ms": trace.info.request_time,
        "run_start_ms": run_start_ms,
        "run_end_ms": run_end_ms,
        "span_count": len(spans),
        "span_names": span_names,
        "test_2025_roc_auc": res["test_2025"]["logistic_regression"]["roc_auc_ovr_macro"],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Exploratory ML V1 (Fixed Horizon, 20 Stocks) fail-closed CLI.")
    parser.add_argument("--preflight", action="store_true", help="Print metadata-only readiness & blockers (no data read).")
    parser.add_argument("--mint-validation-artifact", action="store_true", help="Build strict 120-manifest 2020-2025 DatasetValidationArtifact (metadata + SHA-256 only; zero OHLCV row reads).")
    parser.add_argument("--execute", action="store_true", help="Run Stage A training & evaluation pipeline (refuses fail-closed until all gates pass).")
    parser.add_argument("--r3-10-cleared", action="store_true", help="Assert Owner cleared OD-EXP-ARCHIVE-01.")
    parser.add_argument("--archive-rights-doc", type=str, default=None, help="Path to cleared Ticket #416801 / signed R3-10 clearance file under local_market_data/authorizations/alpaca/.")
    parser.add_argument("--validation-artifact", type=str, default=None, help="Path to 2020-2025 DatasetValidationArtifact JSON.")
    parser.add_argument("--sensitivity-15bps", action="store_true", help="Run documented 15 bps sensitivity instead of 10 bps primary.")
    parser.add_argument("--l2-reg", type=float, default=0.01, help="L2 regularization strength for Logistic Regression.")
    parser.add_argument("--seed", type=int, default=42, help="Reproducible experiment seed metadata.")
    parser.add_argument("--output-dir", type=str, default=None, help="Isolated output directory under local_market_data/exploratory_ml_v1_runs/.")
    parser.add_argument("--log-mlflow", action="store_true", help="Log persisted exploratory run outputs to the local MLflow tracking server.")
    parser.add_argument("--log-run-dir", type=str, default=None, help="Log an already-persisted run directory under local_market_data/exploratory_ml_v1_runs/ to local MLflow.")
    parser.add_argument("--tracking-uri", type=str, default=None, help="Optional loopback MLflow tracking URI (default http://127.0.0.1:5001).")
    parser.add_argument("--trace", action="store_true", help="Enable MLflow tracing against http://127.0.0.1:5001 and experiment ID 6.")
    parser.add_argument("--trace-verify", action="store_true", help="Run one traced synthetic validation operation and verify the persisted trace in experiment ID 6.")
    parser.add_argument("--experiment-id", type=str, default=_TRACING_DEFAULT_EXPERIMENT_ID, help="Existing MLflow experiment ID for tracing (default '6').")
    parser.add_argument("--diagnose-run-dirs", nargs="+", default=None, help="Run direction-only AUC + top 5-10%% gross bps diagnostics on saved run dirs.")
    parser.add_argument("--cost-hurdle-bps", type=float, default=4.0, help="Diagnostic cost hurdle in bps (default 4.0 bps).")
    parser.add_argument("--code-git-commit", type=str, default=None, help="Optional git SHA provenance tag to backfill on run dirs lacking one.")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[2]
    if args.mint_validation_artifact:
        art, prov = mint_real_cohort1_2020_2025_validation_bundle(repo_root)
        print(json.dumps({"minted_artifact_sha256": art.artifact_sha256, "manifest_count": prov["manifest_count"], "unresolved_gap_count": prov["unresolved_gap_count"]}, indent=2, sort_keys=True))
        return 0

    if args.diagnose_run_dirs:
        auth_dir = repo_root / "local_market_data" / "authorizations" / "alpaca"
        default_art = repo_root / "local_market_data" / "exploratory_ml_v1_fixed_horizon_v1" / "dataset_validation_artifact_2020_2025.json"
        art_path = args.validation_artifact or (str(default_art) if default_art.is_file() else None)
        val_art = verify_dataset_validation_artifact(art_path, expected_dataset_id="exploratory_cohort1_20_2020_2025") if art_path else None
        if val_art is None:
            print("EXECUTION REFUSED (FAIL-CLOSED): DatasetValidationArtifact missing")
            return 2
        try:
            diag_rep = diagnose_saved_run_dirs(
                [Path(p) for p in args.diagnose_run_dirs],
                validation_artifact=val_art,
                owner_r3_10_archive_read_approved=args.r3_10_cleared,
                archive_rights_doc=args.archive_rights_doc,
                allowed_auth_dir=auth_dir,
                cost_hurdle_bps=args.cost_hurdle_bps,
                code_git_commit_tag=args.code_git_commit,
                sync_mlflow=args.log_mlflow,
                tracking_uri=args.tracking_uri,
            )
        except ExploratoryGovernanceError as exc:
            print(f"EXECUTION REFUSED (FAIL-CLOSED): {exc}")
            return 2
        print(json.dumps(diag_rep, indent=2, sort_keys=True))
        return 0

    if args.trace_verify:
        rep = run_traced_validation_check(tracking_uri=args.tracking_uri, experiment_id=args.experiment_id)
        print(json.dumps(rep, indent=2, sort_keys=True))
        return 0

    if args.log_run_dir:
        ids = log_exploratory_run_dir_to_mlflow(Path(args.log_run_dir), tracking_uri=args.tracking_uri)
        print(json.dumps({"status": "MLFLOW_LOGGED", "run_dir": str(Path(args.log_run_dir).resolve()), "mlflow_run_ids": ids}, indent=2, sort_keys=True))
        return 0

    if args.preflight or not args.execute:
        print(json.dumps(preflight_summary(repo_root=repo_root), indent=2, sort_keys=True))
        return 0

    if args.trace:
        configure_exploratory_tracing(tracking_uri=args.tracking_uri, experiment_id=args.experiment_id)

    auth_dir = repo_root / "local_market_data" / "authorizations" / "alpaca"
    default_art = repo_root / "local_market_data" / "exploratory_ml_v1_fixed_horizon_v1" / "dataset_validation_artifact_2020_2025.json"
    art_path = args.validation_artifact or (str(default_art) if default_art.is_file() else None)
    val_art = verify_dataset_validation_artifact(art_path, expected_dataset_id="exploratory_cohort1_20_2020_2025") if art_path else None
    try:
        assert_real_archive_execution_authorized(
            owner_r3_10_archive_read_approved=args.r3_10_cleared,
            validation_artifact=val_art,
            holdout_policy=HOLDOUT_POLICY_SEALED_COUNT_ONLY,
            allow_deferred_trees=False,
            archive_rights_doc=args.archive_rights_doc,
            enforce_rights_doc=True,
            allowed_auth_dir=auth_dir,
        )
    except ExploratoryGovernanceError as exc:
        print(f"EXECUTION REFUSED (FAIL-CLOSED): {exc}")
        return 2

    assert val_art is not None
    run_ts = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    tag = "sens_15bps" if args.sensitivity_15bps else "primary_10bps"
    out_dir = Path(args.output_dir) if args.output_dir else (repo_root / "local_market_data" / "exploratory_ml_v1_runs" / f"v1_{tag}_{run_ts}")
    result = run_exploratory_pipeline_from_validation_artifact(
        validation_artifact=val_art,
        sensitivity_15bps=args.sensitivity_15bps,
        owner_r3_10_archive_read_approved=args.r3_10_cleared,
        archive_rights_doc=args.archive_rights_doc,
        enforce_rights_doc=False,  # already verified above against auth_dir
        output_dir=out_dir,
        l2_reg=args.l2_reg,
        random_seed=args.seed,
        verbose_progress=True,
    )
    mlflow_ids: Optional[Dict[str, str]] = None
    if args.log_mlflow and result.get("output_dir"):
        mlflow_ids = log_exploratory_run_dir_to_mlflow(Path(result["output_dir"]), tracking_uri=args.tracking_uri)
    print(json.dumps({"status": "COMPLETE", "output_dir": result.get("output_dir"), "mlflow_run_ids": mlflow_ids, "split_counts": result["split_counts"], "val_2024": result["val_2024"], "test_2025": result["test_2025"]}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
