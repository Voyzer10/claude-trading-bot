"""Walk-forward pipeline <-> MLflow integration (fake MLflow client; the real pipeline in production mode).

The pipeline runs on the deterministic synthetic 2-instrument fixture of test_p0c (verified DatasetValidationArtifact,
no diagnostic bypass). Every run is tagged as a synthetic integration smoke test: these numbers are NOT model results.
"""
from __future__ import annotations

import csv
import importlib.util
import io
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from ml_data.experiments import lineage as L
from ml_data.experiments import mlflow_tracking as T
from ml_data.experiments import walk_forward_tracking as W
from ml_data.labels import LabelConfig
from ml_data.models import run_end_to_end_ml_research_pipeline
from ml_data.predictions import DecisionPolicyArtifact, compute_cost_profile_sha256
from ml_data.research import (
    LABEL_EXECUTION_CONTRACT_VERSION,
    VALIDATION_PROTOCOL_VERSION,
    ExecutionAssumptionContract,
    ModelAcceptanceThresholds,
    SplitStrategy,
    ValidationProtocolConfig,
    ValidationProtocolError,
)
from ml_data.simulator import CostProfile
from ml_data.tests.experiments.test_mlflow_tracking import FakeClient, FakeTracker, settings
from ml_data.tests.models.test_p0c_identity_outcomes_oof import _persist_verified_multi_instrument
from ml_data.tests.predictions.test_prediction_contract import long_kw, make

UTC = timezone.utc
needs_mlflow = pytest.mark.skipif(importlib.util.find_spec("mlflow") is None,
                                  reason="optional MLflow extra not installed (ml_data/requirements-mlflow.txt)")
SMOKE_TAGS = {"project": "V6", "phase": "Phase3_Baseline", "experiment_type": "MetaLabeling",
              "model_type": "V6FusionStack", "dataset_id": "multi_p0c_pilot", "validation_type": "WalkForward",
              "run_purpose": "integration_smoke_test", "dataset_type": "synthetic_smoke_only"}


def pipeline_kwargs(tmp_path: Path, out: str = "out") -> Dict[str, Any]:
    art_path, bars_5m, bars_15m, bars_1h = _persist_verified_multi_instrument(tmp_path)
    t0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    cp = CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"), spread_half_bps=D("0.5"))
    lcfg = LabelConfig(config_id="tb_wf", config_version="1.0.0", method="TRIPLE_BARRIER", horizons_bars=(1,),
                       take_profit_bps=D("40"), stop_loss_bps=D("35"), side="LONG", cost_profile=cp)
    contract = ExecutionAssumptionContract(contract_version=LABEL_EXECUTION_CONTRACT_VERSION, label_config=lcfg,
                                           cost_profile=cp, cost_profile_sha256=compute_cost_profile_sha256(cp))
    vcfg = ValidationProtocolConfig(
        protocol_version=VALIDATION_PROTOCOL_VERSION, split_strategy=SplitStrategy.WALK_FORWARD_EXPANDING,
        train_window=timedelta(hours=18), val_window=timedelta(minutes=30), test_window=timedelta(minutes=30),
        step_size=timedelta(minutes=30), embargo_delta=timedelta(minutes=10), min_train_samples=16, min_val_samples=4,
        min_test_samples=4, min_trades_for_eval=1, final_holdout_start_utc=datetime(2024, 1, 4, 19, 0, tzinfo=UTC))
    thresholds = ModelAcceptanceThresholds(
        min_precision=D("0.5"), min_recall=D("0.5"), min_f1=D("0.5"), max_brier_score=D("0.5"), max_ece=D("0.5"),
        min_oos_positive_folds_ratio=D("0.5"), min_net_expectancy_r=D("0.1"), min_profit_factor=D("1.1"),
        max_drawdown_r=D("10.0"), min_regimes_profitable=1, min_trades=1)
    p = make(long_kw())
    policy = DecisionPolicyArtifact(decision_policy_id=p.model.decision_policy_id,
                                    decision_policy_version=p.model.decision_policy_version,
                                    artifact_sha256=p.model.decision_policy_artifact_sha256,
                                    effective_from_utc=p.model.decision_policy_effective_from_utc)
    return dict(candles_5m=bars_5m, candles_15m=bars_15m, candles_1h=bars_1h, label_config=lcfg,
                execution_contract=contract, protocol_config=vcfg, thresholds=thresholds, policy_artifact=policy,
                dataset_id="multi_p0c_pilot", run_id="wf-smoke", output_dir=str(tmp_path / out),
                holdout_ledger_path=str(tmp_path / f"{out}_holdout_ledger.sqlite3"), isolated_test_ledger=True,
                validation_artifact=art_path)


