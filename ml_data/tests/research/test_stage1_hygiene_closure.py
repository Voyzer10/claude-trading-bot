"""Synthetic Stage 1 ML pipeline hygiene regression tests (Batches A, B, C, D, E, G).

Strictly uses small in-memory synthetic fixtures; zero historical Parquet reads,
zero 2026+ holdout access, zero Role-2 reads, and zero model training.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from ml_data.features import FEATURE_NAMES, build_point_in_time_features
from ml_data.instruments import AssetClass, Instrument, InstrumentRegistry, Market, Segment
from ml_data.labels import LabelConfig, LabelEngine, LabelRecord
from ml_data.models.benchmarks import (
    buy_and_hold_benchmark,
    momentum_ema_benchmark,
    scanner_v6_proxy_benchmark,
)
from ml_data.models.components import (
    FeatureConsumerValidationError,
    NumericalModel,
    validate_and_extract_feature_vector,
)
from ml_data.models.pipeline_e2e import (
    CANONICAL_HOLDOUT_LEDGER_PATH,
    run_end_to_end_ml_research_pipeline,
)
from ml_data.phase2 import folds as F
from ml_data.phase2.spec import FoldProtocol
from ml_data.predictions import DecisionPolicyArtifact, compute_cost_profile_sha256
from ml_data.research import (
    LABEL_EXECUTION_CONTRACT_VERSION,
    VALIDATION_PROTOCOL_VERSION,
    ExecutionAssumptionContract,
    ModelAcceptanceThresholds,
    PredictionOutcomeSample,
    SplitStrategy,
    ValidationProtocolConfig,
    ValidationProtocolError,
    bind_oos_samples_to_plan,
    build_walk_forward_folds,
    compute_validation_metrics,
    run_leakage_audit,
)
from ml_data.research.validation import (
    HOLDOUT_POLICY_SEALED_COUNT_ONLY,
    _hash_records,
)
from ml_data.simulator import CostProfile
from ml_data.storage.canonical_schema import CanonicalCandle
from ml_data.tests.models.test_feature_consumer_mask_and_sealed_holdout import (
    _fully_valid_snapshots,
    _mk_multi_day_regular_candles,
)
from ml_data.tests.models.test_p0c_identity_outcomes_oof import _persist_verified_multi_instrument
from ml_data.tests.predictions.test_prediction_contract import AAPL, long_kw, make

UTC = timezone.utc


def _candle_bar(inst: Instrument, start: datetime, end: datetime, px: str = "100") -> CanonicalCandle:
    p = D(px)
    return CanonicalCandle(
        instrument_id=inst.instrument_id,
        market=inst.market.value,
        asset_class=inst.asset_class.value,
        segment=inst.segment.value,
        exchange=inst.exchange,
        provider="synthetic",
        provider_symbol=inst.trading_symbol,
        provider_instrument_id=inst.trading_symbol,
        timestamp_start_utc=start,
        timestamp_end_utc=end,
        event_time_utc=end,
        received_at_utc=end,
        timeframe="5m",
        trading_date=start.date(),
        trading_session="REGULAR",
        session_id=f"XNAS_{start.date().isoformat()}",
        calendar_id="XNAS",
        calendar_version="1.0.0",
        open=p,
        high=p + D("1"),
        low=p - D("1"),
        close=p + D("0.5"),
        volume=D("1000"),
        provider_feed="synthetic",
        source_snapshot_id="snap-1",
        source_record_id=f"rec-{start.isoformat()}",
        dataset_version="test-v1",
        adjustment_mode="RAW",
        retrieval_run_id="run-1",
        quality_status="VERIFIED",
    )


# ---------------------------------------------------------------------- Batch A: LabelEngine ordering & duplicates
def test_batch_a_label_engine_rejects_duplicates_reversed_overlapping_preserves_valid() -> None:
    reg = InstrumentRegistry(":memory:")
    inst = reg.register(
        Instrument(
            instrument_id="",
            market=Market.US,
            asset_class=AssetClass.EQUITY,
            segment=Segment.US_EQUITY,
            exchange="NASDAQ",
            canonical_symbol="AAPL",
            trading_symbol="AAPL",
            display_name="AAPL",
            price_currency="USD",
            primary_provider="synthetic",
            tick_size=D("0.01"),
            lot_size=D("1"),
            quantity_step=D("1"),
            minimum_order_quantity=D("1"),
        )
    )
    t0 = datetime(2025, 1, 6, 14, 30, tzinfo=UTC)
    b0 = _candle_bar(inst, t0, t0 + timedelta(minutes=5), "100")
    b1 = _candle_bar(inst, t0 + timedelta(minutes=5), t0 + timedelta(minutes=10), "101")
    b2 = _candle_bar(inst, t0 + timedelta(minutes=10), t0 + timedelta(minutes=15), "102")
    eng = LabelEngine(config=LabelConfig(config_id="lh", config_version="1.0", method="FIXED_HORIZON", horizons_bars=(1,)), registry=reg)

    # Valid chronological bars preserve exact horizon labeling
    ok = eng.generate([b0, b1, b2])
    assert len(ok) == 3 and ok[0].completion_status == "COMPLETE"

    # Duplicate timestamp rejected deterministically
    with pytest.raises(ValueError, match="Duplicate candle timestamp_start_utc"):
        eng.generate([b0, b1, replace(b1, close=D("101.5"))])

    # Reversed order rejected instead of silently sorted
    with pytest.raises(ValueError, match="Reversed/out-of-order candle timestamp_start_utc"):
        eng.generate([b0, b2, b1])

    # Overlapping interval rejected
    b_overlap = _candle_bar(inst, t0 + timedelta(minutes=8), t0 + timedelta(minutes=13), "101.5")
    with pytest.raises(ValueError, match="Overlapping candle intervals"):
        eng.generate([b0, b1, b_overlap])


# ---------------------------------------------------------------------- Batch B: phase2/folds.py holdout & overlap
def test_batch_b_folds_enforce_holdout_boundary_and_reject_overlapping_windows() -> None:
    p = FoldProtocol()
    t0 = datetime(2020, 1, 6, 15, 0, tzinfo=UTC)
    wins = F.fold_windows(t0, p)
    assert all(w.test_end <= p.final_holdout_start_utc for w in wins)

    # Manually crafted fold overlapping 2026-01-01 holdout rejected in assign() and check_no_leakage()
    bad_w = replace(wins[-1], test_end=p.final_holdout_start_utc + timedelta(days=1))
    with pytest.raises(ValueError, match="overlaps final_holdout_start_utc"):
        F.assign([], [bad_w], p)

    # Internal embargo violation rejected
    w0 = wins[0]
    w_emb = replace(wins[1], test_start=w0.test_end - timedelta(days=1))
    with pytest.raises(ValueError, match="embargo smaller than protocol embargo"):
        F.assign([], [w0, w_emb], p)

    # Overlapping OOS test windows rejected even when internal fold embargo is intact
    w_ov = replace(
        wins[1],
        train_end=wins[1].train_end - timedelta(days=10),
        val_start=wins[1].val_start - timedelta(days=10),
        val_end=wins[1].val_end - timedelta(days=10),
        test_start=w0.test_end - timedelta(days=10),
    )
    with pytest.raises(ValueError, match="Overlapping OOS test windows"):
        F.assign([], [w0, w_ov], p)

    # check_no_leakage flags test outcomes resolving >= final_holdout_start_utc
    rec_good = {
        "candidate_id": "c_ok",
        "decision_ts_utc": (w0.test_start + timedelta(days=1)).isoformat(),
        "label_available_ts_utc": (w0.test_start + timedelta(days=1, minutes=30)).isoformat(),
    }
    rec_holdout_avail = {
        "candidate_id": "c_bad",
        "decision_ts_utc": (w0.test_end - timedelta(hours=1)).isoformat(),
        "label_available_ts_utc": p.final_holdout_start_utc.isoformat(),
    }
    synthetic_fold = {
        "window": w0.to_dict(),
        "roles": {"train": [], "val": [], "test": ["c_ok", "c_bad"]},
        "purged": {"train": 0, "val": 0, "test": 0},
        "embargoed": 0,
    }
    probs = F.check_no_leakage(
        synthetic_fold,
        {"c_ok": rec_good, "c_bad": rec_holdout_avail},
        p.embargo,
    )
    assert any("final_holdout_start_utc" in msg for msg in probs)


# ---------------------------------------------------------------------- Batch C & G: Benchmarks & Builder Defaults
def test_batch_c_and_g_benchmarks_match_model_validation_and_builder_preserves_masks() -> None:
    _, all_snaps = _fully_valid_snapshots()
    cold_snap = all_snaps[0]
    warm_partial = next(s for s in all_snaps if s.warmup_valid and not s.all_features_valid)
    good_snap = next(s for s in reversed(all_snaps) if s.all_features_valid)

    # Batch G: builder compatibility `.values` substitutes _ZERO_D only alongside explicit None in masked_values & valid_mask=False
    assert cold_snap.warmup_valid is False
    assert any(v is None for v in cold_snap.masked_values)
    assert all(v is not None for v in cold_snap.values)

    # Batch C: standalone benchmarks reject identical invalid inputs as NumericalModel / validate_and_extract_feature_vector
    forged_none = replace(
        good_snap,
        masked_values=(None,) + good_snap.masked_values[1:],
        values=(D("0"),) + good_snap.values[1:],
        valid_mask=(True,) * len(FEATURE_NAMES),
        warmup_valid=True,
        all_features_valid=True,
    )
    for invalid_snap in (cold_snap, warm_partial, forged_none):
        with pytest.raises(FeatureConsumerValidationError):
            validate_and_extract_feature_vector(invalid_snap)
        for bench_fn in (scanner_v6_proxy_benchmark, momentum_ema_benchmark, buy_and_hold_benchmark):
            with pytest.raises(FeatureConsumerValidationError):
                bench_fn(invalid_snap)

    # Valid snapshot accepted consistently by all standalone benchmarks
    for bench_fn in (scanner_v6_proxy_benchmark, momentum_ema_benchmark, buy_and_hold_benchmark):
        d_pred, probs = bench_fn(good_snap)
        assert d_pred in (-1, 0, 1)
        assert sum(probs) == D("1")

    # require_warmup_valid=True filters out cold/partial snapshots cleanly
    bars_5m = _mk_multi_day_regular_candles(
        [
            datetime(2025, 12, 29, 14, 30, tzinfo=UTC),
            datetime(2025, 12, 30, 14, 30, tzinfo=UTC),
        ],
        bars_per_day=78,
    )
    strict_snaps = build_point_in_time_features(
        bars_5m,
        unsafe_diagnostic_bypass=True,
        require_warmup_valid=True,
        require_all_features_valid=True,
    )
    assert all(s.warmup_valid and s.all_features_valid for s in strict_snaps)
    # Smoke fit NumericalModel strictly on valid snaps
    vec = validate_and_extract_feature_vector(good_snap)
    assert len(vec) == len(FEATURE_NAMES)


# ---------------------------------------------------------------------- Batch D: Canonical HoldoutEvaluationLedger
def test_batch_d_pipeline_refuses_implicit_per_output_dir_ledger(tmp_path: Path) -> None:
    assert CANONICAL_HOLDOUT_LEDGER_PATH.name == "holdout_evaluation_ledger.sqlite3"
    assert CANONICAL_HOLDOUT_LEDGER_PATH.parent.name == "local_market_data"

    art_path, bars_5m, bars_15m, bars_1h = _persist_verified_multi_instrument(tmp_path)
    cp = CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"), spread_half_bps=D("0.5"))
    lcfg = LabelConfig(
        config_id="tb_d", config_version="1.0.0", method="TRIPLE_BARRIER",
        horizons_bars=(1,), take_profit_bps=D("40"), stop_loss_bps=D("35"), side="LONG", cost_profile=cp,
    )
    contract = ExecutionAssumptionContract(
        contract_version=LABEL_EXECUTION_CONTRACT_VERSION,
        label_config=lcfg,
        cost_profile=cp,
        cost_profile_sha256=compute_cost_profile_sha256(cp),
    )
    holdout_start = datetime(2024, 1, 4, 19, 0, tzinfo=UTC)
    vcfg_acc = ValidationProtocolConfig(
        protocol_version=VALIDATION_PROTOCOL_VERSION,
        split_strategy=SplitStrategy.WALK_FORWARD_EXPANDING,
        train_window=timedelta(hours=18), val_window=timedelta(minutes=45), test_window=timedelta(minutes=45),
        step_size=timedelta(minutes=45), embargo_delta=timedelta(minutes=10),
        min_train_samples=16, min_val_samples=4, min_test_samples=4, min_trades_for_eval=1,
        final_holdout_start_utc=holdout_start,
    )
    thresholds = ModelAcceptanceThresholds(
        min_precision=D("0.5"), min_recall=D("0.5"), min_f1=D("0.5"),
        max_brier_score=D("0.5"), max_ece=D("0.5"), min_oos_positive_folds_ratio=D("0.5"),
        min_net_expectancy_r=D("0.1"), min_profit_factor=D("1.1"), max_drawdown_r=D("10.0"),
        min_regimes_profitable=1, min_trades=1,
    )
    p = make(long_kw())
    policy = DecisionPolicyArtifact(
        decision_policy_id=p.model.decision_policy_id,
        decision_policy_version=p.model.decision_policy_version,
        artifact_sha256=p.model.decision_policy_artifact_sha256,
        effective_from_utc=p.model.decision_policy_effective_from_utc,
    )

    out_dir = tmp_path / "exp_isolated"
    with pytest.raises(ValidationProtocolError, match="per-output_dir fallback disabled"):
        run_end_to_end_ml_research_pipeline(
            candles_5m=bars_5m, candles_15m=bars_15m, candles_1h=bars_1h,
            label_config=lcfg, execution_contract=contract, protocol_config=vcfg_acc,
            thresholds=thresholds, policy_artifact=policy, dataset_id="multi_p0c_pilot",
            run_id="batch-d-fail", output_dir=str(out_dir), validation_artifact=art_path,
        )
    assert not (out_dir / "holdout_evaluation_ledger.sqlite3").exists()

    # Diagnostic mode cannot write to CANONICAL_HOLDOUT_LEDGER_PATH
    with pytest.raises(ValidationProtocolError, match="CANONICAL_HOLDOUT_LEDGER_PATH"):
        run_end_to_end_ml_research_pipeline(
            candles_5m=bars_5m, candles_15m=bars_15m, candles_1h=bars_1h,
            label_config=lcfg, execution_contract=contract, protocol_config=vcfg_acc,
            thresholds=thresholds, policy_artifact=policy, dataset_id="multi_p0c_pilot",
            run_id="batch-d-diag-block", output_dir=str(tmp_path / "exp_diag"),
            holdout_ledger_path=str(CANONICAL_HOLDOUT_LEDGER_PATH),
            unsafe_diagnostic_mode=True,
        )

    # Under SEALED_COUNT_ONLY, omitting holdout_ledger_path succeeds with holdout_evaluated=False
    vcfg_sealed = ValidationProtocolConfig(
        protocol_version=VALIDATION_PROTOCOL_VERSION,
        split_strategy=SplitStrategy.WALK_FORWARD_EXPANDING,
        train_window=timedelta(hours=18), val_window=timedelta(minutes=45), test_window=timedelta(minutes=45),
        step_size=timedelta(minutes=45), embargo_delta=timedelta(minutes=10),
        min_train_samples=16, min_val_samples=4, min_test_samples=4, min_trades_for_eval=1,
        final_holdout_start_utc=datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
        holdout_policy=HOLDOUT_POLICY_SEALED_COUNT_ONLY,
    )
    rep_sealed = run_end_to_end_ml_research_pipeline(
        candles_5m=bars_5m, candles_15m=bars_15m, candles_1h=bars_1h,
        label_config=lcfg, execution_contract=contract, protocol_config=vcfg_sealed,
        thresholds=thresholds, policy_artifact=policy, dataset_id="multi_p0c_pilot",
        run_id="batch-d-sealed", output_dir=str(tmp_path / "exp_sealed"),
        validation_artifact=art_path, sealed_holdout_count=10,
    )
    assert rep_sealed.holdout_evaluated is False


# ---------------------------------------------------------------------- Batch E: PredictionOutcomeSample NO_TRADE invariants
def test_batch_e_prediction_outcome_sample_no_trade_and_directional_invariants() -> None:
    t0 = datetime(2025, 1, 6, 15, 0, tzinfo=UTC)
    r_nonzero = LabelRecord(
        instrument_id=AAPL, market="US", exchange="NASDAQ", asset_class="EQUITY", timeframe="5m",
        horizon_bars=1, label_method="FIXED_HORIZON", config_version="1.0.0",
        decision_ts_utc=t0, feature_cutoff_utc=t0, earliest_executable_utc=t0,
        label_start_ts_utc=t0, label_end_ts_utc=t0 + timedelta(minutes=5),
        label_available_ts_utc=t0 + timedelta(minutes=5),
        gross_return=D("0.02"), net_return=D("0.016"), direction=1,
        mfe=D("0.02"), mae=D("-0.005"), bars_to_exit=1, completion_status="COMPLETE",
    )

    # Valid NO_TRADE sample even when underlying market moved (+0.016)
    no_trade_ok = PredictionOutcomeSample(
        predicted_direction=0, actual_direction=1, predicted_prob=D("0.7"), net_r=D("0"),
        regime="RANGE", fold_index=0, event_ts_utc=r_nonzero.label_available_ts_utc,
        instrument_id=AAPL, decision_ts_utc=t0, horizon_bars=1, split_role="OOS_TEST",
        class_probs=(D("0.2"), D("0.1"), D("0.7")),
        label_record_sha256=_hash_records((r_nonzero,)),
        actual_net_return=r_nonzero.net_return, risk_unit_return=D("0.008"),
    )
    assert no_trade_ok.net_r == D("0")

    # Contradictory NO_TRADE carrying non-zero net_r must fail closed
    with pytest.raises(ValidationProtocolError, match="NO_TRADE predictions .* must have net_r == 0"):
        PredictionOutcomeSample(
            predicted_direction=0, actual_direction=1, predicted_prob=D("0.7"), net_r=D("2"),
            regime="RANGE", fold_index=0, event_ts_utc=r_nonzero.label_available_ts_utc,
            instrument_id=AAPL, decision_ts_utc=t0, horizon_bars=1, split_role="OOS_TEST",
            class_probs=(D("0.2"), D("0.1"), D("0.7")),
            label_record_sha256=_hash_records((r_nonzero,)),
            actual_net_return=r_nonzero.net_return, risk_unit_return=D("0.008"),
        )

    # Directional sample with mismatched net_r fails closed
    with pytest.raises(ValidationProtocolError, match="net_r must equal actual_net_return / risk_unit_return"):
        PredictionOutcomeSample(
            predicted_direction=1, actual_direction=1, predicted_prob=D("0.8"), net_r=D("0"),
            regime="TREND", fold_index=0, event_ts_utc=r_nonzero.label_available_ts_utc,
            instrument_id=AAPL, decision_ts_utc=t0, horizon_bars=1, split_role="OOS_TEST",
            class_probs=(D("0.8"), D("0.1"), D("0.1")),
            label_record_sha256=_hash_records((r_nonzero,)),
            actual_net_return=r_nonzero.net_return, risk_unit_return=D("0.008"),
        )

    # Metrics compute cleanly when NO_TRADE samples coexist with directional trades
    dir_ok = PredictionOutcomeSample(
        predicted_direction=1, actual_direction=1, predicted_prob=D("0.8"), net_r=D("2"),
        regime="TREND", fold_index=0, event_ts_utc=r_nonzero.label_available_ts_utc,
        instrument_id=AAPL, decision_ts_utc=t0, horizon_bars=1, split_role="OOS_TEST",
        class_probs=(D("0.8"), D("0.1"), D("0.1")),
        label_record_sha256=_hash_records((r_nonzero,)),
        actual_net_return=r_nonzero.net_return, risk_unit_return=D("0.008"),
    )
    m = compute_validation_metrics([no_trade_ok, dir_ok])
    assert m.trade_count == 1
    assert m.net_expectancy_r == D("2")
