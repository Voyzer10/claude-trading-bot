"""End-to-end Phase 2+ ML training, walk-forward validation, benchmark comparison, and artifact persistence."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..features.builder import FeatureSnapshot, build_point_in_time_features
from ..labels import LabelConfig
from ..predictions.provenance import DecisionPolicyArtifact, ModelArtifact
from ..research.labels_contract import (
    ExecutionAssumptionContract,
    generate_contract_bound_labels,
)
from ..research.validation import (
    AcceptanceDecision,
    LeakageAuditReport,
    ModelAcceptanceThresholds,
    PredictionOutcomeSample,
    ValidationMetrics,
    ValidationProtocolConfig,
    WalkForwardPlan,
    _hash_records,
    bind_oos_samples_to_plan,
    build_walk_forward_folds,
    compute_validation_metrics,
    evaluate_model_acceptance,
    run_leakage_audit,
)
from ..storage.canonical_schema import CanonicalCandle
from ..storage.parquet import win_long_path
from .base import save_model_artifact
from .benchmarks import buy_and_hold_benchmark, momentum_ema_benchmark, scanner_v6_benchmark
from .components import (
    ControlledOnlineLearner,
    ControlledOnlineLearnerResult,
    FusionModel,
    NumericalModel,
    OutcomeModel,
    RegimeModel,
)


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


def _eval_rule_benchmark(
    plan: WalkForwardPlan,
    snap_by_ts: Dict[datetime, FeatureSnapshot],
    rule_fn: Callable[[FeatureSnapshot], Tuple[int, Tuple[Decimal, Decimal, Decimal]]],
    *,
    risk_unit: Decimal = Decimal("0.01"),
) -> ValidationMetrics:
    samples: List[PredictionOutcomeSample] = []
    for fold in plan.folds:
        for r in fold.test_records:
            snap = snap_by_ts[r.decision_ts_utc]
            pred_dir, probs = rule_fn(snap)
            pred_prob = probs[0] if pred_dir == 1 else (probs[1] if pred_dir == -1 else probs[2])
            reg = RegimeModel.derive_regime_label(snap)
            reg_lbl = ("TREND", "RANGE", "HIGH_VOL", "ILLIQUID")[reg]
            net_r = r.net_return / risk_unit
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
) -> EndToEndMLReport:
    """Execute Features -> Labels -> Walk-Forward Training (6 Components) -> Benchmarks -> Artifacts & Reports."""
    ordered_5m = sorted(candles_5m, key=lambda c: c.timestamp_start_utc)
    snapshots = build_point_in_time_features(ordered_5m, candles_15m=candles_15m, candles_1h=candles_1h)
    snap_by_ts: Dict[datetime, FeatureSnapshot] = {s.as_of_utc: s for s in snapshots}

    bound_labels = generate_contract_bound_labels(
        ordered_5m,
        execution_contract,
        segment="US_EQUITY",
        currency="USD",
    )
    # Keep only complete labels whose decision_ts_utc has a matching FeatureSnapshot
    valid_labels = [
        cbl.record
        for cbl in bound_labels
        if cbl.record.decision_ts_utc in snap_by_ts and cbl.record.completion_status == "COMPLETE"
    ]
    plan = build_walk_forward_folds(valid_labels, protocol_config)

    fusion_oos_samples: List[PredictionOutcomeSample] = []
    num_oos_samples: List[PredictionOutcomeSample] = []
    feat_ts_by_fold: Dict[int, List[datetime]] = {}
    fitted_until_by_fold: Dict[int, datetime] = {}
    feat_hash_by_fold: Dict[int, str] = {}
    prep_hash_by_fold: Dict[int, str] = {}
    prep_fit_hash_by_fold: Dict[int, str] = {}

    last_num: Optional[NumericalModel] = None
    last_reg: Optional[RegimeModel] = None
    last_out: Optional[OutcomeModel] = None
    last_fus: Optional[FusionModel] = None

    for fold in plan.folds:
        train_snaps = [snap_by_ts[r.decision_ts_utc] for r in fold.train_records]
        train_dirs = [r.direction for r in fold.train_records]
        train_outcomes = [0 if r.net_return > 0 else (1 if r.net_return < 0 else 2) for r in fold.train_records]
        train_moves = [r.net_return for r in fold.train_records]

        num_m = NumericalModel.fit(train_snaps, train_dirs)
        reg_m = RegimeModel.fit(train_snaps)
        out_m = OutcomeModel.fit(train_snaps, train_outcomes, train_moves)

        comp_tuples = [
            (num_m.predict(s), reg_m.predict(s), out_m.predict(s), None)
            for s in train_snaps
        ]
        fus_m = FusionModel.fit(comp_tuples, train_dirs)

        last_num, last_reg, last_out, last_fus = num_m, reg_m, out_m, fus_m

        all_fold_recs = fold.train_records + fold.val_records + fold.test_records
        feat_ts_by_fold[fold.fold_index] = [snap_by_ts[r.decision_ts_utc].as_of_utc for r in all_fold_recs]
        fitted_until_by_fold[fold.fold_index] = fold.train_end_utc
        feat_hash_by_fold[fold.fold_index] = hashlib.sha256(
            "|".join(snap_by_ts[r.decision_ts_utc].content_sha256 for r in all_fold_recs).encode("utf-8")
        ).hexdigest()
        prep_hash_by_fold[fold.fold_index] = num_m.core.content_sha256()
        prep_fit_hash_by_fold[fold.fold_index] = _hash_records(fold.train_records)

        for r in fold.test_records:
            snap = snap_by_ts[r.decision_ts_utc]
            n_out = num_m.predict(snap)
            r_out = reg_m.predict(snap)
            o_out = out_m.predict(snap)
            pred_id = hashlib.sha256(f"{r.instrument_id}:{r.decision_ts_utc.isoformat()}:{fold.fold_index}".encode("utf-8")).hexdigest()
            f_out = fus_m.predict(
                prediction_id=pred_id,
                policy_artifact=policy_artifact,
                num_out=n_out,
                reg_out=r_out,
                out_out=o_out,
                as_of_utc=r.decision_ts_utc,
            )

            for bucket, probs_obj in ((num_oos_samples, n_out.direction_probabilities), (fusion_oos_samples, f_out.direction_probabilities)):
                triple = (probs_obj.long, probs_obj.short, probs_obj.no_trade)
                best_i = max(range(3), key=lambda idx: triple[idx])
                p_dir = (1, -1, 0)[best_i]
                net_r = r.net_return / risk_unit
                bucket.append(
                    PredictionOutcomeSample(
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

    sc_metrics = _eval_rule_benchmark(plan, snap_by_ts, scanner_v6_benchmark, risk_unit=risk_unit)
    mom_metrics = _eval_rule_benchmark(plan, snap_by_ts, momentum_ema_benchmark, risk_unit=risk_unit)
    bh_metrics = _eval_rule_benchmark(plan, snap_by_ts, buy_and_hold_benchmark, risk_unit=risk_unit)

    assert last_num is not None and last_reg is not None and last_out is not None and last_fus is not None
    models_dir = os.path.join(output_dir, "models")
    train_end_ts = plan.folds[-1].train_end_utc
    now_ts = datetime.now(timezone.utc)
    artifacts: Dict[str, ModelArtifact] = {}
    for role_key, core_obj in (
        ("numerical_model", last_num.core),
        ("regime_model", last_reg.core),
        ("outcome_model", last_out.core),
        ("fusion_model", last_fus.core),
    ):
        _, art, _ = save_model_artifact(
            core_obj,
            model_id=role_key,
            model_version=model_version,
            role=role_key.upper(),
            training_data_end_utc=train_end_ts,
            trained_at_utc=now_ts,
            available_at_utc=now_ts,
            output_dir=models_dir,
        )
        artifacts[role_key] = art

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

    # Controlled online learner proposal (unpromoted; requires full revalidation + manual approval)
    last_fold = plan.folds[-1]
    online_res = ControlledOnlineLearner.propose_update(
        last_num.core,
        base_model_version=model_version,
        base_artifact_sha256=artifacts["numerical_model"].artifact_sha256,
        new_snapshots=[snap_by_ts[r.decision_ts_utc] for r in last_fold.test_records],
        new_directions=[r.direction for r in last_fold.test_records],
        training_window_start_utc=last_fold.test_start_utc,
        training_window_end_utc=last_fold.test_end_utc,
    )

    os.makedirs(win_long_path(output_dir), exist_ok=True)
    rep_json = os.path.join(output_dir, "ml_evaluation_report.json")
    rep_md = os.path.join(output_dir, "ml_evaluation_report.md")
    report_doc = {
        "dataset_id": dataset_id,
        "run_id": run_id,
        "feature_count": len(snapshots),
        "label_count": len(valid_labels),
        "fold_count": len(plan.folds),
        "leakage_audit_passed": audit.passed,
        "acceptance_decision": {
            "accepted": decision.accepted,
            "failed_criteria": list(decision.failed_criteria),
            "decision_sha256": decision.decision_sha256,
        },
        "benchmarks": {
            "fusion_model": {"precision": str(fus_metrics.precision), "recall": str(fus_metrics.recall), "f1": str(fus_metrics.f1), "net_expectancy_r": str(fus_metrics.net_expectancy_r), "profit_factor": str(fus_metrics.profit_factor)},
            "numerical_model": {"precision": str(num_metrics.precision), "recall": str(num_metrics.recall), "f1": str(num_metrics.f1), "net_expectancy_r": str(num_metrics.net_expectancy_r), "profit_factor": str(num_metrics.profit_factor)},
            "scanner_v6": {"precision": str(sc_metrics.precision), "recall": str(sc_metrics.recall), "f1": str(sc_metrics.f1), "net_expectancy_r": str(sc_metrics.net_expectancy_r), "profit_factor": str(sc_metrics.profit_factor)},
            "momentum_ema": {"precision": str(mom_metrics.precision), "recall": str(mom_metrics.recall), "f1": str(mom_metrics.f1), "net_expectancy_r": str(mom_metrics.net_expectancy_r), "profit_factor": str(mom_metrics.profit_factor)},
            "buy_and_hold": {"precision": str(bh_metrics.precision), "recall": str(bh_metrics.recall), "f1": str(bh_metrics.f1), "net_expectancy_r": str(bh_metrics.net_expectancy_r), "profit_factor": str(bh_metrics.profit_factor)},
        },
        "model_artifacts": {k: {"model_id": v.model_id, "version": v.model_version, "sha256": v.artifact_sha256} for k, v in artifacts.items()},
        "online_proposal_sha256": online_res.candidate_sha256,
    }
    with open(win_long_path(rep_json), "w", encoding="utf-8") as fh:
        json.dump(report_doc, fh, indent=2, sort_keys=True)

    md_lines = [
        f"# ML Evaluation Report — `{dataset_id}` (`{run_id}`)",
        "",
        f"- **Features**: {len(snapshots)} | **Labels**: {len(valid_labels)} | **Walk-Forward Folds**: {len(plan.folds)}",
        f"- **Leakage Audit Passed**: `{audit.passed}`",
        f"- **Acceptance Decision**: `{decision.accepted}` (failed: `{list(decision.failed_criteria)}`)",
        "",
        "| Model / Benchmark | Precision | Recall | F1 | Net Expectancy (R) | Profit Factor |",
        "|---|---:|---:|---:|---:|---:|",
        f"| Fusion Model | {fus_metrics.precision} | {fus_metrics.recall} | {fus_metrics.f1} | {fus_metrics.net_expectancy_r} | {fus_metrics.profit_factor} |",
        f"| Numerical Model | {num_metrics.precision} | {num_metrics.recall} | {num_metrics.f1} | {num_metrics.net_expectancy_r} | {num_metrics.profit_factor} |",
        f"| Scanner V6 Baseline | {sc_metrics.precision} | {sc_metrics.recall} | {sc_metrics.f1} | {sc_metrics.net_expectancy_r} | {sc_metrics.profit_factor} |",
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
    )
