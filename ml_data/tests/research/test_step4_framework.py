"""Regression tests for Phase 0 Step 4 — Independent Audit Remediation across all 4 workstreams."""
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from ml_data.labels import LabelConfig, LabelEngine, LabelRecord, LeakageError
from ml_data.predictions import (
    EntryAssumption,
    LimitCheck,
    LimitKind,
    ModelArtifact,
    RiskStatus,
    SessionVerification,
    StaticDynamicCostEvidenceResolver,
    StaticRiskEvidenceResolver,
    compute_cost_profile_sha256,
    DecisionPolicyArtifact,
)
from ml_data.research import (
    CANONICAL_MODEL_BOUNDARIES,
    DIRECTION_CLASSES,
    LABEL_EXECUTION_CONTRACT_VERSION,
    SAFETY_POLICY_VERSION,
    VALIDATION_PROTOCOL_VERSION,
    VERIFIED_DEFAULT_MAX_DATA_AGE_SECONDS,
    VERIFIED_MAX_SPREAD_EVIDENCE_AGE_SECONDS,
    ExecutionAssumptionContract,
    ExecutionAssumptionError,
    HardSafetyPolicy,
    HoldoutEvaluationLedger,
    MakerTakerRole,
    MakerTakerSchedule,
    ManualApprovalRecord,
    ModelAcceptanceThresholds,
    ModelBoundaryError,
    ModelLifecycleState,
    ModelRole,
    NumericalModelOutput,
    OnlineUpdateProposal,
    OutcomeModelOutput,
    FusionModelOutput,
    PredictionOutcomeSample,
    SampleBindingReport,
    RegimeStateDistribution,
    SafetyDecision,
    SafetyMarketState,
    SafetyPolicyError,
    SafetyPortfolioState,
    SplitStrategy,
    ValidationProtocolConfig,
    ValidationProtocolError,
    VisionModelOutput,
    apply_dynamic_spread_to_label_record,
    bind_holdout_samples_to_plan,
    bind_oos_samples_to_plan,
    build_walk_forward_folds,
    compute_validation_metrics,
    evaluate_hard_safety,
    evaluate_model_acceptance,
    generate_contract_bound_labels,
    run_leakage_audit,
    validate_model_boundary,
    validate_online_update_guard,
    validate_training_label_dataset,
    verify_label_record_assumptions,
)
from ml_data.simulator import CostProfile
from ml_data.storage import CanonicalCandle
from ml_data.research.validation import _hash_records
from ml_data.tests.predictions.test_artifact_provenance import _make_dyn_record
from ml_data.tests.predictions.test_prediction_contract import (
    AAPL,
    BTC_PERP,
    DEC,
    HARD,
    LABELS,
    POLICIES,
    REGISTRY,
    SNAPSHOTS,
    XNYS,
    assess,
    build_artifact_resolver_for,
    long_kw,
    make,
    state_at,
)

UTC = timezone.utc


def _candle(start: datetime, o: str, h: str, l: str, c: str) -> CanonicalCandle:
    end = start + timedelta(minutes=5)
    return CanonicalCandle(
        instrument_id=AAPL,
        market="US",
        asset_class="EQUITY",
        segment="US_EQUITY",
        exchange="NASDAQ",
        provider="ALPACA",
        provider_symbol="AAPL",
        provider_instrument_id="AAPL",
        timestamp_start_utc=start,
        timestamp_end_utc=end,
        event_time_utc=end,
        received_at_utc=end,
        timeframe="5m",
        trading_date=start.date(),
        trading_session="REGULAR",
        session_id="XNYS_2026-01-05",
        calendar_id="XNYS",
        calendar_version="2026.1",
        open=D(o),
        high=D(h),
        low=D(l),
        close=D(c),
        volume=D("1000"),
        provider_feed="IEX",
        source_snapshot_id="snap-1",
        source_record_id=f"rec-{start.isoformat()}",
        dataset_version="v1",
        adjustment_mode="RAW",
        retrieval_run_id="run-1",
        quality_status="VERIFIED",
    )