def smoke_lineage(manifest: Path) -> L.RunLineage:
    from ml_data.experiments.lineage import (DatasetIdentity, ExecutionIdentity, capture_code_environment,
                                             config_sha256)

    return L.RunLineage(
        dataset=DatasetIdentity(dataset_release_id="synthetic_wf_smoke_v1", dataset_manifest_sha256=L.sha256_file(manifest),
                                symbol_universe=("AAPL", "MSFT"), eligible_instrument_count=2, start_date="2024-01-02",
                                end_date="2024-01-02", timeframes=("5m", "15m", "1h"), total_row_count=144,
                                feature_schema_version="pit-features-v1", label_contract_version=LABEL_EXECUTION_CONTRACT_VERSION,
                                corporate_action_mode="RAW", calendar_eligibility_version="synthetic",
                                dataset_manifest_path=manifest.resolve().as_posix()),
        execution=ExecutionIdentity(scanner_strategy_version="scanner-v6-proxy", candidate_generation_version="all-bars",
                                    simulator_version="labels-contract", execution_cost_config_sha256=config_sha256({"fee_bps": "1.0"}),
                                    entry_exit_policy="triple-barrier-tp40-sl35-long", prediction_horizon="1x5m"),
        environment=capture_code_environment(random_seed=7))


def official(client: FakeClient, **kw) -> FakeTracker:
    return FakeTracker(settings(**kw), required=True, client=client, health=lambda uri, **k: {"ok": True})


def _children(c: FakeClient, parent_id: str):
    return {rid: r for rid, r in c.runs.items() if r["tags"].get("mlflow.parentRunId") == parent_id}


