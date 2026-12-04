"""MLflow tracking for the official walk-forward evaluation (``ml_data.models.pipeline_e2e``).

One parent run per evaluation (experiment identity, lineage, configuration, aggregate OOS metrics, reports) and one
nested child run per walk-forward fold (date ranges, purge/embargo, sample counts, fold outputs). The fold count comes
from the actual ``WalkForwardPlan``; nothing is assumed.

Only values the pipeline already computed are logged. ``Decimal`` metrics are converted to float only when finite;
the adapter rejects NaN/inf. No MLflow import at module import time (the adapter imports it lazily).
"""
from __future__ import annotations

import csv
import tempfile
from dataclasses import asdict, is_dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .lineage import LineageError, RunLineage, verify_lineage
from .mlflow_tracking import (
    ExperimentTracker,
    RunHandle,
    TrackingConfigError,
    TrackingIncompleteError,
    build_run_name,
    validate_metric,
)

WF_TRACKING_VERSION = "v6-walk-forward-tracking-v1"
METRIC_FIELDS = ("precision", "recall", "f1", "directional_accuracy", "brier_score", "ece", "oos_positive_folds_ratio",
                 "net_expectancy_r", "profit_factor", "max_drawdown_r", "trade_count")
PARENT_REQUIRED_METRICS = ("fold_count", "oos.fusion_model.net_expectancy_r", "oos.fusion_model.trade_count")
CHILD_REQUIRED_METRICS = ("train_samples", "val_samples", "oos_samples", "candidate_count", "selected_trade_count")
REPORT_ARTIFACTS = ("report/ml_evaluation_report.json", "report/ml_evaluation_report.md")


def _num(v: Any) -> float:
    """Exact-enough float of a pipeline number (Decimal/int/float). Non-finite values are rejected downstream."""
    if isinstance(v, Decimal):
        return float(v)
    return float(v)


def _jsonable(o: Any) -> Any:
    if is_dataclass(o) and not isinstance(o, type):
        return {k: _jsonable(v) for k, v in asdict(o).items()}
    if isinstance(o, Mapping):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, (Decimal,)):
        return str(o)
    if hasattr(o, "isoformat"):
        return o.isoformat()
    if hasattr(o, "total_seconds"):
        return o.total_seconds()
    if hasattr(o, "value") and not isinstance(o, (str, int, float)):
        return o.value
    return o


def metrics_of(prefix: str, m: Any) -> Dict[str, float]:
    """The ValidationMetrics fields the pipeline computes, as ``{prefix}.{field}``. Non-finite values raise
    MetricValidationError (never coerced or dropped)."""
    return {f"{prefix}.{f}": validate_metric(f"{prefix}.{f}", _num(getattr(m, f))) for f in METRIC_FIELDS}