# ---------------------------------------------------------------------------
# Workstream 1: Labels & Execution Assumptions
# ---------------------------------------------------------------------------

def test_ws1_decision_to_entry_gap_and_sl_gap_execution_alignment() -> None:
    cp = CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"), spread_half_bps=D("1.0"))
    lcfg = LabelConfig(
        config_id="tb_us", config_version="1.0.0", method="TRIPLE_BARRIER",
        horizons_bars=(2,), take_profit_bps=D("50"), stop_loss_bps=D("50"), side="LONG", cost_profile=cp,
    )
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    # Gap between decision bar [14:30, 14:35) and entry bar [14:40, 14:45) -> MISSING_BAR_GAP
    gap_bars = [
        _candle(t0, "100", "100.5", "99.5", "100"),
        _candle(t0 + timedelta(minutes=10), "100", "100.2", "99.8", "100.1"),
        _candle(t0 + timedelta(minutes=15), "100.1", "100.3", "99.9", "100.2"),
    ]
    rec_gap = LabelEngine(config=lcfg).generate(gap_bars)[0]
    assert rec_gap.completion_status == "MISSING_BAR_GAP"

    # SL gap-down open (open=98 < sl_px=99.5) fills at 98.0 (aligned with FillModel)
    sl_gap_bars = [
        _candle(t0, "100", "100.2", "99.8", "100"),
        _candle(t0 + timedelta(minutes=5), "100", "100.2", "99.8", "100.1"),
        _candle(t0 + timedelta(minutes=10), "98", "99", "97.5", "98.5"),
    ]
    rec_sl_gap = LabelEngine(config=lcfg).generate(sl_gap_bars)[0]
    assert rec_sl_gap.gross_return == D("-0.02")