# ------------------------------------------------------------------------------------------------ success path
@needs_mlflow
def test_official_walk_forward_run_parent_and_one_child_per_fold(tmp_path: Path) -> None:
    kw = pipeline_kwargs(tmp_path)
    c = FakeClient()
    wf = W.WalkForwardTracking(official(c), tags=SMOKE_TAGS, lineage=smoke_lineage(Path(kw["validation_artifact"])))
    rep = run_end_to_end_ml_research_pipeline(**kw, tracking=wf, official_evaluation=True)
    pid = wf.parent_run_id
    parent = c.runs[pid]
    assert wf.state == "COMPLETE" and parent["status"] == "FINISHED" and parent["tags"][T.TAG_STATUS] == "COMPLETE"
    assert parent["tags"]["result_validity"] == "NOT_A_MODEL_RESULT" and parent["tags"]["official_evaluation"] == "True"
    kids = _children(c, pid)
    assert rep.fold_count >= 2 and len(kids) == rep.fold_count  # derived from the plan, not assumed
    assert sorted(int(k["tags"]["fold_index"]) for k in kids.values()) == list(range(rep.fold_count))
    assert all(k["status"] == "FINISHED" and k["tags"][T.TAG_STATUS] == "COMPLETE" for k in kids.values())
    assert sorted(k["name"].rsplit("__fold_", 1)[1] for k in kids.values()) == [f"{i + 1:02d}" for i in range(rep.fold_count)]
    # parent: lineage + config + plan + aggregate OOS metrics exactly as the pipeline computed them
    assert parent["params"]["lineage.contract_version"] == L.LINEAGE_CONTRACT_VERSION
    assert parent["params"]["plan.fold_count"] == str(rep.fold_count)
    assert parent["params"]["wf.protocol.embargo_delta"] == "600.0" and parent["params"]["wf.gate"] == "validation_artifact"
    assert parent["metrics"]["oos.fusion_model.net_expectancy_r"] == float(rep.fusion_metrics.net_expectancy_r)
    assert parent["metrics"]["oos.fusion_model.trade_count"] == rep.fusion_metrics.trade_count
    assert parent["metrics"]["oos.numerical_model.brier_score"] == float(rep.numerical_metrics.brier_score)
    assert parent["metrics"]["leakage_audit_passed"] == 1.0 and parent["metrics"]["fold_count"] == rep.fold_count
    assert parent["metrics"]["holdout.fusion_model.trade_count"] == rep.holdout_metrics.trade_count
    assert not any(k.startswith("train") for k in parent["metrics"])  # OOS/holdout only, no training metrics
    arts = c.artifacts[pid]
    assert {"report/ml_evaluation_report.json", "report/ml_evaluation_report.md", "config/evaluation_config.json",
            "lineage/run_lineage.json", "folds/fold_runs.json"} <= set(arts)
    assert arts["report/ml_evaluation_report.json"] == Path(rep.report_json_path).read_bytes()
    assert json.loads(arts["folds/fold_runs.json"])["fold_runs"] == {str(i): r for i, r in sorted(wf.fold_runs.items())}
    assert "output_dir" not in parent["params"] and not any("ledger" in k for k in parent["params"])
    (di,) = c.inputs[pid]
    assert di.dataset.digest == L.sha256_file(Path(kw["validation_artifact"]))[:32]
    # children: their own fold only; nothing shared or overwritten
    oos_total = 0
    for rid, k in kids.items():
        fi = int(k["tags"]["fold_index"])
        assert k["params"]["fold.index"] == str(fi) and k["params"]["fold.embargo_seconds"] == "600.0"
        assert k["params"]["fold.train_end_utc"] < k["params"]["fold.val_start_utc"] <= k["params"]["fold.oos_start_utc"]
        for m in W.CHILD_REQUIRED_METRICS + ("oof_samples", "oos_predictions"):
            assert m in k["metrics"]
        rows = list(csv.DictReader(io.StringIO(c.artifacts[rid]["fold/oos_predictions.csv"].decode())))
        assert len(rows) == k["metrics"]["oos_predictions"] and {r["fold_index"] for r in rows} <= {str(fi)}
        summ = json.loads(c.artifacts[rid]["fold/fold_summary.json"])
        assert summ["fold_index"] == fi and summ["run_id"] == rid
        assert sum(1 for r in rows if r["predicted_direction"] != "0") == k["metrics"]["selected_trade_count"]
        oos_total += len(rows)
    sbr = rep.fusion_metrics.sample_binding_report
    assert sbr is not None and sbr.passed and oos_total == sbr.bound_sample_count  # children cover every OOS sample once
    assert T.ExperimentTracker.verify_run(wf.tracker, pid, required_tags=list(T.REQUIRED_PARENT_TAGS))["complete"]


@needs_mlflow
def test_optional_disabled_tracking_leaves_results_unchanged(tmp_path: Path) -> None:
    kw0 = pipeline_kwargs(tmp_path / "a")
    base = run_end_to_end_ml_research_pipeline(**kw0)
    kw1 = pipeline_kwargs(tmp_path / "b")

    class Boom:
        def __getattr__(self, n):
            raise AssertionError(f"client used while disabled: {n}")

    off = T.ExperimentTracker(settings(enabled=False), required=False, client=Boom(), health=lambda *a, **k: pytest.fail())
    wf = W.WalkForwardTracking(off, tags=SMOKE_TAGS, lineage=None)
    rep = run_end_to_end_ml_research_pipeline(**kw1, tracking=wf)
    assert wf.state == "DISABLED" and wf.parent_run_id is None
    d0 = json.loads(Path(base.report_json_path).read_text(encoding="utf-8"))
    d1 = json.loads(Path(rep.report_json_path).read_text(encoding="utf-8"))
    volatile = {"model_artifacts", "model_artifacts_by_horizon", "acceptance_decision", "holdout_decision",
                "validation_artifact_sha256"}  # trained_at / artifact paths differ between any two runs
    assert {k: v for k, v in d0.items() if k not in volatile} == {k: v for k, v in d1.items() if k not in volatile}
    assert (rep.fold_count, rep.label_count, rep.feature_count) == (base.fold_count, base.label_count, base.feature_count)
    assert rep.fusion_metrics == base.fusion_metrics and rep.holdout_metrics == base.holdout_metrics


