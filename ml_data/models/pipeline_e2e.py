"""End-to-end Phase 2+ ML training, walk-forward validation, benchmark comparison, and artifact persistence."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path as _Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

# Canonical repository-level single-use SQLite ledger path (Docs: PHASE0_DECISION_REGISTER §5.6 / §8.9 & mlflow_tracking ROOT)
CANONICAL_HOLDOUT_LEDGER_PATH: _Path = (
    _Path(__file__).resolve().parents[2] / "local_market_data" / "holdout_evaluation_ledger.sqlite3"
)

HOLDOUT_LEDGER_KIND_CANONICAL = "CANONICAL"
HOLDOUT_LEDGER_KIND_ISOLATED_TEST = "ISOLATED_TEST"
HOLDOUT_LEDGER_KIND_DIAGNOSTIC = "DIAGNOSTIC"


def _is_canonical_holdout_ledger(path: "_Path") -> bool:
    """True when ``path`` designates CANONICAL_HOLDOUT_LEDGER_PATH (symlinks, ``..`` and case on Windows normalised)."""
    return os.path.normcase(str(_Path(path).resolve())) == os.path.normcase(str(CANONICAL_HOLDOUT_LEDGER_PATH.resolve()))


def classify_holdout_ledger(
    holdout_ledger_path: Optional[str],
    *,
    unsafe_diagnostic_mode: bool,
    isolated_test_ledger: bool,
) -> str:
    """Fail-closed single-use holdout ledger routing (Stage 0 S0-R02).

    * non-diagnostic, non-isolated (canonical) runs MUST use CANONICAL_HOLDOUT_LEDGER_PATH: a fresh path would
      silently restart the evaluate-once guarantee;
    * ``isolated_test_ledger=True`` is an explicit synthetic-test opt-in and may NEVER target the canonical path;
    * ``unsafe_diagnostic_mode`` may never target the canonical path.
    """
    if not isinstance(isolated_test_ledger, bool):
        raise ValidationProtocolError(
            f"isolated_test_ledger must be a bool, got {type(isolated_test_ledger).__name__}"
        )
    if not isinstance(unsafe_diagnostic_mode, bool):
        raise ValidationProtocolError(
            f"unsafe_diagnostic_mode must be a bool, got {type(unsafe_diagnostic_mode).__name__}"
        )
    if holdout_ledger_path is None or not str(holdout_ledger_path).strip():
        raise ValidationProtocolError(
            "Final holdout evaluation requires an explicit persistent holdout_ledger_path "
            "(per-output_dir fallback disabled; pass CANONICAL_HOLDOUT_LEDGER_PATH for canonical evaluation "
            "or an explicit isolated tmp_path ledger with isolated_test_ledger=True for synthetic tests)"
        )
    canonical = _is_canonical_holdout_ledger(_Path(holdout_ledger_path))
    if unsafe_diagnostic_mode:
        if canonical:
            raise ValidationProtocolError("unsafe_diagnostic_mode cannot write to CANONICAL_HOLDOUT_LEDGER_PATH")
        return HOLDOUT_LEDGER_KIND_DIAGNOSTIC
    if isolated_test_ledger:
        if canonical:
            raise ValidationProtocolError(
                "isolated_test_ledger=True cannot target CANONICAL_HOLDOUT_LEDGER_PATH"
            )
        return HOLDOUT_LEDGER_KIND_ISOLATED_TEST
    if not canonical:
        raise ValidationProtocolError(
            "Non-diagnostic final holdout evaluation must use CANONICAL_HOLDOUT_LEDGER_PATH; a different ledger path "
            "would restart the evaluate-once guarantee (pass isolated_test_ledger=True only for synthetic tests)"
        )
    return HOLDOUT_LEDGER_KIND_CANONICAL

from ..charts.hashing import sha256_of_payload
from ..features.builder import FeatureSnapshot, build_point_in_time_features
from ..labels import LabelConfig
from ..labels.models import LabelRecord
from ..labels.splits import purged_embargo_split, validate_no_leakage
from ..pipeline.training_gate import (
    DatasetValidationArtifact,
    TrainingGateError,
    TrainingReadinessReport,
    verify_dataset_validation_artifact,
)
from ..predictions.provenance import DecisionPolicyArtifact, ModelArtifact
from ..research.exceptions import ValidationProtocolError
from ..research.labels_contract import (
    ExecutionAssumptionContract,
    generate_contract_bound_labels,
)
from ..research.validation import (
    HOLDOUT_POLICY_ACCESSIBLE,
    HOLDOUT_POLICY_SEALED_COUNT_ONLY,
    AcceptanceDecision,
    HoldoutEvaluationLedger,
    LeakageAuditReport,
    ModelAcceptanceThresholds,
    PredictionOutcomeSample,
    ValidationMetrics,
    ValidationProtocolConfig,
    WalkForwardPlan,
    _hash_records,
    bind_holdout_samples_to_plan,
    bind_oos_samples_to_plan,
    build_walk_forward_folds,
    compute_validation_metrics,
    evaluate_model_acceptance,
    run_leakage_audit,
)
from ..storage.canonical_schema import CanonicalCandle
from ..storage.parquet import win_long_path
from .base import TemperatureCalibrationResult, fit_temperature_scaling, save_model_artifact
from .benchmarks import SCANNER_V6_BENCHMARK_KIND, buy_and_hold_benchmark, momentum_ema_benchmark, scanner_v6_proxy_benchmark
from .components import (
    ControlledOnlineLearner,
    ControlledOnlineLearnerResult,
    FusionModel,
    NumericalModel,
    OutcomeModel,
    RegimeModel,
    VisionModel,
    validate_and_extract_feature_vector,
)

_EVENT_OUTCOME_TO_CLASS: Dict[str, int] = {
    "TARGET_FIRST": 0,
    "STOP_FIRST": 1,
    "HORIZON_EXIT": 2,
}


@dataclass(frozen=True)
class EndToEndMLReport:
    dataset_id: str
    run_id: str
    feature_count: int
    label_count: int
    fold_count: int
    leakage_audit: LeakageAuditReport
    fusion_metrics: ValidationMetrics
    numerical_metrics: ValidationMetrics
    scanner_v6_metrics: ValidationMetrics
    momentum_metrics: ValidationMetrics
    buy_and_hold_metrics: ValidationMetrics
    acceptance_decision: AcceptanceDecision
    model_artifacts: Dict[str, ModelArtifact]
    online_proposal: Optional[ControlledOnlineLearnerResult]
    report_json_path: str
    report_md_path: str
    diagnostic_mode: bool = False
    validation_artifact_sha256: Optional[str] = None
    target_horizons: Tuple[int, ...] = ()
    model_artifacts_by_horizon: Dict[int, Dict[str, ModelArtifact]] = field(default_factory=dict)
    horizon_metrics: Dict[int, Dict[str, ValidationMetrics]] = field(default_factory=dict)
    oof_fusion_samples_count: int = 0
    ambiguous_outcome_skipped_count: int = 0
    outcome_labeling_mode: str = "TRIPLE_BARRIER_EVENT_BASED"
    holdout_evaluated: bool = False
    holdout_metrics: Optional[ValidationMetrics] = None
    holdout_decision: Optional[AcceptanceDecision] = None
    holdout_excluded_count: int = 0
    calibration_status: str = "UNCALIBRATED"
    scanner_v6_benchmark_kind: str = SCANNER_V6_BENCHMARK_KIND
    vision_model_status: str = VisionModel.INTEGRATION_STATUS
    regime_labeling_method: str = RegimeModel.LABELING_KIND
    holdout_policy: str = HOLDOUT_POLICY_ACCESSIBLE
    sealed_holdout_count: Optional[int] = None
    plan_sha256: str = ""


def _sample_snap_key(r: LabelRecord) -> Tuple[str, datetime]:
    return (r.instrument_id, r.decision_ts_utc)


def _sample_full_key(r: LabelRecord) -> Tuple[str, datetime, int]:
    return (r.instrument_id, r.decision_ts_utc, r.horizon_bars)


def _extract_outcome_training_set(
    records: Sequence[LabelRecord],
    snap_by_key: Mapping[Tuple[str, datetime], FeatureSnapshot],
) -> Tuple[List[FeatureSnapshot], List[int], List[Decimal], int]:
    """Extract barrier-event outcome training targets directly from LabelRecord.event_outcome."""
    snaps: List[FeatureSnapshot] = []
    outcomes: List[int] = []
    horizon_moves: List[Decimal] = []
    ambiguous_skipped = 0

    for r in records:
        if r.event_outcome is None:
            raise ValidationProtocolError(
                f"LabelRecord {r.instrument_id}@{r.decision_ts_utc.isoformat()} h={r.horizon_bars} "
                "missing explicit event_outcome (cannot infer outcome from net_return sign)"
            )
        if r.event_outcome == "AMBIGUOUS_BARRIER" or r.completion_status == "AMBIGUOUS_BARRIER":
            ambiguous_skipped += 1
            continue
        cls_idx = _EVENT_OUTCOME_TO_CLASS.get(r.event_outcome)
        if cls_idx is None:
            raise ValidationProtocolError(f"Unsupported event_outcome {r.event_outcome!r}")
        snaps.append(snap_by_key[_sample_snap_key(r)])
        outcomes.append(cls_idx)
        if cls_idx == 2 and r.net_return is not None:
            horizon_moves.append(r.net_return)

    if not snaps:
        raise ValidationProtocolError(
            "Zero non-ambiguous event-outcome labels available for OutcomeModel.fit"
        )
    if not horizon_moves:
        horizon_moves = [Decimal("0")]
    return snaps, outcomes, horizon_moves, ambiguous_skipped


def _collect_purged_oof_meta(
    *,
    ordered: Sequence[LabelRecord],
    snap_by_key: Mapping[Tuple[str, datetime], FeatureSnapshot],
    embargo_delta: timedelta,
) -> Tuple[List[Any], List[int], List[Tuple[str, datetime, int]], List[Dict[str, Any]]]:
    """Build strictly out-of-fold base component meta-features across chronological purged/embargoed blocks."""
    unique_ts = sorted({r.decision_ts_utc for r in ordered})
    if len(unique_ts) < 2:
        raise ValidationProtocolError(
            "Insufficient distinct timestamps in fold training partition for chronological OOF Fusion stacking"
        )

    n_blocks = min(5, max(2, len(unique_ts) // 3))
    n_blocks = min(n_blocks, len(unique_ts))
    block_size = max(1, (len(unique_ts) + n_blocks - 1) // n_blocks)
    blocks: List[List[datetime]] = [
        unique_ts[i : i + block_size] for i in range(0, len(unique_ts), block_size)
    ]

    oof_comp_tuples: List[Any] = []
    oof_dirs: List[int] = []
    oof_keys: List[Tuple[str, datetime, int]] = []
    oof_provenance: List[Dict[str, Any]] = []

    for b_idx, b_ts in enumerate(blocks):
        b_start, b_end = b_ts[0], b_ts[-1]
        sp = purged_embargo_split(
            ordered,
            test_start_utc=b_start,
            test_end_utc=b_end,
            embargo_delta=embargo_delta,
        )
        validate_no_leakage(sp.train, sp.test, embargo_delta=embargo_delta)
        train_keys = {_sample_full_key(r) for r in sp.train}
        test_keys = {_sample_full_key(r) for r in sp.test}
        if train_keys & test_keys:
            raise ValidationProtocolError("OOF split violation: train and test sample keys intersect")

        if not sp.train or not sp.test:
            continue
        for r in sp.train:
            if r.event_outcome is None:
                raise ValidationProtocolError(
                    f"LabelRecord {r.instrument_id}@{r.decision_ts_utc.isoformat()} h={r.horizon_bars} missing explicit event_outcome"
                )
        non_amb = [r for r in sp.train if r.event_outcome != "AMBIGUOUS_BARRIER" and r.completion_status != "AMBIGUOUS_BARRIER"]
        if not non_amb:
            continue
        sub_out_snaps, sub_out_y, sub_out_moves, _ = _extract_outcome_training_set(sp.train, snap_by_key)
        sub_tr_snaps = [snap_by_key[_sample_snap_key(r)] for r in sp.train]
        sub_tr_dirs = [int(r.direction) for r in sp.train]

        sub_num = NumericalModel.fit(sub_tr_snaps, sub_tr_dirs)
        sub_reg = RegimeModel.fit(sub_tr_snaps)
        sub_out = OutcomeModel.fit(sub_out_snaps, sub_out_y, sub_out_moves)

        for r in sp.test:
            fk = _sample_full_key(r)
            if fk in train_keys:
                raise ValidationProtocolError(f"OOF leakage detected for sample {fk}")
            s = snap_by_key[_sample_snap_key(r)]
            oof_comp_tuples.append((sub_num.predict(s), sub_reg.predict(s), sub_out.predict(s), None))
            oof_dirs.append(int(r.direction))
            oof_keys.append(fk)

        oof_provenance.append(
            {
                "block_index": b_idx,
                "block_start_utc": b_start.isoformat(),
                "block_end_utc": b_end.isoformat(),
                "sub_train_count": len(sp.train),
                "sub_test_count": len(sp.test),
                "purged_count": sp.purged_count,
                "embargoed_count": sp.embargoed_count,
            }
        )

    if not oof_comp_tuples:
        raise ValidationProtocolError(
            "Unable to generate chronological purged OOF base predictions for FusionModel (embargo/horizon too wide for train_window)"
        )
    return oof_comp_tuples, oof_dirs, oof_keys, oof_provenance


def _fit_fold_models_with_purged_oof(
    *,
    train_records: Sequence[LabelRecord],
    snap_by_key: Mapping[Tuple[str, datetime], FeatureSnapshot],
    embargo_delta: timedelta,
) -> Tuple[
    NumericalModel,
    RegimeModel,
    OutcomeModel,
    FusionModel,
    int,
    int,
    List[Dict[str, Any]],
]:
    """Fit base models and train FusionModel strictly on chronological purged/embargoed OOF base predictions."""
    ordered = sorted(train_records, key=lambda r: (r.decision_ts_utc, r.instrument_id, r.horizon_bars))
    oof_comp_tuples, oof_dirs, _, oof_provenance = _collect_purged_oof_meta(
        ordered=ordered,
        snap_by_key=snap_by_key,
        embargo_delta=embargo_delta,
    )
    fus_m = FusionModel.fit(oof_comp_tuples, oof_dirs)

    # Fit full-fold base models strictly on train_records for predicting OOS val/test and deployment artifact
    full_snaps = [snap_by_key[_sample_snap_key(r)] for r in ordered]
    full_dirs = [int(r.direction) for r in ordered]
    full_out_snaps, full_out_y, full_out_moves, full_amb_skipped = _extract_outcome_training_set(ordered, snap_by_key)

    num_m = NumericalModel.fit(full_snaps, full_dirs)
    reg_m = RegimeModel.fit(full_snaps)
    out_m = OutcomeModel.fit(full_out_snaps, full_out_y, full_out_moves)

    return num_m, reg_m, out_m, fus_m, len(oof_comp_tuples), full_amb_skipped, oof_provenance


def _eval_rule_benchmark(
    plan: WalkForwardPlan,
    snap_by_key: Mapping[Tuple[str, datetime], FeatureSnapshot],
    rule_fn: Callable[[FeatureSnapshot], Tuple[int, Tuple[Decimal, Decimal, Decimal]]],
    *,
    risk_unit: Decimal = Decimal("0.01"),
) -> ValidationMetrics:
    samples: List[PredictionOutcomeSample] = []
    for fold in plan.folds:
        for r in fold.test_records:
            snap = snap_by_key[_sample_snap_key(r)]
            validate_and_extract_feature_vector(snap)
            pred_dir, probs = rule_fn(snap)
            pred_prob = probs[0] if pred_dir == 1 else (probs[1] if pred_dir == -1 else probs[2])
            reg = RegimeModel.derive_regime_label(snap)
            reg_lbl = ("TREND", "RANGE", "HIGH_VOL", "ILLIQUID")[reg]
            net_r = Decimal("0") if pred_dir == 0 else (r.net_return / risk_unit)
            samples.append(
                PredictionOutcomeSample(
                    predicted_direction=pred_dir,
                    actual_direction=r.direction,
                    predicted_prob=pred_prob,
                    net_r=net_r,
                    regime=reg_lbl,
                    fold_index=fold.fold_index,
                    event_ts_utc=r.label_available_ts_utc,
                    instrument_id=r.instrument_id,
                    decision_ts_utc=r.decision_ts_utc,
                    horizon_bars=r.horizon_bars,
                    split_role="OOS_TEST",
                    class_probs=probs,
                    label_record_sha256=_hash_records((r,)),
                    actual_net_return=r.net_return,
                    risk_unit_return=risk_unit,
                )
            )
    binding = bind_oos_samples_to_plan(samples, plan)
    return compute_validation_metrics(samples, binding_report=binding)


def _diagnostic_rejected_decision(decision: AcceptanceDecision) -> AcceptanceDecision:
    if "UNSAFE_DIAGNOSTIC_MODE" in decision.failed_criteria:
        return decision
    failed = list(decision.failed_criteria) + ["UNSAFE_DIAGNOSTIC_MODE"]
    dec_sha = sha256_of_payload(
        {
            "accepted": False,
            "failed_criteria": failed,
            "candidate_model_id": decision.candidate_model_id,
            "candidate_version": decision.candidate_version,
            "candidate_artifact_sha256": decision.candidate_artifact_sha256,
            "base_model_version": decision.base_model_version,
            "validation_run_id": decision.validation_run_id,
            "leakage_audit_sha256": decision.leakage_audit_sha256,
            "sample_binding_sha256": decision.sample_binding_sha256,
        }
    )
    return AcceptanceDecision(
        accepted=False,
        failed_criteria=tuple(failed),
        candidate_model_id=decision.candidate_model_id,
        candidate_version=decision.candidate_version,
        candidate_artifact_sha256=decision.candidate_artifact_sha256,
        base_model_version=decision.base_model_version,
        validation_run_id=decision.validation_run_id,
        leakage_audit_sha256=decision.leakage_audit_sha256,
        sample_binding_sha256=decision.sample_binding_sha256,
        decision_sha256=dec_sha,
    )


def _run_end_to_end_ml_research_pipeline_core(
    *,
    candles_5m: Sequence[CanonicalCandle],
    candles_15m: Sequence[CanonicalCandle] = (),
    candles_1h: Sequence[CanonicalCandle] = (),
    label_config: LabelConfig,
    execution_contract: ExecutionAssumptionContract,
    protocol_config: ValidationProtocolConfig,
    thresholds: ModelAcceptanceThresholds,
    policy_artifact: DecisionPolicyArtifact,
    dataset_id: str,
    run_id: str,
    output_dir: str,
    model_version: str = "1.0.0",
    base_model_version: str = "0.9.0",
    risk_unit: Decimal = Decimal("0.01"),
    validation_artifact: Optional[DatasetValidationArtifact | str] = None,
    readiness_report: Optional[TrainingReadinessReport] = None,
    readiness_reports_by_instrument: Optional[Mapping[str, TrainingReadinessReport]] = None,
    unsafe_diagnostic_mode: bool = False,
    target_horizon_bars: Optional[int] = None,
    evaluate_final_holdout: Optional[bool] = None,
    sealed_holdout_count: Optional[int] = None,
    holdout_ledger_path: Optional[str] = None,
    isolated_test_ledger: bool = False,
    post_evaluation_stream: Sequence[LabelRecord] = (),
    post_evaluation_snapshots: Sequence[FeatureSnapshot] = (),
    calibrate_on_validation: bool = True,
    _wf_hooks: Optional[Any] = None,
) -> EndToEndMLReport:
    """Execute Features -> Labels -> Walk-Forward Training (6 Components) -> Benchmarks -> Artifacts & Reports.

    ``_wf_hooks`` (internal): walk-forward tracking hooks supplied by the public entry point; observation only."""
    if target_horizon_bars is not None and target_horizon_bars not in label_config.horizons_bars:
        raise ValidationProtocolError(
            f"target_horizon_bars={target_horizon_bars} is not in label_config.horizons_bars={label_config.horizons_bars}"
        )

    ordered_5m = sorted(candles_5m, key=lambda c: (c.timestamp_start_utc, c.instrument_id))

    is_sealed_holdout = protocol_config.holdout_policy == HOLDOUT_POLICY_SEALED_COUNT_ONLY
    if is_sealed_holdout:
        if evaluate_final_holdout is True:
            raise ValidationProtocolError(
                "Final holdout evaluation is forbidden when holdout_policy == 'SEALED_COUNT_ONLY'"
            )
        if (
            sealed_holdout_count is None
            or isinstance(sealed_holdout_count, bool)
            or not isinstance(sealed_holdout_count, int)
            or sealed_holdout_count < 0
        ):
            raise ValidationProtocolError(
                "SEALED_COUNT_ONLY requires an explicit non-negative integer sealed_holdout_count"
            )
        for src_name, src_bars in (("candles_5m", ordered_5m), ("candles_15m", candles_15m), ("candles_1h", candles_1h)):
            for c in src_bars:
                if (
                    c.timestamp_end_utc >= protocol_config.final_holdout_start_utc
                    or c.timestamp_start_utc >= protocol_config.final_holdout_start_utc
                ):
                    raise ValidationProtocolError(
                        f"SEALED_COUNT_ONLY forbids passing or accessing {src_name} bars at/after "
                        f"final_holdout_start_utc ({protocol_config.final_holdout_start_utc.isoformat()})"
                    )
        effective_eval_holdout = False
    else:
        if sealed_holdout_count is not None:
            raise ValidationProtocolError(
                "sealed_holdout_count may only be provided when holdout_policy == 'SEALED_COUNT_ONLY'"
            )
        effective_eval_holdout = True if evaluate_final_holdout is None else bool(evaluate_final_holdout)

    verified_art: Optional[DatasetValidationArtifact] = None

    if unsafe_diagnostic_mode:
        snapshots = build_point_in_time_features(
            ordered_5m,
            candles_15m=candles_15m,
            candles_1h=candles_1h,
            unsafe_diagnostic_bypass=True,
            source_dataset_id=dataset_id,
            require_warmup_valid=True,
            require_all_features_valid=True,
        )
    else:
        if validation_artifact is not None:
            verified_art = verify_dataset_validation_artifact(
                validation_artifact,
                expected_dataset_id=dataset_id,
            )
        if readiness_reports_by_instrument is not None:
            grouped_5m: Dict[str, List[CanonicalCandle]] = {}
            grouped_15m: Dict[str, List[CanonicalCandle]] = {}
            grouped_1h: Dict[str, List[CanonicalCandle]] = {}
            for c in ordered_5m:
                grouped_5m.setdefault(c.instrument_id, []).append(c)
            for c in candles_15m:
                grouped_15m.setdefault(c.instrument_id, []).append(c)
            for c in candles_1h:
                grouped_1h.setdefault(c.instrument_id, []).append(c)
            all_snaps: List[FeatureSnapshot] = []
            for iid, bars in sorted(grouped_5m.items()):
                rep_inst = readiness_reports_by_instrument.get(iid)
                if rep_inst is None:
                    raise TrainingGateError(f"Missing TrainingReadinessReport for instrument {iid!r}")
                all_snaps.extend(
                    build_point_in_time_features(
                        bars,
                        candles_15m=grouped_15m.get(iid, ()),
                        candles_1h=grouped_1h.get(iid, ()),
                        readiness_report=rep_inst,
                        validation_artifact=verified_art,
                        require_validated_gate=True,
                        source_dataset_id=dataset_id,
                        require_warmup_valid=True,
                        require_all_features_valid=True,
                    )
                )
            snapshots = tuple(sorted(all_snaps, key=lambda s: (s.decision_timestamp_utc, s.instrument_id)))
        else:
            if readiness_report is None and verified_art is None:
                raise TrainingGateError(
                    "Production ML pipeline failed closed: missing verified DatasetValidationArtifact or TrainingReadinessReport "
                    "(pass unsafe_diagnostic_mode=True strictly for non-production diagnostics)"
                )
            snapshots = build_point_in_time_features(
                ordered_5m,
                candles_15m=candles_15m,
                candles_1h=candles_1h,
                readiness_report=readiness_report,
                validation_artifact=verified_art,
                require_validated_gate=True,
                source_dataset_id=dataset_id,
                require_warmup_valid=True,
                require_all_features_valid=True,
            )

    if not snapshots:
        raise ValidationProtocolError(
            "Zero valid warmed-up FeatureSnapshots remain after feature-mask and warm-up filtering"
        )

    # S0-R02: route (and fail closed on) the single-use holdout ledger after the training gate and BEFORE any
    # labelling, model fitting, artifact or ledger write.
    if not isinstance(isolated_test_ledger, bool):
        raise ValidationProtocolError(
            f"isolated_test_ledger must be a bool, got {type(isolated_test_ledger).__name__}"
        )
    if effective_eval_holdout:
        classify_holdout_ledger(
            holdout_ledger_path,
            unsafe_diagnostic_mode=unsafe_diagnostic_mode,
            isolated_test_ledger=isolated_test_ledger,
        )

    snap_by_key: Dict[Tuple[str, datetime], FeatureSnapshot] = {}
    for s in snapshots:
        validate_and_extract_feature_vector(s)
        k = s.sample_key()
        if k in snap_by_key:
            raise ValidationProtocolError(f"Duplicate FeatureSnapshot identity key detected: {k}")
        snap_by_key[k] = s

    bound_labels = generate_contract_bound_labels(
        ordered_5m,
        execution_contract,
        segment="US_EQUITY",
        currency="USD",
    )

    valid_labels: List[LabelRecord] = []
    seen_label_keys: Set[Tuple[str, datetime, int]] = set()
    for cbl in bound_labels:
        r = cbl.record
        if r.completion_status not in {"COMPLETE", "AMBIGUOUS_BARRIER"}:
            continue
        if target_horizon_bars is not None and r.horizon_bars != target_horizon_bars:
            continue
        sk = _sample_snap_key(r)
        snap = snap_by_key.get(sk)
        if snap is None:
            continue
        if snap.instrument_id != r.instrument_id or snap.as_of_utc > r.decision_ts_utc or snap.as_of_utc > r.feature_cutoff_utc:
            raise ValidationProtocolError(
                f"Snapshot/label identity or PIT mismatch for {_sample_full_key(r)}"
            )
        fk = _sample_full_key(r)
        if fk in seen_label_keys:
            raise ValidationProtocolError(f"Duplicate label composite key detected: {fk}")
        seen_label_keys.add(fk)
        valid_labels.append(r)

    valid_labels.sort(key=lambda r: (r.decision_ts_utc, r.instrument_id, r.horizon_bars))
    plan = build_walk_forward_folds(valid_labels, protocol_config, sealed_holdout_count=sealed_holdout_count)
    if _wf_hooks is not None:
        _wf_hooks.on_plan(plan, protocol_config)
    horizons_present = tuple(sorted({r.horizon_bars for r in valid_labels}))

    fusion_oos_samples: List[PredictionOutcomeSample] = []
    num_oos_samples: List[PredictionOutcomeSample] = []
    fus_oos_by_h: Dict[int, List[PredictionOutcomeSample]] = {h: [] for h in horizons_present}
    num_oos_by_h: Dict[int, List[PredictionOutcomeSample]] = {h: [] for h in horizons_present}

    feat_ts_by_fold: Dict[int, List[datetime]] = {}
    fitted_until_by_fold: Dict[int, datetime] = {}
    feat_hash_by_fold: Dict[int, str] = {}
    prep_hash_by_fold: Dict[int, str] = {}
    prep_fit_hash_by_fold: Dict[int, str] = {}

    last_models_by_h: Dict[int, Tuple[NumericalModel, RegimeModel, OutcomeModel, FusionModel]] = {}
    total_oof_samples = 0
    total_ambiguous_skipped = 0
    oof_provenance_by_fold_h: List[Dict[str, Any]] = []

    for fold in plan.folds:
        _wf_fus0, _wf_num0 = len(fusion_oos_samples), len(num_oos_samples)  # this fold's OOS samples start here
        if _wf_hooks is not None:
            _wf_hooks.fold_start(fold, protocol_config)
        all_fold_recs = fold.train_records + fold.val_records + fold.test_records
        feat_ts_by_fold[fold.fold_index] = [snap_by_key[_sample_snap_key(r)].as_of_utc for r in all_fold_recs]
        fitted_until_by_fold[fold.fold_index] = fold.train_end_utc
        feat_hash_by_fold[fold.fold_index] = hashlib.sha256(
            "|".join(snap_by_key[_sample_snap_key(r)].content_sha256 for r in all_fold_recs).encode("utf-8")
        ).hexdigest()
        prep_fit_hash_by_fold[fold.fold_index] = _hash_records(fold.train_records)

        fold_prep_hashes: List[str] = []
        for h in horizons_present:
            h_train = [r for r in fold.train_records if r.horizon_bars == h]
            h_test = [r for r in fold.test_records if r.horizon_bars == h]
            if not h_train:
                if h_test:
                    raise ValidationProtocolError(
                        f"Fold {fold.fold_index} horizon={h} has {len(h_test)} test records but zero training records"
                    )
                continue

            num_m, reg_m, out_m, fus_m, n_oof, n_amb, oof_prov = _fit_fold_models_with_purged_oof(
                train_records=h_train,
                snap_by_key=snap_by_key,
                embargo_delta=protocol_config.embargo_delta,
            )
            total_oof_samples += n_oof
            total_ambiguous_skipped += n_amb
            oof_provenance_by_fold_h.append(
                {
                    "fold_index": fold.fold_index,
                    "horizon_bars": h,
                    "oof_samples": n_oof,
                    "ambiguous_skipped": n_amb,
                    "blocks": oof_prov,
                }
            )
            last_models_by_h[h] = (num_m, reg_m, out_m, fus_m)
            fold_prep_hashes.append(f"h{h}:{num_m.core.content_sha256()}")

            for r in h_test:
                snap = snap_by_key[_sample_snap_key(r)]
                n_out = num_m.predict(snap)
                r_out = reg_m.predict(snap)
                o_out = out_m.predict(snap)
                pred_id = hashlib.sha256(
                    f"{r.instrument_id}:{r.decision_ts_utc.isoformat()}:h{r.horizon_bars}:{fold.fold_index}".encode("utf-8")
                ).hexdigest()
                f_out = fus_m.predict(
                    prediction_id=pred_id,
                    policy_artifact=policy_artifact,
                    num_out=n_out,
                    reg_out=r_out,
                    out_out=o_out,
                    as_of_utc=r.decision_ts_utc,
                )

                for bucket_all, bucket_h, probs_obj in (
                    (num_oos_samples, num_oos_by_h[h], n_out.direction_probabilities),
                    (fusion_oos_samples, fus_oos_by_h[h], f_out.direction_probabilities),
                ):
                    triple = (probs_obj.long, probs_obj.short, probs_obj.no_trade)
                    best_i = max(range(3), key=lambda idx: triple[idx])
                    p_dir = (1, -1, 0)[best_i]
                    net_r = Decimal("0") if p_dir == 0 else (r.net_return / risk_unit)
                    sample = PredictionOutcomeSample(
                        predicted_direction=p_dir,
                        actual_direction=r.direction,
                        predicted_prob=triple[best_i],
                        net_r=net_r,
                        regime=r_out.regime_label,
                        fold_index=fold.fold_index,
                        event_ts_utc=r.label_available_ts_utc,
                        instrument_id=r.instrument_id,
                        decision_ts_utc=r.decision_ts_utc,
                        horizon_bars=r.horizon_bars,
                        split_role="OOS_TEST",
                        class_probs=triple,
                        label_record_sha256=_hash_records((r,)),
                        actual_net_return=r.net_return,
                        risk_unit_return=risk_unit,
                    )
                    bucket_all.append(sample)
                    bucket_h.append(sample)

        prep_hash_by_fold[fold.fold_index] = hashlib.sha256(
            "|".join(fold_prep_hashes).encode("utf-8")
        ).hexdigest()
        if _wf_hooks is not None:
            _wf_hooks.fold_end(
                fold,
                fusion_samples=fusion_oos_samples[_wf_fus0:],
                numerical_samples=num_oos_samples[_wf_num0:],
                oof_provenance=oof_provenance_by_fold_h,
            )

    audit = run_leakage_audit(
        dataset_id=dataset_id,
        run_id=run_id,
        plan=plan,
        feature_timestamps_by_fold=feat_ts_by_fold,
        fitted_until_by_fold=fitted_until_by_fold,
        feature_payload_sha256_by_fold=feat_hash_by_fold,
        preprocessing_artifact_sha256_by_fold=prep_hash_by_fold,
        preprocessing_fit_dataset_sha256_by_fold=prep_fit_hash_by_fold,
        embargo_delta=protocol_config.embargo_delta,
    )

    fus_bind = bind_oos_samples_to_plan(fusion_oos_samples, plan)
    fus_metrics = compute_validation_metrics(fusion_oos_samples, binding_report=fus_bind)
    num_bind = bind_oos_samples_to_plan(num_oos_samples, plan)
    num_metrics = compute_validation_metrics(num_oos_samples, binding_report=num_bind)

    horizon_metrics: Dict[int, Dict[str, ValidationMetrics]] = {}
    for h in horizons_present:
        if fus_oos_by_h[h] and num_oos_by_h[h]:
            horizon_metrics[h] = {
                "fusion_model": compute_validation_metrics(fus_oos_by_h[h]),
                "numerical_model": compute_validation_metrics(num_oos_by_h[h]),
            }

    sc_metrics = _eval_rule_benchmark(plan, snap_by_key, scanner_v6_proxy_benchmark, risk_unit=risk_unit)
    mom_metrics = _eval_rule_benchmark(plan, snap_by_key, momentum_ema_benchmark, risk_unit=risk_unit)
    bh_metrics = _eval_rule_benchmark(plan, snap_by_key, buy_and_hold_benchmark, risk_unit=risk_unit)

    if not last_models_by_h:
        raise ValidationProtocolError("No horizon models trained")

    outcome_labeling_mode = (
        "TRIPLE_BARRIER_EVENT_BASED"
        if label_config.method == "TRIPLE_BARRIER"
        else "FIXED_HORIZON_TIMEOUT_ONLY"
    )
    models_dir = os.path.join(output_dir, "models")
    train_end_ts = plan.folds[-1].train_end_utc
    last_fold_val = plan.folds[-1].val_records
    now_ts = max(datetime.now(timezone.utc), plan.folds[-1].val_end_utc)
    artifacts_by_horizon: Dict[int, Dict[str, ModelArtifact]] = {}
    any_calibrated = False
    calibration_summary_by_h: Dict[str, Dict[str, Any]] = {}

    for h in horizons_present:
        if h not in last_models_by_h:
            continue
        h_num, h_reg, h_out, h_fus = last_models_by_h[h]
        h_dir = models_dir if len(horizons_present) == 1 else os.path.join(models_dir, f"h{h}")
        h_val = [r for r in last_fold_val if r.horizon_bars == h]

        cal_res_by_role: Dict[str, Optional[TemperatureCalibrationResult]] = {
            "numerical_model": None,
            "regime_model": None,
            "outcome_model": None,
            "fusion_model": None,
        }
        if calibrate_on_validation and h_val:
            dir_to_idx = {1: 0, -1: 1, 0: 2}
            val_X_num = [validate_and_extract_feature_vector(snap_by_key[_sample_snap_key(r)]) for r in h_val]
            val_y_dir = [dir_to_idx[int(r.direction)] for r in h_val]
            cal_num_core, cal_num_res = fit_temperature_scaling(
                h_num.core,
                val_X_num,
                val_y_dir,
                fitted_on_dataset_id=dataset_id,
                fitted_until_utc=plan.folds[-1].val_end_utc,
                available_at_utc=now_ts,
            )
            cal_res_by_role["numerical_model"] = cal_num_res

            # Outcome calibration on non-ambiguous validation barrier outcomes
            non_amb_val = [r for r in h_val if r.event_outcome in _EVENT_OUTCOME_TO_CLASS]
            if non_amb_val:
                v_out_X = [validate_and_extract_feature_vector(snap_by_key[_sample_snap_key(r)]) for r in non_amb_val]
                v_out_y = [_EVENT_OUTCOME_TO_CLASS[str(r.event_outcome)] for r in non_amb_val]
                cal_out_core, cal_out_res = fit_temperature_scaling(
                    h_out.core,
                    v_out_X,
                    v_out_y,
                    fitted_on_dataset_id=dataset_id,
                    fitted_until_utc=plan.folds[-1].val_end_utc,
                    available_at_utc=now_ts,
                )
                cal_res_by_role["outcome_model"] = cal_out_res
            else:
                cal_out_core = h_out.core

            # Update calibrated base wrappers first before saving/calibrating Fusion
            h_num_cal_tmp = NumericalModel(cal_num_core)
            h_out_cal_tmp = OutcomeModel(cal_out_core, mean_horizon_exit_move=h_out.mean_horizon_exit_move)
            val_fus_X = [
                FusionModel._meta_features(
                    h_num_cal_tmp.predict(snap_by_key[_sample_snap_key(r)]),
                    h_reg.predict(snap_by_key[_sample_snap_key(r)]),
                    h_out_cal_tmp.predict(snap_by_key[_sample_snap_key(r)]),
                    None,
                )
                for r in h_val
            ]
            cal_fus_core, cal_fus_res = fit_temperature_scaling(
                h_fus.core,
                val_fus_X,
                val_y_dir,
                fitted_on_dataset_id=dataset_id,
                fitted_until_utc=plan.folds[-1].val_end_utc,
                available_at_utc=now_ts,
            )
            cal_res_by_role["fusion_model"] = cal_fus_res
            core_map = {
                "numerical_model": cal_num_core,
                "regime_model": h_reg.core,
                "outcome_model": cal_out_core,
                "fusion_model": cal_fus_core,
            }
            any_calibrated = True
        else:
            core_map = {
                "numerical_model": h_num.core,
                "regime_model": h_reg.core,
                "outcome_model": h_out.core,
                "fusion_model": h_fus.core,
            }

        h_arts: Dict[str, ModelArtifact] = {}
        h_cals: Dict[str, Any] = {}
        for role_key in ("numerical_model", "regime_model", "outcome_model", "fusion_model"):
            core_obj = core_map[role_key]
            cal_res = cal_res_by_role[role_key]
            _, art, cal_ref = save_model_artifact(
                core_obj,
                model_id=role_key,
                model_version=model_version,
                role=role_key.upper(),
                training_data_end_utc=train_end_ts,
                trained_at_utc=now_ts,
                available_at_utc=now_ts,
                output_dir=h_dir,
                dataset_id=dataset_id,
                extra_metadata={
                    "horizon_bars": h,
                    "oof_stacking": True,
                    "outcome_labeling_mode": outcome_labeling_mode,
                    "diagnostic_mode": unsafe_diagnostic_mode,
                    "regime_labeling_method": h_reg.labeling_kind,
                    "vision_model_status": VisionModel.INTEGRATION_STATUS,
                },
                calibration_result=cal_res,
            )
            h_arts[role_key] = art
            h_cals[role_key] = cal_ref

        # Freeze final models cleanly with verified CalibrationRefs (when calibrated) prior to holdout!
        h_num = NumericalModel(core_map["numerical_model"], calibration=(h_cals["numerical_model"] if cal_res_by_role["numerical_model"] else None))
        h_out = OutcomeModel(
            core_map["outcome_model"],
            mean_horizon_exit_move=h_out.mean_horizon_exit_move,
            calibration=(h_cals["outcome_model"] if cal_res_by_role["outcome_model"] else None),
        )
        h_fus = FusionModel(core_map["fusion_model"], calibration=(h_cals["fusion_model"] if cal_res_by_role["fusion_model"] else None))
        last_models_by_h[h] = (h_num, h_reg, h_out, h_fus)
        artifacts_by_horizon[h] = h_arts
        calibration_summary_by_h[str(h)] = {
            rk: (
                {
                    "status": "CALIBRATED",
                    "method": cal_res_by_role[rk].method,
                    "temperature": cal_res_by_role[rk].temperature,
                    "val_nll_before": cal_res_by_role[rk].val_nll_before,
                    "val_nll_after": cal_res_by_role[rk].val_nll_after,
                    "val_sample_count": cal_res_by_role[rk].val_sample_count,
                }
                if cal_res_by_role[rk] is not None
                else {"status": "UNCALIBRATED"}
            )
            for rk in ("numerical_model", "regime_model", "outcome_model", "fusion_model")
        }

    overall_calibration_status = "CALIBRATED_TEMPERATURE_SCALING" if any_calibrated else "UNCALIBRATED"

    primary_h = horizons_present[0]
    artifacts = artifacts_by_horizon[primary_h]
    last_num, _, _, _ = last_models_by_h[primary_h]

    decision = evaluate_model_acceptance(
        fus_metrics,
        thresholds,
        leakage_audit=audit,
        candidate_model_id="fusion_model",
        candidate_version=model_version,
        candidate_artifact_sha256=artifacts["fusion_model"].artifact_sha256,
        base_model_version=base_model_version,
        protocol_config=protocol_config,
    )
    if unsafe_diagnostic_mode:
        decision = _diagnostic_rejected_decision(decision)

    holdout_excluded_count = sum(
        1
        for cbl in bound_labels
        if cbl.record.decision_ts_utc >= protocol_config.final_holdout_start_utc
        and (target_horizon_bars is None or cbl.record.horizon_bars == target_horizon_bars)
        and cbl.record.completion_status in {"COMPLETE", "AMBIGUOUS_BARRIER"}
        and _sample_snap_key(cbl.record) not in snap_by_key
    )

    holdout_evaluated = False
    holdout_ledger_kind: Optional[str] = None
    holdout_metrics: Optional[ValidationMetrics] = None
    holdout_decision: Optional[AcceptanceDecision] = None
    if effective_eval_holdout:
        if is_sealed_holdout:
            raise ValidationProtocolError(
                "Final holdout evaluation is forbidden when holdout_policy == 'SEALED_COUNT_ONLY'"
            )
        holdout_samples: List[PredictionOutcomeSample] = []
        for r in plan.final_holdout_records:
            h_models = last_models_by_h.get(r.horizon_bars)
            if h_models is None:
                raise ValidationProtocolError(
                    f"No frozen model available for holdout horizon {r.horizon_bars}"
                )
            h_num, h_reg, h_out, h_fus = h_models
            snap = snap_by_key[_sample_snap_key(r)]
            n_out = h_num.predict(snap)
            r_out = h_reg.predict(snap)
            o_out = h_out.predict(snap)
            pred_id = hashlib.sha256(
                f"{r.instrument_id}:{r.decision_ts_utc.isoformat()}:h{r.horizon_bars}:FINAL_HOLDOUT".encode("utf-8")
            ).hexdigest()
            f_out = h_fus.predict(
                prediction_id=pred_id,
                policy_artifact=policy_artifact,
                num_out=n_out,
                reg_out=r_out,
                out_out=o_out,
                as_of_utc=r.decision_ts_utc,
            )
            probs_obj = f_out.direction_probabilities
            triple = (probs_obj.long, probs_obj.short, probs_obj.no_trade)
            best_i = max(range(3), key=lambda idx: triple[idx])
            p_dir = (1, -1, 0)[best_i]
            holdout_samples.append(
                PredictionOutcomeSample(
                    predicted_direction=p_dir,
                    actual_direction=r.direction,
                    predicted_prob=triple[best_i],
                    net_r=Decimal("0") if p_dir == 0 else (r.net_return / risk_unit),
                    regime=r_out.regime_label,
                    fold_index=-1,
                    event_ts_utc=r.label_available_ts_utc,
                    instrument_id=r.instrument_id,
                    decision_ts_utc=r.decision_ts_utc,
                    horizon_bars=r.horizon_bars,
                    split_role="FINAL_HOLDOUT",
                    class_probs=triple,
                    label_record_sha256=_hash_records((r,)),
                    actual_net_return=r.net_return,
                    risk_unit_return=risk_unit,
                )
            )
        holdout_bind = bind_holdout_samples_to_plan(holdout_samples, plan)
        holdout_metrics = compute_validation_metrics(holdout_samples, binding_report=holdout_bind)
        holdout_ledger_kind = classify_holdout_ledger(
            holdout_ledger_path,
            unsafe_diagnostic_mode=unsafe_diagnostic_mode,
            isolated_test_ledger=isolated_test_ledger,
        )
        ledger_p = _Path(holdout_ledger_path)
        holdout_decision = HoldoutEvaluationLedger(ledger_p).evaluate_once(
            plan=plan,
            holdout_samples=holdout_samples,
            thresholds=thresholds,
            leakage_audit=audit,
            protocol_config=protocol_config,
            candidate_model_id="fusion_model",
            candidate_version=model_version,
            candidate_artifact_sha256=artifacts["fusion_model"].artifact_sha256,
            base_model_version=base_model_version,
        )
        if unsafe_diagnostic_mode:
            holdout_decision = _diagnostic_rejected_decision(holdout_decision)
        holdout_evaluated = True

    # Controlled online learner: strictly forbidden from using val/test/holdout labels!
    # Only updates from an explicit post_evaluation_stream strictly after eval_cutoff_utc.
    eval_cutoff_utc = (
        max((r.label_available_ts_utc or r.decision_ts_utc) for r in plan.final_holdout_records)
        if plan.final_holdout_records
        else plan.folds[-1].test_end_utc
    )
    online_res: Optional[ControlledOnlineLearnerResult] = None
    if post_evaluation_stream:
        post_snap_map = dict(snap_by_key)
        for s in post_evaluation_snapshots:
            validate_and_extract_feature_vector(s)
            post_snap_map[s.sample_key()] = s
        stream_primary = [r for r in post_evaluation_stream if r.horizon_bars == primary_h]
        if not stream_primary:
            raise ValidationProtocolError(
                f"post_evaluation_stream contains no records for primary horizon {primary_h}"
            )
        stream_ordered = sorted(stream_primary, key=lambda r: (r.decision_ts_utc, r.instrument_id))
        online_snaps: List[FeatureSnapshot] = []
        online_dirs: List[int] = []
        online_avails: List[datetime] = []
        for r in stream_ordered:
            if r.decision_ts_utc <= eval_cutoff_utc:
                raise ValidationProtocolError(
                    f"Online stream sample {r.instrument_id}@{r.decision_ts_utc.isoformat()} overlaps evaluation cutoff {eval_cutoff_utc.isoformat()}"
                )
            if r.label_available_ts_utc is None or r.direction not in (-1, 0, 1):
                raise ValidationProtocolError(
                    f"Online stream sample {r.instrument_id}@{r.decision_ts_utc.isoformat()} lacks resolved label availability"
                )
            s = post_snap_map.get(_sample_snap_key(r))
            if s is None:
                raise ValidationProtocolError(
                    f"Missing FeatureSnapshot for post_evaluation_stream sample {_sample_snap_key(r)}"
                )
            online_snaps.append(s)
            online_dirs.append(int(r.direction))
            online_avails.append(r.label_available_ts_utc)

        online_res = ControlledOnlineLearner.propose_update(
            last_num.core,
            base_model_version=model_version,
            base_artifact_sha256=artifacts["numerical_model"].artifact_sha256,
            new_snapshots=online_snaps,
            new_directions=online_dirs,
            training_window_start_utc=stream_ordered[0].decision_ts_utc,
            training_window_end_utc=max(online_avails),
            evaluation_cutoff_utc=eval_cutoff_utc,
            label_available_timestamps_utc=online_avails,
            ledger_path=os.path.join(output_dir, "online_update_ledger.jsonl"),
        )

    os.makedirs(win_long_path(output_dir), exist_ok=True)
    rep_json = os.path.join(output_dir, "ml_evaluation_report.json")
    rep_md = os.path.join(output_dir, "ml_evaluation_report.md")
    report_doc = {
        "dataset_id": dataset_id,
        "run_id": run_id,
        "diagnostic_mode": unsafe_diagnostic_mode,
        "training_gate_verified": not unsafe_diagnostic_mode,
        "holdout_ledger_kind": holdout_ledger_kind,
        "validation_artifact_sha256": verified_art.artifact_sha256 if verified_art else None,
        "target_horizons": list(horizons_present),
        "outcome_labeling_mode": outcome_labeling_mode,
        "oof_fusion_samples_count": total_oof_samples,
        "ambiguous_outcome_skipped_count": total_ambiguous_skipped,
        "oof_provenance": oof_provenance_by_fold_h,
        "feature_count": len(snapshots),
        "label_count": len(valid_labels),
        "fold_count": len(plan.folds),
        "leakage_audit_passed": audit.passed,
        "acceptance_decision": {
            "accepted": decision.accepted,
            "failed_criteria": list(decision.failed_criteria),
            "decision_sha256": decision.decision_sha256,
        },
        "calibration_status": overall_calibration_status,
        "calibration_by_horizon": calibration_summary_by_h,
        "scanner_v6_benchmark_kind": SCANNER_V6_BENCHMARK_KIND,
        "vision_model_status": VisionModel.INTEGRATION_STATUS,
        "regime_labeling_method": RegimeModel.LABELING_KIND,
        "benchmarks": {
            "fusion_model": {
                "precision": str(fus_metrics.precision),
                "recall": str(fus_metrics.recall),
                "f1": str(fus_metrics.f1),
                "net_expectancy_r": str(fus_metrics.net_expectancy_r),
                "profit_factor": str(fus_metrics.profit_factor),
            },
            "numerical_model": {
                "precision": str(num_metrics.precision),
                "recall": str(num_metrics.recall),
                "f1": str(num_metrics.f1),
                "net_expectancy_r": str(num_metrics.net_expectancy_r),
                "profit_factor": str(num_metrics.profit_factor),
            },
            "scanner_v6": {
                "benchmark_kind": SCANNER_V6_BENCHMARK_KIND,
                "precision": str(sc_metrics.precision),
                "recall": str(sc_metrics.recall),
                "f1": str(sc_metrics.f1),
                "net_expectancy_r": str(sc_metrics.net_expectancy_r),
                "profit_factor": str(sc_metrics.profit_factor),
            },
            "scanner_v6_proxy": {
                "benchmark_kind": SCANNER_V6_BENCHMARK_KIND,
                "precision": str(sc_metrics.precision),
                "recall": str(sc_metrics.recall),
                "f1": str(sc_metrics.f1),
                "net_expectancy_r": str(sc_metrics.net_expectancy_r),
                "profit_factor": str(sc_metrics.profit_factor),
            },
            "momentum_ema": {
                "precision": str(mom_metrics.precision),
                "recall": str(mom_metrics.recall),
                "f1": str(mom_metrics.f1),
                "net_expectancy_r": str(mom_metrics.net_expectancy_r),
                "profit_factor": str(mom_metrics.profit_factor),
            },
            "buy_and_hold": {
                "precision": str(bh_metrics.precision),
                "recall": str(bh_metrics.recall),
                "f1": str(bh_metrics.f1),
                "net_expectancy_r": str(bh_metrics.net_expectancy_r),
                "profit_factor": str(bh_metrics.profit_factor),
            },
        },
        "horizon_metrics": {
            str(h): {
                role: {
                    "precision": str(m.precision),
                    "recall": str(m.recall),
                    "f1": str(m.f1),
                    "net_expectancy_r": str(m.net_expectancy_r),
                    "profit_factor": str(m.profit_factor),
                }
                for role, m in rmap.items()
            }
            for h, rmap in horizon_metrics.items()
        },
        "model_artifacts": {
            k: {"model_id": v.model_id, "version": v.model_version, "sha256": v.artifact_sha256}
            for k, v in artifacts.items()
        },
        "model_artifacts_by_horizon": {
            str(h): {
                k: {"model_id": v.model_id, "version": v.model_version, "sha256": v.artifact_sha256}
                for k, v in h_arts.items()
            }
            for h, h_arts in artifacts_by_horizon.items()
        },
        "holdout_evaluated": holdout_evaluated,
        "holdout_policy": plan.holdout_policy,
        "sealed_holdout_count": plan.sealed_holdout_count,
        "plan_sha256": plan.plan_sha256,
        "holdout_excluded_count": holdout_excluded_count,
        "holdout_decision": (
            {
                "accepted": holdout_decision.accepted,
                "failed_criteria": list(holdout_decision.failed_criteria),
                "decision_sha256": holdout_decision.decision_sha256,
            }
            if holdout_decision is not None
            else None
        ),
        "holdout_metrics": (
            {
                "precision": str(holdout_metrics.precision),
                "recall": str(holdout_metrics.recall),
                "f1": str(holdout_metrics.f1),
                "net_expectancy_r": str(holdout_metrics.net_expectancy_r),
                "profit_factor": str(holdout_metrics.profit_factor),
                "trade_count": holdout_metrics.trade_count,
            }
            if holdout_metrics is not None
            else None
        ),
        "online_proposal_sha256": online_res.candidate_sha256 if online_res is not None else None,
    }
    with open(win_long_path(rep_json), "w", encoding="utf-8") as fh:
        json.dump(report_doc, fh, indent=2, sort_keys=True)

    md_lines = [
        f"# ML Evaluation Report — `{dataset_id}` (`{run_id}`)",
        "",
        f"- **Features**: {len(snapshots)} | **Labels**: {len(valid_labels)} | **Walk-Forward Folds**: {len(plan.folds)}",
        f"- **Target Horizons**: `{list(horizons_present)}` | **OOF Stacking Samples**: {total_oof_samples} | **Outcome Labeling**: `{outcome_labeling_mode}`",
        f"- **Calibration**: `{overall_calibration_status}` | **Regime Labeling**: `{RegimeModel.LABELING_KIND}` | **Vision**: `{VisionModel.INTEGRATION_STATUS}`",
        f"- **Diagnostic Mode**: `{unsafe_diagnostic_mode}` | **Leakage Audit Passed**: `{audit.passed}`",
        f"- **Acceptance Decision**: `{decision.accepted}` (failed: `{list(decision.failed_criteria)}`)",
        "",
        "| Model / Benchmark | Precision | Recall | F1 | Net Expectancy (R) | Profit Factor |",
        "|---|---:|---:|---:|---:|---:|",
        f"| Fusion Model | {fus_metrics.precision} | {fus_metrics.recall} | {fus_metrics.f1} | {fus_metrics.net_expectancy_r} | {fus_metrics.profit_factor} |",
        f"| Numerical Model | {num_metrics.precision} | {num_metrics.recall} | {num_metrics.f1} | {num_metrics.net_expectancy_r} | {num_metrics.profit_factor} |",
        f"| Scanner V6 Proxy (SMC Rule) | {sc_metrics.precision} | {sc_metrics.recall} | {sc_metrics.f1} | {sc_metrics.net_expectancy_r} | {sc_metrics.profit_factor} |",
        f"| Momentum EMA | {mom_metrics.precision} | {mom_metrics.recall} | {mom_metrics.f1} | {mom_metrics.net_expectancy_r} | {mom_metrics.profit_factor} |",
        f"| Buy & Hold | {bh_metrics.precision} | {bh_metrics.recall} | {bh_metrics.f1} | {bh_metrics.net_expectancy_r} | {bh_metrics.profit_factor} |",
    ]
    with open(win_long_path(rep_md), "w", encoding="utf-8") as fh:
        fh.write("\n".join(md_lines) + "\n")

    return EndToEndMLReport(
        dataset_id=dataset_id,
        run_id=run_id,
        feature_count=len(snapshots),
        label_count=len(valid_labels),
        fold_count=len(plan.folds),
        leakage_audit=audit,
        fusion_metrics=fus_metrics,
        numerical_metrics=num_metrics,
        scanner_v6_metrics=sc_metrics,
        momentum_metrics=mom_metrics,
        buy_and_hold_metrics=bh_metrics,
        acceptance_decision=decision,
        model_artifacts=artifacts,
        online_proposal=online_res,
        report_json_path=rep_json,
        report_md_path=rep_md,
        diagnostic_mode=unsafe_diagnostic_mode,
        validation_artifact_sha256=verified_art.artifact_sha256 if verified_art else None,
        target_horizons=horizons_present,
        model_artifacts_by_horizon=artifacts_by_horizon,
        horizon_metrics=horizon_metrics,
        oof_fusion_samples_count=total_oof_samples,
        ambiguous_outcome_skipped_count=total_ambiguous_skipped,
        outcome_labeling_mode=outcome_labeling_mode,
        holdout_evaluated=holdout_evaluated,
        holdout_metrics=holdout_metrics,
        holdout_decision=holdout_decision,
        holdout_excluded_count=holdout_excluded_count,
        calibration_status=overall_calibration_status,
        scanner_v6_benchmark_kind=SCANNER_V6_BENCHMARK_KIND,
        vision_model_status=VisionModel.INTEGRATION_STATUS,
        regime_labeling_method=RegimeModel.LABELING_KIND,
        holdout_policy=plan.holdout_policy,
        sealed_holdout_count=plan.sealed_holdout_count,
        plan_sha256=plan.plan_sha256,
    )


def run_end_to_end_ml_research_pipeline(
    *,
    candles_5m: Sequence[CanonicalCandle],
    candles_15m: Sequence[CanonicalCandle] = (),
    candles_1h: Sequence[CanonicalCandle] = (),
    label_config: LabelConfig,
    execution_contract: ExecutionAssumptionContract,
    protocol_config: ValidationProtocolConfig,
    thresholds: ModelAcceptanceThresholds,
    policy_artifact: DecisionPolicyArtifact,
    dataset_id: str,
    run_id: str,
    output_dir: str,
    model_version: str = "1.0.0",
    base_model_version: str = "0.9.0",
    risk_unit: Decimal = Decimal("0.01"),
    validation_artifact: Optional[DatasetValidationArtifact | str] = None,
    readiness_report: Optional[TrainingReadinessReport] = None,
    readiness_reports_by_instrument: Optional[Mapping[str, TrainingReadinessReport]] = None,
    unsafe_diagnostic_mode: bool = False,
    target_horizon_bars: Optional[int] = None,
    evaluate_final_holdout: Optional[bool] = None,
    sealed_holdout_count: Optional[int] = None,
    holdout_ledger_path: Optional[str] = None,
    isolated_test_ledger: bool = False,
    post_evaluation_stream: Sequence[LabelRecord] = (),
    post_evaluation_snapshots: Sequence[FeatureSnapshot] = (),
    calibrate_on_validation: bool = True,
    tracking: Optional[Any] = None,
    official_evaluation: bool = False,
) -> EndToEndMLReport:
    """Execute Features -> Labels -> Walk-Forward Training (6 Components) -> Benchmarks -> Artifacts & Reports.

    Experiment tracking (``ml_data.experiments.walk_forward_tracking.WalkForwardTracking``):

    * ``official_evaluation=True`` is an official research evaluation. It FAILS CLOSED before any computation unless
      ``tracking`` is a WalkForwardTracking built on ``ExperimentTracker(required=True)`` with MLflow enabled and
      reachable and a verified RunLineage; diagnostic mode is refused. One parent run + one child run per fold are
      recorded; any fold/tracking failure marks the runs FAILED and the error propagates (never a successful
      untracked result).
    * ``tracking`` without ``official_evaluation`` is optional tracking (a disabled ``required=False`` tracker is a
      no-op).
    * ``tracking=None`` (default) runs the pipeline exactly as before; it is not an official evaluation.

    Tracking only observes: it never changes features, labels, splits, purge/embargo, models, metrics or the holdout
    ledger.
    """
    kwargs = dict(locals())
    kwargs.pop("tracking")
    kwargs.pop("official_evaluation")
    if official_evaluation:
        if tracking is None:
            raise ValidationProtocolError("official evaluation refused: tracking is required (WalkForwardTracking)")
        if unsafe_diagnostic_mode:
            raise ValidationProtocolError("official evaluation refused: unsafe_diagnostic_mode is not an official run")
        if not getattr(tracking, "official", False):
            raise ValidationProtocolError("official evaluation refused: tracker must be ExperimentTracker(required=True)")
    if tracking is None:
        return _run_end_to_end_ml_research_pipeline_core(**kwargs)
    from ..experiments.walk_forward_tracking import evaluation_context

    tracking.start(evaluation_context(kwargs))
    try:
        rep = _run_end_to_end_ml_research_pipeline_core(**kwargs, _wf_hooks=tracking)
    except BaseException as exc:
        tracking.fail(exc)
        raise
    tracking.finish(rep)
    return rep
