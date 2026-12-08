"""P1-F, P1-G, P1-H regression tests: early-close bounds, ECL precedence, CLI exit codes, calibration & benchmark honesty."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.features import build_point_in_time_features
from ml_data.labels import LabelConfig
from ml_data.models import (
    CALIBRATION_STATUS_CALIBRATED,
    CALIBRATION_STATUS_UNCALIBRATED,
    SCANNER_V6_BENCHMARK_KIND,
    NumericalModel,
    RegimeModel,
    VisionModel,
    fit_temperature_scaling,
    run_end_to_end_ml_research_pipeline,
    save_model_artifact,
    scanner_v6_proxy_benchmark,
)
from ml_data.pipeline import pilot_sip, runner
from ml_data.pipeline.completeness import (
    ExpectedIntervalState,
    SessionPolicy,
    generate_expected_timestamps_for_policy,
    iter_expected_candle_ledger,
)
from ml_data.predictions import DecisionPolicyArtifact, compute_cost_profile_sha256
from ml_data.research import (
    LABEL_EXECUTION_CONTRACT_VERSION,
    VALIDATION_PROTOCOL_VERSION,
    ExecutionAssumptionContract,
    ModelAcceptanceThresholds,
    SplitStrategy,
    ValidationProtocolConfig,
)
from ml_data.simulator import CostProfile
from ml_data.storage.canonical_schema import CanonicalCandle
from ml_data.tests.models.test_p0c_identity_outcomes_oof import _candle, _persist_verified_multi_instrument
from ml_data.tests.pipeline.test_completeness_gate import _sample_master
from ml_data.tests.predictions.test_prediction_contract import long_kw, make
from ml_data.us.client import AlpacaHTTPResponse
from ml_data.us.config import NY_TZ
from ml_data.universes.security_master import (
    InstrumentLifecycle,
    ListingPeriodRecord,
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SecurityType,
    SymbolMappingRecord,
)

UTC = timezone.utc


def test_p1f_early_close_extended_hours_bounds_and_ecl_bar_present_precedence() -> None:
    """Early-close days cap POST_MARKET at 17:00 ET and valid BAR_PRESENT overrides earlier PROVIDER_DATA_GAP cleanly."""
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    # 2024-11-29 (day after Thanksgiving) is an official 13:00 ET early close
    ec_day = date(2024, 11, 29)
    assert ec_day in cal.inner.early_closes

    # 17:00 ET must be CLOSED on early close day, whereas 16:55 ET is POST_MARKET
    ts_1655_ny = datetime(2024, 11, 29, 16, 55, tzinfo=NY_TZ)
    ts_1700_ny = datetime(2024, 11, 29, 17, 0, tzinfo=NY_TZ)
    assert cal.inner.classify_session(ts_1655_ny, require_verified=True) == "POST_MARKET"
    assert cal.inner.classify_session(ts_1700_ny, require_verified=True) == "CLOSED"

    slots = list(
        generate_expected_timestamps_for_policy(
            cal,
            timeframe="5m",
            start_utc=datetime(2024, 11, 29, 8, 0, tzinfo=UTC),
            end_utc=datetime(2024, 11, 30, 3, 0, tzinfo=UTC),
            session_policy=SessionPolicy.ALL_SUPPORTED_SESSIONS,
            require_verified=True,
        )
    )
    post_slots = [s for s in slots if s[2] == "POST_MARKET"]
    assert post_slots[0][0] == datetime(2024, 11, 29, 13, 0, tzinfo=NY_TZ).astimezone(UTC)
    assert post_slots[-1][0] == datetime(2024, 11, 29, 16, 55, tzinfo=NY_TZ).astimezone(UTC)

    # Normal day 2024-12-02 extends POST_MARKET to 19:55 ET
    reg_slots = list(
        generate_expected_timestamps_for_policy(
            cal,
            timeframe="5m",
            start_utc=datetime(2024, 12, 2, 8, 0, tzinfo=UTC),
            end_utc=datetime(2024, 12, 3, 3, 0, tzinfo=UTC),
            session_policy=SessionPolicy.POST_MARKET if hasattr(SessionPolicy, "POST_MARKET") else SessionPolicy.ALL_SUPPORTED_SESSIONS,
            require_verified=True,
        )
    )
    reg_post = [s for s in reg_slots if s[2] == "POST_MARKET"]
    assert reg_post[-1][0] == datetime(2024, 12, 2, 19, 55, tzinfo=NY_TZ).astimezone(UTC)

    # ECL precedence: valid BAR_PRESENT overrides earlier PROVIDER_DATA_GAP & keeps recovery_history
    master, sec = _sample_master()
    t0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)
    t2 = t0 + timedelta(minutes=10)
    bar_recovered = CanonicalCandle(
        instrument_id=sec.instrument_id,
        market="US",
        asset_class="EQUITY",
        segment="US_EQUITY",
        exchange="XNAS",
        provider="alpaca",
        provider_symbol="AAPL",
        provider_instrument_id="AAPL",
        timestamp_start_utc=t0,
        timestamp_end_utc=t1,
        event_time_utc=t1,
        received_at_utc=t1,
        timeframe="5m",
        trading_date=t0.date(),
        trading_session="REGULAR",
        session_id="XNAS_2024-01-02",
        calendar_id="XNAS",
        calendar_version="2024.1",
        open=D("185.0"),
        high=D("185.5"),
        low=D("184.8"),
        close=D("185.2"),
        volume=D("1000"),
        trade_count=10,
        provider_feed="sip",
        source_snapshot_id="s1",
        source_record_id="rec-recovered",
        dataset_version="v1",
        adjustment_mode="RAW",
        retrieval_run_id="r1",
        quality_status="VERIFIED",
    )
    recs = list(
        iter_expected_candle_ledger(
            master=master,
            security=sec,
            calendar=cal,
            start_utc=t0,
            end_utc=t2,
            observed_candles_by_ts={t0: bar_recovered},
            gap_classifications_by_ts={
                t0: (ExpectedIntervalState.PROVIDER_DATA_GAP, "gap_audit_v1"),
                t1: (ExpectedIntervalState.PROVIDER_DATA_GAP, "gap_audit_v1"),
            },
        )
    )
    assert recs[0].classification == ExpectedIntervalState.BAR_PRESENT.value
    assert recs[0].recovery_history == ("OVERRIDDEN_PROVIDER_DATA_GAP:ref=gap_audit_v1",)
    assert recs[1].classification == ExpectedIntervalState.PROVIDER_DATA_GAP.value


def test_p1g_cli_fail_closed_exit_codes_and_allow_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-zero exit codes whenever symbols, replay, charts, manifests or summary fail; --allow-partial never reports COMPLETE."""
    sum_file = tmp_path / "reports" / "pilot_sip_2020_2026_summary.json"
    sum_file.parent.mkdir(parents=True, exist_ok=True)

    # Missing summary -> FAILED, exit code 1
    st_missing, code_missing, _ = pilot_sip.evaluate_pilot_cli_exit(None)
    assert st_missing == "FAILED" and code_missing == 1

    # Replay fail (19/20) -> exit 1 without --allow-partial; PARTIAL + exit 0 with --allow-partial
    bad_replay_summary = {
        "pilot_symbols_count": 20,
        "succeeded_symbols": [f"S{i}" for i in range(19)],
        "failed_symbols": ["XOM"],
        "manifest_verified_symbols": 20,
        "replay_verified_symbols": 19,
        "chart_verified_symbols": 20,
        "error_count": 1,
    }
    sum_file.write_text(json.dumps(bad_replay_summary), encoding="utf-8")
    st_fail, code_fail, errs = pilot_sip.evaluate_pilot_cli_exit(bad_replay_summary, allow_partial=False, summary_path=str(sum_file))
    assert st_fail == "PARTIAL" and code_fail == 1 and errs
    st_part, code_part, _ = pilot_sip.evaluate_pilot_cli_exit(bad_replay_summary, allow_partial=True, summary_path=str(sum_file))
    assert st_part == "PARTIAL" and code_part == 0

    # Complete summary missing file on disk -> fails closed even with allow_partial=True!
    ok_summary = {
        "pilot_symbols_count": 20,
        "succeeded_symbols": [f"S{i}" for i in range(20)],
        "failed_symbols": [],
        "manifest_verified_symbols": 20,
        "replay_verified_symbols": 20,
        "chart_verified_symbols": 20,
        "error_count": 0,
    }
    _, code_nofile, _ = pilot_sip.evaluate_pilot_cli_exit(ok_summary, allow_partial=True, summary_path=str(tmp_path / "missing.json"))
    assert code_nofile == 1

    # CLI test for pilot_sip.main via monkeypatched run_pilot
    monkeypatch.setattr(pilot_sip, "run_pilot", lambda **kw: bad_replay_summary)
    assert pilot_sip.main(["--output-dir", str(tmp_path)]) == 1
    assert pilot_sip.main(["--output-dir", str(tmp_path), "--allow-partial"]) == 0

    # CLI test for runner.main partial retrieval -> exit 1 unless --allow-partial
    t0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    sec_a = SecurityMasterRecord(
        instrument_id=PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="AAPL"),
        issuer_id="ISS_A", security_type=SecurityType.COMMON_STOCK, exchange_mic="XNAS", currency="USD",
        primary_listing_id="XNAS:AAPL", current_ticker="AAPL", historical_tickers=("AAPL",),
        listing_effective_utc=t0 - timedelta(days=10), delisting_effective_utc=None,
        lifecycle_state=InstrumentLifecycle.ACTIVE, corporate_action_refs=(), source_provenance="test", source_verified=True,
    )
    sec_b = SecurityMasterRecord(
        instrument_id=PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNAS", security_type=SecurityType.COMMON_STOCK, primary_symbol="MSFT"),
        issuer_id="ISS_B", security_type=SecurityType.COMMON_STOCK, exchange_mic="XNAS", currency="USD",
        primary_listing_id="XNAS:MSFT", current_ticker="MSFT", historical_tickers=("MSFT",),
        listing_effective_utc=t0 - timedelta(days=10), delisting_effective_utc=None,
        lifecycle_state=InstrumentLifecycle.ACTIVE, corporate_action_refs=(), source_provenance="test", source_verified=True,
    )
    partial_master = PointInTimeSecurityMaster(
        securities=[sec_a, sec_b],
        listing_history=[
            ListingPeriodRecord(sec_a.instrument_id, "ISS_A", "XNAS", SecurityType.COMMON_STOCK, "XNAS:AAPL", t0 - timedelta(days=10), None, "LISTED", "test", True),
            ListingPeriodRecord(sec_b.instrument_id, "ISS_B", "XNAS", SecurityType.COMMON_STOCK, "XNAS:MSFT", t0 - timedelta(days=10), None, "LISTED", "test", True),
        ],
        symbol_mappings=[
            SymbolMappingRecord(sec_a.instrument_id, "AAPL", "XNAS", t0 - timedelta(days=10), None, "INITIAL_LISTING", "test"),
            SymbolMappingRecord(sec_b.instrument_id, "MSFT", "XNAS", t0 - timedelta(days=10), None, "INITIAL_LISTING", "test"),
        ],
        has_verified_historical_listings=True,
    )
    from ml_data.us.client import AlpacaCredential, AlpacaDataClient

    def _partial_transport(m, u, h, p, to):
        sym = (p or {}).get("symbols")
        if sym == "AAPL":
            bars = [
                {"t": "2026-01-05T14:30:00Z", "o": 100.0, "h": 101.0, "l": 99.5, "c": 100.5, "v": 500, "n": 10, "vw": 100.2, "feed": "sip", "S": "AAPL"},
                {"t": "2026-01-05T14:35:00Z", "o": 100.5, "h": 101.2, "l": 100.1, "c": 100.9, "v": 550, "n": 12, "vw": 100.7, "feed": "sip", "S": "AAPL"},
            ]
            return AlpacaHTTPResponse(200, {"bars": {"AAPL": bars}, "next_page_token": None, "feed": "sip"}, {})
        return AlpacaHTTPResponse(200, {"bars": {sym: []}, "next_page_token": None, "feed": "sip"}, {})

    cli = AlpacaDataClient(credential=AlpacaCredential("PKTEST1234", "secret", "test"), transport=_partial_transport)
    argv_base = [
        "--start", "2026-01-05T14:30:00Z",
        "--end", "2026-01-05T14:40:00Z",
        "--data-root", str(tmp_path / "runner_out"),
        "--partial-policy", "MARK",
        "--no-charts",
    ]
    assert runner.main(argv_base, client=cli, master=partial_master) == 1
    assert runner.main(argv_base + ["--allow-partial"], client=cli, master=partial_master) == 0


