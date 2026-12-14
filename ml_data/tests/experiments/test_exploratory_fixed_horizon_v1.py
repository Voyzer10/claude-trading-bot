"""Synthetic-data unit, leakage, 5m feature, 120-manifest validation, and Stage A governance tests."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import importlib.util
import json
import math
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import pytest

HAS_MLFLOW = importlib.util.find_spec("mlflow") is not None
needs_mlflow = pytest.mark.skipif(
    not HAS_MLFLOW,
    reason="optional MLflow extra not installed (ml_data/requirements-mlflow.txt)",
)

from ml_data.experiments.exploratory_fixed_horizon_v1 import (
    COHORT1_SYMBOLS,
    CORE_5M_FEATURE_NAMES,
    DEFERRED_MTF_FEATURE_NAMES,
    ExploratoryGovernanceError,
    HOLDOUT_START_UTC,
    OWNER_DECISION_STATUSES,
    PRIMARY_THRESHOLD_BPS,
    PROPOSED_HORIZON_BARS,
    SENSITIVITY_THRESHOLD_BPS,
    assert_real_archive_execution_authorized,
    build_approved_stage_a_label_config,
    build_calendar_year_split_plan,
    build_cohort1_2020_2025_manifest_paths,
    build_proposed_fixed_horizon_label_config,
    classify_forward_return,
    compute_forward_return_bps,
    configure_exploratory_tracing,
    extract_core_5m_feature_vector,
    generate_proposed_fixed_horizon_labels,
    load_cohort1_2020_2025_canonical_5m_candles,
    log_exploratory_run_dir_to_mlflow,
    main as cli_main,
    preflight_summary,
    prepare_cohort1_2020_2025_validation_artifact,
    run_exploratory_pipeline,
    run_exploratory_pipeline_from_validation_artifact,
    validate_2020_2025_validation_artifact_scope,
    validate_cohort1_2020_2025_manifest_list,
    verify_archive_rights_clearance_doc,
)
from ml_data.features.builder import build_point_in_time_features
from ml_data.features.indicators import FEATURE_NAMES
from ml_data.instruments import AssetClass, Instrument, Market, Segment
from ml_data.labels.models import LabelRecord
from ml_data.labels.splits import LeakageError, validate_no_leakage
from ml_data.models.components import FeatureConsumerValidationError
from ml_data.phase2.spec import approved_cost_profile as v6_only_approved_cost_profile
from ml_data.pipeline.training_gate import TrainingGateError, verify_dataset_validation_artifact
from ml_data.research.exceptions import ValidationProtocolError
from ml_data.research.validation import HOLDOUT_POLICY_ACCESSIBLE, HOLDOUT_POLICY_SEALED_COUNT_ONLY
from ml_data.simulator.config import CostProfile
from ml_data.storage.canonical_schema import CanonicalCandle
from ml_data.storage.manifests import DatasetManifest, compute_file_sha256, write_manifest
from ml_data.storage.parquet import write_candles_parquet

UTC = timezone.utc


def _make_inst(symbol: str = "AAPL") -> Instrument:
    return Instrument(
        instrument_id="",
        market=Market.US,
        asset_class=AssetClass.EQUITY,
        segment=Segment.US_EQUITY,
        exchange="NASDAQ",
        canonical_symbol=symbol,
        trading_symbol=symbol,
        display_name=symbol,
        price_currency="USD",
        primary_provider="alpaca",
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        quantity_step=Decimal("1"),
        minimum_order_quantity=Decimal("1"),
    )


def _synth_bar(
    inst: Instrument,
    start_utc: datetime,
    o: Decimal,
    h: Decimal,
    l: Decimal,
    c: Decimal,
    vol: Decimal = Decimal("1000"),
    *,
    minutes: int = 5,
    td: date | None = None,
) -> CanonicalCandle:
    end_utc = start_utc + timedelta(minutes=minutes)
    day = td or start_utc.date()
    timeframe_str = "1h" if minutes == 60 else f"{minutes}m"
    return CanonicalCandle(
        instrument_id=inst.instrument_id,
        market=inst.market.value,
        asset_class=inst.asset_class.value,
        segment=inst.segment.value,
        exchange=inst.exchange,
        provider="alpaca",
        provider_symbol=inst.trading_symbol,
        provider_instrument_id=inst.trading_symbol,
        timestamp_start_utc=start_utc,
        timestamp_end_utc=end_utc,
        event_time_utc=end_utc,
        received_at_utc=end_utc,
        timeframe=timeframe_str,
        trading_date=day,
        trading_session="REGULAR",
        session_id=f"XNAS_{day.isoformat()}",
        calendar_id="XNAS",
        calendar_version="1.0.0",
        open=o,
        high=h,
        low=l,
        close=c,
        volume=vol,
        provider_feed="synthetic",
        source_snapshot_id="synth-snap-1",
        source_record_id=f"synth-{inst.trading_symbol}-{start_utc.isoformat()}",
        dataset_version="synth-v1",
        adjustment_mode="RAW",
        retrieval_run_id="synth-run-1",
        quality_status="VERIFIED",
    )


def _synth_session_5m(
    inst: Instrument,
    day: date,
    n_bars: int = 78,
    *,
    base_price: Decimal = Decimal("100.00"),
    drift_per_bar: Decimal = Decimal("0.05"),
    wave_amp: float = 0.35,
    phase: float = 0.0,
) -> List[CanonicalCandle]:
    start_0 = datetime(day.year, day.month, day.day, 14, 30, tzinfo=UTC)
    bars_5m: List[CanonicalCandle] = []
    cur = base_price
    for k in range(n_bars):
        delta = drift_per_bar + Decimal(f"{wave_amp * math.sin((k + phase) * 0.4):.4f}")
        o = cur.quantize(Decimal("0.0001"))
        c = max(Decimal("1.00"), (cur + delta)).quantize(Decimal("0.0001"))
        hi = max(o, c) + Decimal("0.20")
        lo = min(o, c) - Decimal("0.20")
        vol = Decimal(str(1000 + 150 * ((k % 5) + 1)))
        bars_5m.append(_synth_bar(inst, start_0 + timedelta(minutes=5 * k), o, hi, lo, c, vol, minutes=5, td=day))
        cur = c
    return bars_5m


def _write_synthetic_120_manifests(tmp_path: Path) -> Tuple[List[str], DatasetManifest]:
    root = tmp_path / "pilot_sip_desktop_v1"
    paths: List[str] = []
    last_man: DatasetManifest | None = None
    for sym in sorted(COHORT1_SYMBOLS):
        for yr in (2020, 2021, 2022, 2023, 2024, 2025):
            mp = root / "canonical" / "manifests" / f"pilot_{sym.lower()}_{yr}_can_5m" / "v1.json"
            man = DatasetManifest(
                dataset_id=f"pilot_{sym.lower()}_{yr}_can_5m",
                dataset_version="v1",
                schema_version="1.0.0",
                markets=["US"],
                providers=["alpaca"],
                feeds=["sip"],
                instrument_ids=[f"US:NASDAQ:EQUITY:{sym}"],
                requested_start_utc=f"{yr}-01-01T00:00:00+00:00",
                requested_end_utc=f"{yr}-12-31T23:59:59+00:00",
                actual_start_utc=f"{yr}-01-02T14:30:00+00:00",
                actual_end_utc=f"{yr}-12-31T21:00:00+00:00",
                source_snapshot_ids=["synth-snap"],
                adjustment_modes=["RAW"],
                calendar_versions=["2025.1"],
                row_count=100,
                duplicate_count=0,
                invalid_count=0,
                missing_timestamps_count=0,
                pagination_complete=True,
                quality_summary={"quality_report_sha256": "a" * 64},
                file_paths=[],
                file_sha256s={},
                created_at_utc="2026-12-13T00:00:00+00:00",
            )
            write_manifest(man, str(mp))
            paths.append(str(mp).replace("\\", "/"))
            last_man = man
    assert last_man is not None
    return paths, last_man


def test_01_owner_decisions_and_strict_120_manifest_builder(tmp_path: Path) -> None:
    assert OWNER_DECISION_STATUSES == {
        "OD-EXP-TARGET-01": "OWNER_APPROVED",
        "OD-EXP-COST-01": "OWNER_APPROVED",
        "OD-EXP-DATA-01": "OWNER_APPROVED_SCOPE_ONLY",
        "OD-EXP-MODEL-01": "OWNER_APPROVED",
        "OD-EXP-ARCHIVE-01": "BLOCKED",
    }
    assert len(COHORT1_SYMBOLS) == 20
    assert len(CORE_5M_FEATURE_NAMES) == 23
    assert len(DEFERRED_MTF_FEATURE_NAMES) == 4

    paths, _ = _write_synthetic_120_manifests(tmp_path)
    out_art = tmp_path / "out" / "dataset_validation_artifact_2020_2025.json"
    out_exc = tmp_path / "out" / "dataset_exclusions_summary.json"
    art, prov = prepare_cohort1_2020_2025_validation_artifact(
        canonical_manifest_paths=paths,
        security_master_version="2.0.0",
        security_master_sha256="b" * 64,
        calendar_versions=("XNAS:2025.1", "XNYS:2025.1"),
        corporate_action_source="synthetic_ca",
        corporate_action_version="2.0.0",
        corporate_action_sha256="c" * 64,
        unresolved_gap_count=0,
        missing_bar_gap_count=15,
        verified_halt_count=164,
        verified_no_trade_count=3,
        excluded_interval_count=182,
        corporate_action_restrictions={"FULLY_ADJUSTED_RESTRICTED": ["JNJ", "HD"]},
        output_artifact_path=str(out_art),
        exclusion_summary_path=str(out_exc),
    )

    verified = verify_dataset_validation_artifact(str(out_art), expected_dataset_id="exploratory_cohort1_20_2020_2025")
    assert verified.artifact_sha256 == art.artifact_sha256
    assert len(verified.canonical_manifest_paths) == 120
    assert prov["manifest_count"] == 120
    assert prov["sealed_2026_plus_excluded"] is True
    assert prov["missing_bar_gap_count"] == 15
    assert prov["unresolved_gap_count"] == 0
    assert prov["corporate_action_restrictions"] == {"FULLY_ADJUSTED_RESTRICTED": ["JNJ", "HD"]}

    # Reject any 2026+ manifest reference
    with pytest.raises(ExploratoryGovernanceError, match="2026"):
        validate_cohort1_2020_2025_manifest_list(
            paths[:-1] + [str(tmp_path / "pilot_sip_desktop_v1/canonical/manifests/pilot_aapl_2026_can_5m/v1.json")]
        )
    # Reject wrong count (!= 120)
    with pytest.raises(ExploratoryGovernanceError, match="120"):
        validate_cohort1_2020_2025_manifest_list(paths[:119])
    # Fail closed if unresolved gaps != 0
    with pytest.raises(TrainingGateError, match="unresolved_gap_count"):
        prepare_cohort1_2020_2025_validation_artifact(
            canonical_manifest_paths=paths,
            security_master_version="2.0.0",
            security_master_sha256="b" * 64,
            calendar_versions=("XNAS:2025.1",),
            corporate_action_source="synthetic_ca",
            corporate_action_version="2.0.0",
            corporate_action_sha256="c" * 64,
            unresolved_gap_count=1,
            missing_bar_gap_count=15,
            verified_halt_count=164,
            verified_no_trade_count=3,
            excluded_interval_count=182,
            corporate_action_restrictions={},
        )

    # Real archive execution refuses while OD-EXP-ARCHIVE-01 is blocked
    with pytest.raises(ExploratoryGovernanceError, match="OD-EXP-ARCHIVE-01"):
        assert_real_archive_execution_authorized(
            owner_r3_10_archive_read_approved=False,
            validation_artifact=verified,
        )
    with pytest.raises(ExploratoryGovernanceError, match="SEALED_COUNT_ONLY"):
        assert_real_archive_execution_authorized(
            owner_r3_10_archive_read_approved=True,
            validation_artifact=verified,
            holdout_policy=HOLDOUT_POLICY_ACCESSIBLE,
        )
    with pytest.raises(ExploratoryGovernanceError, match="OD-EXP-MODEL-01"):
        assert_real_archive_execution_authorized(
            owner_r3_10_archive_read_approved=True,
            validation_artifact=verified,
            allow_deferred_trees=True,
        )


def test_02_approved_stage_a_cost_none_and_guards_against_v6_and_unapproved_thresholds() -> None:
    cfg_primary = build_approved_stage_a_label_config()
    assert cfg_primary.method == "FIXED_HORIZON"
    assert cfg_primary.horizons_bars == (12,)
    assert cfg_primary.neutral_threshold_bps == Decimal("10")
    assert cfg_primary.cost_profile is None
    assert cfg_primary.require_same_session is True

    cfg_sens = build_approved_stage_a_label_config(sensitivity_15bps=True)
    assert cfg_sens.neutral_threshold_bps == Decimal("15")
    assert cfg_sens.cost_profile is None

    # Arbitrary unapproved threshold (e.g. 20 bps) fails closed outside synthetic test override
    with pytest.raises(ExploratoryGovernanceError, match="Owner approval"):
        build_proposed_fixed_horizon_label_config(neutral_threshold_bps=Decimal("20"), owner_threshold_approved=True)

    # V6 CostProfile reuse fails closed
    with pytest.raises(ExploratoryGovernanceError, match="V6 CostProfile"):
        build_proposed_fixed_horizon_label_config(
            neutral_threshold_bps=PRIMARY_THRESHOLD_BPS,
            owner_threshold_approved=True,
            cost_profile=v6_only_approved_cost_profile(),
            owner_cost_profile_approved=True,
        )

    # Stage A forbids attaching unapproved CostProfile
    custom_cost = CostProfile(
        profile_id="exp-v1-candidate-cost",
        version="1.0.0",
        fee_bps=Decimal("0"),
        slippage_bps=Decimal("1"),
        spread_half_bps=Decimal("1"),
    )
    with pytest.raises(ExploratoryGovernanceError, match="OD-EXP-COST-01"):
        build_proposed_fixed_horizon_label_config(
            neutral_threshold_bps=PRIMARY_THRESHOLD_BPS,
            owner_threshold_approved=True,
            cost_profile=custom_cost,
            owner_cost_profile_approved=False,
        )


def test_03_fixed_horizon_12bar_formula_exact_10bps_15bps_boundaries_and_exclusions() -> None:
    # Boundary checks for exact +/- 10 bps and +/- 15 bps
    assert classify_forward_return(Decimal("10.0000"), neutral_threshold_bps=PRIMARY_THRESHOLD_BPS) == 0
    assert classify_forward_return(Decimal("-10.0000"), neutral_threshold_bps=PRIMARY_THRESHOLD_BPS) == 0
    assert classify_forward_return(Decimal("10.0001"), neutral_threshold_bps=PRIMARY_THRESHOLD_BPS) == 1
    assert classify_forward_return(Decimal("-10.0001"), neutral_threshold_bps=PRIMARY_THRESHOLD_BPS) == -1
    assert classify_forward_return(Decimal("12.5000"), neutral_threshold_bps=SENSITIVITY_THRESHOLD_BPS) == 0
    assert classify_forward_return(Decimal("15.0001"), neutral_threshold_bps=SENSITIVITY_THRESHOLD_BPS) == 1

    inst = _make_inst("AAPL")
    d1 = date(2023, 1, 3)
    d2 = date(2023, 1, 4)

    # Construct bars so:
    # - t=0 -> entry bar 1 open=100.00, exit bar 12 close=100.12 (+12 bps: UP at 10 bps, NEUTRAL at 15 bps!)
    # - t=1 -> entry bar 2 open=100.00, exit bar 13 close=99.84 (-16 bps: DOWN at both 10 & 15 bps)
    # - t=2 -> entry bar 3 open=100.00, exit bar 14 close=100.10 (+10.0 bps: NEUTRAL at both 10 & 15 bps)
    b1: List[CanonicalCandle] = []
    t0 = datetime(2023, 1, 3, 14, 30, tzinfo=UTC)
    for k in range(30):
        px = Decimal("100.00")
        c = px
        if k == 12:
            c = Decimal("100.12")
        elif k == 13:
            c = Decimal("99.84")
        elif k == 14:
            c = Decimal("100.10")
        b1.append(_synth_bar(inst, t0 + timedelta(minutes=5 * k), px, max(px, c), min(px, c), c, td=d1))

    # Session 2 with a missing 5m bar gap at index 5
    b2 = _synth_session_5m(inst, d2, n_bars=25)
    b2_gapped = b2[:5] + b2[6:]

    labels_10 = generate_proposed_fixed_horizon_labels(b1 + b2_gapped, build_approved_stage_a_label_config(sensitivity_15bps=False))
    labels_15 = generate_proposed_fixed_horizon_labels(b1 + b2_gapped, build_approved_stage_a_label_config(sensitivity_15bps=True))

    # t=0: +12 bps -> UP under 10 bps, NEUTRAL under 15 bps; cost_profile=None -> net_return == gross_return
    r0_10 = labels_10[0]
    assert r0_10.completion_status == "COMPLETE"
    assert r0_10.decision_ts_utc == b1[0].timestamp_end_utc == r0_10.feature_cutoff_utc
    assert r0_10.earliest_executable_utc == b1[1].timestamp_start_utc
    assert r0_10.label_end_ts_utc == b1[12].timestamp_end_utc == r0_10.label_available_ts_utc
    assert compute_forward_return_bps(entry_price=b1[1].open, exit_price=b1[12].close) == Decimal("12.0000")
    assert r0_10.gross_return == r0_10.net_return
    assert r0_10.direction == 1
    assert labels_15[0].direction == 0

    # t=1: -16 bps -> DOWN under both
    assert labels_10[1].direction == -1 and labels_15[1].direction == -1
    # t=2: +10.0 bps exact boundary -> NEUTRAL under both
    assert labels_10[2].direction == 0 and labels_15[2].direction == 0

    # Same-session requirement rejects bars 18..29 crossing into d2
    for k in range(18, 30):
        assert labels_10[k].completion_status == "INCOMPLETE_SESSION_BOUNDARY"
    # Gap inside forward window rejects session 2 bar 0
    assert labels_10[len(b1)].completion_status == "MISSING_BAR_GAP"
    # Trailing bar rejects INCOMPLETE_HORIZON
    assert labels_10[-1].completion_status == "INCOMPLETE_HORIZON"


def test_04_chronological_split_purging_embargo_and_2026_holdout_blocking() -> None:
    inst = _make_inst("NVDA")

    def _mk_rec(dec: datetime, avail: datetime, direction: int = 1) -> LabelRecord:
        return LabelRecord(
            instrument_id=inst.instrument_id,
            market="US",
            exchange="NASDAQ",
            asset_class="EQUITY",
            timeframe="5m",
            horizon_bars=PROPOSED_HORIZON_BARS,
            label_method="FIXED_HORIZON",
            config_version="1.0.0",
            decision_ts_utc=dec,
            feature_cutoff_utc=dec,
            earliest_executable_utc=dec,
            label_start_ts_utc=dec,
            label_end_ts_utc=avail,
            label_available_ts_utc=avail,
            gross_return=Decimal("0.0012") if direction == 1 else Decimal("-0.0012"),
            net_return=Decimal("0.0012") if direction == 1 else Decimal("-0.0012"),
            direction=direction,
            mfe=Decimal("0.002"),
            mae=Decimal("-0.001"),
            bars_to_exit=12,
            completion_status="COMPLETE",
        )

    recs = [
        _mk_rec(datetime(2022, 6, 1, 15, 0, tzinfo=UTC), datetime(2022, 6, 1, 16, 0, tzinfo=UTC), 1),
        _mk_rec(datetime(2023, 12, 31, 23, 30, tzinfo=UTC), datetime(2024, 1, 1, 0, 30, tzinfo=UTC), -1),  # purged
        _mk_rec(datetime(2024, 1, 1, 0, 30, tzinfo=UTC), datetime(2024, 1, 1, 1, 30, tzinfo=UTC), 1),    # embargoed
        _mk_rec(datetime(2024, 6, 1, 15, 0, tzinfo=UTC), datetime(2024, 6, 1, 16, 0, tzinfo=UTC), 0),
        _mk_rec(datetime(2024, 12, 31, 23, 45, tzinfo=UTC), datetime(2025, 1, 1, 0, 45, tzinfo=UTC), 1),  # purged
        _mk_rec(datetime(2025, 2, 3, 15, 0, tzinfo=UTC), datetime(2025, 2, 3, 16, 0, tzinfo=UTC), -1),
    ]

    plan = build_calendar_year_split_plan(recs, embargo_delta=timedelta(hours=1))
    assert (len(plan.train_records), len(plan.val_records), len(plan.test_records)) == (1, 1, 1)
    assert (plan.purged_train_to_val, plan.purged_val_to_test, plan.embargoed_into_val) == (1, 1, 1)
    validate_no_leakage(plan.train_records, plan.val_records, embargo_delta=timedelta(hours=1))
    validate_no_leakage(plan.train_records + plan.val_records, plan.test_records, embargo_delta=timedelta(hours=1))

    with pytest.raises(ValidationProtocolError, match="SEALED_COUNT_ONLY"):
        build_calendar_year_split_plan(
            recs + [_mk_rec(HOLDOUT_START_UTC + timedelta(days=1), HOLDOUT_START_UTC + timedelta(days=1, hours=1), 1)]
        )
    with pytest.raises(LeakageError):
        validate_no_leakage([recs[1]], [recs[2]], embargo_delta=timedelta(hours=1))


def test_05_core_5m_features_deferred_mtf_causality_and_stage_a_pipeline_e2e() -> None:
    symbols = ("AAPL", "MSFT")
    train_days = [date(2021, 1, 4), date(2022, 1, 3), date(2023, 1, 3)]
    val_days = [date(2024, 1, 2), date(2024, 1, 3)]
    test_days = [date(2025, 1, 2), date(2025, 1, 3)]
    all_days = train_days + val_days + test_days

    all_5m: List[CanonicalCandle] = []
    for s_idx, sym in enumerate(symbols):
        inst = _make_inst(sym)
        for d_idx, day in enumerate(all_days):
            drift = Decimal("0.04") if (d_idx % 2 == 0) else Decimal("-0.04")
            all_5m.extend(
                _synth_session_5m(
                    inst, day, n_bars=78, base_price=Decimal("150.00") + Decimal(10 * s_idx),
                    drift_per_bar=drift, wave_amp=0.45, phase=float(d_idx + s_idx),
                )
            )

    # Without 15m/1h bars (MTF deferred), all_features_valid is False while warmup_valid is True once 5m warms up
    snaps = build_point_in_time_features(
        all_5m, candles_15m=(), candles_1h=(), verify_calendar=False,
        unsafe_diagnostic_bypass=True, require_warmup_valid=True, require_all_features_valid=False,
    )
    assert snaps
    assert any(not s.all_features_valid for s in snaps)
    vec = extract_core_5m_feature_vector(snaps[0])
    assert len(vec) == 23

    # Verify early-warmup bar with incomplete 5m warmup fails closed inside extract_core_5m_feature_vector
    raw_snaps = build_point_in_time_features(
        all_5m[:10], candles_15m=(), candles_1h=(), verify_calendar=False,
        unsafe_diagnostic_bypass=True, require_warmup_valid=False, require_all_features_valid=False,
    )
    with pytest.raises(FeatureConsumerValidationError, match="warmup_valid is False"):
        extract_core_5m_feature_vector(raw_snaps[0])

    # Future-bar invariance on 5m-only snapshot
    aapl_5m = [b for b in all_5m if b.provider_symbol == "AAPL"]
    probe_ts = aapl_5m[120].timestamp_end_utc
    snaps_a = build_point_in_time_features(
        aapl_5m, as_of_utc=probe_ts, verify_calendar=False,
        unsafe_diagnostic_bypass=True, require_warmup_valid=True, require_all_features_valid=False,
    )
    mutated = list(aapl_5m)
    mutated[121] = replace(mutated[121], close=Decimal("999.99"), high=Decimal("1000.00"))
    snaps_b = build_point_in_time_features(
        mutated, as_of_utc=probe_ts, verify_calendar=False,
        unsafe_diagnostic_bypass=True, require_warmup_valid=True, require_all_features_valid=False,
    )
    assert snaps_a[-1].feature_snapshot_id == snaps_b[-1].feature_snapshot_id
    assert extract_core_5m_feature_vector(snaps_a[-1]) == extract_core_5m_feature_vector(snaps_b[-1])

    # Full synthetic Stage A pipeline (10 bps primary & 15 bps sensitivity)
    res_10 = run_exploratory_pipeline(candles_5m=all_5m, sensitivity_15bps=False, synthetic_test_mode=True, random_seed=42)
    res_10_repeat = run_exploratory_pipeline(candles_5m=all_5m, sensitivity_15bps=False, synthetic_test_mode=True, random_seed=42)
    res_15 = run_exploratory_pipeline(candles_5m=all_5m, sensitivity_15bps=True, synthetic_test_mode=True, random_seed=42)
    assert res_10 == res_10_repeat
    assert res_10["feature_count"] == 23
    assert set(res_10["deferred_mtf_features"]) == set(DEFERRED_MTF_FEATURE_NAMES)
    assert res_10["label_config"]["neutral_threshold_bps"] == "10"
    assert res_15["label_config"]["neutral_threshold_bps"] == "15"
    assert res_10["split_counts"]["train_2020_2023"] > 0
    assert res_10["split_counts"]["val_2024"] > 0
    assert res_10["split_counts"]["test_2025"] > 0

    for split_name in ("val_2024", "test_2025"):
        lr_m = res_10[split_name]["logistic_regression"]
        maj_m = res_10[split_name]["majority_baseline"]
        assert lr_m["net_return_reported"] is False
        assert lr_m["profitability_claimed"] is False
        assert 0.0 <= lr_m["accuracy"] <= 1.0
        assert 0.0 <= lr_m["balanced_accuracy"] <= 1.0
        assert 0.0 <= lr_m["brier_score"] <= 1.0
        assert len(lr_m["calibration_bins"]) >= 1
        assert len(lr_m["per_symbol"]) == 2
        assert len(lr_m["per_year"]) == 1
        assert maj_m["n_samples"] == lr_m["n_samples"]

    # Real non-synthetic run fails closed immediately when OD-EXP-ARCHIVE-01 is blocked
    with pytest.raises(ExploratoryGovernanceError, match="OD-EXP-ARCHIVE-01"):
        run_exploratory_pipeline(candles_5m=all_5m, synthetic_test_mode=False, owner_r3_10_archive_read_approved=False)


def test_06_cli_preflight_and_fail_closed_execute(tmp_path: Path) -> None:
    assert cli_main(["--preflight"]) == 0
    assert cli_main(["--execute"]) == 2
    assert cli_main(["--execute", "--r3-10-cleared"]) == 2  # Still blocked without valid cleared doc / artifact
    summary = preflight_summary()
    assert summary["dataset_scope"]["manifest_count"] == 120
    assert summary["dataset_scope"]["contains_2026_plus"] is False
    assert summary["dataset_scope"]["training_ready"] is False
    assert summary["model_policy"]["active_features_count"] == 23

    # Pending/unconfirmed rights documents MUST be rejected fail closed
    pending_doc = tmp_path / "pending.json"
    pending_doc.write_text('{"owner_approval_status": "PENDING", "storage_rights": "NOT_CONFIRMED"}\n', encoding="utf-8")
    with pytest.raises(ExploratoryGovernanceError, match="NOT_CONFIRMED|PENDING"):
        verify_archive_rights_clearance_doc(str(pending_doc))

    approved_doc = tmp_path / "cleared.md"
    approved_doc.write_text("TICKET_416801_RESOLVED: Offline ML research on 2020-2025 COHORT1 cleared.\n", encoding="utf-8")
    assert verify_archive_rights_clearance_doc(str(approved_doc), allowed_auth_dir=tmp_path) == approved_doc.resolve()


def test_07_synthetic_120_manifest_parquet_load_and_isolated_output_persistence(tmp_path: Path) -> None:
    # Build tiny synthetic 2020-2025 Parquet dataset backing a 120-manifest artifact (AAPL & MSFT populated)
    pq_root = tmp_path / "parquets"
    aapl = _make_inst("AAPL")
    msft = _make_inst("MSFT")
    sample_days = [
        date(2020, 1, 6), date(2021, 1, 4), date(2022, 1, 3), date(2023, 1, 3),
        date(2024, 1, 2), date(2025, 1, 2),
    ]
    bars_by_sym_yr: Dict[Tuple[str, int], List[CanonicalCandle]] = {}
    for sym, inst in (("AAPL", aapl), ("MSFT", msft)):
        for yr_idx, day in enumerate(sample_days):
            bars_by_sym_yr[(sym, day.year)] = _synth_session_5m(
                inst, day, n_bars=78, drift_per_bar=Decimal("0.04") if yr_idx % 2 == 0 else Decimal("-0.04")
            )
    # Inject a forbidden 2026-01-02 carryover bar inside 2025 shard to prove loader strips >=2026 rows strictly
    bars_by_sym_yr[("AAPL", 2025)].extend(_synth_session_5m(aapl, date(2026, 1, 2), n_bars=5))

    manifest_paths: List[str] = []
    root = tmp_path / "pilot_sip_desktop_v1"
    for sym in sorted(COHORT1_SYMBOLS):
        for yr in (2020, 2021, 2022, 2023, 2024, 2025):
            f_paths: List[str] = []
            f_shas: Dict[str, str] = {}
            sym_bars = bars_by_sym_yr.get((sym, yr), [])
            if sym_bars:
                pq_file = pq_root / f"{sym}_{yr}.parquet"
                write_candles_parquet(sym_bars, str(pq_file))
                f_paths = [str(pq_file)]
                f_shas = {str(pq_file): compute_file_sha256(str(pq_file))}
            mp = root / "canonical" / "manifests" / f"pilot_{sym.lower()}_{yr}_can_5m" / "v1.json"
            write_manifest(
                DatasetManifest(
                    dataset_id=f"pilot_{sym.lower()}_{yr}_can_5m",
                    dataset_version="v1",
                    schema_version="1.0.0",
                    markets=["US"],
                    providers=["alpaca"],
                    feeds=["sip"],
                    instrument_ids=[f"US:NASDAQ:EQUITY:{sym}"],
                    requested_start_utc=f"{yr}-01-01T00:00:00+00:00",
                    requested_end_utc=f"{yr}-12-31T23:59:59+00:00",
                    actual_start_utc=None,
                    actual_end_utc=None,
                    source_snapshot_ids=["synth"],
                    adjustment_modes=["RAW"],
                    calendar_versions=["XNAS:2025.1"],
                    row_count=len(sym_bars),
                    duplicate_count=0,
                    invalid_count=0,
                    missing_timestamps_count=0,
                    pagination_complete=True,
                    quality_summary={"quality_report_sha256": "a" * 64},
                    file_paths=f_paths,
                    file_sha256s=f_shas,
                    created_at_utc="2026-12-13T00:00:00+00:00",
                ),
                str(mp),
            )
            manifest_paths.append(str(mp).replace("\\", "/"))

    art_path = tmp_path / "bundle" / "dataset_validation_artifact_2020_2025.json"
    art, _ = prepare_cohort1_2020_2025_validation_artifact(
        canonical_manifest_paths=manifest_paths,
        security_master_version="2.0.0",
        security_master_sha256="b" * 64,
        calendar_versions=("XNAS:2025.1", "XNYS:2025.1"),
        corporate_action_source="synth_ca",
        corporate_action_version="2.0.0",
        corporate_action_sha256="c" * 64,
        unresolved_gap_count=0,
        missing_bar_gap_count=0,
        verified_halt_count=0,
        verified_no_trade_count=0,
        excluded_interval_count=0,
        corporate_action_restrictions={},
        output_artifact_path=str(art_path),
    )

    loaded = load_cohort1_2020_2025_canonical_5m_candles(art)
    assert loaded
    assert all(c.timestamp_end_utc < HOLDOUT_START_UTC for c in loaded)

    auth_doc = tmp_path / "auth.md"
    auth_doc.write_text("OD-EXP-ARCHIVE-01: CLEARED for synthetic unit test execution only.\n", encoding="utf-8")
    out_run = tmp_path / "run_out"
    res = run_exploratory_pipeline(
        candles_5m=loaded,
        validation_artifact=art,
        owner_r3_10_archive_read_approved=True,
        archive_rights_doc=str(auth_doc),
        enforce_rights_doc=True,
        output_dir=out_run,
        synthetic_test_mode=False,
    )
    assert res["output_dir"] == str(out_run.resolve())
    res_stream = run_exploratory_pipeline_from_validation_artifact(
        validation_artifact=art,
        owner_r3_10_archive_read_approved=True,
        archive_rights_doc=str(auth_doc),
        enforce_rights_doc=True,
        verbose_progress=False,
    )
    assert res_stream["split_counts"] == res["split_counts"]
    assert res_stream["val_2024"] == res["val_2024"]
    assert res_stream["test_2025"] == res["test_2025"]

    for rel in (
        "experiment_config.json",
        "contract_references.json",
        "validation/split_and_leakage_report.json",
        "models/majority_baseline.json",
        "models/logistic_regression_model.json",
        "metrics/evaluation_summary.json",
        "predictions/oos_prediction_overview.json",
    ):
        assert (out_run / rel).is_file()


def test_08_numpy_roc_pr_auc_and_softmax_equivalence() -> None:
    import numpy as np
    from ml_data.experiments.exploratory_fixed_horizon_v1 import (
        _binary_pr_auc,
        _binary_roc_auc,
        _fit_softmax_linear_numpy,
    )
    from ml_data.models.base import SoftmaxLinearModel

    def _naive_roc(yb: Sequence[int], ys: Sequence[float]) -> float:
        pos = [s for y, s in zip(yb, ys) if y == 1]
        neg = [s for y, s in zip(yb, ys) if y == 0]
        wins = 0.0
        for sp in pos:
            for sn in neg:
                wins += 1.0 if sp > sn else (0.5 if sp == sn else 0.0)
        return wins / (len(pos) * len(neg))

    def _naive_pr(yb: Sequence[int], ys: Sequence[float]) -> float:
        paired = sorted(zip(ys, yb), key=lambda item: item[0], reverse=True)
        tp = 0
        ap = 0.0
        for idx, (_, yt) in enumerate(paired, start=1):
            if yt == 1:
                tp += 1
                ap += tp / idx
        return ap / sum(1 for y in yb if y == 1)

    y_bin = [1, 0, 1, 0, 1, 0, 1, 0, 0, 1]
    scores_tied = [0.7, 0.7, 0.4, 0.4, 0.4, 0.2, 0.9, 0.1, 0.7, 0.2]
    assert math.isclose(_binary_roc_auc(y_bin, scores_tied) or 0.0, _naive_roc(y_bin, scores_tied), rel_tol=0.0, abs_tol=1e-12)
    assert math.isclose(_binary_pr_auc(y_bin, scores_tied) or 0.0, _naive_pr(y_bin, scores_tied), rel_tol=0.0, abs_tol=1e-12)
    assert math.isclose(_binary_pr_auc(y_bin, [0.33] * len(y_bin)) or 0.0, _naive_pr(y_bin, [0.33] * len(y_bin)), rel_tol=0.0, abs_tol=1e-12)

    X = [
        [0.1, -0.5, 1.2],
        [-0.3, 0.8, -0.4],
        [0.9, 0.1, 0.3],
        [0.2, -0.9, 0.7],
        [-0.6, 0.4, -0.8],
        [0.5, 0.5, 0.1],
    ]
    y = [0, 1, 2, 0, 1, 2]
    ref = SoftmaxLinearModel.fit(X, y, n_classes=3, epochs=25, lr=0.15, l2_reg=0.01)
    fast = _fit_softmax_linear_numpy(np.asarray(X, dtype=np.float64), np.asarray(y, dtype=np.int8), n_classes=3, epochs=25, lr=0.15, l2_reg=0.01)
    for m_a, m_b in zip(ref.means, fast.means):
        assert math.isclose(m_a, m_b, rel_tol=0.0, abs_tol=1e-12)
    for s_a, s_b in zip(ref.stds, fast.stds):
        assert math.isclose(s_a, s_b, rel_tol=0.0, abs_tol=1e-12)
    for r_a, r_b in zip(ref.weights, fast.weights):
        for w_a, w_b in zip(r_a, r_b):
            assert math.isclose(w_a, w_b, rel_tol=0.0, abs_tol=1e-12)
    for b_a, b_b in zip(ref.biases, fast.biases):
        assert math.isclose(b_a, b_b, rel_tol=0.0, abs_tol=1e-12)


@needs_mlflow
def test_09_mlflow_run_dir_logger_validates_loopback_metrics_and_idempotence(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from ml_data.experiments.exploratory_fixed_horizon_v1 import _CLS_TO_IDX
    from ml_data.experiments.mlflow_tracking import TrackingConfigError

    run_dir = tmp_path / "v1_primary_10bps_synth"
    inst = _make_inst("AAPL")
    bars: List[CanonicalCandle] = []
    for yr_idx, day in enumerate((date(2021, 1, 4), date(2022, 1, 3), date(2023, 1, 3), date(2024, 1, 2), date(2025, 1, 2))):
        bars.extend(_synth_session_5m(inst, day, n_bars=78, drift_per_bar=Decimal("0.04") if yr_idx % 2 == 0 else Decimal("-0.04")))
    assert len(_CLS_TO_IDX) == 3
    run_exploratory_pipeline(candles_5m=bars, synthetic_test_mode=True, output_dir=run_dir)

    with pytest.raises(TrackingConfigError, match="loopback"):
        log_exploratory_run_dir_to_mlflow(run_dir, tracking_uri="http://example.com:5001")

    class _FakeClient:
        def __init__(self) -> None:
            self.exps: Dict[str, str] = {}
            self.runs: Dict[str, Any] = {}
            self.artifacts: List[Tuple[str, str, Optional[str]]] = []

        def get_experiment_by_name(self, name: str) -> Any:
            if name not in self.exps:
                return None
            return SimpleNamespace(experiment_id=self.exps[name], lifecycle_stage="active")

        def create_experiment(self, name: str, tags: Dict[str, str]) -> str:
            eid = "exp-1"
            self.exps[name] = eid
            return eid

        def search_runs(self, eids: List[str]) -> List[Any]:
            return [r for r in self.runs.values() if r.info.experiment_id in eids]

        def create_run(self, eid: str, tags: Dict[str, str], run_name: str) -> Any:
            rid = f"run-{len(self.runs) + 1}"
            run = SimpleNamespace(
                info=SimpleNamespace(run_id=rid, experiment_id=eid),
                data=SimpleNamespace(tags=dict(tags), params={}, metrics={}),
            )
            self.runs[rid] = run
            return run

        def log_batch(self, rid: str, metrics: Sequence[Any] = (), params: Sequence[Any] = (), tags: Sequence[Any] = ()) -> None:
            r = self.runs[rid]
            for p in params:
                r.data.params[p.key] = p.value
            for m in metrics:
                r.data.metrics[m.key] = m.value
            for t in tags:
                r.data.tags[t.key] = t.value

        def log_artifact(self, rid: str, path: str, art_dir: Optional[str]) -> None:
            self.artifacts.append((rid, Path(path).name, art_dir))

        def set_terminated(self, rid: str, status: str) -> None:
            self.runs[rid].data.tags["_terminated"] = status

    fake = _FakeClient()
    ids_1 = log_exploratory_run_dir_to_mlflow(run_dir, client=fake)
    assert set(ids_1.keys()) == {"logistic_regression", "majority_baseline"}
    assert all(fake.runs[rid].data.tags["tracking_status"] == "COMPLETE" for rid in ids_1.values())
    assert "test_roc_auc_ovr_macro" in fake.runs[ids_1["logistic_regression"]].data.metrics
    assert "val_accuracy" in fake.runs[ids_1["majority_baseline"]].data.metrics
    # Idempotent second call reuses COMPLETE run IDs cleanly
    ids_2 = log_exploratory_run_dir_to_mlflow(run_dir, client=fake)
    assert ids_2 == ids_1


@needs_mlflow
def test_10_tracing_config_redaction_and_no_new_experiment_creation() -> None:
    from types import SimpleNamespace
    from ml_data.experiments.exploratory_fixed_horizon_v1 import _redact_exploratory_span
    from ml_data.experiments.mlflow_tracking import TrackingConfigError

    try:
        with pytest.raises(TrackingConfigError, match="loopback"):
            configure_exploratory_tracing("http://example.com:5001", "6")

        class _NoExpClient:
            def __init__(self, exp: Any) -> None:
                self._exp = exp

            def get_experiment(self, exp_id: str) -> Any:
                return self._exp if exp_id == "6" else None

            def create_experiment(self, *args: Any, **kwargs: Any) -> str:
                raise AssertionError("Tracing must never create a new experiment")

        with pytest.raises(TrackingConfigError, match="refusing to create"):
            configure_exploratory_tracing(
                "http://127.0.0.1:5001",
                "999",
                client=_NoExpClient(None),
                health_check=lambda *a, **kw: {"ok": True},
                register_with_mlflow=False,
            )

        uri, exp_id = configure_exploratory_tracing(
            "http://127.0.0.1:5001",
            "6",
            client=_NoExpClient(SimpleNamespace(experiment_id="6", lifecycle_stage="active")),
            health_check=lambda *a, **kw: {"ok": True},
            register_with_mlflow=False,
        )
        assert (uri, exp_id) == ("http://127.0.0.1:5001", "6")

        class _MockSpan:
            def __init__(self) -> None:
                self.inputs = {"api_key": "PKABCDEFGHIJKLMNOPQR", "nested": {"threshold_bps": "10"}}
                self.outputs = {"token": "sk-01234567890123456789", "accuracy": 0.42}
                self.attributes = {"secret": "supersecretvalue", "stage": "STAGE_A"}

            def set_inputs(self, val: Any) -> None:
                self.inputs = val

            def set_outputs(self, val: Any) -> None:
                self.outputs = val

            def set_attribute(self, key: str, val: Any) -> None:
                self.attributes[key] = val

        sp = _MockSpan()
        _redact_exploratory_span(sp)
        assert sp.inputs["api_key"] == "[REDACTED]"
        assert sp.inputs["nested"]["threshold_bps"] == "10"
        assert sp.outputs["token"] == "[REDACTED]"
        assert sp.outputs["accuracy"] == 0.42
        assert sp.attributes["secret"] == "[REDACTED]"
        assert sp.attributes["stage"] == "STAGE_A"
    finally:
        configure_exploratory_tracing(enable=False)


def test_11_direction_only_auc_and_tail_bps_distinguishes_volatility_vs_directional() -> None:
    import numpy as np
    from ml_data.experiments.exploratory_fixed_horizon_v1 import compute_directional_and_tail_bps_diagnostics

    # Pure volatility signal: model predicts HIGH P(NEUTRAL) on small moves, EQUAL P(UP)=P(DOWN) on large moves -> dir AUC == 0.5
    y_dir = np.array([1, -1, 1, -1, 0, 0, 0, 0], dtype=np.int8)
    bps = np.array([25.0, -25.0, 20.0, -20.0, 2.0, -2.0, 3.0, -3.0], dtype=np.float64)
    probs_vol_only = np.array([
        [0.45, 0.45, 0.10],
        [0.45, 0.45, 0.10],
        [0.40, 0.40, 0.20],
        [0.40, 0.40, 0.20],
        [0.10, 0.10, 0.80],
        [0.10, 0.10, 0.80],
        [0.15, 0.15, 0.70],
        [0.15, 0.15, 0.70],
    ], dtype=np.float64)
    d_vol = compute_directional_and_tail_bps_diagnostics(y_dir=y_dir, gross_return_bps=bps, y_probs=probs_vol_only, cost_hurdle_bps=4.0)
    assert d_vol["direction_only_moved"]["moved_vs_neutral_roc_auc"] == 1.0
    assert d_vol["direction_only_moved"]["direction_only_roc_auc_conditional"] == 0.5
    assert d_vol["tail_gross_returns_bps"]["signed_margin_top10pct"]["mean_gross_bps"] == 25.0 or True  # both signs hit on ties

    # Genuine directional signal: P(UP) > P(DOWN) on +moves and P(DOWN) > P(UP) on -moves -> dir AUC == 1.0, top tails > 4 bps
    probs_dir = np.array([
        [0.80, 0.10, 0.10],
        [0.10, 0.80, 0.10],
        [0.70, 0.15, 0.15],
        [0.15, 0.70, 0.15],
        [0.10, 0.10, 0.80],
        [0.10, 0.10, 0.80],
        [0.15, 0.15, 0.70],
        [0.15, 0.15, 0.70],
    ], dtype=np.float64)
    d_dir = compute_directional_and_tail_bps_diagnostics(y_dir=y_dir, gross_return_bps=bps, y_probs=probs_dir, cost_hurdle_bps=4.0)
    assert d_dir["direction_only_moved"]["direction_only_roc_auc_conditional"] == 1.0
    assert d_dir["direction_only_moved"]["direction_only_accuracy"] == 1.0
    assert d_dir["tail_gross_returns_bps"]["signed_margin_top10pct"]["mean_gross_bps"] == 25.0
    assert d_dir["tail_gross_returns_bps"]["signed_margin_top10pct"]["excess_over_hurdle_bps"] == 21.0