class WalkForwardTracking:
    """Hooks used by ``run_end_to_end_ml_research_pipeline(tracking=...)``.

    Lifecycle: ``start`` (before any computation; fails closed) -> ``on_plan`` -> ``fold_start``/``fold_end`` per fold
    -> ``finish`` (aggregate metrics + reports, fold-count check, completeness verification) or ``fail``."""

    def __init__(self, tracker: ExperimentTracker, *, tags: Mapping[str, Any], lineage: Optional[RunLineage],
                 run_name: Optional[str] = None, model_type: Optional[str] = None) -> None:
        self.tracker = tracker
        self.tags = {k: str(v) for k, v in tags.items()}
        self.lineage = lineage
        self.run_name = run_name or build_run_name(model_type or self.tags.get("model_type", "model"),
                                                   self.tags.get("dataset_id", "dataset"), "parent")
        self.parent: Optional[RunHandle] = None
        self._parent_cm: Any = None
        self._child_cm: Any = None
        self._child: Optional[RunHandle] = None
        self._expected_folds: Optional[List[int]] = None
        self.fold_runs: Dict[int, Optional[str]] = {}
        self.state = "NEW"

    # ---------------------------------------------------------------- properties
    @property
    def official(self) -> bool:
        return self.tracker.required

    @property
    def parent_run_id(self) -> Optional[str]:
        return self.parent.run_id if self.parent else None

    # ---------------------------------------------------------------- lifecycle
    def require_official(self) -> None:
        """Preconditions of an official evaluation (checked before the pipeline computes anything)."""
        if not self.tracker.required:
            raise TrackingConfigError("official evaluations need ExperimentTracker(required=True)")
        if not self.tracker.enabled:
            raise TrackingConfigError("official evaluations need MLFLOW_ENABLED=true")
        if self.lineage is None:
            raise LineageError("official evaluations need a RunLineage")
        verify_lineage(self.lineage, require_manifest_file=True)

    def start(self, context: Mapping[str, Any]) -> None:
        if self.state != "NEW":
            raise TrackingConfigError(f"tracking already {self.state}")
        if self.official:
            self.require_official()
        cm = self.tracker.parent_run(self.run_name, self.tags, required_metrics=PARENT_REQUIRED_METRICS,
                                     required_artifacts=REPORT_ARTIFACTS + ("config/evaluation_config.json",),
                                     require_lineage=self.official)
        handle = cm.__enter__()  # health check + experiment + parent run: fails closed here (nothing computed yet)
        if not handle.active:  # optional tracking, MLFLOW_ENABLED=false: every hook below is a no-op
            cm.__exit__(None, None, None)
            self.state = "DISABLED"
            return
        self._parent_cm, self.parent, self.state = cm, handle, "RUNNING"
        try:
            self.parent.set_tags({"wf_tracking_version": WF_TRACKING_VERSION, "official_evaluation": str(self.official)})
            if self.lineage is not None:
                self.parent.log_lineage(self.lineage)
            self.parent.log_params({"wf": _jsonable(dict(context))})
            self.parent.log_dict(_jsonable(dict(context)), "config/evaluation_config.json")
        except BaseException as exc:
            self.fail(exc)
            raise

    def on_plan(self, plan: Any, protocol_config: Any) -> None:
        self._expected_folds = [f.fold_index for f in plan.folds]
        if self.parent is None:
            return
        self.parent.log_params({"plan.plan_sha256": plan.plan_sha256, "plan.fold_count": len(plan.folds),
                                "plan.fold_indices": self._expected_folds,
                                "plan.final_holdout_start_utc": plan.final_holdout_start_utc.isoformat(),
                                "plan.final_holdout_records": len(plan.final_holdout_records)})

    def fold_start(self, fold: Any, protocol_config: Any) -> None:
        if self.parent is None:
            return
        if self._child_cm is not None:
            raise TrackingIncompleteError(f"fold {fold.fold_index} started while another fold run is open")
        if fold.fold_index in self.fold_runs:
            raise TrackingIncompleteError(f"fold {fold.fold_index} tracked twice")
        fid = f"{fold.fold_index + 1:02d}"
        self._child_cm = self.tracker.child_run(self.parent, fid, {"fold_index": fold.fold_index},
                                                required_metrics=CHILD_REQUIRED_METRICS)
        self._child = self._child_cm.__enter__()
        self.fold_runs[fold.fold_index] = self._child.run_id
        self._child.log_params({
            "fold.index": fold.fold_index,
            "fold.train_start_utc": fold.train_start_utc.isoformat(), "fold.train_end_utc": fold.train_end_utc.isoformat(),
            "fold.val_start_utc": fold.val_start_utc.isoformat(), "fold.val_end_utc": fold.val_end_utc.isoformat(),
            "fold.oos_start_utc": fold.test_start_utc.isoformat(), "fold.oos_end_utc": fold.test_end_utc.isoformat(),
            "fold.embargo_seconds": protocol_config.embargo_delta.total_seconds(),
            "fold.purged_count": fold.purged_count, "fold.embargoed_count": fold.embargoed_count,
        })
        self._child.log_metrics({"train_samples": len(fold.train_records), "val_samples": len(fold.val_records),
                                 "oos_samples": len(fold.test_records), "candidate_count": len(fold.test_records),
                                 "purged_count": fold.purged_count, "embargoed_count": fold.embargoed_count})

    def fold_end(self, fold: Any, *, fusion_samples: Sequence[Any], numerical_samples: Sequence[Any],
                 oof_provenance: Sequence[Mapping[str, Any]]) -> None:
        if self.parent is None:
            return
        if self._child is None or self.fold_runs.get(fold.fold_index) != self._child.run_id:
            raise TrackingIncompleteError(f"fold {fold.fold_index} ended without its own open run")
        mine = [s for s in fusion_samples if s.fold_index == fold.fold_index]
        if len(mine) != len(fusion_samples):
            raise TrackingIncompleteError(f"fold {fold.fold_index} received samples of another fold")
        selected = sum(1 for s in mine if s.predicted_direction != 0)
        oof = [p for p in oof_provenance if p["fold_index"] == fold.fold_index]
        self._child.log_metrics({"oos_predictions": len(mine), "selected_trade_count": selected,
                                 "numerical_oos_predictions": len(numerical_samples),
                                 "oof_samples": sum(int(p["oof_samples"]) for p in oof),
                                 "ambiguous_skipped": sum(int(p["ambiguous_skipped"]) for p in oof)})
        summary = {"fold_index": fold.fold_index, "run_id": self._child.run_id,
                   "train": [fold.train_start_utc.isoformat(), fold.train_end_utc.isoformat()],
                   "val": [fold.val_start_utc.isoformat(), fold.val_end_utc.isoformat()],
                   "oos": [fold.test_start_utc.isoformat(), fold.test_end_utc.isoformat()],
                   "counts": {"train": len(fold.train_records), "val": len(fold.val_records), "oos": len(fold.test_records),
                              "purged": fold.purged_count, "embargoed": fold.embargoed_count,
                              "oos_predictions": len(mine), "selected_trades": selected},
                   "oof_provenance": [{k: v for k, v in p.items() if k != "blocks"} for p in oof]}
        self._child.log_dict(summary, "fold/fold_summary.json")
        with tempfile.TemporaryDirectory(prefix="v6_wf_fold_") as td:
            p = Path(td) / "oos_predictions.csv"
            with open(p, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh, lineterminator="\n")
                w.writerow(["fold_index", "instrument_id", "decision_ts_utc", "horizon_bars", "predicted_direction",
                            "predicted_prob", "actual_direction", "net_r", "regime"])
                for s in sorted(mine, key=lambda x: (x.decision_ts_utc, x.instrument_id, x.horizon_bars)):
                    w.writerow([s.fold_index, s.instrument_id, s.decision_ts_utc.isoformat(), s.horizon_bars,
                                s.predicted_direction, str(s.predicted_prob), s.actual_direction, str(s.net_r), s.regime])
            self._child.log_artifact(p, "fold")
        cm, self._child_cm, self._child = self._child_cm, None, None
        cm.__exit__(None, None, None)  # verifies the fold run, tags it COMPLETE, FINISHED (raises if incomplete)

    def finish(self, report: Any) -> None:
        if self.parent is None:
            self.state = "DISABLED"
            return
        try:
            if self._child_cm is not None:
                raise TrackingIncompleteError("a fold run is still open at the end of the evaluation")
            expected = self._expected_folds or []
            if sorted(self.fold_runs) != sorted(expected) or len(expected) != report.fold_count:
                raise TrackingIncompleteError(f"tracked folds {sorted(self.fold_runs)} != plan folds {expected} "
                                              f"(report fold_count={report.fold_count})")
            m: Dict[str, float] = {"fold_count": report.fold_count, "label_count": report.label_count,
                                   "feature_count": report.feature_count,
                                   "oof_fusion_samples_count": report.oof_fusion_samples_count,
                                   "ambiguous_outcome_skipped_count": report.ambiguous_outcome_skipped_count,
                                   "holdout_excluded_count": report.holdout_excluded_count,
                                   "leakage_audit_passed": 1.0 if report.leakage_audit.passed else 0.0,
                                   "acceptance_accepted": 1.0 if report.acceptance_decision.accepted else 0.0}
            for name, vm in (("fusion_model", report.fusion_metrics), ("numerical_model", report.numerical_metrics),
                             ("scanner_v6_proxy", report.scanner_v6_metrics), ("momentum_ema", report.momentum_metrics),
                             ("buy_and_hold", report.buy_and_hold_metrics)):
                m.update(metrics_of(f"oos.{name}", vm))
            for h, rmap in report.horizon_metrics.items():
                for role, vm in rmap.items():
                    m.update(metrics_of(f"oos.h{h}.{role}", vm))
            if report.holdout_evaluated and report.holdout_metrics is not None:
                m.update(metrics_of("holdout.fusion_model", report.holdout_metrics))
                m["holdout_accepted"] = 1.0 if report.holdout_decision and report.holdout_decision.accepted else 0.0
            self.parent.log_metrics(m)
            self.parent.log_params({"result.diagnostic_mode": report.diagnostic_mode,
                                    "result.validation_artifact_sha256": report.validation_artifact_sha256 or "",
                                    "result.target_horizons": list(report.target_horizons),
                                    "result.outcome_labeling_mode": report.outcome_labeling_mode,
                                    "result.calibration_status": report.calibration_status,
                                    "result.acceptance_decision_sha256": report.acceptance_decision.decision_sha256,
                                    "result.model_artifacts_sha256": {k: v.artifact_sha256 for k, v in report.model_artifacts.items()}})
            self.parent.log_artifact(Path(report.report_json_path), "report")
            self.parent.log_artifact(Path(report.report_md_path), "report")
            self.parent.log_dict({"fold_runs": {str(k): v for k, v in sorted(self.fold_runs.items())}}, "folds/fold_runs.json")
        except BaseException as exc:
            self.fail(exc)
            raise
        cm, self._parent_cm = self._parent_cm, None
        try:
            cm.__exit__(None, None, None)  # completeness verification (children included) -> COMPLETE / FINISHED
        except BaseException:
            self.state = "FAILED"
            raise
        self.state = "COMPLETE"

    def fail(self, exc: BaseException) -> None:
        """Mark the open fold run (if any) and the parent run FAILED; never raises over the original error."""
        if self._child_cm is not None:
            cm, self._child_cm, self._child = self._child_cm, None, None
            try:
                cm.__exit__(type(exc), exc, exc.__traceback__)
            except BaseException:  # noqa: BLE001 - the original exception is what the caller sees
                pass
        if self._parent_cm is not None:
            cm, self._parent_cm = self._parent_cm, None
            try:
                cm.__exit__(type(exc), exc, exc.__traceback__)
            except BaseException:  # noqa: BLE001
                pass
        self.state = "FAILED"


