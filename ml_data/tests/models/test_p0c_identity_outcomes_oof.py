"""P0-C regression tests: composite sample identity, multi-horizon isolation, event-based outcomes, and OOF Fusion stacking."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.features import build_point_in_time_features
from ml_data.labels import LabelConfig, LabelEngine, LabelRecord
from ml_data.models import run_end_to_end_ml_research_pipeline
from ml_data.models.pipeline_e2e import _collect_purged_oof_meta, _extract_outcome_training_set, _fit_fold_models_with_purged_oof
from ml_data.pipeline.storage_layers import RawProviderArchive, persist_three_layer_datasets
from ml_data.pipeline.training_gate import TrainingGateError, build_and_persist_dataset_validation_artifact
from ml_data.predictions import DecisionPolicyArtifact, compute_cost_profile_sha256
from ml_data.research import (
    LABEL_EXECUTION_CONTRACT_VERSION,
    VALIDATION_PROTOCOL_VERSION,
    ExecutionAssumptionContract,
    ModelAcceptanceThresholds,
    SplitStrategy,
    ValidationProtocolConfig,
    ValidationProtocolError,
    generate_contract_bound_labels,
)
from ml_data.simulator import CostProfile
from ml_data.storage.canonical_schema import CanonicalCandle, resample_candles
from ml_data.tests.predictions.test_prediction_contract import long_kw, make
from ml_data.universes.security_master import PointInTimeSecurityMaster, SecurityType

UTC = timezone.utc


def _raw_bars_wave(symbol: str, start_utc: datetime, count: int, *, base_px: float, amp: float) -> List[Dict[str, Any]]:
    bars: List[Dict[str, Any]] = []
    px = base_px
    for i in range(count):
        ts = start_utc + timedelta(minutes=5 * i)
        # Smooth clean waves (~0.45% per leg) with small wicks so TP and SL never trigger together
        if i % 6 in (0, 1):
            delta = amp
        elif i % 6 in (2, 3):
            delta = -amp * 0.95
        else:
            delta = amp * 0.05
        op = px
        cl = max(10.0, px + delta)
        hi = max(op, cl) + abs(amp) * 0.05
        lo = min(op, cl) - abs(amp) * 0.05
        bars.append(
            {
                "t": ts.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "o": round(op, 4),
                "h": round(hi, 4),
                "l": round(lo, 4),
                "c": round(cl, 4),
                "v": 2000 + i * 25,
                "n": 20 + (i % 7),
                "vw": round((op + cl) / 2.0, 4),
                "feed": "sip",
                "S": symbol,
            }
        )
        px = cl
    return bars


def _candle(
    iid: str,
    ts_start: datetime,
    o: str,
    h: str,
    l: str,
    c: str,
    *,
    exchange: str = "XNAS",
) -> CanonicalCandle:
    ts_end = ts_start + timedelta(minutes=5)
    sym = iid.split(":")[-1].split("#")[0]
    return CanonicalCandle(
        instrument_id=iid,
        market="US",
        asset_class="EQUITY",
        segment="US_EQUITY",
        exchange=exchange,
        provider="alpaca",
        provider_symbol=sym,
        provider_instrument_id=sym,
        timestamp_start_utc=ts_start,
        timestamp_end_utc=ts_end,
        event_time_utc=ts_end,
        received_at_utc=ts_end,
        timeframe="5m",
        trading_date=ts_start.date(),
        trading_session="REGULAR",
        session_id=f"{exchange}_{ts_start.date().isoformat()}",
        calendar_id=exchange,
        calendar_version="2026.1",
        open=D(o),
        high=D(h),
        low=D(l),
        close=D(c),
        volume=D("5000"),
        trade_count=25,
        provider_feed="sip",
        source_snapshot_id="snap-p0c",
        source_record_id=f"{sym}-{ts_start.isoformat()}",
        dataset_version="v1",
        adjustment_mode="RAW",
        retrieval_run_id="p0c-run",
        quality_status="VERIFIED",
    )


def _persist_verified_multi_instrument(tmp_path: Path) -> tuple[str, List[CanonicalCandle], List[CanonicalCandle], List[CanonicalCandle]]:
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    session_starts = (
        datetime(2024, 1, 2, 14, 30, tzinfo=UTC),
        datetime(2024, 1, 3, 14, 30, tzinfo=UTC),
        datetime(2024, 1, 4, 14, 30, tzinfo=UTC),
    )
    req_s = session_starts[0]
    req_e = session_starts[-1] + timedelta(hours=6, minutes=30)  # 3 regular 6.5h days = 234 bars per symbol
    raw_arch = RawProviderArchive(str(tmp_path / "raw"))
    can_root = str(tmp_path / "can")
    res_root = str(tmp_path / "res")

    all_5m: List[CanonicalCandle] = []
    manifest_paths: List[str] = []

    for sym, bpx, amp in (("AAPL", 150.0, 0.9), ("MSFT", 350.0, 2.0)):
        iid = PointInTimeSecurityMaster.build_instrument_id(
            exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol=sym
        )
        raw_bars: List[Dict[str, Any]] = []
        cur_px = bpx
        for d_s in session_starts:
            day_bars = _raw_bars_wave(sym, d_s, 78, base_px=cur_px, amp=amp)
            cur_px = float(day_bars[-1]["c"])
            raw_bars.extend(day_bars)
        _, q_rep, can_man, _ = persist_three_layer_datasets(
            raw_archive=raw_arch,
            canonical_root=can_root,
            research_root=res_root,
            instrument_id=iid,
            symbol=sym,
            exchange="XNAS",
            raw_bars=raw_bars,
            calendar=cal,
            requested_start_utc=req_s,
            requested_end_utc=req_e,
            dataset_id=f"p0c_ds_{sym.lower()}",
            dataset_version="v1",
            universe_version="2.0.0",
            partial_policy="MARK",
            raw_pages=[{"page_index": 1, "next_page_token": None}],
        )
        manifest_paths.append(str(Path(can_root) / "manifests" / f"p0c_ds_{sym.lower()}_can_5m" / "v1.json"))
        # Also read persisted canonical candles cleanly
        from ml_data.storage.parquet import read_candles_parquet

        for fp in can_man.file_paths:
            all_5m.extend(read_candles_parquet(fp))

    art_path = str(tmp_path / "dataset_validation_artifact.json")
    build_and_persist_dataset_validation_artifact(
        dataset_id="multi_p0c_pilot",
        dataset_version="v1",
        security_master_version="2.0.0-test",
        security_master_sha256="sm_p0c",
        calendar_ids=["XNAS"],
        calendar_versions=["test-cal"],
        canonical_manifest_paths=manifest_paths,
        corporate_action_source="alpaca",
        corporate_action_version="v1",
        corporate_action_sha256="ca_p0c",
        adjustment_mode="RAW",
        readiness_status="TRAINING_READY",
        allow_declared_scope=True,
        unresolved_gap_count=0,
        output_path=art_path,
    )
    all_15m = list(resample_candles(all_5m, "15m", partial_policy="MARK"))
    all_1h = list(resample_candles(all_5m, "1h", partial_policy="MARK"))
    return art_path, all_5m, all_15m, all_1h


def test_p0c_event_based_barrier_outcomes_never_use_net_return_sign() -> None:
    """TARGET_FIRST with negative net return (due to fees), STOP_FIRST, HORIZON_EXIT with >0 return, and AMBIGUOUS_BARRIER."""
    iid = PointInTimeSecurityMaster.build_instrument_id(
        exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="AAPL"
    )
    t0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    # Use high fees so tiny TP (+5 bps TP vs 30 bps round-trip cost) yields NEGATIVE net_return yet MUST be TARGET_FIRST (0)!
    cp = CostProfile(
        profile_id="high_cost",
        version="1.0.0",
        fee_bps=D("10.0"),
        slippage_bps=D("3.0"),
        spread_half_bps=D("2.0"),
    )  # 30 bps round-trip cost
    lcfg = LabelConfig(
        config_id="tb_event_test",
        config_version="1.0.0",
        method="TRIPLE_BARRIER",
        horizons_bars=(2,),
        take_profit_bps=D("5"),   # +5 bps TP -> net_return ≈ -25 bps < 0, still TARGET_FIRST!
        stop_loss_bps=D("100"),   # -100 bps SL
        side="LONG",
        cost_profile=cp,
    )
    bars = [
        # Decision 0: entry at bar 1 open = 100.00; bar 1 hits TP (high=100.10 >= 100.05) -> TARGET_FIRST despite negative net_return!
        _candle(iid, t0 + timedelta(minutes=0), "100.00", "100.02", "99.98", "100.00"),
        _candle(iid, t0 + timedelta(minutes=5), "100.00", "100.10", "99.95", "100.04"),
        # Decision 1 -> entry bar 2 (100.00); bar 2 hits SL (low=98.50 <= 99.00) -> STOP_FIRST!
        _candle(iid, t0 + timedelta(minutes=10), "100.00", "100.01", "98.50", "98.60"),
        # Decision 2 -> entry bar 3 (100.00); neither bar 3 nor bar 4 hits +5 TP? Wait TP=5bps=100.05, SL=100bps=99.00 -> stay inside [99.10, 100.03], close 100.04 -> HORIZON_EXIT even though gross_ret > 0!
        _candle(iid, t0 + timedelta(minutes=15), "100.00", "100.03", "99.50", "100.02"),
        _candle(iid, t0 + timedelta(minutes=20), "100.02", "100.04", "99.60", "100.04"),
        # Decision 3/4 helper bars covering BOTH TP and SL -> AMBIGUOUS_BARRIER skipped by outcome extractor
        _candle(iid, t0 + timedelta(minutes=25), "100.00", "101.00", "98.00", "99.50"),
        _candle(iid, t0 + timedelta(minutes=30), "100.00", "100.02", "99.90", "100.01"),
    ]
    snaps = build_point_in_time_features(bars, unsafe_diagnostic_bypass=True)
    snap_by_key = {s.sample_key(): s for s in snaps}
    recs = LabelEngine(config=lcfg).generate(bars)
    by_dec = {r.decision_ts_utc: r for r in recs}

    r0 = by_dec[t0 + timedelta(minutes=5)]
    assert r0.event_outcome == "TARGET_FIRST"
    assert r0.net_return < 0  # Negative net return after fees!
    r1 = by_dec[t0 + timedelta(minutes=10)]
    assert r1.event_outcome == "STOP_FIRST"
    r2 = by_dec[t0 + timedelta(minutes=15)]
    assert r2.event_outcome == "HORIZON_EXIT"
    assert r2.gross_return > 0  # Positive excursion timeout, NOT TP!
    r_amb = by_dec[t0 + timedelta(minutes=25)]
    assert r_amb.completion_status == "AMBIGUOUS_BARRIER"
    assert r_amb.event_outcome == "AMBIGUOUS_BARRIER"

    _, outs, _, amb_skipped = _extract_outcome_training_set([r0, r1, r2, r_amb], snap_by_key)
    assert outs == [0, 1, 2]  # exact TARGET_FIRST=0, STOP_FIRST=1, HORIZON_EXIT=2; NEVER inferred from net_return!
    assert amb_skipped == 1

    # Fail closed if a synthetic LabelRecord omits event_outcome
    no_ev = LabelRecord(**{**r0.__dict__, "event_outcome": None})
    with pytest.raises(ValidationProtocolError, match="missing explicit event_outcome"):
        _extract_outcome_training_set([no_ev], snap_by_key)


def test_p0c_multi_instrument_multi_horizon_and_validated_gate_e2e(tmp_path: Path) -> None:
    """Simultaneous AAPL+MSFT + multi-horizon (1, 3) + validated DatasetValidationArtifact E2E verification."""
    art_path, bars_5m, bars_15m, bars_1h = _persist_verified_multi_instrument(tmp_path)
    holdout_start = datetime(2024, 1, 4, 19, 0, tzinfo=UTC)

    cp = CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"), spread_half_bps=D("0.5"))
    lcfg = LabelConfig(
        config_id="tb_multi",
        config_version="1.0.0",
        method="TRIPLE_BARRIER",
        horizons_bars=(1, 3),
        take_profit_bps=D("40"),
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
    vcfg = ValidationProtocolConfig(
        protocol_version=VALIDATION_PROTOCOL_VERSION,
        split_strategy=SplitStrategy.WALK_FORWARD_EXPANDING,
        train_window=timedelta(hours=18),
        val_window=timedelta(minutes=45),
        test_window=timedelta(minutes=45),
        step_size=timedelta(minutes=45),
        embargo_delta=timedelta(minutes=10),
        min_train_samples=16,
        min_val_samples=4,
        min_test_samples=4,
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

    # Without validation artifact / readiness report -> fail closed!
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
            dataset_id="multi_p0c_pilot",
            run_id="fail-closed",
            output_dir=str(tmp_path / "fail_out"),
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
        dataset_id="multi_p0c_pilot",
        run_id="multi-p0c-run",
        output_dir=str(tmp_path / "ml_multi"),
        holdout_ledger_path=str(tmp_path / "test_p0c_holdout_ledger.sqlite3"),
        isolated_test_ledger=True,
        validation_artifact=art_path,
    )
    assert rep.diagnostic_mode is False
    assert rep.validation_artifact_sha256 is not None
    assert rep.leakage_audit.passed is True
    assert rep.target_horizons == (1, 3)
    assert set(rep.model_artifacts_by_horizon.keys()) == {1, 3}
    assert set(rep.horizon_metrics.keys()) == {1, 3}
    assert rep.outcome_labeling_mode == "TRIPLE_BARRIER_EVENT_BASED"
    assert rep.oof_fusion_samples_count > 0

    # Verify BOTH AAPL and MSFT valid post-warmup samples were preserved without collision & warm-up rows excluded
    valid_snaps = build_point_in_time_features(
        bars_5m,
        candles_15m=bars_15m,
        candles_1h=bars_1h,
        validation_artifact=art_path,
        require_warmup_valid=True,
        require_all_features_valid=True,
    )
    assert rep.feature_count == len(valid_snaps)
    assert 0 < rep.feature_count < len(bars_5m)
    assert len({s.instrument_id for s in valid_snaps}) == 2
    # OOS binding must cover ALL test samples for BOTH instruments x BOTH horizons!
    assert rep.fusion_metrics.sample_binding_report is not None
    assert rep.fusion_metrics.sample_binding_report.passed is True
    assert rep.fusion_metrics.sample_binding_report.expected_record_count >= 16

    # Verify horizon h=1 and h=3 persisted distinct isolated artifacts
    assert rep.model_artifacts_by_horizon[1]["fusion_model"].artifact_sha256 != rep.model_artifacts_by_horizon[3]["fusion_model"].artifact_sha256
    assert os.path.isfile(tmp_path / "ml_multi" / "models" / "h1" / "fusion_model_1.0.0.json")
    assert os.path.isfile(tmp_path / "ml_multi" / "models" / "h3" / "fusion_model_1.0.0.json")
    doc = json.loads(Path(rep.report_json_path).read_text(encoding="utf-8"))
    assert doc["training_gate_verified"] is True
    assert doc["target_horizons"] == [1, 3]
    assert len(doc["oof_provenance"]) >= 2


def test_p0c_purged_oof_stacking_zero_in_sample_leakage() -> None:
    """Modifying a sample block's direction labels never changes its own base model predictions inside OOF stacking."""
    iid = PointInTimeSecurityMaster.build_instrument_id(
        exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="AAPL"
    )
    bars: List[CanonicalCandle] = []
    px = 100.0
    idx = 0
    for d_s in (
        datetime(2024, 1, 2, 14, 30, tzinfo=UTC),
        datetime(2024, 1, 3, 14, 30, tzinfo=UTC),
        datetime(2024, 1, 4, 14, 30, tzinfo=UTC),
    ):
        for j in range(78):
            step = 0.50 if idx % 4 < 2 else -0.45
            op = px
            cl = px + step
            hi = max(op, cl) + 0.04
            lo = min(op, cl) - 0.04
            bars.append(
                _candle(
                    iid,
                    d_s + timedelta(minutes=5 * j),
                    f"{op:.2f}",
                    f"{hi:.2f}",
                    f"{lo:.2f}",
                    f"{cl:.2f}",
                )
            )
            px = cl
            idx += 1

    snaps = build_point_in_time_features(
        bars,
        candles_15m=resample_candles(bars, "15m", partial_policy="MARK"),
        candles_1h=resample_candles(bars, "1h", partial_policy="MARK"),
        unsafe_diagnostic_bypass=True,
        require_warmup_valid=True,
        require_all_features_valid=True,
    )
    snap_by_key = {s.sample_key(): s for s in snaps}

    cp = CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"), spread_half_bps=D("0.5"))
    lcfg = LabelConfig(
        config_id="tb_oof",
        config_version="1.0.0",
        method="TRIPLE_BARRIER",
        horizons_bars=(1,),
        take_profit_bps=D("30"),
        stop_loss_bps=D("30"),
        side="LONG",
        cost_profile=cp,
    )
    contract = ExecutionAssumptionContract(
        contract_version=LABEL_EXECUTION_CONTRACT_VERSION,
        label_config=lcfg,
        cost_profile=cp,
        cost_profile_sha256=compute_cost_profile_sha256(cp),
    )
    recs = [cbl.record for cbl in generate_contract_bound_labels(bars, contract, segment="US_EQUITY", currency="USD") if cbl.record.decision_ts_utc in {s.as_of_utc for s in snaps}]
    train_recs = recs[:25]

    meta_orig, _, keys_orig, prov_orig = _collect_purged_oof_meta(
        ordered=train_recs,
        snap_by_key=snap_by_key,
        embargo_delta=timedelta(minutes=10),
    )
    assert len(meta_orig) == 25
    assert len(prov_orig) == 5

    # Flip directions inside ONLY block 0 (indices 0..4):
    # Base predictors evaluating block 0 are fitted ONLY on sp.train (strictly after block 0 + embargo),
    # so block 0's own OOF meta-features MUST be bit-for-bit identical!
    from dataclasses import replace

    flipped_recs = list(train_recs)
    for i in range(0, 5):
        flipped_recs[i] = replace(flipped_recs[i], direction=-1 if flipped_recs[i].direction != -1 else 1)
    meta_flip, _, keys_flip, prov_flip = _collect_purged_oof_meta(
        ordered=flipped_recs,
        snap_by_key=snap_by_key,
        embargo_delta=timedelta(minutes=10),
    )
    assert keys_flip == keys_orig
    assert prov_flip == prov_orig
    for idx in range(5):
        # Numerical, Regime, Outcome outputs on block 0 samples remain 100% invariant to block 0's own labels!
        assert meta_flip[idx][0].content_sha256 == meta_orig[idx][0].content_sha256
        assert meta_flip[idx][1].content_sha256 == meta_orig[idx][1].content_sha256
        assert meta_flip[idx][2].content_sha256 == meta_orig[idx][2].content_sha256