def test_ws1_contract_bound_generation_single_spread_and_dataset_validation() -> None:
    cp_zero = CostProfile(profile_id="us_zero", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"), spread_half_bps=D("0"))
    lcfg_zero = LabelConfig(config_id="fh_zero", config_version="1.0.0", method="FIXED_HORIZON", horizons_bars=(1,), cost_profile=cp_zero)
    contract_zero = ExecutionAssumptionContract(
        contract_version=LABEL_EXECUTION_CONTRACT_VERSION,
        label_config=lcfg_zero,
        cost_profile=cp_zero,
        cost_profile_sha256=compute_cost_profile_sha256(cp_zero),
    )
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    bars = [
        _candle(t0, "100", "100.5", "99.5", "100"),
        _candle(t0 + timedelta(minutes=5), "100", "101", "99.5", "100.8"),
        _candle(t0 + timedelta(minutes=10), "100.8", "101.2", "100.5", "101.0"),
    ]
    ev0 = _make_dyn_record(
        instrument_id=AAPL, cost_field="spread_cost_per_unit", source="ALPACA_L1",
        observed_at_utc=t0 + timedelta(minutes=5), currency="USD", value_per_unit=D("0.05"),
    )
    ev1 = _make_dyn_record(
        instrument_id=AAPL, cost_field="spread_cost_per_unit", source="ALPACA_L1",
        observed_at_utc=t0 + timedelta(minutes=10), currency="USD", value_per_unit=D("0.05"),
    )
    dyn_res = StaticDynamicCostEvidenceResolver((ev0, ev1))
    sha_map = {
        (AAPL, t0 + timedelta(minutes=5)): ev0.evidence_sha256,
        (AAPL, t0 + timedelta(minutes=10)): ev1.evidence_sha256,
    }

    bound = generate_contract_bound_labels(
        bars, contract_zero, segment="US_EQUITY", currency="USD",
        dynamic_cost_resolver=dyn_res, spread_evidence_sha_by_decision=sha_map,
    )
    assert len(bound) == 2
    assert bound[0].dynamic_spread_applied is True
    assert bound[0].dynamic_spread_evidence_sha256 == ev0.evidence_sha256
    validate_training_label_dataset(bound, contract_zero, dynamic_cost_resolver=dyn_res)

    # Double-applying dynamic spread is forbidden
    with pytest.raises(ExecutionAssumptionError):
        apply_dynamic_spread_to_label_record(
            bound[0].record, contract_zero, expected_entry_price=bound[0].expected_entry_price,
            currency="USD", spread_evidence=ev0, already_applied=bound[0].dynamic_spread_applied,
        )

    # Artificially inflated cost return is rejected
    inflated = dataclasses.replace(
        bound[0],
        record=dataclasses.replace(bound[0].record, net_return=bound[0].record.net_return - D("0.01")),
    )
    with pytest.raises(ExecutionAssumptionError):
        validate_training_label_dataset((inflated,), contract_zero, dynamic_cost_resolver=dyn_res)

    # Incomplete completion_status is rejected from training dataset
    incomplete = dataclasses.replace(
        bound[0],
        record=dataclasses.replace(bound[0].record, completion_status="INCOMPLETE_HORIZON"),
    )
    with pytest.raises(ExecutionAssumptionError):
        validate_training_label_dataset((incomplete,), contract_zero, dynamic_cost_resolver=dyn_res)


# ---------------------------------------------------------------------------
# Workstream 2: Model Boundaries & Lineage Binding
# ---------------------------------------------------------------------------

def test_ws2_role_interfaces_provenance_and_approval_binding() -> None:
    assert set(CANONICAL_MODEL_BOUNDARIES.keys()) == set(ModelRole)
    p = make(long_kw())
    art_res = build_artifact_resolver_for(p)
    art = ModelArtifact(
        model_id=p.model.model_id, model_version=p.model.model_version, artifact_sha256=p.model.model_artifact_sha256,
        training_data_end_utc=p.model.training_data_end_utc, trained_at_utc=p.model.model_trained_at_utc,
        available_at_utc=p.model.model_available_at_utc,
    )

    # Role mismatch rejected
    with pytest.raises(ModelBoundaryError):
        validate_model_boundary(
            ModelRole.NUMERICAL_MODEL, p, art,
            declared_artifact_role=ModelRole.FUSION_MODEL,
            artifact_resolver=art_res,
            numerical_output=NumericalModelOutput(p.direction_probabilities, DEC, p.model.feature_snapshot_id),
        )

    # Valid Numerical, Regime, Outcome, Fusion
    validate_model_boundary(
        ModelRole.NUMERICAL_MODEL, p, art,
        declared_artifact_role=ModelRole.NUMERICAL_MODEL,
        artifact_resolver=art_res,
        numerical_output=NumericalModelOutput(p.direction_probabilities, DEC, p.model.feature_snapshot_id),
    )
    validate_model_boundary(
        ModelRole.REGIME_MODEL, p, art,
        declared_artifact_role=ModelRole.REGIME_MODEL,
        artifact_resolver=art_res,
        regime_output=RegimeStateDistribution(D("0.7"), D("0.2"), D("0.1"), D("0.0"), "TREND", DEC, p.model.feature_snapshot_id),
    )
    validate_model_boundary(
        ModelRole.OUTCOME_MODEL, p, art,
        declared_artifact_role=ModelRole.OUTCOME_MODEL,
        artifact_resolver=art_res,
        outcome_output=OutcomeModelOutput(p.outcome_probabilities, p.expected_horizon_exit_move_per_unit, DEC, p.model.feature_snapshot_id),
    )
    with pytest.raises(ModelBoundaryError):
        validate_model_boundary(
            ModelRole.FUSION_MODEL, p, art,
            declared_artifact_role=ModelRole.FUSION_MODEL,
            artifact_resolver=art_res,
        )
    num_out = NumericalModelOutput(p.direction_probabilities, DEC, p.model.feature_snapshot_id)
    reg_out = RegimeStateDistribution(D("0.7"), D("0.2"), D("0.1"), D("0.0"), "TREND", DEC, p.model.feature_snapshot_id)
    out_out = OutcomeModelOutput(p.outcome_probabilities, p.expected_horizon_exit_move_per_unit, DEC, p.model.feature_snapshot_id)
    policy_artifact = DecisionPolicyArtifact(
        decision_policy_id=p.model.decision_policy_id,
        decision_policy_version=p.model.decision_policy_version,
        artifact_sha256=p.model.decision_policy_artifact_sha256,
        effective_from_utc=p.model.decision_policy_effective_from_utc,
    )
    fusion_out = FusionModelOutput(
        prediction_id=p.prediction_id,
        decision_policy_id=policy_artifact.decision_policy_id,
        decision_policy_version=policy_artifact.decision_policy_version,
        decision_policy_artifact_sha256=policy_artifact.artifact_sha256,
        component_output_sha256={
            "NUMERICAL_MODEL": num_out.content_sha256,
            "REGIME_MODEL": reg_out.content_sha256,
            "OUTCOME_MODEL": out_out.content_sha256,
        },
        direction_probabilities=p.direction_probabilities,
        as_of_utc=DEC,
    )
    validate_model_boundary(
        ModelRole.FUSION_MODEL, p, art,
        declared_artifact_role=ModelRole.FUSION_MODEL,
        artifact_resolver=art_res,
        numerical_output=num_out,
        regime_output=reg_out,
        outcome_output=out_out,
        fusion_output=fusion_out,
        decision_policy_artifact=policy_artifact,
    )

    # Vision requires chart_snapshot_ids + VisionModelOutput
    with pytest.raises(ModelBoundaryError):
        validate_model_boundary(
            ModelRole.VISION_MODEL, p, art,
            declared_artifact_role=ModelRole.VISION_MODEL,
            artifact_resolver=art_res,
            vision_output=VisionModelOutput(("a" * 64,), (D("1"), D("0"), D("0")), DEC),
        )

    # Approval reuse across different candidate SHA is rejected
    audit, decision, _, _ = _build_passing_audit_and_decision()
    approval = ManualApprovalRecord(
        approval_id="apr-1", approver_id="lead_quant", approved_at_utc=DEC + timedelta(hours=1),
        candidate_model_id=decision.candidate_model_id, candidate_version=decision.candidate_version,
        candidate_artifact_sha256=decision.candidate_artifact_sha256,
        acceptance_decision_sha256=decision.decision_sha256,
        rationale="OOS validated",
    )
    with pytest.raises(ModelBoundaryError):
        validate_online_update_guard(
            OnlineUpdateProposal(
                base_model_id=decision.candidate_model_id, base_model_version="1.0.0", base_artifact_sha256="a" * 64,
                base_lifecycle_state=ModelLifecycleState.APPROVED,
                candidate_model_id=decision.candidate_model_id, candidate_version=decision.candidate_version,
                candidate_artifact_sha256="c" * 64,  # DIFFERENT candidate SHA!
                current_lifecycle_state=ModelLifecycleState.VALIDATED,
                target_lifecycle_state=ModelLifecycleState.APPROVED,
                label_cutoff_utc=DEC, proposed_at_utc=DEC,
                acceptance_decision=decision, leakage_audit=audit, manual_approval=approval,
            )
        )

    # Invalid lifecycle transition (RESEARCH_CANDIDATE -> APPROVED skipping VALIDATED) rejected
    with pytest.raises(ModelBoundaryError):
        validate_online_update_guard(
            OnlineUpdateProposal(
                base_model_id=decision.candidate_model_id, base_model_version="1.0.0", base_artifact_sha256="a" * 64,
                base_lifecycle_state=ModelLifecycleState.APPROVED,
                candidate_model_id=decision.candidate_model_id, candidate_version=decision.candidate_version,
                candidate_artifact_sha256=decision.candidate_artifact_sha256,
                current_lifecycle_state=ModelLifecycleState.RESEARCH_CANDIDATE,
                target_lifecycle_state=ModelLifecycleState.APPROVED,
                label_cutoff_utc=DEC, proposed_at_utc=DEC,
                acceptance_decision=decision, leakage_audit=audit, manual_approval=approval,
            )
        )

    # Valid VALIDATED -> APPROVED transition
    assert (
        validate_online_update_guard(
            OnlineUpdateProposal(
                base_model_id=decision.candidate_model_id, base_model_version="1.0.0", base_artifact_sha256="a" * 64,
                base_lifecycle_state=ModelLifecycleState.APPROVED,
                candidate_model_id=decision.candidate_model_id, candidate_version=decision.candidate_version,
                candidate_artifact_sha256=decision.candidate_artifact_sha256,
                current_lifecycle_state=ModelLifecycleState.VALIDATED,
                target_lifecycle_state=ModelLifecycleState.APPROVED,
                label_cutoff_utc=DEC, proposed_at_utc=DEC,
                acceptance_decision=decision, leakage_audit=audit, manual_approval=approval,
            )
        )
        is ModelLifecycleState.APPROVED
    )


# ---------------------------------------------------------------------------
# Workstream 3: Hard Safety Boundaries (No Forgeable Proofs, Frozen Policy)
# ---------------------------------------------------------------------------

def test_ws3_hard_safety_frozen_policy_reverification_and_expiry() -> None:
    policy = HardSafetyPolicy(
        policy_id="core_safety", policy_version=SAFETY_POLICY_VERSION,
        max_position_units_by_segment={"US_EQUITY": D("1000")},
        max_per_trade_risk_pct=D("0.01"), max_gross_exposure_pct=D("1.00"),
        max_leverage_by_segment={"US_EQUITY": D("1.0")},
        max_daily_loss_pct=D("0.02"), max_drawdown_pct=D("0.10"),
        max_spread_bps_by_segment={"US_EQUITY": D("20")},
        max_participation_rate=D("0.25"),  # illustrative test fixture only; policy owner must approve actual cap
    )
    # Policy mappings are deep-frozen
    with pytest.raises(TypeError):
        policy.max_position_units_by_segment["US_EQUITY"] = D("999999")  # type: ignore[index]

    p = make(long_kw())
    eval_ts = DEC + timedelta(seconds=10)
    st = state_at(p, eval_ts)
    ev = StaticRiskEvidenceResolver()
    max_spread_chk = LimitCheck.evaluate(
        "max_spread",
        LimitKind.MAX_SPREAD,
        "1",
        observed_value=D("5"),
        limit_value=D("20"),
        observed_at_utc=st.evaluated_at_utc,
        evidence_source_id="risk_obs_v1",
        evidence_reference="snap:spread:1",
        evidence_version="1.0.0",
        max_evidence_age_seconds=10,
    )
    checks_with_spread = [dataclasses.replace(c, observed_at_utc=st.evaluated_at_utc) for c in HARD] + [max_spread_chk]
    ev.add_from_checks(
        checks_with_spread,
        instrument_id=p.instrument_id,
    )
    art = build_artifact_resolver_for(p)
    ra = assess(p, st, checks=checks_with_spread, evidence_resolver=ev, artifact_resolver=art)
    assert ra.status is RiskStatus.APPROVED

    ok_port = SafetyPortfolioState(
        kill_switch_active=False, daily_loss_pct=D("0.005"), current_drawdown_pct=D("0.02"),
        current_position_units=D("100"), proposed_order_units=D("50"), proposed_trade_risk_pct=D("0.005"),
        gross_exposure_pct_after_trade=D("0.50"), leverage_after_trade=D("0.50"),
    )
    ok_mkt = SafetyMarketState(
        instrument_id=p.instrument_id, segment="US_EQUITY", data_valid=True, data_age_seconds=2,
        spread_bps=D("5"), participation_rate=D("0.05"), observed_at_utc=eval_ts,
    )

    res_ok = evaluate_hard_safety(
        policy, ok_port, ok_mkt,
        prediction=p, state_record=st, risk_assessment=ra, evaluated_at_utc=eval_ts,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ev, policy_resolver=POLICIES, artifact_resolver=art,
    )
    assert res_ok.decision is SafetyDecision.ALLOWED

    # Missing resolvers fails authoritative reverification
    res_no_cal = evaluate_hard_safety(
        policy, ok_port, ok_mkt,
        prediction=p, state_record=st, risk_assessment=ra, evaluated_at_utc=eval_ts,
        calendar=None, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ev, policy_resolver=POLICIES, artifact_resolver=art,
    )
    assert res_no_cal.decision is SafetyDecision.REJECTED
    assert "EXECUTION_NOT_ELIGIBLE" in res_no_cal.rejection_reasons

    # Expired RiskAssessment (> max_data_age_seconds) fails closed
    res_expired = evaluate_hard_safety(
        policy, ok_port, dataclasses.replace(ok_mkt, observed_at_utc=eval_ts + timedelta(seconds=15)),
        prediction=p, state_record=st, risk_assessment=ra, evaluated_at_utc=eval_ts + timedelta(seconds=15),
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ev, policy_resolver=POLICIES, artifact_resolver=art,
    )
    assert res_expired.decision is SafetyDecision.REJECTED
    assert "RISK_ASSESSMENT_EXPIRED_OR_FUTURE" in res_expired.rejection_reasons

    # Restricted instrument flag fails closed
    res_restricted = evaluate_hard_safety(
        policy, dataclasses.replace(ok_port, restricted_instrument=True), ok_mkt,
        prediction=p, state_record=st, risk_assessment=ra, evaluated_at_utc=eval_ts,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ev, policy_resolver=POLICIES, artifact_resolver=art,
    )
    assert res_restricted.decision is SafetyDecision.REJECTED
    assert "RESTRICTED_INSTRUMENT_ACTIVE" in res_restricted.rejection_reasons


# ---------------------------------------------------------------------------
# Workstream 4: Historical Validation, Audit Evidence & Durable Holdout Ledger
# ---------------------------------------------------------------------------

def _build_passing_audit_and_decision():
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    records = [
        LabelRecord(
            instrument_id=AAPL, market="US", exchange="NASDAQ", asset_class="EQUITY",
            timeframe="1h", horizon_bars=1, label_method="FIXED_HORIZON", config_version="1.0.0",
            decision_ts_utc=t0 + timedelta(hours=k), feature_cutoff_utc=t0 + timedelta(hours=k),
            earliest_executable_utc=t0 + timedelta(hours=k), label_start_ts_utc=t0 + timedelta(hours=k),
            label_end_ts_utc=t0 + timedelta(hours=k, minutes=30),
            label_available_ts_utc=t0 + timedelta(hours=k, minutes=30),
            gross_return=D("0.01") if (1, 0, -1)[k % 3] != 0 else D("0"),
            net_return=D("0.008") if (1, 0, -1)[k % 3] != 0 else D("0"),
            direction=(1, 0, -1)[k % 3],
            mfe=D("0.012"), mae=D("-0.002"), bars_to_exit=1, completion_status="COMPLETE",
        )
        for k in range(48)
    ]
    holdout_start = t0 + timedelta(hours=36)
    vcfg = ValidationProtocolConfig(
        protocol_version=VALIDATION_PROTOCOL_VERSION,
        split_strategy=SplitStrategy.WALK_FORWARD_EXPANDING,
        train_window=timedelta(hours=12), val_window=timedelta(hours=6),
        test_window=timedelta(hours=6), step_size=timedelta(hours=6),
        embargo_delta=timedelta(minutes=30),
        min_train_samples=5, min_val_samples=3, min_test_samples=3, min_trades_for_eval=4,
        final_holdout_start_utc=holdout_start,
    )
    plan = build_walk_forward_folds(records, vcfg)
    feat_ts = {
        f.fold_index: [r.decision_ts_utc for r in (f.train_records + f.val_records + f.test_records)]
        for f in plan.folds
    }
    fitted_until = {f.fold_index: f.train_end_utc for f in plan.folds}
    feature_hashes = {f.fold_index: ("a" * 64) for f in plan.folds}
    preprocessing_hashes = {f.fold_index: ("b" * 64) for f in plan.folds}
    from ml_data.research.validation import _hash_records as hash_labels
    preprocessing_fit_hashes = {f.fold_index: hash_labels(f.train_records) for f in plan.folds}
    audit = run_leakage_audit(
        dataset_id="ds-1", run_id="run-1", plan=plan,
        feature_timestamps_by_fold=feat_ts, fitted_until_by_fold=fitted_until,
        feature_payload_sha256_by_fold=feature_hashes,
        preprocessing_artifact_sha256_by_fold=preprocessing_hashes,
        preprocessing_fit_dataset_sha256_by_fold=preprocessing_fit_hashes,
        embargo_delta=vcfg.embargo_delta,
    )
    assert audit.passed is True

    thresholds = ModelAcceptanceThresholds(
        min_precision=D("0.5"), min_recall=D("0.5"), min_f1=D("0.5"),
        max_brier_score=D("0.50"), max_ece=D("0.30"), min_oos_positive_folds_ratio=D("0.5"),
        min_net_expectancy_r=D("0.1"), min_profit_factor=D("1.2"), max_drawdown_r=D("2.0"),
        min_regimes_profitable=2, min_trades=4,
    )
    oos_samples = []
    _probs_by_dir = {
        1: (D("0.8"), D("0.1"), D("0.1")),
        -1: (D("0.1"), D("0.8"), D("0.1")),
        0: (D("0.1"), D("0.1"), D("0.8")),
    }
    for fold in plan.folds:
        for i, r in enumerate(fold.test_records):
            probs = _probs_by_dir[r.direction]
            risk_unit = D("0.008")
            oos_samples.append(PredictionOutcomeSample(
                predicted_direction=r.direction,
                actual_direction=r.direction,
                predicted_prob=D("0.8"),
                net_r=r.net_return / risk_unit,
                regime="TREND" if i % 2 == 0 else "RANGE",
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
            ))
    binding = bind_oos_samples_to_plan(oos_samples, plan)
    metrics = compute_validation_metrics(oos_samples, binding_report=binding)
    decision = evaluate_model_acceptance(
        metrics, thresholds, leakage_audit=audit,
        candidate_model_id="m", candidate_version="1.0.1", candidate_artifact_sha256="b" * 64,
        base_model_version="1.0.0", protocol_config=vcfg,
    )
    assert decision.accepted is True
    return audit, decision, plan, vcfg


def test_ws4_missing_leakage_evidence_oos_binding_and_durable_holdout(tmp_path: Path) -> None:
    audit, decision, plan, vcfg = _build_passing_audit_and_decision()
    assert decision.accepted is True

    # Overlapping walk-forward test windows (step_size < test_window) rejected
    with pytest.raises(ValidationProtocolError):
        ValidationProtocolConfig(
            protocol_version=VALIDATION_PROTOCOL_VERSION,
            split_strategy=SplitStrategy.WALK_FORWARD_ROLLING,
            train_window=timedelta(hours=12), val_window=timedelta(hours=6),
            test_window=timedelta(hours=6), step_size=timedelta(hours=3),
            embargo_delta=timedelta(minutes=30),
            min_train_samples=5, min_val_samples=3, min_test_samples=3, min_trades_for_eval=4,
            final_holdout_start_utc=vcfg.final_holdout_start_utc,
        )

    # Missing feature/preprocessing leakage evidence MUST fail closed (passed=False)
    missing_audit = run_leakage_audit(
        dataset_id="ds-1", run_id="run-2", plan=plan,
        feature_timestamps_by_fold=None, fitted_until_by_fold=None, embargo_delta=vcfg.embargo_delta,
    )
    assert missing_audit.passed is False

    # Train/val record passed as OOS_TEST sample is rejected by bind_oos_samples_to_plan
    train_rec = plan.folds[0].train_records[0]
    bad_sample = PredictionOutcomeSample(
        predicted_direction=1, actual_direction=train_rec.direction, predicted_prob=D("0.8"), net_r=D("1.0"),
        regime="TREND", fold_index=0, event_ts_utc=train_rec.label_available_ts_utc,
        instrument_id=train_rec.instrument_id, decision_ts_utc=train_rec.decision_ts_utc,
        horizon_bars=train_rec.horizon_bars, split_role="OOS_TEST", class_probs=(D("0.8"), D("0.1"), D("0.1")),
        label_record_sha256=_hash_records((train_rec,)), actual_net_return=train_rec.net_return, risk_unit_return=D("0.008"),
    )
    with pytest.raises(ValidationProtocolError):
        bind_oos_samples_to_plan((bad_sample,), plan)

    # Durable HoldoutEvaluationLedger persists across instances
    ledger_file = tmp_path / "holdout_ledger.sqlite"
    ledger1 = HoldoutEvaluationLedger(ledger_file)
    _probs_by_dir = {
        1: (D("0.8"), D("0.1"), D("0.1")),
        -1: (D("0.1"), D("0.8"), D("0.1")),
        0: (D("0.1"), D("0.1"), D("0.8")),
    }
    holdout_samples = [
        PredictionOutcomeSample(
            predicted_direction=r.direction, actual_direction=r.direction, predicted_prob=D("0.8"),
            net_r=r.net_return / D("0.008"), regime="TREND" if i % 2 == 0 else "RANGE", fold_index=-1,
            event_ts_utc=r.label_available_ts_utc, instrument_id=r.instrument_id,
            decision_ts_utc=r.decision_ts_utc, horizon_bars=r.horizon_bars,
            split_role="FINAL_HOLDOUT", class_probs=_probs_by_dir[r.direction],
            label_record_sha256=_hash_records((r,)), actual_net_return=r.net_return, risk_unit_return=D("0.008"),
        )
        for i, r in enumerate(plan.final_holdout_records)
    ]
    thresholds = ModelAcceptanceThresholds(
        min_precision=D("0.5"), min_recall=D("0.5"), min_f1=D("0.5"),
        max_brier_score=D("0.50"), max_ece=D("0.30"), min_oos_positive_folds_ratio=D("0.5"),
        min_net_expectancy_r=D("0.1"), min_profit_factor=D("1.2"), max_drawdown_r=D("2.0"),
        min_regimes_profitable=2, min_trades=4,
    )
    d_holdout = ledger1.evaluate_once(
        plan=plan, holdout_samples=holdout_samples, thresholds=thresholds,
        leakage_audit=audit, protocol_config=vcfg,
        candidate_model_id="m", candidate_version="1.0.1", candidate_artifact_sha256="b" * 64,
        base_model_version="1.0.0",
    )
    assert d_holdout.accepted is True

    # Reloaded ledger from disk still blocks second evaluation!
    ledger2 = HoldoutEvaluationLedger(ledger_file)
    with pytest.raises(ValidationProtocolError):
        ledger2.evaluate_once(
            plan=plan, holdout_samples=holdout_samples, thresholds=thresholds,
            leakage_audit=audit, protocol_config=vcfg,
            candidate_model_id="m", candidate_version="1.0.1", candidate_artifact_sha256="b" * 64,
            base_model_version="1.0.0",
        )