def evaluation_context(kwargs: Mapping[str, Any]) -> Dict[str, Any]:
    """Configuration identity of one pipeline invocation (parent-run params + config artifact). Local filesystem paths
    (output_dir, ledger path) are deliberately excluded; candles are summarized by count."""
    ec = kwargs["execution_contract"]
    pa = kwargs["policy_artifact"]
    return {
        "dataset_id": kwargs["dataset_id"], "pipeline_run_id": kwargs["run_id"],
        "model_version": kwargs["model_version"], "base_model_version": kwargs["base_model_version"],
        "risk_unit": kwargs["risk_unit"], "target_horizon_bars": kwargs["target_horizon_bars"],
        "evaluate_final_holdout": kwargs["evaluate_final_holdout"],
        "calibrate_on_validation": kwargs["calibrate_on_validation"],
        "unsafe_diagnostic_mode": kwargs["unsafe_diagnostic_mode"],
        "gate": ("validation_artifact" if kwargs.get("validation_artifact") is not None else
                 "readiness_reports_by_instrument" if kwargs.get("readiness_reports_by_instrument") is not None else
                 "readiness_report" if kwargs.get("readiness_report") is not None else "none"),
        "inputs": {"candles_5m": len(kwargs["candles_5m"]), "candles_15m": len(kwargs["candles_15m"]),
                   "candles_1h": len(kwargs["candles_1h"]), "post_evaluation_stream": len(kwargs["post_evaluation_stream"])},
        "protocol": _jsonable(kwargs["protocol_config"]),
        "label_config": _jsonable(kwargs["label_config"]),
        "execution_contract": {"contract_version": ec.contract_version, "cost_profile_sha256": ec.cost_profile_sha256},
        "thresholds": _jsonable(kwargs["thresholds"]),
        "decision_policy": {"id": pa.decision_policy_id, "version": pa.decision_policy_version,
                            "artifact_sha256": pa.artifact_sha256},
    }