# ------------------------------------------------------------------------------------------------ fail closed
def test_official_evaluation_refuses_missing_or_optional_tracking(tmp_path: Path) -> None:
    with pytest.raises(ValidationProtocolError, match="tracking is required"):
        run_end_to_end_ml_research_pipeline(**_bare(tmp_path), official_evaluation=True)
    opt = W.WalkForwardTracking(FakeTracker(settings(), required=False, client=FakeClient(), health=lambda *a, **k: {}),
                                tags=SMOKE_TAGS, lineage=None)
    with pytest.raises(ValidationProtocolError, match="required=True"):
        run_end_to_end_ml_research_pipeline(**_bare(tmp_path), tracking=opt, official_evaluation=True)
    off = W.WalkForwardTracking(FakeTracker(settings(), required=True, client=FakeClient(), health=lambda *a, **k: {}),
                                tags=SMOKE_TAGS, lineage=None)
    with pytest.raises(ValidationProtocolError, match="diagnostic"):
        run_end_to_end_ml_research_pipeline(**{**_bare(tmp_path), "unsafe_diagnostic_mode": True}, tracking=off,
                                            official_evaluation=True)
    with pytest.raises(T.TrackingConfigError, match="MLFLOW_ENABLED"):  # tracking disabled
        T.ExperimentTracker.official(settings(enabled=False))
    # (the _bare inputs are never read: every refusal fires before any computation)


def _bare(tmp_path: Path) -> Dict[str, Any]:
    """Minimal, never-executed inputs: official refusals must fire before the pipeline reads anything."""
    return dict(candles_5m=(), label_config=None, execution_contract=None, protocol_config=None, thresholds=None,
                policy_artifact=None, dataset_id="x", run_id="x", output_dir=str(tmp_path / "never"))


@needs_mlflow
def test_server_unavailable_fails_before_any_computation(tmp_path: Path) -> None:
    kw = pipeline_kwargs(tmp_path)
    c = FakeClient()

    def down(uri, **k):
        raise T.TrackingUnavailableError("connection refused")

    wf = W.WalkForwardTracking(FakeTracker(settings(), required=True, client=c, health=down), tags=SMOKE_TAGS,
                               lineage=smoke_lineage(Path(kw["validation_artifact"])))
    with pytest.raises(T.TrackingUnavailableError):
        run_end_to_end_ml_research_pipeline(**kw, tracking=wf, official_evaluation=True)
    assert c.runs == {} and not Path(kw["output_dir"]).exists()  # nothing computed, nothing written


@needs_mlflow
def test_missing_or_unverifiable_lineage_is_refused(tmp_path: Path) -> None:
    kw = pipeline_kwargs(tmp_path)
    c = FakeClient()
    wf = W.WalkForwardTracking(official(c), tags=SMOKE_TAGS, lineage=None)
    with pytest.raises(L.LineageError, match="RunLineage"):
        run_end_to_end_ml_research_pipeline(**kw, tracking=wf, official_evaluation=True)
    lin = smoke_lineage(Path(kw["validation_artifact"]))
    bad = L.RunLineage(dataset=L.DatasetIdentity(**{**lin.dataset.__dict__, "dataset_manifest_sha256": "0" * 64}),
                       execution=lin.execution, environment=lin.environment)
    with pytest.raises(L.LineageError, match="sha256"):
        run_end_to_end_ml_research_pipeline(**kw, tracking=W.WalkForwardTracking(official(c), tags=SMOKE_TAGS, lineage=bad),
                                            official_evaluation=True)
    stale = L.RunLineage(dataset=lin.dataset, execution=lin.execution,
                         environment=L.CodeEnvironment(**{**lin.environment.__dict__, "code_fingerprint": "f" * 64}))
    with pytest.raises(L.LineageError, match="current checkout"):
        run_end_to_end_ml_research_pipeline(**kw, tracking=W.WalkForwardTracking(official(c), tags=SMOKE_TAGS, lineage=stale),
                                            official_evaluation=True)
    assert c.runs == {} and not Path(kw["output_dir"]).exists()


