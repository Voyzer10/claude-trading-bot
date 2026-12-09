"""P1-D & P1-E regression tests: Holdout evaluation ledger, online stream separation, and permanent instrument identity."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.features import build_point_in_time_features
from ml_data.labels import LabelConfig
from ml_data.models import ControlledOnlineLearner, run_end_to_end_ml_research_pipeline
from ml_data.predictions import DecisionPolicyArtifact, compute_cost_profile_sha256
from ml_data.research import (
    LABEL_EXECUTION_CONTRACT_VERSION,
    VALIDATION_PROTOCOL_VERSION,
    ExecutionAssumptionContract,
    ModelAcceptanceThresholds,
    ModelBoundaryError,
    SplitStrategy,
    ValidationProtocolConfig,
    ValidationProtocolError,
    generate_contract_bound_labels,
)
from ml_data.simulator import CostProfile
from ml_data.storage.canonical_schema import CanonicalCandle, resample_candles
from ml_data.tests.models.test_p0c_identity_outcomes_oof import _candle, _persist_verified_multi_instrument
from ml_data.tests.predictions.test_prediction_contract import long_kw, make
from ml_data.universes.security_master import (
    InstrumentLifecycle,
    ListingPeriodRecord,
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SecurityType,
    SymbolMappingRecord,
    filter_authoritative_alpaca_assets,
)

UTC = timezone.utc


def test_p1d_holdout_evaluated_once_and_online_learner_blocked_from_eval_labels(tmp_path: Path) -> None:
    """Holdout is genuinely scored once using frozen models; second holdout run fails; online learner accepts ONLY post-eval stream."""
    art_path, dev_plus_holdout_5m, bars_15m, bars_1h = _persist_verified_multi_instrument(tmp_path)
    t0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)

    cp = CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"), spread_half_bps=D("0.5"))
    lcfg = LabelConfig(
        config_id="tb_p1d",
        config_version="1.0.0",
        method="TRIPLE_BARRIER",
        horizons_bars=(1,),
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
    holdout_start = datetime(2024, 1, 4, 19, 0, tzinfo=UTC)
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

    shared_ledger = str(tmp_path / "canonical_holdout_ledger.sqlite3")
    rep1 = run_end_to_end_ml_research_pipeline(
        candles_5m=dev_plus_holdout_5m,
        candles_15m=bars_15m,
        candles_1h=bars_1h,
        label_config=lcfg,
        execution_contract=contract,
        protocol_config=vcfg,
        thresholds=thresholds,
        policy_artifact=policy_art,
        dataset_id="multi_p0c_pilot",
        run_id="p1d-run-1",
        output_dir=str(tmp_path / "out1"),
        validation_artifact=art_path,
        holdout_ledger_path=shared_ledger,
        isolated_test_ledger=True,
    )
    assert rep1.holdout_evaluated is True
    assert rep1.holdout_metrics is not None
    assert rep1.holdout_metrics.sample_binding_report is not None
    assert rep1.holdout_metrics.sample_binding_report.split_role == "FINAL_HOLDOUT"
    assert rep1.holdout_decision is not None
    assert rep1.online_proposal is None  # Must NEVER use OOS test/holdout labels!

    # Re-evaluating a second candidate against the SAME split plan ledger must FAIL CLOSED!
    with pytest.raises(ValidationProtocolError, match="already evaluated"):
        run_end_to_end_ml_research_pipeline(
            candles_5m=dev_plus_holdout_5m,
            candles_15m=bars_15m,
            candles_1h=bars_1h,
            label_config=lcfg,
            execution_contract=contract,
            protocol_config=vcfg,
            thresholds=thresholds,
            policy_artifact=policy_art,
            dataset_id="multi_p0c_pilot",
            run_id="p1d-run-2",
            output_dir=str(tmp_path / "out2"),
            validation_artifact=art_path,
            holdout_ledger_path=shared_ledger,
            isolated_test_ledger=True,
        )

    # Supplying an overlapping test/holdout label stream into online learner fails closed
    all_labels = [cbl.record for cbl in generate_contract_bound_labels(dev_plus_holdout_5m, contract, segment="US_EQUITY", currency="USD")]
    overlap_rec = all_labels[len(all_labels) // 2]
    with pytest.raises(ValidationProtocolError, match="overlaps evaluation cutoff"):
        run_end_to_end_ml_research_pipeline(
            candles_5m=dev_plus_holdout_5m,
            candles_15m=bars_15m,
            candles_1h=bars_1h,
            label_config=lcfg,
            execution_contract=contract,
            protocol_config=vcfg,
            thresholds=thresholds,
            policy_artifact=policy_art,
            dataset_id="multi_p0c_pilot",
            run_id="p1d-run-overlap",
            output_dir=str(tmp_path / "out_overlap"),
            validation_artifact=art_path,
            holdout_ledger_path=str(tmp_path / "ledger_overlap.sqlite3"),
            isolated_test_ledger=True,
            post_evaluation_stream=[overlap_rec],
        )

    # Strictly post-holdout live/post-evaluation stream works cleanly & writes online_update_ledger.jsonl
    iid_aapl = sorted({c.instrument_id for c in dev_plus_holdout_5m})[0]
    post_bars: List[CanonicalCandle] = []
    idx_post = 0
    for d_post in (
        datetime(2024, 1, 5, 14, 30, tzinfo=UTC),
        datetime(2024, 1, 8, 14, 30, tzinfo=UTC),
        datetime(2024, 1, 9, 14, 30, tzinfo=UTC),
    ):
        for j in range(78):
            px_p = 160.0 + idx_post * 0.15
            post_bars.append(
                _candle(iid_aapl, d_post + timedelta(minutes=5 * j), f"{px_p:.2f}", f"{px_p + 0.5:.2f}", f"{px_p - 0.1:.2f}", f"{px_p + 0.35:.2f}")
            )
            idx_post += 1
    post_snaps = build_point_in_time_features(
        post_bars,
        candles_15m=resample_candles(post_bars, "15m", partial_policy="MARK"),
        candles_1h=resample_candles(post_bars, "1h", partial_policy="MARK"),
        unsafe_diagnostic_bypass=True,
        require_warmup_valid=True,
        require_all_features_valid=True,
    )[-12:]
    post_snap_ts = {s.as_of_utc for s in post_snaps}
    post_labels = [
        cbl.record
        for cbl in generate_contract_bound_labels(post_bars, contract, segment="US_EQUITY", currency="USD")
        if cbl.record.decision_ts_utc in post_snap_ts and cbl.record.completion_status in ("COMPLETE", "AMBIGUOUS_BARRIER")
    ]
    assert len(post_labels) >= 3

    rep_post = run_end_to_end_ml_research_pipeline(
        candles_5m=dev_plus_holdout_5m,
        candles_15m=bars_15m,
        candles_1h=bars_1h,
        label_config=lcfg,
        execution_contract=contract,
        protocol_config=vcfg,
        thresholds=thresholds,
        policy_artifact=policy_art,
        dataset_id="multi_p0c_pilot",
        run_id="p1d-run-post",
        output_dir=str(tmp_path / "out_post"),
        validation_artifact=art_path,
        holdout_ledger_path=str(tmp_path / "ledger_post.sqlite3"),
        isolated_test_ledger=True,
        post_evaluation_stream=post_labels,
        post_evaluation_snapshots=post_snaps,
    )
    assert rep_post.online_proposal is not None
    assert (tmp_path / "out_post" / "online_update_ledger.jsonl").is_file()

    # ControlledOnlineLearner direct guard rejects window or samples <= evaluation_cutoff_utc
    with pytest.raises(ModelBoundaryError, match="must strictly post-date evaluation_cutoff_utc"):
        ControlledOnlineLearner.propose_update(
            rep_post.online_proposal.candidate_model,
            base_model_version="1.0.0",
            base_artifact_sha256="a" * 64,
            new_snapshots=post_snaps[:2],
            new_directions=[1, -1],
            training_window_start_utc=post_snaps[0].as_of_utc,
            training_window_end_utc=post_snaps[1].as_of_utc,
            evaluation_cutoff_utc=post_snaps[5].as_of_utc,
        )


def test_p1e_permanent_instrument_identity_ticker_change_exchange_transfer_merger_and_reuse() -> None:
    """Permanent instrument_id never changes across ticker change or exchange transfer; ticker reuse and unresolved stay distinct."""
    t_list = datetime(2020, 1, 2, 14, 30, tzinfo=UTC)
    t_tick = datetime(2021, 10, 28, 14, 30, tzinfo=UTC)
    t_xfr = datetime(2023, 6, 1, 14, 30, tzinfo=UTC)
    t_mrg = datetime(2025, 3, 15, 14, 30, tzinfo=UTC)

    # Permanent ID anchored purely on issuer_id -> invariant regardless of symbol or exchange
    perm_id, id_status = PointInTimeSecurityMaster.build_permanent_instrument_id(
        issuer_id="CIK:0001326801", security_type=SecurityType.COMMON_STOCK, share_class="CLASS_A"
    )
    assert perm_id is not None and perm_id.startswith("US:SEC#")
    assert id_status == "VERIFIED_PERMANENT_ID"

    # Missing entity identifiers -> IDENTITY_UNRESOLVED (never fabricates ID from ticker/exchange)
    unres_id, unres_status = PointInTimeSecurityMaster.build_permanent_instrument_id(
        security_type=SecurityType.COMMON_STOCK, share_class="COMMON"
    )
    assert unres_id is None and unres_status == "IDENTITY_UNRESOLVED"

    # Legacy alias preservation (e.g. from pilot_sip_* immutable Parquet)
    legacy_fb_id = PointInTimeSecurityMaster.build_instrument_id(
        exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="FB"
    )
    sec_meta = SecurityMasterRecord(
        instrument_id=perm_id,
        issuer_id="CIK:0001326801",
        security_type=SecurityType.COMMON_STOCK,
        exchange_mic="XNAS",
        currency="USD",
        primary_listing_id="XNAS:FB",
        current_ticker="FB",
        historical_tickers=("FB",),
        listing_effective_utc=t_list,
        delisting_effective_utc=None,
        lifecycle_state=InstrumentLifecycle.ACTIVE,
        corporate_action_refs=(),
        source_provenance="sec_edgar_master",
        source_verified=True,
        share_class="CLASS_A",
        alias_instrument_ids=(legacy_fb_id,),
    )
    lp0 = ListingPeriodRecord(
        instrument_id=perm_id,
        issuer_id="CIK:0001326801",
        exchange_mic="XNAS",
        security_type=SecurityType.COMMON_STOCK,
        primary_listing_id="XNAS:FB",
        effective_start_utc=t_list,
        effective_end_utc=None,
        listing_status="LISTED",
        source_provenance="nasdaq_master",
        source_verified=True,
    )
    mp0 = SymbolMappingRecord(
        instrument_id=perm_id,
        ticker="FB",
        exchange_mic="XNAS",
        effective_start_utc=t_list,
        effective_end_utc=None,
        mapping_reason="INITIAL_LISTING",
        source_provenance="nasdaq_master",
    )

    # Disjoint ticker reuse: OLDCO used "REUSE" 2020-2022, NEWCO uses "REUSE" 2023+
    id_old, _ = PointInTimeSecurityMaster.build_permanent_instrument_id(cusip="111111111", security_type=SecurityType.COMMON_STOCK)
    id_new, _ = PointInTimeSecurityMaster.build_permanent_instrument_id(cusip="222222222", security_type=SecurityType.COMMON_STOCK)
    t_old_end = datetime(2022, 6, 1, 14, 30, tzinfo=UTC)
    sec_old = SecurityMasterRecord(
        instrument_id=id_old, issuer_id="ISS_OLD", security_type=SecurityType.COMMON_STOCK, exchange_mic="XNYS",
        currency="USD", primary_listing_id="XNYS:REUSE_OLD", current_ticker="REUSE", historical_tickers=("REUSE",),
        listing_effective_utc=t_list, delisting_effective_utc=t_old_end, lifecycle_state=InstrumentLifecycle.DELISTED,
        corporate_action_refs=(), source_provenance="nyse_master", source_verified=True,
    )
    sec_new = SecurityMasterRecord(
        instrument_id=id_new, issuer_id="ISS_NEW", security_type=SecurityType.COMMON_STOCK, exchange_mic="XNAS",
        currency="USD", primary_listing_id="XNAS:REUSE_NEW", current_ticker="REUSE", historical_tickers=("REUSE",),
        listing_effective_utc=t_xfr, delisting_effective_utc=None, lifecycle_state=InstrumentLifecycle.ACTIVE,
        corporate_action_refs=(), source_provenance="nasdaq_master", source_verified=True,
    )

    master = PointInTimeSecurityMaster(
        securities=[sec_meta, sec_old, sec_new],
        listing_history=[
            lp0,
            ListingPeriodRecord(id_old, "ISS_OLD", "XNYS", SecurityType.COMMON_STOCK, "XNYS:REUSE_OLD", t_list, t_old_end, "DELISTED", "nyse", True),
            ListingPeriodRecord(id_new, "ISS_NEW", "XNAS", SecurityType.COMMON_STOCK, "XNAS:REUSE_NEW", t_xfr, None, "LISTED", "nasdaq", True),
        ],
        symbol_mappings=[
            mp0,
            SymbolMappingRecord(id_old, "REUSE", "XNYS", t_list, t_old_end, "INITIAL_LISTING", "nyse"),
            SymbolMappingRecord(id_new, "REUSE", "XNAS", t_xfr, None, "INITIAL_LISTING", "nasdaq"),
        ],
        has_verified_historical_listings=True,
    )

    # Ticker change FB -> META preserves identical perm_id
    master_tick = master.apply_ticker_change(instrument_id=perm_id, new_ticker="META", effective_utc=t_tick, ca_ref="ca-fb-meta")
    assert master_tick.resolve_instrument_at("FB", t_tick - timedelta(days=1)) == (perm_id, "VERIFIED_PERMANENT_ID")
    assert master_tick.resolve_instrument_at("META", t_tick + timedelta(days=1)) == (perm_id, "VERIFIED_PERMANENT_ID")
    assert master_tick.resolve_instrument_at(legacy_fb_id, t_tick + timedelta(days=1)) == (perm_id, "VERIFIED_PERMANENT_ID")

    # Exchange transfer XNAS -> XNYS preserves identical perm_id!
    master_xfr = master_tick.apply_exchange_transfer(instrument_id=perm_id, new_exchange_mic="XNYS", effective_utc=t_xfr, ca_ref="ca-xfr")
    assert master_xfr.securities[perm_id].exchange_mic == "XNYS"
    assert master_xfr.resolve_instrument_at("META", t_xfr + timedelta(days=1)) == (perm_id, "VERIFIED_PERMANENT_ID")

    # Merger links successor cleanly & delists target after effective date
    master_mrg = master_xfr.apply_merger(target_instrument_id=perm_id, successor_instrument_id=id_new, effective_utc=t_mrg, ca_ref="ca-mrg")
    assert master_mrg.securities[perm_id].lifecycle_state is InstrumentLifecycle.DELISTED
    assert master_mrg.securities[perm_id].successor_instrument_id == id_new

    # Disjoint ticker reuse resolves accurately over time!
    assert master_mrg.resolve_instrument_at("REUSE", datetime(2021, 1, 1, tzinfo=UTC)) == (id_old, "VERIFIED_PERMANENT_ID")
    assert master_mrg.resolve_instrument_at("REUSE", datetime(2024, 1, 1, tzinfo=UTC)) == (id_new, "VERIFIED_PERMANENT_ID")

    # Alpaca ingestion with use_permanent_instrument_id=True marks unanchored symbols IDENTITY_UNRESOLVED instead of conflating with permanent IDs
    alp_m = filter_authoritative_alpaca_assets(
        [
            {"symbol": "AAPL", "exchange": "NASDAQ", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active", "issuer_id": "CIK:0000320193"},
            {"symbol": "GHOST", "exchange": "NYSE", "security_type": "COMMON_STOCK", "currency": "USD", "status": "active"},
        ],
        effective_utc=t_list,
        source_verified=True,
        use_permanent_instrument_id=True,
    )
    aapl_sec = [s for s in alp_m.securities.values() if s.current_ticker == "AAPL"][0]
    ghost_sec = [s for s in alp_m.securities.values() if s.current_ticker == "GHOST"][0]
    assert aapl_sec.identity_status == "VERIFIED_PERMANENT_ID"
    assert aapl_sec.instrument_id.startswith("US:SEC#")
    assert len(aapl_sec.alias_instrument_ids) == 1
    assert ghost_sec.identity_status == "IDENTITY_UNRESOLVED"
    assert alp_m.resolve_instrument_at("GHOST", t_list + timedelta(days=1)) == (None, "IDENTITY_UNRESOLVED")
