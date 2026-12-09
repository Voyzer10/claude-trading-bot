"""Regression tests for P0-02 (Label event_outcome Parquet persistence) and P0-04/P1-02 (SEALED_COUNT_ONLY & embargo)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import List

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ml_data.labels import (
    LABEL_ARROW_SCHEMA,
    LabelConfig,
    LabelEngine,
    LabelRecord,
    LeakageError,
    purged_embargo_split,
    read_labels_parquet,
    validate_no_leakage,
    write_labels_parquet,
)
from ml_data.labels.storage import ALLOWED_EVENT_OUTCOMES, LabelStorageSchemaError, inspect_label_parquet_schema
from ml_data.models.pipeline_e2e import _extract_outcome_training_set
from ml_data.research.exceptions import ValidationProtocolError
from ml_data.research.validation import (
    DIRECTION_CLASSES,
    HOLDOUT_POLICY_ACCESSIBLE,
    HOLDOUT_POLICY_SEALED_COUNT_ONLY,
    HoldoutEvaluationLedger,
    ModelAcceptanceThresholds,
    PredictionOutcomeSample,
    SplitStrategy,
    ValidationProtocolConfig,
    VALIDATION_PROTOCOL_VERSION,
    _hash_records,
    bind_holdout_samples_to_plan,
    build_walk_forward_folds,
)
from ml_data.storage.canonical_schema import CanonicalCandle

UTC = timezone.utc


def _candle(iid: str, start: datetime, o: str, h: str, l: str, c: str) -> CanonicalCandle:
    end = start + timedelta(minutes=5)
    return CanonicalCandle(
        instrument_id=iid,
        market="US",
        asset_class="EQUITY",
        segment="US_EQUITY",
        exchange="XNAS",
        provider="alpaca",
        provider_symbol=iid.split(":")[-1],
        provider_instrument_id=iid.split(":")[-1],
        timestamp_start_utc=start,
        timestamp_end_utc=end,
        event_time_utc=end,
        received_at_utc=end,
        timeframe="5m",
        trading_date=start.date(),
        trading_session="REGULAR",
        session_id=f"XNAS_{start.date().isoformat()}",
        calendar_id="XNAS",
        calendar_version="2026.1",
        open=D(o),
        high=D(h),
        low=D(l),
        close=D(c),
        volume=D("1000"),
        provider_feed="synthetic",
        source_snapshot_id="snap-1",
        source_record_id=f"rec-{iid}-{start.isoformat()}",
        dataset_version="v1",
        adjustment_mode="RAW",
        retrieval_run_id="run-1",
        quality_status="VERIFIED",
    )


def _lbl(
    iid: str,
    dec: datetime,
    *,
    avail: datetime | None = None,
    horizon: int = 1,
    event_outcome: str | None = "TARGET_FIRST",
    status: str = "COMPLETE",
    net_ret: D | None = D("0.01"),
) -> LabelRecord:
    av = avail if avail is not None else dec + timedelta(minutes=5 * horizon)
    return LabelRecord(
        instrument_id=iid,
        market="US",
        exchange="XNAS",
        asset_class="EQUITY",
        timeframe="5m",
        horizon_bars=horizon,
        label_method="TRIPLE_BARRIER" if event_outcome in ("TARGET_FIRST", "STOP_FIRST", "AMBIGUOUS_BARRIER") else "FIXED_HORIZON",
        config_version="1.0.0",
        decision_ts_utc=dec,
        feature_cutoff_utc=dec,
        earliest_executable_utc=dec,
        label_start_ts_utc=dec,
        label_end_ts_utc=av,
        label_available_ts_utc=av,
        gross_return=net_ret,
        net_return=net_ret,
        direction=1 if (net_ret or D(0)) > 0 else (-1 if (net_ret or D(0)) < 0 else 0),
        mfe=D("0.02"),
        mae=D("-0.01"),
        bars_to_exit=horizon,
        completion_status=status,
        dataset_id="ds-test",
        dataset_version="1.0.0",
        manifest_sha256="a" * 64,
        spec_version_id=1,
        quality_flags=("q1",),
        event_outcome=event_outcome,
    )


# ============================================================================== P0-02 Label Parquet Tests


def test_p0_02_event_outcome_roundtrip_all_valid_and_nullable_categories(tmp_path: Path) -> None:
    t0 = datetime(2025, 1, 6, 14, 35, tzinfo=UTC)
    records = [
        _lbl("US:EQUITY:XNAS:MSFT", t0 + timedelta(minutes=15), event_outcome="STOP_FIRST", net_ret=D("-0.02")),
        _lbl("US:EQUITY:XNAS:AAPL", t0, event_outcome="TARGET_FIRST", net_ret=D("0.03")),
        _lbl("US:EQUITY:XNAS:AAPL", t0 + timedelta(minutes=5), event_outcome="HORIZON_EXIT", net_ret=D("0.005")),
        _lbl("US:EQUITY:XNAS:AAPL", t0 + timedelta(minutes=10), event_outcome="AMBIGUOUS_BARRIER", status="AMBIGUOUS_BARRIER", net_ret=D("-0.03")),
        # Pending / incomplete nullable record preserves event_outcome=None strictly
        LabelRecord(
            instrument_id="US:EQUITY:XNAS:AAPL",
            market="US",
            exchange="XNAS",
            asset_class="EQUITY",
            timeframe="5m",
            horizon_bars=2,
            label_method="FIXED_HORIZON",
            config_version="1.0.0",
            decision_ts_utc=t0 + timedelta(minutes=20),
            feature_cutoff_utc=t0 + timedelta(minutes=20),
            earliest_executable_utc=None,
            label_start_ts_utc=None,
            label_end_ts_utc=None,
            label_available_ts_utc=None,
            gross_return=None,
            net_return=None,
            direction=None,
            mfe=None,
            mae=None,
            bars_to_exit=None,
            completion_status="INCOMPLETE_HORIZON",
            event_outcome=None,
        ),
    ]
    assert "event_outcome" in LABEL_ARROW_SCHEMA.names
    pq_path = str(tmp_path / "labels_v2.parquet")
    digest = write_labels_parquet(records, pq_path)
    assert len(digest) == 64

    info = inspect_label_parquet_schema(pq_path)
    assert info["has_event_outcome"] is True
    assert info["schema_version"] == "2.0.0"

    loaded = read_labels_parquet(pq_path)
    assert len(loaded) == len(records)
    # Preserves deterministic sort by (instrument_id, decision_ts_utc, horizon_bars)
    expected_ordered = sorted(records, key=lambda x: (x.instrument_id, x.decision_ts_utc, x.horizon_bars))
    assert [r.event_outcome for r in loaded] == [r.event_outcome for r in expected_ordered]
    assert [r.instrument_id for r in loaded] == [r.instrument_id for r in expected_ordered]
    assert [r.decision_ts_utc for r in loaded] == [r.decision_ts_utc for r in expected_ordered]
    pending = next(r for r in loaded if r.completion_status == "INCOMPLETE_HORIZON")
    assert pending.event_outcome is None
    # Hash compatibility with ml_data.research.validation._hash_records
    assert _hash_records(loaded) == _hash_records(expected_ordered)


def test_p0_02_legacy_schema_detection_and_fail_closed_policy(tmp_path: Path) -> None:
    t0 = datetime(2025, 1, 6, 14, 35, tzinfo=UTC)
    r = _lbl("US:EQUITY:XNAS:AAPL", t0, event_outcome="TARGET_FIRST", net_ret=D("0.02"))
    modern_path = str(tmp_path / "modern.parquet")
    write_labels_parquet([r], modern_path)

    # Create a legacy Parquet file lacking 'event_outcome' column
    legacy_table = pq.read_table(modern_path).drop(["event_outcome"])
    legacy_path = str(tmp_path / "legacy.parquet")
    pq.write_table(legacy_table, legacy_path)

    info = inspect_label_parquet_schema(legacy_path)
    assert info["has_event_outcome"] is False
    assert "legacy" in info["schema_version"]

    # Default read fails closed on legacy schema
    with pytest.raises(LabelStorageSchemaError, match="missing 'event_outcome'"):
        read_labels_parquet(legacy_path)

    # Explicit legacy opt-in restores event_outcome=None (never fabricated from net_return or completion_status!)
    loaded_legacy = read_labels_parquet(legacy_path, allow_legacy_schema=True)
    assert len(loaded_legacy) == 1
    assert loaded_legacy[0].event_outcome is None
    assert loaded_legacy[0].net_return == D("0.02")


def test_p0_02_invalid_event_outcome_rejected_on_write_and_read(tmp_path: Path) -> None:
    t0 = datetime(2025, 1, 6, 14, 35, tzinfo=UTC)
    bad = _lbl("US:EQUITY:XNAS:AAPL", t0, event_outcome="INVENTED_OUTCOME")
    with pytest.raises(LabelStorageSchemaError, match="Invalid LabelRecord.event_outcome"):
        write_labels_parquet([bad], str(tmp_path / "bad.parquet"))

    good = _lbl("US:EQUITY:XNAS:AAPL", t0, event_outcome="TARGET_FIRST")
    pq_path = str(tmp_path / "tampered.parquet")
    write_labels_parquet([good], pq_path)
    tbl = pq.read_table(pq_path)
    idx = tbl.schema.get_field_index("event_outcome")
    tampered = tbl.set_column(idx, "event_outcome", pa.array(["UNKNOWN_GARBAGE"], type=pa.string()))
    pq.write_table(tampered, pq_path)

    with pytest.raises(LabelStorageSchemaError, match="Invalid LabelRecord.event_outcome"):
        read_labels_parquet(pq_path)


def test_p0_02_e2e_label_engine_to_parquet_to_outcome_extractor(tmp_path: Path) -> None:
    t0 = datetime(2025, 1, 6, 14, 30, tzinfo=UTC)
    iid = "US:EQUITY:XNAS:AAPL"
    bars = [
        _candle(iid, t0, "100", "100.1", "99.9", "100"),
        _candle(iid, t0 + timedelta(minutes=5), "100", "102", "99.8", "101.5"),   # hits +1% TP
        _candle(iid, t0 + timedelta(minutes=10), "101", "101.1", "98", "98.5"),   # hits -1% SL
        _candle(iid, t0 + timedelta(minutes=15), "99", "99.2", "98.9", "99.1"),   # horizon exit
        _candle(iid, t0 + timedelta(minutes=20), "99.1", "99.2", "99.0", "99.15"),
    ]
    cfg = LabelConfig(
        config_id="tb_rt",
        config_version="1.0.0",
        method="TRIPLE_BARRIER",
        horizons_bars=(2,),
        take_profit_bps=D("100"),
        stop_loss_bps=D("100"),
    )
    labels = LabelEngine(config=cfg).generate(bars)
    pq_path = str(tmp_path / "engine_labels.parquet")
    write_labels_parquet(labels, pq_path)
    reloaded = read_labels_parquet(pq_path)
    complete = [r for r in reloaded if r.completion_status in ("COMPLETE", "AMBIGUOUS_BARRIER")]
    assert len(complete) >= 2
    assert all(r.event_outcome in ALLOWED_EVENT_OUTCOMES for r in complete)

    # Compatible with pipeline_e2e outcome extractor & validation._hash_records (idempotent across Parquet quantization)
    fake_snaps = {(r.instrument_id, r.decision_ts_utc): type("S", (), {"values": (D("0.1"),)})() for r in complete}
    _, outs, _, _ = _extract_outcome_training_set(complete, fake_snaps)  # type: ignore[arg-type]
    assert set(outs).issubset({0, 1, 2})
    expected_sorted = sorted(labels, key=lambda x: (x.instrument_id, x.decision_ts_utc, x.horizon_bars))
    assert [r.event_outcome for r in reloaded] == [r.event_outcome for r in expected_sorted]
    pq_path_2 = str(tmp_path / "engine_labels_recheck.parquet")
    write_labels_parquet(reloaded, pq_path_2)
    assert _hash_records(read_labels_parquet(pq_path_2)) == _hash_records(reloaded)


# ============================================================================== P0-04 & P1-02 Validation & Leakage Tests


def test_p0_04_sealed_count_only_builds_folds_and_blocks_holdout_evaluation(tmp_path: Path) -> None:
    t0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    holdout_start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    dev_recs: List[LabelRecord] = [
        _lbl("US:EQUITY:XNAS:AAPL", t0 + timedelta(days=3 * i), event_outcome="HORIZON_EXIT")
        for i in range(180)  # covers ~540 days inside 2024-2025 strictly before 2026-01-01
    ]
    cfg = ValidationProtocolConfig(
        protocol_version=VALIDATION_PROTOCOL_VERSION,
        split_strategy=SplitStrategy.WALK_FORWARD_EXPANDING,
        train_window=timedelta(days=200),
        val_window=timedelta(days=60),
        test_window=timedelta(days=60),
        step_size=timedelta(days=60),
        embargo_delta=timedelta(days=1),
        min_train_samples=10,
        min_val_samples=5,
        min_test_samples=5,
        min_trades_for_eval=1,
        final_holdout_start_utc=holdout_start,
        holdout_policy=HOLDOUT_POLICY_SEALED_COUNT_ONLY,
    )

    # 1. Non-zero sealed count without loading sealed records
    plan = build_walk_forward_folds(dev_recs, cfg, sealed_holdout_count=631)
    assert len(plan.folds) >= 1
    assert plan.final_holdout_records == ()
    assert plan.holdout_policy == HOLDOUT_POLICY_SEALED_COUNT_ONLY
    assert plan.sealed_holdout_count == 631

    # 2. Zero accessible / zero sealed count permitted cleanly when explicitly 0
    plan_zero = build_walk_forward_folds(dev_recs, cfg, sealed_holdout_count=0)
    assert plan_zero.sealed_holdout_count == 0
    assert plan_zero.plan_sha256 != plan.plan_sha256  # count bound into split-plan digest

    # 3. Actual holdout evaluation MUST stay blocked/unavailable under SEALED_COUNT_ONLY
    with pytest.raises(ValidationProtocolError, match="unavailable under SEALED_COUNT_ONLY"):
        bind_holdout_samples_to_plan([], plan)
    with pytest.raises(ValidationProtocolError, match="unavailable under SEALED_COUNT_ONLY"):
        bind_holdout_samples_to_plan([], plan_zero)

    # HoldoutEvaluationLedger must also refuse sealed plan evaluation
    ledger = HoldoutEvaluationLedger(tmp_path / "holdout.sqlite3")
    with pytest.raises(ValidationProtocolError, match="SEALED_COUNT_ONLY"):
        ledger.evaluate_once(
            plan=plan,
            holdout_samples=[],
            thresholds=ModelAcceptanceThresholds(
                D("0.5"), D("0.5"), D("0.5"), D("0.5"), D("0.5"),
                D("0.5"), D("0.01"), D("1.0"), D("10"), 1, 1,
            ),
            leakage_audit=None,  # type: ignore[arg-type]
            protocol_config=cfg,
            candidate_model_id="m",
            candidate_version="1",
            candidate_artifact_sha256="a" * 64,
            base_model_version="0",
        )


def test_p0_04_invalid_holdout_metadata_and_sealed_leak_rejected() -> None:
    t0 = datetime(2025, 1, 6, 14, 30, tzinfo=UTC)
    holdout_start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

    with pytest.raises(ValidationProtocolError, match="holdout_policy"):
        ValidationProtocolConfig(
            VALIDATION_PROTOCOL_VERSION,
            SplitStrategy.WALK_FORWARD_EXPANDING,
            timedelta(days=100), timedelta(days=30), timedelta(days=30), timedelta(days=30),
            timedelta(days=1), 1, 1, 1, 1, holdout_start,
            holdout_policy="UNKNOWN_POLICY",
        )

    cfg_sealed = ValidationProtocolConfig(
        VALIDATION_PROTOCOL_VERSION,
        SplitStrategy.WALK_FORWARD_EXPANDING,
        timedelta(days=100), timedelta(days=30), timedelta(days=30), timedelta(days=30),
        timedelta(days=1), 1, 1, 1, 1, holdout_start,
        holdout_policy=HOLDOUT_POLICY_SEALED_COUNT_ONLY,
    )
    dev_recs = [_lbl("US:EQUITY:XNAS:AAPL", t0 + timedelta(days=3 * i)) for i in range(70)]

    # Missing or negative sealed_holdout_count fails closed
    with pytest.raises(ValidationProtocolError, match="sealed_holdout_count"):
        build_walk_forward_folds(dev_recs, cfg_sealed, sealed_holdout_count=None)
    with pytest.raises(ValidationProtocolError, match="sealed_holdout_count"):
        build_walk_forward_folds(dev_recs, cfg_sealed, sealed_holdout_count=-1)

    # Accessible >= 2026 record slipped into SEALED_COUNT_ONLY fails closed
    leaked = dev_recs + [_lbl("US:EQUITY:XNAS:AAPL", holdout_start + timedelta(days=1))]
    with pytest.raises(ValidationProtocolError, match="SEALED_COUNT_ONLY forbids"):
        build_walk_forward_folds(leaked, cfg_sealed, sealed_holdout_count=1)

    # Accessible holdout mode still rejects empty holdout records & preserves standard behavior
    cfg_acc = ValidationProtocolConfig(
        VALIDATION_PROTOCOL_VERSION,
        SplitStrategy.WALK_FORWARD_EXPANDING,
        timedelta(days=100), timedelta(days=30), timedelta(days=30), timedelta(days=30),
        timedelta(days=1), 1, 1, 1, 1, holdout_start,
        holdout_policy=HOLDOUT_POLICY_ACCESSIBLE,
    )
    with pytest.raises(ValidationProtocolError, match="Final holdout partition"):
        build_walk_forward_folds(dev_recs, cfg_acc)


def test_p1_02_validate_no_leakage_interval_endpoints_horizon_and_utc() -> None:
    t0 = datetime(2025, 1, 6, 14, 30, tzinfo=UTC)
    # Test window decisions: [t0+30m, t0+60m], horizon 20m -> test_max = t0+80m; embargo = 15m -> protected end = t0+95m
    test_recs = [
        _lbl("US:EQUITY:XNAS:AAPL", t0 + timedelta(minutes=30), avail=t0 + timedelta(minutes=50)),
        _lbl("US:EQUITY:XNAS:AAPL", t0 + timedelta(minutes=60), avail=t0 + timedelta(minutes=80)),
    ]
    embargo = timedelta(minutes=15)

    # 1. Exact endpoint [test_min] and interior [test_min, test_end] and unresolved horizon (test_end, test_max]
    for bad_min in (30, 45, 60, 65, 80, 95):
        tr = [_lbl("US:EQUITY:XNAS:AAPL", t0 + timedelta(minutes=bad_min), avail=t0 + timedelta(minutes=bad_min + 5))]
        with pytest.raises(LeakageError, match="protected test/embargo interval"):
            validate_no_leakage(tr, test_recs, embargo_delta=embargo)

    # 2. Pre-test record whose label availability touches or crosses test_min -> LeakageError
    overlap_pre = [_lbl("US:EQUITY:XNAS:AAPL", t0 + timedelta(minutes=15), avail=t0 + timedelta(minutes=30))]
    with pytest.raises(LeakageError, match="overlaps test window"):
        validate_no_leakage(overlap_pre, test_recs, embargo_delta=embargo)

    # 3. Records strictly outside protected bounds -> PASS (pre-test resolved before 30m, post-test strictly > 95m)
    safe_train = [
        _lbl("US:EQUITY:XNAS:AAPL", t0, avail=t0 + timedelta(minutes=29)),
        _lbl("US:EQUITY:XNAS:AAPL", t0 + timedelta(minutes=96), avail=t0 + timedelta(minutes=110)),
    ]
    validate_no_leakage(safe_train, test_recs, embargo_delta=embargo)

    # 4. Explicit test_end_utc extension (e.g. test window ends at t0+70m even if last sample at t0+60m)
    # With avail=80m and test_end=70m, max(70,80)=80; with test_end=90m -> protected = 105m
    tr_90 = [_lbl("US:EQUITY:XNAS:AAPL", t0 + timedelta(minutes=100), avail=t0 + timedelta(minutes=110))]
    with pytest.raises(LeakageError, match="protected test/embargo interval"):
        validate_no_leakage(tr_90, test_recs, embargo_delta=embargo, test_end_utc=t0 + timedelta(minutes=90))

    # 5. Non-UTC offset converted accurately; naive datetime & malformed intervals rejected
    est = timezone(timedelta(hours=-5))
    safe_est = [_lbl("US:EQUITY:XNAS:AAPL", (t0 + timedelta(minutes=96)).astimezone(est), avail=(t0 + timedelta(minutes=110)).astimezone(est))]
    validate_no_leakage(safe_est, test_recs, embargo_delta=embargo)

    naive_rec = _lbl("US:EQUITY:XNAS:AAPL", datetime(2025, 1, 6, 14, 30), avail=datetime(2025, 1, 6, 14, 35))
    with pytest.raises(LeakageError, match="timezone-aware"):
        validate_no_leakage([naive_rec], test_recs)

    bad_exec = LabelRecord(**{**safe_train[0].__dict__, "earliest_executable_utc": safe_train[0].decision_ts_utc - timedelta(seconds=1)})
    with pytest.raises(LeakageError, match="precedes decision_ts"):
        validate_no_leakage([bad_exec], [])

    with pytest.raises(LeakageError, match="embargo_delta must be >= 0"):
        validate_no_leakage(safe_train, test_recs, embargo_delta=timedelta(seconds=-1))
