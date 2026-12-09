"""Synthetic regression tests for FeatureSnapshot consumer mask safety, session warm-up boundaries, and SEALED_COUNT_ONLY wiring."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import List

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.features import FEATURE_NAMES, build_point_in_time_features
from ml_data.features.indicators import FEATURE_SCHEMA_VERSION
from ml_data.labels import LabelConfig
from ml_data.models import (
    ControlledOnlineLearner,
    NumericalModel,
    OutcomeModel,
    RegimeModel,
    run_end_to_end_ml_research_pipeline,
)
from ml_data.models.components import (
    FeatureConsumerValidationError,
    validate_and_extract_feature_vector,
)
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
from ml_data.research.validation import HOLDOUT_POLICY_ACCESSIBLE, HOLDOUT_POLICY_SEALED_COUNT_ONLY
from ml_data.simulator import CostProfile
from ml_data.storage.canonical_schema import CanonicalCandle, resample_candles
from ml_data.tests.predictions.test_prediction_contract import AAPL, long_kw, make

UTC = timezone.utc


def _mk_multi_day_regular_candles(session_starts: List[datetime], bars_per_day: int = 78) -> List[CanonicalCandle]:
    out: List[CanonicalCandle] = []
    px = D("100.00")
    idx = 0
    for day_start in session_starts:
        for j in range(bars_per_day):
            s = day_start + timedelta(minutes=5 * j)
            e = s + timedelta(minutes=5)
            step = D("0.30") if (idx // 5) % 2 == 0 else D("-0.25")
            o = px
            c = (px + step).quantize(D("0.01"))
            h = (max(o, c) + D("0.15")).quantize(D("0.01"))
            l = (min(o, c) - D("0.15")).quantize(D("0.01"))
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
                    volume=D(str(1200 + (idx % 6) * 150)),
                    trade_count=20 + idx,
                    provider_feed="sip",
                    source_snapshot_id="snap-synth",
                    source_record_id=f"rec:{AAPL}:{idx}",
                    dataset_version="v1",
                    adjustment_mode="RAW",
                    retrieval_run_id="run-1",
                    quality_status="VERIFIED",
                )
            )
            idx += 1
    return out


def _fully_valid_snapshots() -> tuple[List[CanonicalCandle], list]:
    days = [
        datetime(2025, 12, 29, 14, 30, tzinfo=UTC),
        datetime(2025, 12, 30, 14, 30, tzinfo=UTC),
        datetime(2025, 12, 31, 14, 30, tzinfo=UTC),
    ]
    bars_5m = _mk_multi_day_regular_candles(days, bars_per_day=78)
    bars_15m = resample_candles(bars_5m, "15m", partial_policy="MARK")
    bars_1h = resample_candles(bars_5m, "1h", partial_policy="MARK")
    all_snaps = list(build_point_in_time_features(bars_5m, candles_15m=bars_15m, candles_1h=bars_1h, unsafe_diagnostic_bypass=True))
    return bars_5m, all_snaps


# ============================================================================== Section 2 & 5: Consumer Mask Safety


def test_consumer_accepts_valid_snapshot_and_preserves_genuine_zero_and_order() -> None:
    _, all_snaps = _fully_valid_snapshots()
    valid_snaps = [s for s in all_snaps if s.all_features_valid]
    assert len(valid_snaps) >= 20

    # Enforce genuine zero preservation (smc_fvg == 0 is common on valid bars, and also verify forced valid zero at idx 0)
    ref = valid_snaps[-1]
    masked_with_zero = list(ref.masked_values)
    masked_with_zero[0] = D("0.00000000")
    vals_with_zero = list(ref.values)
    vals_with_zero[0] = D("0.00000000")
    valid_zero_snap = replace(ref, values=tuple(vals_with_zero), masked_values=tuple(masked_with_zero))

    vec = validate_and_extract_feature_vector(valid_zero_snap)
    assert len(vec) == len(FEATURE_NAMES)
    assert vec[0] == 0.0
    for idx, expected_dec in enumerate(valid_zero_snap.masked_values):
        assert expected_dec is not None
        assert vec[idx] == pytest.approx(float(expected_dec))

    train_snaps = valid_snaps[-20:] + [valid_zero_snap]
    dirs = [1 if i % 3 == 0 else (-1 if i % 3 == 1 else 0) for i in range(len(train_snaps))]
    outs = [0 if d == 1 else (1 if d == -1 else 2) for d in dirs]
    moves = [D("0.005") if d == 1 else (D("-0.004") if d == -1 else D("0")) for d in dirs]

    num_m = NumericalModel.fit(train_snaps, dirs)
    reg_m = RegimeModel.fit(train_snaps)
    out_m = OutcomeModel.fit(train_snaps, outs, moves)
    assert num_m.predict(valid_zero_snap).feature_snapshot_id == valid_zero_snap.feature_snapshot_id
    assert reg_m.predict(valid_zero_snap).feature_snapshot_id == valid_zero_snap.feature_snapshot_id
    assert out_m.predict(valid_zero_snap).feature_snapshot_id == valid_zero_snap.feature_snapshot_id

    upd = ControlledOnlineLearner.propose_update(
        num_m.core,
        base_model_version="1.0.0",
        base_artifact_sha256="a" * 64,
        new_snapshots=[valid_zero_snap],
        new_directions=[1],
        training_window_start_utc=valid_zero_snap.as_of_utc,
        training_window_end_utc=valid_zero_snap.as_of_utc,
    )
    assert upd.candidate_sha256


def test_consumer_rejects_invalid_masked_none_warmup_count_schema_and_order() -> None:
    _, all_snaps = _fully_valid_snapshots()
    valid_snaps = [s for s in all_snaps if s.all_features_valid]
    good = valid_snaps[-1]
    warm_only_invalid = next(s for s in all_snaps if s.warmup_valid and not s.all_features_valid)
    cold_invalid = all_snaps[0]
    assert cold_invalid.warmup_valid is False and cold_invalid.all_features_valid is False

    num_m = NumericalModel.fit(valid_snaps[-10:], [1, -1, 0, 1, -1, 0, 1, -1, 0, 1])
    reg_m = RegimeModel.fit(valid_snaps[-10:])
    out_m = OutcomeModel.fit(valid_snaps[-10:], [0, 1, 2] * 3 + [0], [D("0.01")] * 10)

    # 1. Masked None even with forged valid flags & zero-filled compatibility .values must NEVER become 0.0!
    forged_none = replace(
        good,
        masked_values=(None,) + good.masked_values[1:],
        values=(D("0"),) + good.values[1:],
        valid_mask=(True,) * len(FEATURE_NAMES),
        warmup_valid=True,
        all_features_valid=True,
    )
    # 2. valid_mask False even with non-None masked_values & forged flags must fail closed
    forged_mask = replace(
        good,
        valid_mask=(False,) + good.valid_mask[1:],
        all_features_valid=True,
        warmup_valid=True,
    )
    # 3. Wrong feature count (truncated)
    wrong_count = replace(
        good,
        feature_names=good.feature_names[:-1],
        values=good.values[:-1],
        masked_values=good.masked_values[:-1],
        valid_mask=good.valid_mask[:-1],
    )
    # 4. Invalid schema version
    bad_schema = replace(good, feature_schema_version="0.9.0")
    # 5. Swapped feature order (ret_1 <-> ret_3)
    swapped_names = (FEATURE_NAMES[1], FEATURE_NAMES[0]) + FEATURE_NAMES[2:]
    swapped_order = replace(good, feature_names=swapped_names)
    # 6. Unresolved CA flag
    unresolved_ca = replace(good, invalid_reasons=("UNRESOLVED_CORPORATE_ACTION",))

    bad_cases = [
        ("cold_warmup", cold_invalid),
        ("partial_mtf_invalid", warm_only_invalid),
        ("none_masked", forged_none),
        ("mask_false", forged_mask),
        ("wrong_count", wrong_count),
        ("bad_schema", bad_schema),
        ("swapped_order", swapped_order),
        ("unresolved_ca", unresolved_ca),
    ]
    for label, bad_snap in bad_cases:
        with pytest.raises(FeatureConsumerValidationError, match="."):
            validate_and_extract_feature_vector(bad_snap)
        with pytest.raises(FeatureConsumerValidationError):
            NumericalModel.fit([bad_snap], [1])
        with pytest.raises(FeatureConsumerValidationError):
            num_m.predict(bad_snap)
        with pytest.raises(FeatureConsumerValidationError):
            RegimeModel.derive_regime_label(bad_snap)
        with pytest.raises(FeatureConsumerValidationError):
            RegimeModel.fit([bad_snap])
        with pytest.raises(FeatureConsumerValidationError):
            reg_m.predict(bad_snap)
        with pytest.raises(FeatureConsumerValidationError):
            OutcomeModel.fit([bad_snap], [0], [D("0.01")])
        with pytest.raises(FeatureConsumerValidationError):
            out_m.predict(bad_snap)
        with pytest.raises(FeatureConsumerValidationError):
            ControlledOnlineLearner.propose_update(
                num_m.core,
                base_model_version="1.0.0",
                base_artifact_sha256="a" * 64,
                new_snapshots=[bad_snap],
                new_directions=[1],
                training_window_start_utc=bad_snap.as_of_utc,
                training_window_end_utc=bad_snap.as_of_utc,
            )


# ============================================================================== Section 3 & 5: Session-Local 13-Bar Warm-Up Boundary


def test_session_local_13_bar_warmup_boundary_ret12_and_realized_vol12() -> None:
    """First 12 bars of every session have ret_12/realized_vol_12 invalid (None); bar 13 (idx 12) is first valid snapshot."""
    _, all_snaps = _fully_valid_snapshots()
    day3 = date(2025, 12, 31)
    day3_snaps = [s for s in all_snaps if s.as_of_utc.astimezone(UTC).date() == day3]
    assert len(day3_snaps) == 78

    # First 12 regular bars of Day 3 (indices 0..11) MUST NOT import Day 2 bars & MUST be invalid
    for idx in range(12):
        s = day3_snaps[idx]
        d_masked = s.as_masked_dict()
        assert d_masked["ret_12"] is None
        assert d_masked["realized_vol_12"] is None
        assert s.is_feature_valid("ret_12") is False
        assert s.is_feature_valid("realized_vol_12") is False
        assert s.warmup_valid is False
        assert s.all_features_valid is False
        # Downstream consumer cannot turn this invalid bar into numeric prediction input
        with pytest.raises(FeatureConsumerValidationError):
            validate_and_extract_feature_vector(s)

    # 13th regular bar of Day 3 (index 12, 10:35 ET / 15:35 UTC): first fully valid Day-3 snapshot
    first_valid_day3 = day3_snaps[12]
    d_valid = first_valid_day3.as_masked_dict()
    assert d_valid["ret_12"] is not None
    assert d_valid["realized_vol_12"] is not None
    assert first_valid_day3.warmup_valid is True
    assert first_valid_day3.all_features_valid is True
    vec = validate_and_extract_feature_vector(first_valid_day3)
    assert len(vec) == len(FEATURE_NAMES)


# ============================================================================== Section 4 & 5: SEALED_COUNT_ONLY Wiring in pipeline_e2e


def test_pipeline_e2e_sealed_count_only_wiring_and_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    days = [
        datetime(2025, 12, 29, 14, 30, tzinfo=UTC),
        datetime(2025, 12, 30, 14, 30, tzinfo=UTC),
        datetime(2025, 12, 31, 14, 30, tzinfo=UTC),
    ]
    dev_5m = _mk_multi_day_regular_candles(days, bars_per_day=78)
    dev_15m = resample_candles(dev_5m, "15m", partial_policy="MARK")
    dev_1h = resample_candles(dev_5m, "1h", partial_policy="MARK")

    cp = CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"), spread_half_bps=D("0.5"))
    lcfg = LabelConfig(
        config_id="tb_sealed",
        config_version="1.0.0",
        method="TRIPLE_BARRIER",
        horizons_bars=(1,),
        take_profit_bps=D("35"),
        stop_loss_bps=D("35"),
        side="LONG",
        cost_profile=cp,
    )
    contract = ExecutionAssumptionContract(
        contract_version=LABEL_EXECUTION_CONTRACT_VERSION,
        label_config=lcfg,
        cost_profile=cp,
        cost_profile_sha256=compute_cost_profile_sha256(cp),
    )
    sealed_boundary = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    vcfg_sealed = ValidationProtocolConfig(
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
        final_holdout_start_utc=sealed_boundary,
        holdout_policy=HOLDOUT_POLICY_SEALED_COUNT_ONLY,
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
    ledger_path = tmp_path / "sealed_ledger.sqlite3"

    # 1. Valid SEALED_COUNT_ONLY forwarding: binds count into plan_sha256, keeps holdout blocked, creates NO holdout ledger!
    rep1 = run_end_to_end_ml_research_pipeline(
        candles_5m=dev_5m,
        candles_15m=dev_15m,
        candles_1h=dev_1h,
        label_config=lcfg,
        execution_contract=contract,
        protocol_config=vcfg_sealed,
        thresholds=thresholds,
        policy_artifact=policy_art,
        dataset_id="h5_dev_only",
        run_id="sealed-run-1",
        output_dir=str(tmp_path / "out_s1"),
        unsafe_diagnostic_mode=True,
        sealed_holdout_count=631,
        holdout_ledger_path=str(ledger_path),
    )
    rep2 = run_end_to_end_ml_research_pipeline(
        candles_5m=dev_5m,
        candles_15m=dev_15m,
        candles_1h=dev_1h,
        label_config=lcfg,
        execution_contract=contract,
        protocol_config=vcfg_sealed,
        thresholds=thresholds,
        policy_artifact=policy_art,
        dataset_id="h5_dev_only",
        run_id="sealed-run-2",
        output_dir=str(tmp_path / "out_s2"),
        unsafe_diagnostic_mode=True,
        sealed_holdout_count=632,
        holdout_ledger_path=str(ledger_path),
    )
    assert rep1.holdout_policy == HOLDOUT_POLICY_SEALED_COUNT_ONLY
    assert rep1.sealed_holdout_count == 631
    assert rep1.holdout_evaluated is False
    assert rep1.holdout_metrics is None
    assert rep1.holdout_decision is None
    assert rep1.holdout_excluded_count == 0
    assert rep1.plan_sha256 != rep2.plan_sha256  # count bound into split-plan digest
    assert not ledger_path.exists()
    doc1 = json.loads(Path(rep1.report_json_path).read_text(encoding="utf-8"))
    assert doc1["holdout_policy"] == HOLDOUT_POLICY_SEALED_COUNT_ONLY
    assert doc1["sealed_holdout_count"] == 631
    assert doc1["holdout_evaluated"] is False
    # Verify invalid session-local initial bars were excluded cleanly & timestamps align strictly
    assert rep1.feature_count < len(dev_5m)

    # 2. Missing, negative, or boolean sealed_holdout_count fails closed BEFORE touching features/labels
    for bad_cnt in (None, -1, True):
        with pytest.raises(ValidationProtocolError, match="sealed_holdout_count"):
            run_end_to_end_ml_research_pipeline(
                candles_5m=dev_5m,
                candles_15m=dev_15m,
                candles_1h=dev_1h,
                label_config=lcfg,
                execution_contract=contract,
                protocol_config=vcfg_sealed,
                thresholds=thresholds,
                policy_artifact=policy_art,
                dataset_id="h5_dev_only",
                run_id="sealed-bad-cnt",
                output_dir=str(tmp_path / "out_bad_cnt"),
                unsafe_diagnostic_mode=True,
                sealed_holdout_count=bad_cnt,  # type: ignore[arg-type]
            )

    # 3. Explicit evaluate_final_holdout=True under SEALED_COUNT_ONLY fails closed
    with pytest.raises(ValidationProtocolError, match="forbidden when holdout_policy == 'SEALED_COUNT_ONLY'"):
        run_end_to_end_ml_research_pipeline(
            candles_5m=dev_5m,
            candles_15m=dev_15m,
            candles_1h=dev_1h,
            label_config=lcfg,
            execution_contract=contract,
            protocol_config=vcfg_sealed,
            thresholds=thresholds,
            policy_artifact=policy_art,
            dataset_id="h5_dev_only",
            run_id="sealed-eval-err",
            output_dir=str(tmp_path / "out_eval_err"),
            unsafe_diagnostic_mode=True,
            evaluate_final_holdout=True,
            sealed_holdout_count=631,
        )

    # 4. Passing >= 2026 sealed candles fails closed BEFORE build_point_in_time_features or labels execute!
    import ml_data.models.pipeline_e2e as pe2e

    called = {"features": False, "labels": False}
    monkeypatch.setattr(pe2e, "build_point_in_time_features", lambda *a, **k: called.__setitem__("features", True))
    monkeypatch.setattr(pe2e, "generate_contract_bound_labels", lambda *a, **k: called.__setitem__("labels", True))
    sealed_bar = _mk_multi_day_regular_candles([datetime(2026, 1, 2, 14, 30, tzinfo=UTC)], bars_per_day=1)
    with pytest.raises(ValidationProtocolError, match="SEALED_COUNT_ONLY forbids"):
        run_end_to_end_ml_research_pipeline(
            candles_5m=dev_5m + sealed_bar,
            candles_15m=dev_15m,
            candles_1h=dev_1h,
            label_config=lcfg,
            execution_contract=contract,
            protocol_config=vcfg_sealed,
            thresholds=thresholds,
            policy_artifact=policy_art,
            dataset_id="h5_dev_only",
            run_id="sealed-leak-bar",
            output_dir=str(tmp_path / "out_leak_bar"),
            unsafe_diagnostic_mode=True,
            sealed_holdout_count=1,
        )
    assert called == {"features": False, "labels": False}

    # 5. ACCESSIBLE_HOLDOUT refuses sealed_holdout_count (no silent fallback)
    vcfg_acc = replace(vcfg_sealed, holdout_policy=HOLDOUT_POLICY_ACCESSIBLE)
    with pytest.raises(ValidationProtocolError, match="sealed_holdout_count may only be provided"):
        run_end_to_end_ml_research_pipeline(
            candles_5m=dev_5m,
            candles_15m=dev_15m,
            candles_1h=dev_1h,
            label_config=lcfg,
            execution_contract=contract,
            protocol_config=vcfg_acc,
            thresholds=thresholds,
            policy_artifact=policy_art,
            dataset_id="h5_dev_only",
            run_id="acc-bad-cnt",
            output_dir=str(tmp_path / "out_acc_bad"),
            unsafe_diagnostic_mode=True,
            sealed_holdout_count=5,
        )