@needs_mlflow
def test_parent_run_creation_failure_is_fatal(tmp_path: Path) -> None:
    kw = pipeline_kwargs(tmp_path)
    c = FakeClient()
    c.fail.add("create_run")
    wf = W.WalkForwardTracking(official(c), tags=SMOKE_TAGS, lineage=smoke_lineage(Path(kw["validation_artifact"])))
    with pytest.raises(T.TrackingUnavailableError, match="could not create run"):
        run_end_to_end_ml_research_pipeline(**kw, tracking=wf, official_evaluation=True)
    assert not Path(kw["output_dir"]).exists()


@needs_mlflow
def test_child_fold_failure_fails_child_and_parent(tmp_path: Path) -> None:
    kw = pipeline_kwargs(tmp_path)
    c = FakeClient()
    orig = c.log_artifact

    def flaky(rid, local, artifact_path=None):  # the 2nd fold's prediction artifact upload fails
        if artifact_path == "fold" and len([r for r in c.runs.values() if "fold_index" in r["tags"]]) == 2:
            raise ConnectionError("disk full on tracking server")
        return orig(rid, local, artifact_path)

    c.log_artifact = flaky
    wf = W.WalkForwardTracking(official(c), tags=SMOKE_TAGS, lineage=smoke_lineage(Path(kw["validation_artifact"])))
    with pytest.raises(T.TrackingIncompleteError, match="log_artifact"):
        run_end_to_end_ml_research_pipeline(**kw, tracking=wf, official_evaluation=True)
    pid = wf.parent_run_id
    kids = sorted(_children(c, pid).values(), key=lambda r: int(r["tags"]["fold_index"]))
    assert [k["tags"][T.TAG_STATUS] for k in kids] == ["COMPLETE", "FAILED"]  # fold 01 done, fold 02 failed, no fold 03
    assert c.runs[pid]["tags"][T.TAG_STATUS] == "FAILED" and c.runs[pid]["status"] == "FAILED"
    assert "log_artifact" in kids[1]["tags"]["failure_reason"] and wf.state == "FAILED"


@needs_mlflow
def test_report_artifact_failure_fails_parent(tmp_path: Path) -> None:
    kw = pipeline_kwargs(tmp_path)
    c = FakeClient()
    orig = c.log_artifact

    def flaky(rid, local, artifact_path=None):
        if artifact_path == "report":
            raise ConnectionError("artifact store unavailable")
        return orig(rid, local, artifact_path)

    c.log_artifact = flaky
    wf = W.WalkForwardTracking(official(c), tags=SMOKE_TAGS, lineage=smoke_lineage(Path(kw["validation_artifact"])))
    with pytest.raises(T.TrackingIncompleteError):
        run_end_to_end_ml_research_pipeline(**kw, tracking=wf, official_evaluation=True)
    assert c.runs[wf.parent_run_id]["tags"][T.TAG_STATUS] == "FAILED"
    assert all(k["tags"][T.TAG_STATUS] == "COMPLETE" for k in _children(c, wf.parent_run_id).values())