def test_p1h_calibration_honesty_proxy_benchmark_and_provenance(tmp_path: Path) -> None:
    """Uncalibrated saves record UNCALIBRATED, genuine temperature scaling calibrates on val, and proxy/prototype statuses are explicit."""
    art_path, bars_5m, bars_15m, bars_1h = _persist_verified_multi_instrument(tmp_path)
    t0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    snaps = build_point_in_time_features(
        bars_5m,
        candles_15m=bars_15m,
        candles_1h=bars_1h,
        unsafe_diagnostic_bypass=True,
        require_warmup_valid=True,
        require_all_features_valid=True,
    )[-24:]
    dirs = [1 if i % 3 == 0 else (-1 if i % 3 == 1 else 0) for i in range(len(snaps))]
    num_m = NumericalModel.fit(snaps, dirs)

    # Save WITHOUT calibration -> must record UNCALIBRATED (never falsely claim temperature_scaling!)
    unc_path, _, unc_cal = save_model_artifact(
        num_m.core,
        model_id="unc_num",
        model_version="1.0.0",
        role="NUMERICAL_MODEL",
        training_data_end_utc=t0 + timedelta(hours=2),
        trained_at_utc=t0 + timedelta(hours=2),
        available_at_utc=t0 + timedelta(hours=2),
        output_dir=str(tmp_path / "unc_arts"),
    )
    assert unc_cal.method == CALIBRATION_STATUS_UNCALIBRATED
    assert json.loads(Path(unc_path).read_text(encoding="utf-8"))["calibration_status"] == CALIBRATION_STATUS_UNCALIBRATED

    # Genuine temperature scaling on validation data -> records CALIBRATED + metrics
    val_X = [[float(v) for v in s.values] for s in snaps[-6:]]
    val_y = [{1: 0, -1: 1, 0: 2}[d] for d in dirs[-6:]]
    cal_core, cal_res = fit_temperature_scaling(
        num_m.core,
        val_X,
        val_y,
        fitted_on_dataset_id="multi_p0c_pilot",
        fitted_until_utc=t0 + timedelta(hours=2),
    )
    cal_path, _, cal_ref = save_model_artifact(
        cal_core,
        model_id="cal_num",
        model_version="1.0.0",
        role="NUMERICAL_MODEL",
        training_data_end_utc=t0 + timedelta(hours=2),
        trained_at_utc=t0 + timedelta(hours=2),
        available_at_utc=t0 + timedelta(hours=2),
        output_dir=str(tmp_path / "cal_arts"),
        calibration_result=cal_res,
    )
    assert cal_ref.method == "temperature_scaling"
    cal_doc = json.loads(Path(cal_path).read_text(encoding="utf-8"))
    assert cal_doc["calibration_status"] == CALIBRATION_STATUS_CALIBRATED
    assert cal_doc["calibration"]["val_nll_after"] <= cal_doc["calibration"]["val_nll_before"]

    # End-to-end report exposes honest SCANNER_V6_PROXY, regime weak-label, vision status & calibration
    cp = CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1.0"), slippage_bps=D("0.5"), spread_half_bps=D("0.5"))
    lcfg = LabelConfig(
        config_id="tb_p1h", config_version="1.0.0", method="TRIPLE_BARRIER",
        horizons_bars=(1,), take_profit_bps=D("40"), stop_loss_bps=D("35"), side="LONG", cost_profile=cp,
    )
    contract = ExecutionAssumptionContract(
        contract_version=LABEL_EXECUTION_CONTRACT_VERSION, label_config=lcfg,
        cost_profile=cp, cost_profile_sha256=compute_cost_profile_sha256(cp),
    )
    vcfg = ValidationProtocolConfig(
        protocol_version=VALIDATION_PROTOCOL_VERSION, split_strategy=SplitStrategy.WALK_FORWARD_EXPANDING,
        train_window=timedelta(hours=18), val_window=timedelta(minutes=45), test_window=timedelta(minutes=45),
        step_size=timedelta(minutes=45), embargo_delta=timedelta(minutes=10),
        min_train_samples=16, min_val_samples=4, min_test_samples=4, min_trades_for_eval=1,
        final_holdout_start_utc=datetime(2024, 1, 4, 19, 0, tzinfo=UTC),
    )
    thresholds = ModelAcceptanceThresholds(
        min_precision=D("0.5"), min_recall=D("0.5"), min_f1=D("0.5"),
        max_brier_score=D("0.5"), max_ece=D("0.5"), min_oos_positive_folds_ratio=D("0.5"),
        min_net_expectancy_r=D("0.1"), min_profit_factor=D("1.1"), max_drawdown_r=D("10.0"),
        min_regimes_profitable=1, min_trades=1,
    )
    p = make(long_kw())
    policy_art = DecisionPolicyArtifact(
        decision_policy_id=p.model.decision_policy_id, decision_policy_version=p.model.decision_policy_version,
        artifact_sha256=p.model.decision_policy_artifact_sha256, effective_from_utc=p.model.decision_policy_effective_from_utc,
    )
    rep = run_end_to_end_ml_research_pipeline(
        candles_5m=bars_5m, candles_15m=bars_15m, candles_1h=bars_1h,
        label_config=lcfg, execution_contract=contract, protocol_config=vcfg,
        thresholds=thresholds, policy_artifact=policy_art, dataset_id="multi_p0c_pilot",
        run_id="p1h-run", output_dir=str(tmp_path / "p1h_out"),
        holdout_ledger_path=str(tmp_path / "test_p1h_holdout_ledger.sqlite3"),
        isolated_test_ledger=True,
        validation_artifact=art_path,
    )
    assert rep.calibration_status == "CALIBRATED_TEMPERATURE_SCALING"
    assert rep.scanner_v6_benchmark_kind == SCANNER_V6_BENCHMARK_KIND
    assert rep.vision_model_status == VisionModel.INTEGRATION_STATUS
    assert rep.regime_labeling_method == RegimeModel.LABELING_KIND
    doc = json.loads(Path(rep.report_json_path).read_text(encoding="utf-8"))
    assert doc["benchmarks"]["scanner_v6"]["benchmark_kind"] == "SCANNER_V6_PROXY"
    assert doc["vision_model_status"] == "STANDALONE_PROTOTYPE_NOT_INTEGRATED"
    assert doc["regime_labeling_method"] == "HEURISTIC_DERIVED_WEAK_LABEL"
    assert callable(scanner_v6_proxy_benchmark)
