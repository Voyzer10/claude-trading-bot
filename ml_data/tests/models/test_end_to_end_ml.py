"""End-to-end tests for Phase 2+ point-in-time features, 6 ML components, benchmarks, and walk-forward validation."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import List, Sequence

import pytest

from ml_data.charts.renderer import render_candles_to_png_bytes
from ml_data.charts.spec import ChartSpec
from ml_data.features import (
    FEATURE_NAMES,
    build_point_in_time_features,
    read_feature_snapshots_parquet,
    write_feature_snapshots_parquet,
)
from ml_data.labels import LabelConfig
from ml_data.models import (
    ControlledOnlineLearner,
    FusionModel,
    NumericalModel,
    OutcomeModel,
    RegimeModel,
    VisionModel,
    load_model_artifact,
    run_end_to_end_ml_research_pipeline,
    save_model_artifact,
)
from ml_data.predictions import DecisionPolicyArtifact, compute_cost_profile_sha256
from ml_data.research import (
    LABEL_EXECUTION_CONTRACT_VERSION,
    VALIDATION_PROTOCOL_VERSION,
    ExecutionAssumptionContract,
    ModelAcceptanceThresholds,
    ModelBoundaryError,
    ModelLifecycleState,
    ModelRole,
    SplitStrategy,
    ValidationProtocolConfig,
    validate_model_boundary,
    validate_online_update_guard,
)
from ml_data.simulator import CostProfile
from ml_data.storage.canonical_schema import CanonicalCandle, resample_candles
from ml_data.tests.predictions.test_prediction_contract import AAPL, DEC, build_artifact_resolver_for, long_kw, make

UTC = timezone.utc


def _make_5m_series(start_utc: datetime, count: int) -> List[CanonicalCandle]:
    out: List[CanonicalCandle] = []
    px = D("100")
    for i in range(count):
        s = start_utc + timedelta(minutes=5 * i)
        e = s + timedelta(minutes=5)
        # Alternating trend waves so both LONG/SHORT/NO_TRADE regimes appear
        delta = D("0.35") if (i // 6) % 2 == 0 else D("-0.30")
        o = px
        c = (px + delta).quantize(D("0.01"))
        h = (max(o, c) + D("0.20")).quantize(D("0.01"))
        l = (min(o, c) - D("0.20")).quantize(D("0.01"))
        px = c
        out.append(
            CanonicalCandle(
                instrument_id=AAPL,
                market="US",
                asset_class="EQUITY",
                segment="US_EQUITY",
                exchange="XNAS",
                provider="alpaca",
                provider_symbol="AAPL",
                provider_instrument_id="AAPL",
                timestamp_start_utc=s,
                timestamp_end_utc=e,
                event_time_utc=e,
                received_at_utc=e,
                timeframe="5m",
                trading_date=s.date(),
                trading_session="REGULAR",
                session_id=f"XNAS_{s.date().isoformat()}",
                calendar_id="XNAS",
                calendar_version="2026.1",
                open=o,
                high=h,
                low=l,
                close=c,
                volume=D(str(1000 + (i % 7) * 200)),
                trade_count=20 + i,
                provider_feed="sip",
                source_snapshot_id="snap-1",
                source_record_id=f"rec-{i}",
                dataset_version="v1",
                adjustment_mode="RAW",
                retrieval_run_id="run-1",
                quality_status="VERIFIED",
            )
        )
    return out


def _make_multi_session_5m_series(days: Sequence[datetime], bars_per_day: int = 78) -> List[CanonicalCandle]:
    out: List[CanonicalCandle] = []
    px = D("100")
    idx = 0
    for day_start in days:
        for j in range(bars_per_day):
            s = day_start + timedelta(minutes=5 * j)
            e = s + timedelta(minutes=5)
            delta = D("0.35") if (idx // 6) % 2 == 0 else D("-0.30")
            o = px
            c = (px + delta).quantize(D("0.01"))
            h = (max(o, c) + D("0.20")).quantize(D("0.01"))
            l = (min(o, c) - D("0.20")).quantize(D("0.01"))
            px = c
            out.append(
                CanonicalCandle(
                    instrument_id=AAPL,
                    market="US",
                    asset_class="EQUITY",
                    segment="US_EQUITY",
                    exchange="XNAS",
                    provider="alpaca",
                    provider_symbol="AAPL",
                    provider_instrument_id="AAPL",
                    timestamp_start_utc=s,
                    timestamp_end_utc=e,
                    event_time_utc=e,
                    received_at_utc=e,
                    timeframe="5m",
                    trading_date=s.date(),
                    trading_session="REGULAR",
                    session_id=f"XNAS_{s.date().isoformat()}",
                    calendar_id="XNAS",
                    calendar_version="2026.1",
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=D(str(1000 + (idx % 7) * 200)),
                    trade_count=20 + idx,
                    provider_feed="sip",
                    source_snapshot_id="snap-1",
                    source_record_id=f"rec-{idx}",
                    dataset_version="v1",
                    adjustment_mode="RAW",
                    retrieval_run_id="run-1",
                    quality_status="VERIFIED",
                )
            )
            idx += 1
    return out


def test_point_in_time_features_zero_lookahead_and_parquet_roundtrip(tmp_path: Path) -> None:
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    bars = _make_5m_series(t0, 40)
    snaps_full = build_point_in_time_features(bars, unsafe_diagnostic_bypass=True)
    assert len(snaps_full) == 40
    assert snaps_full[0].feature_names == FEATURE_NAMES

    # Zero look-ahead: mutating bar 30+ must not alter snapshot 25
    mutated = list(bars)
    mutated[35] = CanonicalCandle(**{**bars[35].__dict__, "close": D("999.00"), "high": D("999.50")})
    snaps_mut = build_point_in_time_features(mutated, unsafe_diagnostic_bypass=True)
    assert snaps_full[25].content_sha256 == snaps_mut[25].content_sha256

    # Parquet round-trip
    pq_path = str(tmp_path / "features.parquet")
    write_feature_snapshots_parquet(snaps_full, pq_path)
    reloaded = read_feature_snapshots_parquet(pq_path)
    assert len(reloaded) == 40
    assert reloaded[10].content_sha256 == snaps_full[10].content_sha256


def test_six_ml_components_boundaries_vision_and_online_guard(tmp_path: Path) -> None:
    days = [
        datetime(2026, 1, 2, 14, 30, tzinfo=UTC),
        datetime(2026, 1, 5, 14, 30, tzinfo=UTC),
        datetime(2026, 1, 6, 14, 30, tzinfo=UTC),
    ]
    bars = _make_multi_session_5m_series(days, bars_per_day=78)
    bars_15m = resample_candles(bars, "15m", partial_policy="MARK")
    bars_1h = resample_candles(bars, "1h", partial_policy="MARK")
    snaps = build_point_in_time_features(
        bars,
        candles_15m=bars_15m,
        candles_1h=bars_1h,
        unsafe_diagnostic_bypass=True,
        require_warmup_valid=True,
        require_all_features_valid=True,
    )[-30:]
    assert len(snaps) == 30
    dirs = [1 if i % 3 == 0 else (-1 if i % 3 == 1 else 0) for i in range(len(snaps))]
    outcomes = [0 if d == 1 else (1 if d == -1 else 2) for d in dirs]
    moves = [D("0.005") if d == 1 else (D("-0.004") if d == -1 else D("0")) for d in dirs]

    num_m = NumericalModel.fit(snaps, dirs)
    reg_m = RegimeModel.fit(snaps)
    out_m = OutcomeModel.fit(snaps, outcomes, moves)

    # Vision model on actual rendered PNG bytes
    chart_bars = bars[-30:]
    cspec = ChartSpec.create(
        instrument_id=AAPL, timeframe="5m", decision_timestamp_utc=chart_bars[-1].timestamp_end_utc,
        data_snapshot_id="a" * 64, display_timezone="America/New_York",
    )
    png_bytes = render_candles_to_png_bytes(chart_bars, spec=cspec, price_axis_min=D("95"), price_axis_max=D("105"))
    vis_m = VisionModel.fit([png_bytes, png_bytes, png_bytes], [1, -1, 0], width_px=cspec.width_px, height_px=cspec.height_px)
    vis_out = vis_m.predict(png_bytes, chart_snapshot_ids=("b" * 64,), as_of_utc=DEC)

    p = make(long_kw())
    art_res = build_artifact_resolver_for(p)
    _, art, _ = save_model_artifact(
        num_m.core,
        model_id=p.model.model_id,
        model_version=p.model.model_version,
        role="NUMERICAL_MODEL",
        training_data_end_utc=p.model.training_data_end_utc,
        trained_at_utc=p.model.model_trained_at_utc,
        available_at_utc=p.model.model_available_at_utc,
        output_dir=str(tmp_path / "arts"),
    )
    loaded_core, loaded_art = load_model_artifact(
        str(tmp_path / "arts" / f"{p.model.model_id}_{p.model.model_version}.json"),
        expected_sha256=art.artifact_sha256,
    )
    assert loaded_core.content_sha256() == num_m.core.content_sha256()
    assert loaded_art.artifact_sha256 == art.artifact_sha256

    # Validate component boundary outputs against Phase 0 contracts
    n_out = num_m.predict(snaps[-1])
    r_out = reg_m.predict(snaps[-1])
    o_out = out_m.predict(snaps[-1])
    comp_tuples = [(num_m.predict(s), reg_m.predict(s), out_m.predict(s), vis_out) for s in snaps]
    fus_m = FusionModel.fit(comp_tuples, dirs)
    policy_art = DecisionPolicyArtifact(
        decision_policy_id=p.model.decision_policy_id,
        decision_policy_version=p.model.decision_policy_version,
        artifact_sha256=p.model.decision_policy_artifact_sha256,
        effective_from_utc=p.model.decision_policy_effective_from_utc,
    )
    f_out = fus_m.predict(
        prediction_id=p.prediction_id,
        policy_artifact=policy_art,
        num_out=n_out,
        reg_out=r_out,
        out_out=o_out,
        vis_out=vis_out,
        as_of_utc=DEC,
    )
    assert vis_out.content_sha256 and f_out.prediction_id == p.prediction_id

    # ControlledOnlineLearner does NOT mutate base weights and cannot promote without manual approval
    orig_w0 = list(num_m.core.weights[0])
    online_res = ControlledOnlineLearner.propose_update(
        num_m.core,
        base_model_version=p.model.model_version,
        base_artifact_sha256=art.artifact_sha256,
        new_snapshots=snaps[-5:],
        new_directions=dirs[-5:],
        training_window_start_utc=snaps[-5].as_of_utc,
        training_window_end_utc=snaps[-1].as_of_utc,
    )
    assert num_m.core.weights[0] == orig_w0
    from dataclasses import replace as dc_replace
    with pytest.raises(ModelBoundaryError):
        validate_online_update_guard(
            dc_replace(online_res.proposal, target_lifecycle_state=ModelLifecycleState.VALIDATED)
        )


def test_end_to_end_ml_research_pipeline_walk_forward_and_benchmarks(tmp_path: Path) -> None:
    days = [
        datetime(2026, 1, 2, 14, 30, tzinfo=UTC),
        datetime(2026, 1, 5, 14, 30, tzinfo=UTC),
        datetime(2026, 1, 6, 14, 30, tzinfo=UTC),
    ]
    bars_5m = _make_multi_session_5m_series(days, bars_per_day=78)
    bars_15m = resample_candles(bars_5m, "15m", partial_policy="MARK")
    bars_1h = resample_candles(bars_5m, "1h", partial_policy="MARK")

    cp = CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"), spread_half_bps=D("0.5"))
    lcfg = LabelConfig(config_id="fh_us", config_version="1.0.0", method="FIXED_HORIZON", horizons_bars=(1,), cost_profile=cp)
    contract = ExecutionAssumptionContract(
        contract_version=LABEL_EXECUTION_CONTRACT_VERSION,
        label_config=lcfg,
        cost_profile=cp,
        cost_profile_sha256=compute_cost_profile_sha256(cp),
    )

    holdout_start = datetime(2026, 1, 6, 18, 30, tzinfo=UTC)
    vcfg = ValidationProtocolConfig(
        protocol_version=VALIDATION_PROTOCOL_VERSION,
        split_strategy=SplitStrategy.WALK_FORWARD_EXPANDING,
        train_window=timedelta(hours=18),
        val_window=timedelta(minutes=45),
        test_window=timedelta(minutes=45),
        step_size=timedelta(minutes=45),
        embargo_delta=timedelta(minutes=10),
        min_train_samples=10,
        min_val_samples=3,
        min_test_samples=3,
        min_trades_for_eval=1,
        final_holdout_start_utc=holdout_start,
    )
    thresholds = ModelAcceptanceThresholds(
        min_precision=D("0.5"), min_recall=D("0.5"), min_f1=D("0.5"),
        max_brier_score=D("0.5"), max_ece=D("0.5"), min_oos_positive_folds_ratio=D("0.5"),
        min_net_expectancy_r=D("0.1"), min_profit_factor=D("1.1"), max_drawdown_r=D("10.0"),
        min_regimes_profitable=1, min_trades=1,
    )
    p = make(long_kw())
    policy_art = DecisionPolicyArtifact(
        decision_policy_id=p.model.decision_policy_id,
        decision_policy_version=p.model.decision_policy_version,
        artifact_sha256=p.model.decision_policy_artifact_sha256,
        effective_from_utc=p.model.decision_policy_effective_from_utc,
    )

    # Production gate fails closed without validation_artifact / readiness_report
    from ml_data.pipeline.training_gate import TrainingGateError

    with pytest.raises(TrainingGateError):
        run_end_to_end_ml_research_pipeline(
            candles_5m=bars_5m,
            candles_15m=bars_15m,
            candles_1h=bars_1h,
            label_config=lcfg,
            execution_contract=contract,
            protocol_config=vcfg,
            thresholds=thresholds,
            policy_artifact=policy_art,
            dataset_id="us_aapl_pilot",
            run_id="e2e-run-fail",
            output_dir=str(tmp_path / "ml_fail"),
        )

    rep = run_end_to_end_ml_research_pipeline(
        candles_5m=bars_5m,
        candles_15m=bars_15m,
        candles_1h=bars_1h,
        label_config=lcfg,
        execution_contract=contract,
        protocol_config=vcfg,
        thresholds=thresholds,
        policy_artifact=policy_art,
        dataset_id="us_aapl_pilot",
        run_id="e2e-run-1",
        output_dir=str(tmp_path / "ml_out"),
        holdout_ledger_path=str(tmp_path / "test_e2e_holdout_ledger.sqlite3"),
        unsafe_diagnostic_mode=True,
    )
    assert rep.diagnostic_mode is True
    assert rep.leakage_audit.passed is True
    assert rep.fold_count >= 1
    assert rep.oof_fusion_samples_count > 0
    assert set(rep.model_artifacts.keys()) == {"numerical_model", "regime_model", "outcome_model", "fusion_model"}
    assert rep.holdout_evaluated is True
    assert rep.holdout_metrics is not None
    assert rep.holdout_decision is not None
    assert rep.online_proposal is None  # Strictly forbidden from using OOS test/holdout labels without post-eval stream
    assert os.path.isfile(rep.report_json_path) and os.path.isfile(rep.report_md_path)
    doc = json.loads(Path(rep.report_json_path).read_text(encoding="utf-8"))
    assert "scanner_v6" in doc["benchmarks"] and "fusion_model" in doc["benchmarks"]