@needs_mlflow
def test_pipeline_error_inside_a_fold_marks_runs_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ml_data.models.pipeline_e2e as P

    kw = pipeline_kwargs(tmp_path)
    c = FakeClient()
    calls = {"n": 0}
    real = P._fit_fold_models_with_purged_oof

    def boom(**k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValidationProtocolError("synthetic fold failure")
        return real(**k)

    monkeypatch.setattr(P, "_fit_fold_models_with_purged_oof", boom)
    wf = W.WalkForwardTracking(official(c), tags=SMOKE_TAGS, lineage=smoke_lineage(Path(kw["validation_artifact"])))
    with pytest.raises(ValidationProtocolError, match="synthetic fold failure"):  # the original error propagates
        run_end_to_end_ml_research_pipeline(**kw, tracking=wf, official_evaluation=True)
    kids = sorted(_children(c, wf.parent_run_id).values(), key=lambda r: int(r["tags"]["fold_index"]))
    assert [k["tags"][T.TAG_STATUS] for k in kids] == ["COMPLETE", "FAILED"]
    assert c.runs[wf.parent_run_id]["tags"][T.TAG_STATUS] == "FAILED"


@needs_mlflow
def test_invalid_metric_and_open_child_are_incomplete() -> None:
    c = FakeClient()
    wf = W.WalkForwardTracking(FakeTracker(settings(), required=False, client=c, health=lambda *a, **k: {}),
                               tags={**SMOKE_TAGS}, lineage=None)
    wf.start({"dataset_id": "x"})
    fold = SimpleNamespace(fold_index=0, train_start_utc=datetime(2024, 1, 2, tzinfo=UTC),
                           train_end_utc=datetime(2024, 1, 3, tzinfo=UTC), val_start_utc=datetime(2024, 1, 4, tzinfo=UTC),
                           val_end_utc=datetime(2024, 1, 5, tzinfo=UTC), test_start_utc=datetime(2024, 1, 6, tzinfo=UTC),
                           test_end_utc=datetime(2024, 1, 7, tzinfo=UTC), train_records=(1,) * 5, val_records=(1,),
                           test_records=(1,) * 2, purged_count=0, embargoed_count=0)
    wf.on_plan(SimpleNamespace(folds=(fold,), plan_sha256="p" * 64, final_holdout_start_utc=datetime(2024, 2, 1, tzinfo=UTC),
                               final_holdout_records=()), SimpleNamespace(embargo_delta=timedelta(minutes=5)))
    wf.fold_start(fold, SimpleNamespace(embargo_delta=timedelta(minutes=5)))
    rep = SimpleNamespace(fold_count=1)
    with pytest.raises(T.TrackingIncompleteError, match="still open"):  # a fold run that never ended
        wf.finish(rep)
    assert c.runs[wf.parent_run_id]["tags"][T.TAG_STATUS] == "FAILED"
    assert [r["tags"][T.TAG_STATUS] for r in _children(c, wf.parent_run_id).values()] == ["FAILED"]
    with pytest.raises(T.MetricValidationError):
        W.metrics_of("oos.x", SimpleNamespace(**{f: D("NaN") for f in W.METRIC_FIELDS}))
    with pytest.raises(T.MetricValidationError):
        T.validate_metric("oos.x.profit_factor", W._num(D("Infinity")))


# ------------------------------------------------------------------------------------------------ real server
def official_wf_run(uri: str, root: Path, work: Path) -> Dict[str, Any]:
    """One official synthetic walk-forward evaluation against a real server; returns what must survive a restart."""
    kw = pipeline_kwargs(work)
    st = T.TrackingSettings(tracking_uri=uri, experiment_name=T.DEFAULT_EXPERIMENT, enabled=True, storage_root=root)
    wf = W.WalkForwardTracking(T.ExperimentTracker.official(st), tags=SMOKE_TAGS,
                               lineage=smoke_lineage(Path(kw["validation_artifact"])))
    rep = run_end_to_end_ml_research_pipeline(**kw, tracking=wf, official_evaluation=True)
    c = wf.tracker.client()
    pid = wf.parent_run_id
    parent = c.get_run(pid)
    return {"parent_run_id": pid, "experiment": T.DEFAULT_EXPERIMENT, "fold_count": rep.fold_count,
            "child_run_ids": {str(k): v for k, v in sorted(wf.fold_runs.items())},
            "parent_metrics": dict(parent.data.metrics),
            "report_sha256": L.sha256_file(Path(rep.report_json_path)),
            "lineage_sha256": wf.parent.artifacts.get(T.LINEAGE_ARTIFACT),
            "child_metrics": {rid: dict(c.get_run(rid).data.metrics) for rid in wf.fold_runs.values()},
            "tracking_state": wf.state}


def verify_wf_persisted(uri: str, root: Path, rec: Dict[str, Any]) -> Dict[str, Any]:
    """Re-read everything through a (re)started server: runs, metrics, children, byte-identical artifacts, no parquet."""
    st = T.TrackingSettings(tracking_uri=uri, experiment_name=rec["experiment"], enabled=True, storage_root=root)
    t = T.ExperimentTracker(st, required=True)
    c = t.client()
    ver = t.verify_run(rec["parent_run_id"], required_metrics=list(W.PARENT_REQUIRED_METRICS),
                       required_tags=list(T.REQUIRED_PARENT_TAGS) + ["result_validity", "official_evaluation"],
                       required_params=[T.LINEAGE_PARAM, "plan.fold_count"],
                       expected_artifact_sha256={"report/ml_evaluation_report.json": rec["report_sha256"],
                                                 T.LINEAGE_ARTIFACT: rec["lineage_sha256"]})
    kids = {}
    for fi, rid in rec["child_run_ids"].items():
        kv = t.verify_run(rid, required_metrics=list(W.CHILD_REQUIRED_METRICS),
                          required_artifacts=["fold/fold_summary.json", "fold/oos_predictions.csv"])
        r = c.get_run(rid)
        kids[fi] = {"complete": kv["complete"], "problems": kv["problems"], "fold_index": r.data.tags.get("fold_index"),
                    "parent": r.data.tags.get("mlflow.parentRunId"),
                    "metrics_match": dict(r.data.metrics) == rec["child_metrics"][rid]}
    parent = c.get_run(rec["parent_run_id"])
    return {"parent": ver, "children": kids, "parent_metrics_match": dict(parent.data.metrics) == rec["parent_metrics"],
            "result_validity": parent.data.tags.get("result_validity"),
            "child_set_matches": sorted(ver["children"]) == sorted(rec["child_run_ids"].values())}


def artifact_store_summary(root: Path) -> Dict[str, int]:
    files = [p for p in (root / "artifacts").rglob("*") if p.is_file()]
    return {"files": len(files), "bytes": sum(p.stat().st_size for p in files),
            "parquet_files": sum(1 for p in files if p.suffix.lower() == ".parquet")}


@pytest.mark.mlflow_server
def test_real_server_official_walk_forward_restart_persistence(tmp_path: Path) -> None:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    root, uri = tmp_path / "store", f"http://127.0.0.1:{port}"
    log = tmp_path / "server.log"
    proc = T.start_server_process(root, port, log)
    try:
        T.wait_ready(uri)
        rec = official_wf_run(uri, root, tmp_path / "work")
    finally:
        T.stop_server_process(proc, port=port)
    assert not T.port_in_use(port)
    with pytest.raises(T.TrackingUnavailableError):  # server down -> an official run refuses to start
        official_wf_run(uri, root, tmp_path / "work_down")
    proc2 = T.start_server_process(root, port, log)
    try:
        T.wait_ready(uri)
        v = verify_wf_persisted(uri, root, rec)
    finally:
        T.stop_server_process(proc2, port=port)
    assert rec["tracking_state"] == "COMPLETE" and rec["fold_count"] >= 2
    assert v["parent"]["complete"], v["parent"]["problems"]
    assert v["child_set_matches"] and len(v["children"]) == rec["fold_count"] and v["parent_metrics_match"]
    assert all(k["complete"] and k["metrics_match"] and k["parent"] == rec["parent_run_id"] and k["fold_index"] == fi
               for fi, k in v["children"].items()), v["children"]
    assert v["result_validity"] == "NOT_A_MODEL_RESULT"
    store = artifact_store_summary(root)
    assert store["parquet_files"] == 0 and store["bytes"] < 2_000_000, store
    assert not T.port_in_use(port)
