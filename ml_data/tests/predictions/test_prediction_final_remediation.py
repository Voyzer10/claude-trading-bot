"""Phase 0 Step 3 Final Remediation tests: freshness, Step 1/2 provenance, calendars, futures scope, and labels."""
from __future__ import annotations

import dataclasses
import json
import struct
import zlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from ml_data.calendars.crypto import CryptoCalendarAdapter
from ml_data.calendars.india import IndiaNSECalendarAdapter
from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.calendars.us_futures import USFuturesCalendarAdapter
from ml_data.charts import (
    ChartSpec,
    RendererInfo,
    build_chart_snapshot_manifest,
    build_data_snapshot,
    compute_font_fingerprint,
)
from ml_data.instruments import (
    AssetClass,
    ContractType,
    Instrument,
    InstrumentRegistry,
    MarginType,
    Market,
    OptionRight,
    Segment,
    SettlementType,
)
from ml_data.instruments.identity import compute_spec_hash
from ml_data.instruments.schemas import InstrumentSpecVersion
from ml_data.labels.config import LabelConfig
from ml_data.predictions import (
    AuthoritativeSnapshotStore,
    CheckResult,
    DataQualityCode,
    Direction,
    HorizonSpec,
    LabelDefinitionArtifact,
    LimitCheck,
    LimitEvidenceRule,
    LimitKind,
    MAX_LIMIT_EVIDENCE_AGE_CEILINGS,
    Prediction,
    PredictionContractError,
    PredictionStateRecord,
    ResolvedChartSnapshot,
    ResolvedDataSnapshot,
    ResolvedLimitEvidence,
    RiskAssessment,
    RiskAssessmentContractError,
    RiskEvidencePolicy,
    RiskLevels,
    RiskRejectionCode,
    RiskStatus,
    SessionKind,
    SessionVerification,
    StaticImageBytesResolver,
    StaticInstrumentResolver,
    StaticLabelDefinitionResolver,
    StaticRiskEvidenceResolver,
    StaticRiskPolicyResolver,
    TrustedRiskPolicy,
    UsageClass,
    ValidationFailureCode,
    VerificationStatus,
    assess_prediction,
    is_execution_eligible,
    verify_calendar_selection,
    verify_currency_binding,
    verify_instrument_specification,
    verify_label_definition,
    verify_risk_assessment,
    verify_snapshot_provenance,
)
from ml_data.predictions.risk_assessment import verify_session_with_calendar
from ml_data.simulator.config import CostProfile
from ml_data.storage import CanonicalCandle, DatasetManifest
from ml_data.tests.fixtures import build_all_fixtures, build_supporting_underlyings

from .test_prediction_contract import (
    AAPL,
    BTC_PERP,
    CAL,
    CRYPTO_CAL,
    DEC,
    EV_KW,
    EV_TS,
    EVIDENCE,
    FIXTURES,
    HARD,
    LABELS,
    MODEL,
    NIFTY_FUT,
    POLICIES,
    REAL_DS_IDS,
    REGISTRY,
    SNAPSHOTS,
    SPEC_RECORDED_AT,
    SPECS,
    TRUSTED_POLICY,
    XNSE,
    XNYS,
    assess,
    build_artifact_resolver_for,
    costs,
    dprobs,
    entry,
    inputs,
    long_kw,
    make,
    oprobs,
    spec_inputs,
    state_at,
    us_horizon,
)
from .test_prediction_remediation import (
    D_IN,
    ES_FUT,
    IST_CLOSE,
    IST_OPEN,
    crypto_horizon,
    nifty_kw,
    perp_kw,
    rehash_assessment,
)

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
CT = ZoneInfo("America/Chicago")
V, DQ, R = ValidationFailureCode, DataQualityCode, RiskRejectionCode
T10 = DEC + timedelta(seconds=10)
FONT_FP = compute_font_fingerprint({"DejaVuSans.ttf": "b" * 64})
# Live-registry fixture: instruments are registered at a fixed instant (injected clock), strictly before DEC_LIVE, so the
# tests never depend on the wall clock (a registry stamped with now() fails once the real time passes DEC_LIVE).
LIVE_REGISTERED_AT = datetime(2026, 12, 1, 15, 0, 0, tzinfo=UTC)
DEC_LIVE = datetime(2026, 12, 1, 15, 0, 2, tzinfo=UTC)  # after live InstrumentRegistry registration timestamp


def _code(exc) -> str:
    return exc.value.code


def _png_bytes(width: int = 1280, height: int = 720) -> bytes:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\x10" * (width * 3) for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"sRGB", b"\x00")
        + chunk(b"IDAT", zlib.compress(raw, 1))
        + chunk(b"IEND", b"")
    )


def _live_registry_with_aapl_and_spy_option():
    """Real Step 1 SQLite InstrumentRegistry populated with AAPL, SPY, and a late-close SPY option."""
    reg = InstrumentRegistry(":memory:", clock=lambda: LIVE_REGISTERED_AT)
    aapl = FIXTURES["aapl"]
    reg.register(aapl)

    spy = Instrument(
        instrument_id="", market=Market.US, asset_class=AssetClass.ETF, segment=Segment.US_EQUITY,
        exchange="NYSE_ARCA", exchange_mic="ARCX", venue="NYSE_ARCA",
        canonical_symbol="SPY", trading_symbol="SPY", display_name="SPDR S&P 500 ETF Trust",
        price_currency="USD", tick_size=D("0.01"), lot_size=D("1"), contract_multiplier=D("1"),
        minimum_order_quantity=D("1"), quantity_step=D("1"), contract_type=ContractType.ETF,
        settlement_type=SettlementType.PHYSICAL, margin_type=MarginType.STANDARD,
        trading_calendar="XNYS", timezone="America/New_York", primary_provider="alpaca", provider_symbol="SPY",
        metadata={"options_late_close": True},
    )
    reg.register(spy)

    spy_opt = Instrument(
        instrument_id="", market=Market.US, asset_class=AssetClass.OPTION, segment=Segment.US_OPTIONS,
        exchange="US_OPTIONS", venue="CBOE", canonical_symbol="SPY261218C00580000",
        trading_symbol="SPY261218C00580000", display_name="SPY Dec 18 2026 580 Call",
        underlying_instrument_id=spy.instrument_id, price_currency="USD",
        expiry_date=date(2026, 12, 18), last_trade_date=date(2026, 12, 18),
        strike_price=D("580"), option_right=OptionRight.CALL, contract_multiplier=D("100"),
        deliverable_shares=D("100"), deliverable_type="STANDARD", exercise_style="AMERICAN",
        lot_size=D("1"), tick_size=D("0.01"), minimum_order_quantity=D("1"), quantity_step=D("1"),
        contract_type=ContractType.OPTION, settlement_type=SettlementType.PHYSICAL,
        margin_type=MarginType.STANDARD, trading_calendar="XNYS", timezone="America/New_York",
        primary_provider="alpaca", provider_symbol="SPY261218C00580000",
        metadata={"options_late_close": True},
    )
    reg.register(spy_opt)
    return reg, aapl, spy, spy_opt


def _build_snapshot_bundle(
    inst: Instrument,
    spec_ver: InstrumentSpecVersion,
    *,
    decision: datetime,
    cal: object,
    cal_id: str,
    cal_ver: str,
    session_id: str,
    trading_session: str = "REGULAR",
    availability_mode: str = "AS_KNOWN_AT_DECISION",
    event_time_utc: datetime | None = None,
    received_at_utc: datetime | None = None,
    with_chart: bool = True,
    render_image: bool = True,
):
    bar_end_limit = event_time_utc or (decision - timedelta(seconds=2))
    rec_delta = (received_at_utc - bar_end_limit) if received_at_utc is not None else timedelta(seconds=1)
    # Build 200 genuine contiguous 5m bars within verified regular sessions up to bar_end_limit
    tz = ZoneInfo(inst.timezone)
    collected: list[CanonicalCandle] = []
    cur_day = bar_end_limit.astimezone(tz).date()
    while len(collected) < 200:
        if getattr(cal, "is_trading_day")(cur_day, require_verified=True):
            bounds = getattr(getattr(cal, "inner", None), "session_bounds")(cur_day, require_verified=True)
            assert bounds is not None
            s_open, s_close = bounds[0].astimezone(UTC), bounds[1].astimezone(UTC)
            t = s_open
            day_bars: list[CanonicalCandle] = []
            while t + timedelta(minutes=5) <= min(s_close, bar_end_limit):
                b_end = t + timedelta(minutes=5)
                sid = f"{cal_id}_{cur_day.isoformat()}"
                idx = len(collected) + len(day_bars)
                day_bars.append(CanonicalCandle(
                    instrument_id=inst.instrument_id, market=inst.market.value, asset_class=inst.asset_class.value,
                    segment=inst.segment.value, exchange=inst.exchange, provider=inst.primary_provider,
                    provider_symbol=inst.trading_symbol, provider_instrument_id=inst.trading_symbol,
                    timestamp_start_utc=t, timestamp_end_utc=b_end,
                    event_time_utc=b_end, received_at_utc=b_end + rec_delta,
                    timeframe="5m", trading_date=cur_day,
                    trading_session=trading_session, session_id=sid,
                    calendar_id=cal_id, calendar_version=cal_ver,
                    open=D("100"), high=D("101"), low=D("99"), close=D("100"), volume=D("50"),
                    provider_feed="iex" if inst.market == Market.US else "ws",
                    source_snapshot_id="snap-real-1", source_record_id=f"rec-{cur_day.isoformat()}-{idx}",
                    dataset_version="v1", adjustment_mode="RAW", retrieval_run_id="run-1", quality_status="VERIFIED",
                ))
                t = b_end
            collected = day_bars + collected
        cur_day -= timedelta(days=1)
    candles = collected[-200:]
    a_start, a_end = candles[0].timestamp_start_utc, candles[-1].timestamp_end_utc
    man = DatasetManifest(
        dataset_id=f"ds_{inst.canonical_symbol.lower()}", dataset_version="v1", schema_version="1.0.0",
        markets=[inst.market.value], providers=[inst.primary_provider], feeds=[candles[-1].provider_feed],
        instrument_ids=[inst.instrument_id],
        requested_start_utc=a_start.isoformat(), requested_end_utc=a_end.isoformat(),
        actual_start_utc=a_start.isoformat(), actual_end_utc=a_end.isoformat(),
        source_snapshot_ids=["snap-real-1"], adjustment_modes=["RAW"],
        calendar_versions=[f"{cal_id}:{cal_ver}"],
        row_count=len(candles), duplicate_count=0, invalid_count=0, missing_timestamps_count=0,
        pagination_complete=True, quality_summary={"status": "VERIFIED"},
        file_paths=["part-0001.parquet"], file_sha256s={"part-0001.parquet": "f" * 64},
        created_at_utc=a_end.isoformat(), git_commit=None,
    )
    ds = build_data_snapshot(
        instrument_id=inst.instrument_id, timeframe="5m", decision_timestamp_utc=decision,
        availability_mode=availability_mode, visible_candles=candles, warmup_candles=[],
        dataset_manifest=man, instrument_spec_version=spec_ver, calendar=cal,
    )
    cs = spec = rend = img_bytes = None
    if with_chart:
        spec = ChartSpec.create(
            instrument_id=inst.instrument_id, timeframe="5m", decision_timestamp_utc=decision,
            data_snapshot_id=ds.data_snapshot_id, display_timezone=inst.timezone,
            availability_mode=availability_mode, warmup_candle_count=0,
        )
        rend = RendererInfo(
            renderer_name="ml-chart-renderer", renderer_version="1.0.0",
            renderer_build_id="build-1", font_fingerprint=FONT_FP,
        )
        img_bytes = _png_bytes() if render_image else None
        cs = build_chart_snapshot_manifest(
            spec=spec, data_snapshot=ds, renderer=rend, created_at_utc=decision,
            image_bytes=img_bytes,
            image_path="charts/out.png" if render_image else None,
        )
    return ds, man, candles, cs, spec, rend, img_bytes


def _hard_checks(at: datetime, **ages: int) -> list[LimitCheck]:
    return [
        LimitCheck.evaluate(
            "kill_switch", LimitKind.KILL_SWITCH, "1", observed_flag=False,
            observed_at_utc=at - timedelta(seconds=ages.get("kill_switch", 0)),
            evidence_source_id="risk_obs", evidence_reference="ref:kill:1",
            evidence_version="1.0.0", max_evidence_age_seconds=10,
        ),
        LimitCheck.evaluate(
            "daily_loss", LimitKind.DAILY_LOSS_LIMIT, "1", observed_value=D("100"), limit_value=D("150"),
            observed_at_utc=at - timedelta(seconds=ages.get("daily_loss", 0)),
            evidence_source_id="risk_obs", evidence_reference="ref:dl:1",
            evidence_version="1.0.0", max_evidence_age_seconds=30,
        ),
        LimitCheck.evaluate(
            "position", LimitKind.POSITION_LIMIT, "1", observed_value=D("1"), limit_value=D("3"),
            observed_at_utc=at - timedelta(seconds=ages.get("position", 0)),
            evidence_source_id="risk_obs", evidence_reference="ref:pos:1",
            evidence_version="1.0.0", max_evidence_age_seconds=30,
        ),
        LimitCheck.evaluate(
            "exposure", LimitKind.EXPOSURE_LIMIT, "1", observed_value=D("2000"), limit_value=D("5000"),
            observed_at_utc=at - timedelta(seconds=ages.get("exposure", 0)),
            evidence_source_id="risk_obs", evidence_reference="ref:exp:1",
            evidence_version="1.0.0", max_evidence_age_seconds=30,
        ),
        LimitCheck.evaluate(
            "restricted", LimitKind.RESTRICTED_INSTRUMENT, "1", observed_flag=False,
            observed_at_utc=at - timedelta(seconds=ages.get("restricted", 0)),
            evidence_source_id="ref_list", evidence_reference="ref:res:1",
            evidence_version="1.0.0", max_evidence_age_seconds=300,
        ),
    ]


# ================================================================================================
# Section 2: Risk-limit evidence freshness
# ================================================================================================

def _ev_for(checks: list[LimitCheck], *, instrument_id: str | None = AAPL) -> StaticRiskEvidenceResolver:
    res = StaticRiskEvidenceResolver()
    res.add_from_checks(checks, instrument_id=instrument_id)
    return res


def test_p1_1_fresh_and_stale_hard_control_evidence() -> None:
    p = make(long_kw())
    st = state_at(p, T10)

    # Fresh hard-control evidence -> APPROVED & eligible
    ok_checks = _hard_checks(T10)
    ok_ev = _ev_for(ok_checks)
    ok = assess(p, st, checks=ok_checks, evidence_resolver=ok_ev)
    assert ok.status is RiskStatus.APPROVED
    assert is_execution_eligible(
        p, st, ok, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ok_ev, policy_resolver=POLICIES,
        artifact_resolver=build_artifact_resolver_for(p),
    )

    # Stale kill switch (older than 10s ceiling) -> NEVER approved, even with custom limit_id
    stale_kill = _hard_checks(T10, kill_switch=11)
    stale_kill[0] = dataclasses.replace(stale_kill[0], limit_id="soft_named_kill")
    rej_kill = assess(p, st, checks=stale_kill, evidence_resolver=_ev_for(stale_kill))
    assert rej_kill.status is RiskStatus.REJECTED and R.STALE_LIMIT_EVIDENCE in rej_kill.rejection_reasons
    assert not is_execution_eligible(
        p, st, rej_kill, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=_ev_for(stale_kill), policy_resolver=POLICIES,
    )
    with pytest.raises(RiskAssessmentContractError) as e:
        RiskAssessment.from_dict(rehash_assessment(rej_kill, status="APPROVED", rejection_reasons=[]))
    assert _code(e) == V.LIMIT_EVIDENCE_VERIFICATION_FAILED.value

    # Even if evidence_verification were forged VERIFIED, STALE_LIMIT_EVIDENCE still blocks APPROVED
    with pytest.raises(RiskAssessmentContractError) as e_stale:
        RiskAssessment.from_dict(rehash_assessment(
            rej_kill, status="APPROVED", rejection_reasons=[], evidence_verification="VERIFIED",
        ))
    assert _code(e_stale) == V.STALE_LIMIT_EVIDENCE.value

    # Stale exposure evidence (older than 30s) -> NEVER approved even though 2000 <= 5000
    stale_exp = _hard_checks(T10, exposure=31)
    rej_exp = assess(p, st, checks=stale_exp, evidence_resolver=_ev_for(stale_exp))
    assert rej_exp.status is RiskStatus.REJECTED and R.STALE_LIMIT_EVIDENCE in rej_exp.rejection_reasons
    with pytest.raises(RiskAssessmentContractError) as e2:
        RiskAssessment.from_dict(rehash_assessment(
            rej_exp, status="APPROVED", rejection_reasons=[], evidence_verification="VERIFIED",
        ))
    assert _code(e2) == V.STALE_LIMIT_EVIDENCE.value

    # Valid observation whose own max_evidence_age_seconds window expired before policy ceiling
    tight = _hard_checks(T10, daily_loss=6)
    tight[1] = dataclasses.replace(tight[1], max_evidence_age_seconds=5)
    rej_tight = assess(p, st, checks=tight, evidence_resolver=_ev_for(tight))
    assert rej_tight.status is RiskStatus.REJECTED and R.STALE_LIMIT_EVIDENCE in rej_tight.rejection_reasons


def test_p1_1_future_missing_version_mismatch_and_tamper_evidence() -> None:
    p = make(long_kw())
    st = state_at(p, T10)

    # Missing observation timestamp or evidence reference -> fail closed
    for miss_kw in (
        dict(observed_at_utc=None),
        dict(evidence_source_id=None),
        dict(evidence_reference=None),
        dict(evidence_version=None),
        dict(max_evidence_age_seconds=None),
    ):
        kw = {**EV_KW, **miss_kw}
        with pytest.raises(RiskAssessmentContractError) as e:
            LimitCheck.evaluate("kill_switch", LimitKind.KILL_SWITCH, "1", observed_flag=False, **kw)
        assert _code(e) == V.MISSING_LIMIT_EVIDENCE.value

    # JSON deserialization without evidence fields also rejected
    d_ok = json.loads(HARD[0].to_json())
    del d_ok["observed_at_utc"]
    with pytest.raises(PredictionContractError) as e_miss:
        LimitCheck.from_dict(d_ok)
    assert _code(e_miss) == V.MISSING_FIELD.value

    # Future-dated evidence relative to assessed_at_utc -> rejected
    future_checks = _hard_checks(T10)
    future_checks[0] = dataclasses.replace(future_checks[0], observed_at_utc=T10 + timedelta(seconds=1))
    with pytest.raises(RiskAssessmentContractError) as e:
        assess(p, st, checks=future_checks)
    assert _code(e) == V.FUTURE_LIMIT_EVIDENCE.value

    # Evidence version mismatch -> rejected
    ver_checks = _hard_checks(T10)
    ver_checks[3] = dataclasses.replace(ver_checks[3], evidence_version="0.9.0")
    with pytest.raises(RiskAssessmentContractError) as e:
        assess(p, st, checks=ver_checks)
    assert _code(e) == V.EVIDENCE_VERSION_MISMATCH.value

    # Custom bounded policy allows tuned cadence, while exceeding hard ceiling is rejected
    with pytest.raises(RiskAssessmentContractError):
        LimitEvidenceRule(LimitKind.KILL_SWITCH, "1.0.0", 99999)

    # Tampered evidence timestamp invalidates content ID; JSON round trip preserves provenance
    ok = assess(p, st, checks=_hard_checks(T10))
    assert RiskAssessment.from_json(ok.to_json()) == ok
    raw = json.loads(ok.to_json())
    raw["limit_checks"][0]["observed_at_utc"] = (T10 - timedelta(seconds=1)).isoformat()
    with pytest.raises(RiskAssessmentContractError) as e:
        RiskAssessment.from_dict(raw)
    assert _code(e) == V.INVALID_RISK_ASSESSMENT.value


# ================================================================================================
# Section 3: Authoritative InstrumentRegistry & InstrumentSpecVersion binding
# ================================================================================================

def test_p1_2_authoritative_instrument_registry_binding() -> None:
    reg, aapl, _spy, _spy_opt = _live_registry_with_aapl_and_spy_option()
    try:
        sv = reg.get_spec_history(aapl.instrument_id)[-1]
        snap_store = AuthoritativeSnapshotStore()
        ds, man, ds_candles, cs, cspec, crend, img_bytes = _build_snapshot_bundle(
            aapl, sv, decision=DEC_LIVE, cal=XNYS, cal_id="XNYS", cal_ver="2026.1",
            session_id="XNYS_2026-12-01",
        )
        snap_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=ds_candles, calendar=XNYS)
        assert cs is not None
        snap_store.add_chart_snapshot(cs, spec=cspec, renderer=crend, image_bytes=img_bytes)

        cal_live = dataclasses.replace(CAL, available_at_utc=datetime(2026, 1, 1, tzinfo=UTC))
        model_live = dataclasses.replace(MODEL, model_available_at_utc=datetime(2026, 11, 20, tzinfo=UTC))
        hz = us_horizon(
            DEC_LIVE, calendar_id="XNYS", calendar_version="2026.1", session_id="XNYS_2026-12-01",
            session_open_utc=datetime(2026, 12, 1, 14, 30, tzinfo=UTC),
            session_close_utc=datetime(2026, 12, 1, 21, 0, tzinfo=UTC),
        )
        inp = inputs(
            DEC_LIVE, data_snapshot_ids=(ds.data_snapshot_id,), chart_snapshot_ids=(cs.chart_snapshot_id,),
            instrument_spec_version_id=sv.version_id, instrument_spec_hash=sv.spec_hash,
            instrument_spec_recorded_at_utc=sv.recorded_at, instrument_specification=sv.specification,
        )
        p = make(long_kw(
            decision_timestamp_utc=DEC_LIVE, inference_at_utc=DEC_LIVE + timedelta(seconds=1),
            created_at_utc=DEC_LIVE + timedelta(seconds=2), expires_at_utc=DEC_LIVE + timedelta(minutes=5),
            model=model_live, inputs=inp, horizon=hz,
            entry=entry(DEC_LIVE), direction_probabilities=dprobs(cal=cal_live), outcome_probabilities=oprobs(cal=cal_live),
        ))

        ver = verify_instrument_specification(p, reg)
        assert ver.is_verified and ver.verified_currency == "USD" and ver.verified_calendar_id == "XNYS"
        assert verify_currency_binding(p, instrument_verification=ver) == "USD"
        assert verify_calendar_selection(p, instrument_verification=ver) == "XNYS"

        st = state_at(p, DEC_LIVE + timedelta(seconds=5))
        live_checks = _hard_checks(DEC_LIVE + timedelta(seconds=5))
        live_ev = _ev_for(live_checks)
        us_live_policy = TrustedRiskPolicy.create(risk_policy_id="us_live", risk_policy_version="1.0.0")
        us_live_pols = StaticRiskPolicyResolver((us_live_policy,))
        ra = assess_prediction(
            p, st, risk_policy_id="us_live", risk_policy_version="1.0.0",
            assessed_at_utc=DEC_LIVE + timedelta(seconds=5),
            limit_checks=live_checks,
            calendar=XNYS, registry=reg, snapshot_resolver=snap_store,
            label_resolver=LABELS, evidence_resolver=live_ev, policy_resolver=us_live_pols,
            artifact_resolver=build_artifact_resolver_for(p),
        )
        assert ra.status is RiskStatus.APPROVED and ra.instrument_verification is VerificationStatus.VERIFIED
        assert is_execution_eligible(
            p, st, ra, calendar=XNYS, registry=reg, snapshot_resolver=snap_store,
            label_resolver=LABELS, evidence_resolver=live_ev, policy_resolver=us_live_pols,
            artifact_resolver=build_artifact_resolver_for(p),
        )

        # Unresolved (registry=None) -> NEVER verified currency, calendar, or APPROVED
        unres = verify_instrument_specification(p, None)
        assert not unres.is_verified and verify_currency_binding(p, instrument_verification=unres) is None
        assert verify_calendar_selection(p, instrument_verification=unres) is None
        rej_no_reg = assess_prediction(
            p, st, risk_policy_id="us_live", risk_policy_version="1.0.0",
            assessed_at_utc=DEC_LIVE + timedelta(seconds=5),
            limit_checks=live_checks,
            calendar=XNYS, registry=None, snapshot_resolver=snap_store,
            label_resolver=LABELS, evidence_resolver=live_ev, policy_resolver=us_live_pols,
        )
        assert rej_no_reg.status is RiskStatus.REJECTED and R.INSTRUMENT_SPEC_UNVERIFIED in rej_no_reg.rejection_reasons
        assert not is_execution_eligible(
            p, st, ra, calendar=XNYS, registry=None, snapshot_resolver=snap_store,
            label_resolver=LABELS, evidence_resolver=live_ev, policy_resolver=us_live_pols,
        )
    finally:
        reg.close()


def test_p1_2_forged_and_mismatched_instrument_specifications_fail_closed() -> None:
    reg, aapl, spy, _ = _live_registry_with_aapl_and_spy_option()
    try:
        sv = reg.get_spec_history(aapl.instrument_id)[-1]
        base_kw = dict(
            decision_timestamp_utc=DEC_LIVE, inference_at_utc=DEC_LIVE, created_at_utc=DEC_LIVE + timedelta(seconds=1),
            expires_at_utc=DEC_LIVE + timedelta(minutes=5), entry=entry(DEC_LIVE),
            horizon=us_horizon(DEC_LIVE, session_id="XNYS_2026-12-01",
                               session_open_utc=datetime(2026, 12, 1, 14, 30, tzinfo=UTC),
                               session_close_utc=datetime(2026, 12, 1, 21, 0, tzinfo=UTC)),
        )

        # 1. AAPL identity with forged INR specification & recomputed self-consistent hash
        forged_spec = {**sv.specification, "price_currency": "INR"}
        forged_p = make(long_kw(
            **base_kw,
            costs=costs(price_currency="INR"),
            inputs=inputs(DEC_LIVE, instrument_spec_version_id=sv.version_id,
                          instrument_spec_recorded_at_utc=sv.recorded_at,
                          instrument_specification=forged_spec,
                          instrument_spec_hash=compute_spec_hash(forged_spec)),
        ))
        assert not verify_instrument_specification(forged_p, reg).is_verified

        # 2. Wrong instrument's valid specification (SPY spec in AAPL prediction)
        spy_sv = reg.get_spec_history(spy.instrument_id)[-1]
        wrong_inst_p = make(long_kw(
            **base_kw,
            inputs=inputs(DEC_LIVE, instrument_spec_version_id=spy_sv.version_id,
                          instrument_spec_recorded_at_utc=spy_sv.recorded_at,
                          instrument_specification=spy_sv.specification, instrument_spec_hash=spy_sv.spec_hash),
        ))
        assert not verify_instrument_specification(wrong_inst_p, reg).is_verified

        # 3. Wrong spec revision ID
        wrong_rev = make(long_kw(**base_kw, inputs=inputs(
            DEC_LIVE, instrument_spec_version_id=999, instrument_spec_recorded_at_utc=sv.recorded_at,
            instrument_specification=sv.specification, instrument_spec_hash=sv.spec_hash,
        )))
        assert not verify_instrument_specification(wrong_rev, reg).is_verified

        # 4. Unknown instrument
        empty_reg = InstrumentRegistry(":memory:")
        try:
            good_p = make(long_kw(**base_kw, inputs=inputs(
                DEC_LIVE, instrument_spec_version_id=sv.version_id, instrument_spec_recorded_at_utc=sv.recorded_at,
                instrument_specification=sv.specification, instrument_spec_hash=sv.spec_hash,
            )))
            assert not verify_instrument_specification(good_p, empty_reg).is_verified
        finally:
            empty_reg.close()

        # 5. Incompatible timing: live-faithful prediction at DEC (2026-01-05) vs recorded_at (~2026-11-29) or future effective_from
        later_reg_p = make(long_kw(
            inputs=inputs(DEC, instrument_spec_version_id=sv.version_id,
                          instrument_spec_recorded_at_utc=SPEC_RECORDED_AT,
                          instrument_specification=sv.specification, instrument_spec_hash=sv.spec_hash),
        ))
        assert not verify_instrument_specification(later_reg_p, reg).is_verified
        future_eff = StaticInstrumentResolver(
            instruments={aapl.instrument_id: aapl},
            spec_histories={aapl.instrument_id: (dataclasses.replace(
                sv, effective_from=DEC_LIVE + timedelta(days=1), recorded_at=SPEC_RECORDED_AT
            ),)},
        )
        assert not verify_instrument_specification(good_p, future_eff).is_verified

        # 6. Resolver returns a different spec than embedded snapshot (correct version_id & self-hash on embedded)
        changed_sv = dataclasses.replace(
            sv, specification={**sv.specification, "tick_size": "0.05"},
            spec_hash=compute_spec_hash({**sv.specification, "tick_size": "0.05"}),
        )
        diff_res = StaticInstrumentResolver(instruments={aapl.instrument_id: aapl}, spec_histories={aapl.instrument_id: (changed_sv,)})
        assert not verify_instrument_specification(good_p, diff_res).is_verified

        # 7. Indian index & crypto quote-currency verified cleanly against authoritative resolver
        in_p = make(nifty_kw())
        assert verify_instrument_specification(in_p, REGISTRY).verified_currency == "INR"
        crypto_p = make(perp_kw())
        assert verify_instrument_specification(crypto_p, REGISTRY).verified_currency == "USDT"
    finally:
        reg.close()


# ================================================================================================
# Section 4: Actual Step 2 DataSnapshot & ChartSnapshotManifest provenance verification
# ================================================================================================

def test_p1_3_data_and_chart_snapshot_provenance_verification() -> None:
    aapl = FIXTURES["aapl"]
    sv = REGISTRY.get_spec_history(aapl.instrument_id)[0]
    d_snap = datetime(2026, 1, 8, 15, 0, 2, tzinfo=UTC)
    s_open = datetime(2026, 1, 8, 14, 30, tzinfo=UTC)
    s_close = datetime(2026, 1, 8, 21, 0, tzinfo=UTC)
    hz_snap = us_horizon(d_snap, session_id="XNYS_2026-01-08", session_open_utc=s_open, session_close_utc=s_close)

    def _p_for(inp):
        return make(long_kw(
            decision_timestamp_utc=d_snap, inference_at_utc=d_snap + timedelta(seconds=1),
            created_at_utc=d_snap + timedelta(seconds=2), expires_at_utc=d_snap + timedelta(minutes=5),
            inputs=inp, horizon=hz_snap, entry=entry(d_snap),
        ))

    ds, man, candles, cs, cspec, crend, img_bytes = _build_snapshot_bundle(
        aapl, sv, decision=d_snap, cal=XNYS, cal_id="XNYS", cal_ver="2026.1", session_id="XNYS_2026-01-08",
    )
    assert cs is not None
    store = AuthoritativeSnapshotStore()
    store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    store.add_chart_snapshot(cs, spec=cspec, renderer=crend, image_bytes=img_bytes)

    p = _p_for(inputs(d_snap, data_snapshot_ids=(ds.data_snapshot_id,), chart_snapshot_ids=(cs.chart_snapshot_id,)))
    st = state_at(p, d_snap + timedelta(seconds=10))
    assert verify_snapshot_provenance(p, store).is_verified
    snap_checks = _hard_checks(st.evaluated_at_utc)
    snap_ev = _ev_for(snap_checks)
    ok = assess(p, st, checks=snap_checks, snapshot_resolver=store, evidence_resolver=snap_ev)
    assert ok.status is RiskStatus.APPROVED and ok.snapshot_verification is VerificationStatus.VERIFIED
    assert is_execution_eligible(
        p, st, ok, calendar=XNYS, registry=REGISTRY, snapshot_resolver=store,
        label_resolver=LABELS, evidence_resolver=snap_ev, policy_resolver=POLICIES,
        artifact_resolver=build_artifact_resolver_for(p),
    )

    # 1. EVENT_TIME snapshot declared as AS_KNOWN_AT_DECISION
    ev_ds, ev_man, ev_candles, ev_cs, ev_spec, ev_rend, ev_img = _build_snapshot_bundle(
        aapl, sv, decision=d_snap, cal=XNYS, cal_id="XNYS", cal_ver="2026.1", session_id="XNYS_2026-01-08",
        availability_mode="EVENT_TIME", received_at_utc=d_snap + timedelta(hours=1),
    )
    ev_store = AuthoritativeSnapshotStore()
    ev_store.add_data_snapshot(ev_ds, dataset_manifest=ev_man, visible_candles=ev_candles, calendar=XNYS)
    assert ev_cs is not None
    ev_store.add_chart_snapshot(ev_cs, spec=ev_spec, renderer=ev_rend, image_bytes=ev_img)
    p_claimed_live = _p_for(inputs(d_snap, data_snapshot_ids=(ev_ds.data_snapshot_id,)))
    assert not verify_snapshot_provenance(p_claimed_live, ev_store).is_verified

    # 2. Wrong instrument snapshot
    spy = FIXTURES["spy"]
    spy_sv = REGISTRY.get_spec_history(spy.instrument_id)[0]
    spy_ds, spy_man, spy_candles, *_ = _build_snapshot_bundle(
        spy, spy_sv, decision=d_snap, cal=XNYS, cal_id="XNYS", cal_ver="2026.1", session_id="XNYS_2026-01-08",
    )
    bad_store = AuthoritativeSnapshotStore()
    bad_store.add_data_snapshot(spy_ds, dataset_manifest=spy_man, visible_candles=spy_candles, calendar=XNYS)
    p_spy = _p_for(inputs(d_snap, data_snapshot_ids=(spy_ds.data_snapshot_id,)))
    assert not verify_snapshot_provenance(p_spy, bad_store).is_verified

    # 3. Wrong decision timestamp
    old_ds, old_man, old_candles, *_ = _build_snapshot_bundle(
        aapl, sv, decision=d_snap - timedelta(minutes=5), cal=XNYS, cal_id="XNYS", cal_ver="2026.1",
        session_id="XNYS_2026-01-08", event_time_utc=d_snap - timedelta(minutes=6), received_at_utc=d_snap - timedelta(minutes=6),
    )
    old_store = AuthoritativeSnapshotStore()
    old_store.add_data_snapshot(old_ds, dataset_manifest=old_man, visible_candles=old_candles, calendar=XNYS)
    p_old_snap = _p_for(inputs(d_snap, data_snapshot_ids=(old_ds.data_snapshot_id,)))
    assert not verify_snapshot_provenance(p_old_snap, old_store).is_verified

    # 4. Snapshot ID / hash mismatch
    mismatch_store = AuthoritativeSnapshotStore()
    mismatch_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS, snapshot_id="e" * 64)
    p_id_mismatch = _p_for(inputs(d_snap, data_snapshot_ids=("e" * 64,)))
    assert not verify_snapshot_provenance(p_id_mismatch, mismatch_store).is_verified

    # 5. Missing manifest
    no_man_store = AuthoritativeSnapshotStore()
    no_man_store.add_data_snapshot(ds, dataset_manifest=None, visible_candles=candles, calendar=XNYS)
    p_ds_only = _p_for(inputs(d_snap, data_snapshot_ids=(ds.data_snapshot_id,)))
    assert not verify_snapshot_provenance(p_ds_only, no_man_store).is_verified

    # 6. Wrong chart-to-data snapshot reference
    ds2, man2, candles2, *_ = _build_snapshot_bundle(
        aapl, sv, decision=d_snap, cal=XNYS, cal_id="XNYS", cal_ver="2026.1", session_id="XNYS_2026-01-08",
        event_time_utc=d_snap - timedelta(seconds=1), received_at_utc=d_snap - timedelta(seconds=1),
    )
    wrong_link = AuthoritativeSnapshotStore()
    wrong_link.add_data_snapshot(ds2, dataset_manifest=man2, visible_candles=candles2, calendar=XNYS)
    wrong_link.add_chart_snapshot(cs, spec=cspec, renderer=crend, image_bytes=img_bytes)  # cs points to ds, not ds2!
    p_wrong_link = _p_for(inputs(d_snap, data_snapshot_ids=(ds2.data_snapshot_id,), chart_snapshot_ids=(cs.chart_snapshot_id,)))
    assert not verify_snapshot_provenance(p_wrong_link, wrong_link).is_verified

    # 7. Chart availability mode mismatch (store has EVENT_TIME chart under an AS_KNOWN prediction ID)
    bad_chart_store = AuthoritativeSnapshotStore()
    bad_chart_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    bad_chart_store.add_chart_snapshot(ev_cs, spec=ev_spec, renderer=ev_rend, image_bytes=ev_img, snapshot_id=cs.chart_snapshot_id)
    assert not verify_snapshot_provenance(p, bad_chart_store).is_verified

    # 8. Unresolved data / chart snapshot
    assert not verify_snapshot_provenance(p, None).is_verified
    assert not verify_snapshot_provenance(p_ds_only, AuthoritativeSnapshotStore()).is_verified
    chart_missing_store = AuthoritativeSnapshotStore()
    chart_missing_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    assert not verify_snapshot_provenance(p, chart_missing_store).is_verified

    # 9. Research snapshot never becomes risk-approvable
    p_res = _p_for(inputs(
        d_snap, availability_mode="EVENT_TIME", max_input_received_at_utc=d_snap + timedelta(hours=1),
        data_snapshot_ids=(ev_ds.data_snapshot_id,), chart_snapshot_ids=(ev_cs.chart_snapshot_id,),
    ))
    assert verify_snapshot_provenance(p_res, ev_store).is_verified
    st_res = state_at(p_res, d_snap + timedelta(seconds=10))
    ra_res = assess(p_res, st_res, checks=_hard_checks(st_res.evaluated_at_utc), snapshot_resolver=ev_store)
    assert ra_res.status is RiskStatus.REJECTED and R.RESEARCH_ONLY_PREDICTION in ra_res.rejection_reasons

    # 10. Tampered snapshot / manifest metadata fails verification
    tampered_man = dataclasses.replace(man, file_sha256s={"part-0001.parquet": "0" * 64})
    tamp_store = AuthoritativeSnapshotStore()
    tamp_store.add_data_snapshot(ds, dataset_manifest=tampered_man, visible_candles=candles, calendar=XNYS)
    assert not verify_snapshot_provenance(p_ds_only, tamp_store).is_verified
    tampered_ds = dataclasses.replace(ds, last_visible_event_time_utc=d_snap + timedelta(seconds=5))
    tamp_ds_store = AuthoritativeSnapshotStore()
    tamp_ds_store.add_data_snapshot(tampered_ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    assert not verify_snapshot_provenance(p_ds_only, tamp_ds_store).is_verified


# ================================================================================================
# Section 5: Exchange calendar integration (US futures Globex + US options late close)
# ================================================================================================

def _globex_pred(sym: str, und: str, und_id: str, exp: date, mult: D, *,
                 start_utc: datetime, open_utc: datetime, close_utc: datetime,
                 session_id: str, bars: int = 12, reg_out: list | None = None):
    fut = Instrument(
        instrument_id="", market=Market.US, asset_class=AssetClass.FUTURE, segment=Segment.US_FUTURES,
        exchange="CME", exchange_mic="XCME", venue="CME", canonical_symbol=sym, trading_symbol=sym,
        display_name=sym, underlying_instrument_id=und_id, price_currency="USD",
        expiry_date=exp, last_trade_date=exp, contract_multiplier=mult,
        lot_size=D("1"), tick_size=D("0.25"), minimum_order_quantity=D("1"), quantity_step=D("1"),
        contract_type=ContractType.DATED_FUTURE, settlement_type=SettlementType.CASH,
        margin_type=MarginType.STANDARD, trading_calendar="XCME", timezone="America/Chicago",
        primary_provider="databento", provider_symbol=sym,
    )
    if reg_out is not None:
        reg_out.append(fut)
    sv_spec = fut.spec_dict()
    hz = HorizonSpec.build(
        timeframe="5m", horizon_bars=bars, start_utc=start_utc, session_kind=SessionKind.EXCHANGE_SESSION,
        calendar_id="XCME_GLOBEX", calendar_version="2026.1", session_id=session_id,
        session_open_utc=open_utc, session_close_utc=close_utc,
    )
    p = make(long_kw(
        instrument_id=fut.instrument_id, segment="US_FUTURES",
        decision_timestamp_utc=start_utc, inference_at_utc=start_utc,
        created_at_utc=start_utc + timedelta(seconds=1), expires_at_utc=start_utc + timedelta(minutes=5),
        inputs=inputs(
            start_utc, data_snapshot_ids=(REAL_DS_IDS["aapl"],),
            instrument_specification=sv_spec, instrument_spec_hash=compute_spec_hash(sv_spec),
        ),
        horizon=hz, entry=entry(start_utc, "5800"), levels=RiskLevels(D("5790"), D("5820")),
    ))
    return fut, p


def test_p1_4_us_futures_globex_regular_overnight_maintenance_early_close_and_holidays() -> None:
    cme = USFuturesCalendarAdapter()
    spx = build_supporting_underlyings()["spx_idx"]
    ndx = Instrument(
        instrument_id="", market=Market.US, asset_class=AssetClass.INDEX, segment=Segment.US_INDEX,
        exchange="NASDAQ", exchange_mic="XNAS", canonical_symbol="NDX", trading_symbol="NDX",
        display_name="Nasdaq-100 Index", price_currency="USD", contract_type=ContractType.INDEX,
        settlement_type=SettlementType.CASH, margin_type=MarginType.STANDARD, is_tradable=False,
        trading_calendar="XNAS", timezone="America/New_York", primary_provider="synthetic", provider_symbol="NDX",
    )

    # 1. ES/MES overnight Sunday 2026-01-04 17:00 CT -> Monday 2026-01-05 16:00 CT (Globex trade date 2026-01-05)
    g_open = datetime(2026, 1, 4, 17, 0, tzinfo=CT).astimezone(UTC)
    g_close = datetime(2026, 1, 5, 16, 0, tzinfo=CT).astimezone(UTC)
    t_overnight = datetime(2026, 1, 4, 18, 30, tzinfo=CT).astimezone(UTC)  # Sunday evening -> Mon trade date!
    _es, p_es = _globex_pred("ESZ26", "SPX", spx.instrument_id, date(2026, 12, 18), D("50"),
                             start_utc=t_overnight, open_utc=g_open, close_utc=g_close, session_id="XCME_GLOBEX_2026-01-05")
    assert verify_session_with_calendar(p_es, cme) is SessionVerification.VERIFIED

    # 2. NQ/MNQ Tuesday 2026-12-01 (opened Mon 2026-11-30 17:00 CT -> Tue 2026-12-01 16:00 CT)
    tue_open = datetime(2026, 11, 30, 17, 0, tzinfo=CT).astimezone(UTC)
    tue_close = datetime(2026, 12, 1, 16, 0, tzinfo=CT).astimezone(UTC)
    t_nq = datetime(2026, 12, 1, 9, 30, tzinfo=CT).astimezone(UTC)
    _mnq, p_mnq = _globex_pred("MNQZ26", "NDX", ndx.instrument_id, date(2026, 12, 18), D("2"),
                               start_utc=t_nq, open_utc=tue_open, close_utc=tue_close, session_id="XCME_GLOBEX_2026-12-01")
    assert verify_session_with_calendar(p_mnq, cme) is SessionVerification.VERIFIED

    # 3. CME maintenance break (16:00-17:00 CT): claiming close at 17:00 CT fails!
    bad_break_close = datetime(2026, 1, 5, 17, 0, tzinfo=CT).astimezone(UTC)
    _, p_break = _globex_pred("MESZ26", "SPX", spx.instrument_id, date(2026, 12, 18), D("5"),
                              start_utc=datetime(2026, 1, 5, 15, 55, tzinfo=CT).astimezone(UTC),
                              open_utc=g_open, close_utc=bad_break_close, session_id="XCME_GLOBEX_2026-01-05")
    assert verify_session_with_calendar(p_break, cme) is SessionVerification.UNVERIFIED

    # 4. CME holiday (Good Friday 2026-04-03) -> UNVERIFIED
    hol_open = datetime(2026, 4, 2, 17, 0, tzinfo=CT).astimezone(UTC)
    hol_close = datetime(2026, 4, 3, 16, 0, tzinfo=CT).astimezone(UTC)
    _, p_hol = _globex_pred("ESZ26", "SPX", spx.instrument_id, date(2026, 12, 18), D("50"),
                            start_utc=datetime(2026, 4, 3, 10, 0, tzinfo=CT).astimezone(UTC),
                            open_utc=hol_open, close_utc=hol_close, session_id="XCME_GLOBEX_2026-04-03")
    assert verify_session_with_calendar(p_hol, cme) is SessionVerification.UNVERIFIED

    # 5. CME early close (MLK Day 2026-01-19 closes 12:00 CT): real early close VERIFIED, full 16:00 CT UNVERIFIED
    mlk_open = datetime(2026, 1, 18, 17, 0, tzinfo=CT).astimezone(UTC)
    mlk_early = datetime(2026, 1, 19, 12, 0, tzinfo=CT).astimezone(UTC)
    mlk_fake = datetime(2026, 1, 19, 16, 0, tzinfo=CT).astimezone(UTC)
    _, p_mlk_ok = _globex_pred("ESZ26", "SPX", spx.instrument_id, date(2026, 12, 18), D("50"),
                               start_utc=datetime(2026, 1, 19, 9, 0, tzinfo=CT).astimezone(UTC),
                               open_utc=mlk_open, close_utc=mlk_early, session_id="XCME_GLOBEX_2026-01-19")
    assert verify_session_with_calendar(p_mlk_ok, cme) is SessionVerification.VERIFIED
    _, p_mlk_bad = _globex_pred("ESZ26", "SPX", spx.instrument_id, date(2026, 12, 18), D("50"),
                                start_utc=datetime(2026, 1, 19, 13, 0, tzinfo=CT).astimezone(UTC),
                                open_utc=mlk_open, close_utc=mlk_fake, session_id="XCME_GLOBEX_2026-01-19")
    assert verify_session_with_calendar(p_mlk_bad, cme) is SessionVerification.UNVERIFIED

    # 6. Unverified year (2027 in CMEGlobexCalendar) -> UNVERIFIED
    u_open = datetime(2027, 1, 4, 17, 0, tzinfo=CT).astimezone(UTC)
    u_close = datetime(2027, 1, 5, 16, 0, tzinfo=CT).astimezone(UTC)
    _, p_2027 = _globex_pred("ESH7", "SPX", spx.instrument_id, date(2027, 3, 19), D("50"),
                             start_utc=datetime(2027, 1, 5, 10, 0, tzinfo=CT).astimezone(UTC),
                             open_utc=u_open, close_utc=u_close, session_id="XCME_GLOBEX_2027-01-05")
    assert verify_session_with_calendar(p_2027, cme) is SessionVerification.UNVERIFIED


def test_p1_4_us_options_late_close_nse_crypto_and_mismatches() -> None:
    reg, aapl, _spy, spy_opt = _live_registry_with_aapl_and_spy_option()
    try:
        spy_sv = reg.get_spec_history(spy_opt.instrument_id)[-1]
        late_cal = USEquityCalendarAdapter(calendar_id="XNYS", options_late_close=True)
        reg_cal = USEquityCalendarAdapter(calendar_id="XNYS", options_late_close=False)

        # Late-close US option on DEC_LIVE (2026-12-01): closes 16:15 NY (21:15 UTC)
        t_open = datetime(2026, 12, 1, 9, 30, tzinfo=NY).astimezone(UTC)
        t_late_close = datetime(2026, 12, 1, 16, 15, tzinfo=NY).astimezone(UTC)
        t_reg_close = datetime(2026, 12, 1, 16, 0, tzinfo=NY).astimezone(UTC)
        t_dec = datetime(2026, 12, 1, 16, 5, tzinfo=NY).astimezone(UTC)
        p_late = make(long_kw(
            instrument_id=spy_opt.instrument_id, segment="US_OPTIONS",
            decision_timestamp_utc=t_dec, inference_at_utc=t_dec, created_at_utc=t_dec + timedelta(seconds=1),
            expires_at_utc=t_dec + timedelta(minutes=5),
            inputs=inputs(t_dec, instrument_spec_version_id=spy_sv.version_id, instrument_spec_hash=spy_sv.spec_hash,
                          instrument_spec_recorded_at_utc=spy_sv.recorded_at, instrument_specification=spy_sv.specification),
            horizon=us_horizon(t_dec, bars=1, session_id="XNYS_2026-12-01",
                               session_open_utc=t_open, session_close_utc=t_late_close),
            entry=entry(t_dec, "10"), levels=RiskLevels(D("8"), D("14")),
        ))
        assert verify_session_with_calendar(p_late, late_cal, registry=reg) is SessionVerification.VERIFIED
        # Regular 16:00 equity adapter MUST reject a 16:15 late-close option!
        assert verify_session_with_calendar(p_late, reg_cal, registry=reg) is SessionVerification.UNVERIFIED

        # Early close + late close (2026-11-27 black friday closes 13:15 NY for late-close options)
        ec_open = datetime(2026, 11, 27, 9, 30, tzinfo=NY).astimezone(UTC)
        ec_close = datetime(2026, 11, 27, 13, 15, tzinfo=NY).astimezone(UTC)
        t_ec = datetime(2026, 11, 27, 13, 5, tzinfo=NY).astimezone(UTC)
        p_ec_late = make(long_kw(
            instrument_id=spy_opt.instrument_id, segment="US_OPTIONS",
            decision_timestamp_utc=t_ec, inference_at_utc=t_ec, created_at_utc=t_ec + timedelta(seconds=1),
            expires_at_utc=t_ec + timedelta(minutes=5),
            inputs=inputs(t_ec, availability_mode="EVENT_TIME", max_input_received_at_utc=t_ec,
                          instrument_spec_version_id=spy_sv.version_id, instrument_spec_hash=spy_sv.spec_hash,
                          instrument_spec_recorded_at_utc=spy_sv.recorded_at, instrument_specification=spy_sv.specification),
            horizon=us_horizon(t_ec, bars=1, session_id="XNYS_2026-11-27",
                               session_open_utc=ec_open, session_close_utc=ec_close),
            entry=entry(t_ec, "10"), levels=RiskLevels(D("8"), D("14")),
        ))
        assert verify_session_with_calendar(p_ec_late, late_cal) is SessionVerification.VERIFIED
        # Even for options: a regular equity stock prediction CANNOT verify against options_late_close=True
        p_eq = make(long_kw())
        assert verify_session_with_calendar(p_eq, XNYS) is SessionVerification.VERIFIED
        assert verify_session_with_calendar(p_eq, late_cal) is SessionVerification.UNVERIFIED
        assert verify_session_with_calendar(p_eq, XNSE) is SessionVerification.UNVERIFIED

        # NSE regular session & wrong calendar
        p_in = make(nifty_kw())
        assert verify_session_with_calendar(p_in, XNSE) is SessionVerification.VERIFIED
        assert verify_session_with_calendar(p_in, XNYS) is SessionVerification.UNVERIFIED

        # Crypto continuous & wrong calendar
        p_c = make(perp_kw())
        assert verify_session_with_calendar(p_c, CRYPTO_CAL) is SessionVerification.NOT_REQUIRED
        assert verify_session_with_calendar(p_c, XNYS) is SessionVerification.UNVERIFIED

        # Wrong / tampered bounds on equity session -> UNVERIFIED
        bad_bounds = make(long_kw(horizon=us_horizon(session_close_utc=datetime(2026, 1, 5, 21, 15, tzinfo=UTC))))
        assert verify_session_with_calendar(bad_bounds, XNYS) is SessionVerification.UNVERIFIED
        # Unverified XNAS calendar
        xnas = USEquityCalendarAdapter(calendar_id="XNAS")
        assert verify_session_with_calendar(p_eq, xnas) is SessionVerification.UNVERIFIED
    finally:
        reg.close()


# ================================================================================================
# Section 6: Supported US index-futures scope
# ================================================================================================

@pytest.mark.parametrize("root,und_sym,raw_sym", [
    ("ES", "SPX", "ESZ26"),
    ("MES", "SPX", "MESZ6"),
    ("NQ", "NDX", "NQH26"),
    ("MNQ", "NDX", "MNQM26"),
    ("YM", "DJI", "YMU26"),
    ("MYM", "DJI", "MYMZ26"),
    ("RTY", "RUT", "RTYZ26"),
    ("M2K", "RUT", "M2KH26"),
])
def test_p2_1_supported_us_index_futures_accepted(root: str, und_sym: str, raw_sym: str) -> None:
    und = Instrument(
        instrument_id="", market=Market.US, asset_class=AssetClass.INDEX, segment=Segment.US_INDEX,
        exchange="CME", canonical_symbol=und_sym, trading_symbol=und_sym, display_name=und_sym,
        price_currency="USD", contract_type=ContractType.INDEX, settlement_type=SettlementType.CASH,
        margin_type=MarginType.STANDARD, is_tradable=False, trading_calendar="XCME_GLOBEX", timezone="America/Chicago",
    )
    fut = Instrument(
        instrument_id="", market=Market.US, asset_class=AssetClass.FUTURE, segment=Segment.US_FUTURES,
        exchange="CME", exchange_mic="XCME", venue="CME", canonical_symbol=raw_sym, trading_symbol=raw_sym,
        display_name=raw_sym, underlying_instrument_id=und.instrument_id, price_currency="USD",
        expiry_date=date(2026, 12, 18), last_trade_date=date(2026, 12, 18),
        contract_multiplier=D("5"), tick_size=D("0.25"), lot_size=D("1"),
        contract_type=ContractType.DATED_FUTURE, settlement_type=SettlementType.CASH,
        margin_type=MarginType.STANDARD, trading_calendar="XCME", timezone="America/Chicago",
    )
    sp = fut.spec_dict()
    p = make(long_kw(
        instrument_id=fut.instrument_id, segment="US_FUTURES",
        inputs=inputs(DEC, instrument_specification=sp, instrument_spec_hash=compute_spec_hash(sp)),
        horizon=us_horizon(DEC, calendar_id="XCME_GLOBEX", session_id="XCME_GLOBEX_2026-01-05",
                           session_open_utc=datetime(2026, 1, 4, 17, 0, tzinfo=CT).astimezone(UTC),
                           session_close_utc=datetime(2026, 1, 5, 16, 0, tzinfo=CT).astimezone(UTC)),
        entry=entry(DEC, "5000"), levels=RiskLevels(D("4990"), D("5020")),
    ))
    assert p.segment == "US_FUTURES"


@pytest.mark.parametrize("raw_sym,und_tok", [
    ("CLZ26", "WTI"),
    ("GCZ26", "GOLD"),
    ("ZNZ26", "ZN"),
    ("6EZ26", "EUR"),
    ("ESCLZ6", "SPX"),     # adversarial prefix trick; not valid CME month/year suffix
    ("ESSZ6", "SPX"),
    ("ESZ26", "WTI"),      # valid symbol paired with non-index underlying
])
def test_p2_1_unsupported_us_futures_rejected(raw_sym: str, und_tok: str) -> None:
    bad_id = f"US:CME:FUTURE:{und_tok}:20261218:{raw_sym}#{'1' * 32}"
    with pytest.raises(PredictionContractError) as e:
        make(long_kw(instrument_id=bad_id, segment="US_FUTURES", inputs=inputs(DEC, **spec_inputs("es_fut"))))
    assert _code(e) == V.INSTRUMENT_SCOPE_MISMATCH.value


# ================================================================================================
# Section 7: Label-definition artifact availability
# ================================================================================================

def test_p2_2_label_definition_provenance_and_availability() -> None:
    cfg_v1 = LabelConfig(
        config_id="tb_nifty", config_version="1.0.0", method="TRIPLE_BARRIER",
        horizons_bars=(1, 3, 5), take_profit_bps=D("25"), stop_loss_bps=D("12"),
        cost_profile=CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1")),
    )
    art_v1 = LabelDefinitionArtifact.from_label_config(
        cfg_v1, effective_from_utc=datetime(2025, 12, 1, tzinfo=UTC), available_at_utc=datetime(2025, 12, 2, tzinfo=UTC),
    )
    model_ok = dataclasses.replace(
        MODEL,
        label_definition_id=art_v1.label_definition_id,
        label_definition_version=art_v1.label_definition_version,
        label_definition_artifact_sha256=art_v1.artifact_sha256,
        label_definition_effective_from_utc=art_v1.effective_from_utc,
        label_definition_available_at_utc=art_v1.available_at_utc,
    )
    p = make(long_kw(model=model_ok))
    assert p.is_label_definition_known_at_decision
    assert verify_label_definition(p, StaticLabelDefinitionResolver((art_v1,))) is True
    assert Prediction.from_json(p.to_json()) == p

    # Available AFTER decision -> forbidden in LIVE_FAITHFUL
    late_model = dataclasses.replace(model_ok, label_definition_available_at_utc=DEC + timedelta(seconds=1))
    with pytest.raises(PredictionContractError) as e:
        make(long_kw(model=late_model))
    assert _code(e) == DQ.LOOKAHEAD_LABEL_DEFINITION.value

    # Missing label definition identity or hash
    d = json.loads(p.to_json())
    d["model"]["label_definition_id"] = ""
    with pytest.raises(PredictionContractError):
        Prediction.from_dict(d)
    d2 = json.loads(p.to_json())
    del d2["model"]["label_definition_artifact_sha256"]
    with pytest.raises(PredictionContractError) as e2:
        Prediction.from_dict(d2)
    assert _code(e2) == V.MISSING_FIELD.value

    # Version mismatch against authoritative LabelDefinitionResolver
    cfg_v2 = dataclasses.replace(cfg_v1, config_version="2.0.0")
    art_v2 = LabelDefinitionArtifact.from_label_config(
        cfg_v2, effective_from_utc=art_v1.effective_from_utc, available_at_utc=art_v1.available_at_utc,
    )
    with pytest.raises(PredictionContractError) as e3:
        verify_label_definition(p, StaticLabelDefinitionResolver((art_v2,)))
    assert _code(e3) == V.LABEL_DEFINITION_MISMATCH.value

    # Research retrospective with later-defined label definition: allowed for research ONLY, never claims known or APPROVED
    p_res = make(long_kw(model=late_model, inputs=inputs(availability_mode="EVENT_TIME")))
    assert p_res.usage_class is UsageClass.RESEARCH_RETROSPECTIVE
    assert not p_res.is_label_definition_known_at_decision
    ra_res = assess(p_res, state_at(p_res, T10))
    assert ra_res.status is RiskStatus.REJECTED and R.RESEARCH_ONLY_PREDICTION in ra_res.rejection_reasons


# ================================================================================================
# Section 8: Mandatory label-definition verification for approval
# ================================================================================================

def test_final_1_mandatory_label_definition_verification_for_approval() -> None:
    cfg = LabelConfig(
        config_id="tb_live", config_version="1.0.0", method="TRIPLE_BARRIER",
        horizons_bars=(1, 3, 5), take_profit_bps=D("25"), stop_loss_bps=D("12"),
        cost_profile=CostProfile(profile_id="us_eq", version="1.0.0", fee_bps=D("1")),
    )
    eff = datetime(2025, 12, 1, tzinfo=UTC)
    avail = datetime(2025, 12, 2, tzinfo=UTC)
    art = LabelDefinitionArtifact.from_label_config(cfg, effective_from_utc=eff, available_at_utc=avail)
    model_ok = dataclasses.replace(
        MODEL,
        label_definition_id=art.label_definition_id,
        label_definition_version=art.label_definition_version,
        label_definition_artifact_sha256=art.artifact_sha256,
        label_definition_effective_from_utc=art.effective_from_utc,
        label_definition_available_at_utc=art.available_at_utc,
    )
    p = make(long_kw(model=model_ok))
    st = state_at(p, T10)
    ok_res = StaticLabelDefinitionResolver((art,))

    # 1. Valid registered label definition permits APPROVED & eligible
    ok = assess(p, st, label_resolver=ok_res)
    assert ok.status is RiskStatus.APPROVED and ok.label_verification is VerificationStatus.VERIFIED
    assert is_execution_eligible(
        p, st, ok, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=ok_res, evidence_resolver=EVIDENCE, policy_resolver=POLICIES,
        artifact_resolver=build_artifact_resolver_for(p),
    )

    # 2. Missing resolver (label_resolver=None) fails closed
    no_res = assess(p, st, label_resolver=None)
    assert no_res.status is RiskStatus.REJECTED
    assert no_res.label_verification is VerificationStatus.UNVERIFIED
    assert R.LABEL_DEFINITION_UNVERIFIED in no_res.rejection_reasons
    assert not is_execution_eligible(
        p, st, ok, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=None, evidence_resolver=EVIDENCE,
    )

    # 3. Unknown label definition
    empty_res = StaticLabelDefinitionResolver(())
    rej_unk = assess(p, st, label_resolver=empty_res)
    assert rej_unk.status is RiskStatus.REJECTED and R.LABEL_DEFINITION_UNVERIFIED in rej_unk.rejection_reasons
    assert not is_execution_eligible(
        p, st, ok, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=empty_res, evidence_resolver=EVIDENCE,
    )

    # 4. Correct ID, wrong version
    wrong_ver = dataclasses.replace(art, label_definition_version="9.9.9")
    rej_ver = assess(p, st, label_resolver=StaticLabelDefinitionResolver((wrong_ver,)))
    assert rej_ver.status is RiskStatus.REJECTED and R.LABEL_DEFINITION_UNVERIFIED in rej_ver.rejection_reasons

    # 5. Correct version, wrong artifact SHA
    wrong_sha = dataclasses.replace(art, artifact_sha256="9" * 64)
    rej_sha = assess(p, st, label_resolver=StaticLabelDefinitionResolver((wrong_sha,)))
    assert rej_sha.status is RiskStatus.REJECTED and R.LABEL_DEFINITION_UNVERIFIED in rej_sha.rejection_reasons

    # 6. Correct artifact with mismatched availability/effective timestamps
    wrong_avail = dataclasses.replace(art, available_at_utc=avail + timedelta(seconds=1))
    rej_ts = assess(p, st, label_resolver=StaticLabelDefinitionResolver((wrong_avail,)))
    assert rej_ts.status is RiskStatus.REJECTED and R.LABEL_DEFINITION_UNVERIFIED in rej_ts.rejection_reasons

    # 7. Tampered RiskAssessment cannot bypass label verification
    with pytest.raises(RiskAssessmentContractError) as e_tamp:
        RiskAssessment.from_dict(rehash_assessment(no_res, status="APPROVED", rejection_reasons=[]))
    assert _code(e_tamp) == V.LABEL_DEFINITION_MISMATCH.value

    d_missing = json.loads(ok.to_json())
    del d_missing["label_verification"]
    with pytest.raises(PredictionContractError) as e_miss:
        RiskAssessment.from_dict(d_missing)
    assert _code(e_miss) == V.MISSING_FIELD.value

    forged_ok = RiskAssessment.from_dict(rehash_assessment(
        no_res, status="APPROVED", rejection_reasons=[], label_verification="VERIFIED",
    ))
    with pytest.raises(RiskAssessmentContractError) as e_reverify:
        verify_risk_assessment(
            forged_ok, p, st, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
            label_resolver=None, evidence_resolver=EVIDENCE, policy_resolver=POLICIES,
        )
    assert _code(e_reverify) == V.PREDICTION_MISMATCH.value

    # 8. Retrospective research with valid or late label definition is preserved but NEVER approved
    p_res = make(long_kw(
        model=dataclasses.replace(model_ok, label_definition_available_at_utc=DEC + timedelta(days=1)),
        inputs=inputs(availability_mode="EVENT_TIME"),
    ))
    st_res = state_at(p_res, T10)
    ra_res = assess(p_res, st_res, label_resolver=StaticLabelDefinitionResolver((
        dataclasses.replace(art, available_at_utc=DEC + timedelta(days=1)),
    )))
    assert ra_res.status is RiskStatus.REJECTED and R.RESEARCH_ONLY_PREDICTION in ra_res.rejection_reasons
    assert ra_res.label_verification is VerificationStatus.VERIFIED


# ================================================================================================
# Section 9: Mandatory snapshot & image bytes identity recomputation
# ================================================================================================

def test_final_2_mandatory_snapshot_and_image_recomputation(tmp_path) -> None:
    aapl = FIXTURES["aapl"]
    sv = REGISTRY.get_spec_history(aapl.instrument_id)[0]
    d_snap = datetime(2026, 1, 8, 15, 0, 2, tzinfo=UTC)
    s_open = datetime(2026, 1, 8, 14, 30, tzinfo=UTC)
    s_close = datetime(2026, 1, 8, 21, 0, tzinfo=UTC)
    hz = us_horizon(d_snap, session_id="XNYS_2026-01-08", session_open_utc=s_open, session_close_utc=s_close)

    ds, man, candles, cs, cspec, crend, img_bytes = _build_snapshot_bundle(
        aapl, sv, decision=d_snap, cal=XNYS, cal_id="XNYS", cal_ver="2026.1", session_id="XNYS_2026-01-08",
    )
    assert cs is not None and cspec is not None and crend is not None and img_bytes is not None

    p = make(long_kw(
        decision_timestamp_utc=d_snap, inference_at_utc=d_snap + timedelta(seconds=1),
        created_at_utc=d_snap + timedelta(seconds=2), expires_at_utc=d_snap + timedelta(minutes=5),
        inputs=inputs(d_snap, data_snapshot_ids=(ds.data_snapshot_id,), chart_snapshot_ids=(cs.chart_snapshot_id,)),
        horizon=hz, entry=entry(d_snap),
    ))
    st = state_at(p, d_snap + timedelta(seconds=10))
    checks = _hard_checks(st.evaluated_at_utc)
    ev = _ev_for(checks)

    # 1. Valid complete snapshots + StaticImageBytesResolver pass cleanly
    img_res = StaticImageBytesResolver({cs.chart_snapshot_id: img_bytes})
    ok_store = AuthoritativeSnapshotStore(image_resolver=img_res)
    ok_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    ok_store.add_chart_snapshot(cs, spec=cspec, renderer=crend)
    assert verify_snapshot_provenance(p, ok_store).is_verified
    ok_ra = assess(p, st, checks=checks, snapshot_resolver=ok_store, evidence_resolver=ev)
    assert ok_ra.status is RiskStatus.APPROVED and is_execution_eligible(
        p, st, ok_ra, calendar=XNYS, registry=REGISTRY, snapshot_resolver=ok_store,
        label_resolver=LABELS, evidence_resolver=ev, policy_resolver=POLICIES,
        artifact_resolver=build_artifact_resolver_for(p),
    )

    # Disk image_root verification also passes
    disk_img = tmp_path / "charts" / "out.png"
    disk_img.parent.mkdir(parents=True, exist_ok=True)
    disk_img.write_bytes(img_bytes)
    disk_store = AuthoritativeSnapshotStore()
    disk_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    disk_store.add_chart_snapshot(cs, spec=cspec, renderer=crend, image_root=str(tmp_path))
    assert verify_snapshot_provenance(p, disk_store).is_verified

    # 2. DataSnapshot without visible_candles -> UNVERIFIED (even with valid ID and manifest)
    no_candles = AuthoritativeSnapshotStore()
    no_candles.add_data_snapshot(ds, dataset_manifest=man, visible_candles=None, calendar=XNYS)
    no_candles.add_chart_snapshot(cs, spec=cspec, renderer=crend, image_bytes=img_bytes)
    res_no_candles = verify_snapshot_provenance(p, no_candles)
    assert not res_no_candles.is_verified and any("MISSING_DATA_SNAPSHOT_CANDLES" in x for x in res_no_candles.issues)

    # 3. Tampered DataSnapshot with SAME supplied data_snapshot_id -> UNVERIFIED
    tampered_same_id = dataclasses.replace(ds, visible_low="1", all_inputs_quality_verified=False)
    tamp_ds_store = AuthoritativeSnapshotStore()
    tamp_ds_store.add_data_snapshot(tampered_same_id, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    tamp_ds_store.add_chart_snapshot(cs, spec=cspec, renderer=crend, image_bytes=img_bytes)
    res_tamp_ds = verify_snapshot_provenance(p, tamp_ds_store)
    assert not res_tamp_ds.is_verified and any("TAMPERED_DATA_SNAPSHOT_FIELDS" in x for x in res_tamp_ds.issues)

    # Replaced candle content keeping same ds ID -> rehash mismatch -> UNVERIFIED
    altered_candles = list(candles)
    altered_candles[-1] = dataclasses.replace(altered_candles[-1], high=D("102"), close=D("101"))
    rehash_ds_store = AuthoritativeSnapshotStore()
    rehash_ds_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=altered_candles, calendar=XNYS)
    rehash_ds_store.add_chart_snapshot(cs, spec=cspec, renderer=crend, image_bytes=img_bytes)
    res_rehash = verify_snapshot_provenance(p, rehash_ds_store)
    assert not res_rehash.is_verified and any("DATA_SNAPSHOT_REHASH_MISMATCH" in x for x in res_rehash.issues)

    # 4. ChartSnapshot without ChartSpec / RendererInfo -> UNVERIFIED
    no_spec_store = AuthoritativeSnapshotStore()
    no_spec_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    no_spec_store.add_chart_snapshot(cs, spec=None, renderer=crend, image_bytes=img_bytes)
    res_no_spec = verify_snapshot_provenance(p, no_spec_store)
    assert not res_no_spec.is_verified and any("MISSING_CHART_SPEC" in x for x in res_no_spec.issues)

    no_rend_store = AuthoritativeSnapshotStore()
    no_rend_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    no_rend_store.add_chart_snapshot(cs, spec=cspec, renderer=None, image_bytes=img_bytes)
    res_no_rend = verify_snapshot_provenance(p, no_rend_store)
    assert not res_no_rend.is_verified and any("MISSING_CHART_RENDERER" in x for x in res_no_rend.issues)

    # 5. Tampered ChartSnapshotManifest with SAME supplied chart_snapshot_id -> UNVERIFIED
    fake_rend = dataclasses.replace(crend, renderer_version="9.9.9")
    tampered_cs = dataclasses.replace(cs, renderer_version="9.9.9")
    tamp_cs_store = AuthoritativeSnapshotStore()
    tamp_cs_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    tamp_cs_store.add_chart_snapshot(tampered_cs, spec=cspec, renderer=fake_rend, image_bytes=img_bytes)
    res_tamp_cs = verify_snapshot_provenance(p, tamp_cs_store)
    assert not res_tamp_cs.is_verified and any("CHART_ID_REHASH_MISMATCH" in x for x in res_tamp_cs.issues)

    # Tampered manifest field passing from_dict while renderer+spec stay original -> verify_chart_snapshot catches it
    tampered_cs2 = dataclasses.replace(cs, renderer_build_id="forged-build")
    tamp_cs2_store = AuthoritativeSnapshotStore()
    tamp_cs2_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    tamp_cs2_store.add_chart_snapshot(tampered_cs2, spec=cspec, renderer=crend, image_bytes=img_bytes)
    assert not verify_snapshot_provenance(p, tamp_cs2_store).is_verified

    # 6. Missing or mismatched image bytes vs image_sha256 -> UNVERIFIED
    no_img_store = AuthoritativeSnapshotStore()
    no_img_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    no_img_store.add_chart_snapshot(cs, spec=cspec, renderer=crend, image_bytes=None)
    res_no_img = verify_snapshot_provenance(p, no_img_store)
    assert not res_no_img.is_verified and any("MISSING_CHART_IMAGE_BYTES" in x for x in res_no_img.issues)

    wrong_img = _png_bytes(width=1280, height=720)[:-1] + b"\x01"
    bad_img_store = AuthoritativeSnapshotStore()
    bad_img_store.add_data_snapshot(ds, dataset_manifest=man, visible_candles=candles, calendar=XNYS)
    bad_img_store.add_chart_snapshot(cs, spec=cspec, renderer=crend, image_bytes=wrong_img)
    res_bad_img = verify_snapshot_provenance(p, bad_img_store)
    assert not res_bad_img.is_verified and any("CHART_IMAGE_SHA_MISMATCH" in x for x in res_bad_img.issues)


# ================================================================================================
# Section 10: Authoritative RiskEvidenceResolver verification
# ================================================================================================

def test_final_3_authoritative_risk_evidence_resolution() -> None:
    p = make(long_kw())
    st = state_at(p, T10)
    checks = _hard_checks(T10)
    ok_res = _ev_for(checks)

    # 1. Valid evidence from an authoritative test resolver permits approval & execution eligibility
    ok = assess(p, st, checks=checks, evidence_resolver=ok_res)
    assert ok.status is RiskStatus.APPROVED and ok.evidence_verification is VerificationStatus.VERIFIED
    assert is_execution_eligible(
        p, st, ok, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ok_res, policy_resolver=POLICIES,
        artifact_resolver=build_artifact_resolver_for(p),
    )

    # 2. Unresolved source (evidence_resolver=None or empty store) -> REJECTED & never eligible
    no_ev = assess(p, st, checks=checks, evidence_resolver=None)
    assert no_ev.status is RiskStatus.REJECTED and R.LIMIT_EVIDENCE_UNVERIFIED in no_ev.rejection_reasons
    assert no_ev.evidence_verification is VerificationStatus.UNVERIFIED
    assert not is_execution_eligible(
        p, st, ok, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=None,
    )
    empty_ev = StaticRiskEvidenceResolver()
    assert R.LIMIT_EVIDENCE_UNVERIFIED in assess(p, st, checks=checks, evidence_resolver=empty_ev).rejection_reasons

    # 3. Fake source ID / fake reference -> rejected
    fake_src = list(checks)
    fake_src[0] = dataclasses.replace(fake_src[0], evidence_source_id="fake_source")
    assert R.LIMIT_EVIDENCE_UNVERIFIED in assess(p, st, checks=fake_src, evidence_resolver=ok_res).rejection_reasons
    fake_ref = list(checks)
    fake_ref[1] = dataclasses.replace(fake_ref[1], evidence_reference="ref:fake:999")
    assert R.LIMIT_EVIDENCE_UNVERIFIED in assess(p, st, checks=fake_ref, evidence_resolver=ok_res).rejection_reasons

    # 4. Wrong evidence version (in resolver vs check/policy)
    wrong_ver_ev = StaticRiskEvidenceResolver(
        [
            ResolvedLimitEvidence.create(
                evidence_source_id=c.evidence_source_id,
                evidence_reference=c.evidence_reference,
                evidence_version="0.9.0" if i == 0 else c.evidence_version,
                limit_kind=c.limit_kind,
                observed_at_utc=c.observed_at_utc,
                observed_value=c.observed_value,
                limit_value=c.limit_value,
                observed_flag=c.observed_flag,
            )
            for i, c in enumerate(checks)
        ]
    )
    assert R.LIMIT_EVIDENCE_UNVERIFIED in assess(p, st, checks=checks, evidence_resolver=wrong_ver_ev).rejection_reasons

    # 5. Wrong observed value / flag
    wrong_obs = _ev_for([
        dataclasses.replace(c, observed_value=D("120")) if c.limit_kind is LimitKind.DAILY_LOSS_LIMIT else c
        for c in checks
    ])
    assert R.LIMIT_EVIDENCE_UNVERIFIED in assess(p, st, checks=checks, evidence_resolver=wrong_obs).rejection_reasons
    wrong_flag = _ev_for([
        dataclasses.replace(c, observed_flag=True, result=CheckResult.FAIL)
        if c.limit_kind is LimitKind.KILL_SWITCH else c
        for c in checks
    ])
    assert R.LIMIT_EVIDENCE_UNVERIFIED in assess(p, st, checks=checks, evidence_resolver=wrong_flag).rejection_reasons

    # 6. Wrong limit value
    wrong_lim = _ev_for([
        dataclasses.replace(c, limit_value=D("6000")) if c.limit_kind is LimitKind.EXPOSURE_LIMIT else c
        for c in checks
    ])
    assert R.LIMIT_EVIDENCE_UNVERIFIED in assess(p, st, checks=checks, evidence_resolver=wrong_lim).rejection_reasons

    # 7. Wrong observed timestamp
    wrong_ts = _ev_for([
        dataclasses.replace(c, observed_at_utc=T10 - timedelta(seconds=1))
        if c.limit_kind is LimitKind.POSITION_LIMIT else c
        for c in checks
    ])
    assert R.LIMIT_EVIDENCE_UNVERIFIED in assess(p, st, checks=checks, evidence_resolver=wrong_ts).rejection_reasons

    # 8. Stale & future-dated evidence
    stale_checks = _hard_checks(T10, kill_switch=11)
    rej_stale = assess(p, st, checks=stale_checks, evidence_resolver=_ev_for(stale_checks))
    assert rej_stale.status is RiskStatus.REJECTED and R.STALE_LIMIT_EVIDENCE in rej_stale.rejection_reasons
    assert rej_stale.evidence_verification is VerificationStatus.UNVERIFIED

    # Future-dated check raises; and future-dated resolved evidence mismatch fails closed
    fut_checks = list(checks)
    fut_checks[0] = dataclasses.replace(fut_checks[0], observed_at_utc=T10 + timedelta(seconds=1))
    with pytest.raises(RiskAssessmentContractError) as e_fut:
        assess(p, st, checks=fut_checks, evidence_resolver=_ev_for(fut_checks))
    assert _code(e_fut) == V.FUTURE_LIMIT_EVIDENCE.value

    fut_in_resolver = _ev_for([
        dataclasses.replace(c, observed_at_utc=T10 + timedelta(seconds=5)) if i == 0 else c
        for i, c in enumerate(checks)
    ])
    assert R.LIMIT_EVIDENCE_UNVERIFIED in assess(p, st, checks=checks, evidence_resolver=fut_in_resolver).rejection_reasons

    # 9. Missing hard-control evidence -> never APPROVED
    rej_missing_hc = assess(p, st, checks=checks[1:], evidence_resolver=_ev_for(checks[1:]))
    assert rej_missing_hc.status is RiskStatus.REJECTED
    assert R.POLICY_REJECTION in rej_missing_hc.rejection_reasons
    assert R.LIMIT_EVIDENCE_UNVERIFIED in rej_missing_hc.rejection_reasons

    # 10. Tampered evidence record & tampered RiskAssessment fail verification
    tampered_rec = ResolvedLimitEvidence.from_limit_check(checks[1])
    object.__setattr__(tampered_rec, "observed_value", D("999"))
    tampered_resolver = StaticRiskEvidenceResolver(
        [tampered_rec if c.limit_kind is LimitKind.DAILY_LOSS_LIMIT else ResolvedLimitEvidence.from_limit_check(c)
         for c in checks]
    )
    rej_tampered = assess(p, st, checks=checks, evidence_resolver=tampered_resolver)
    assert rej_tampered.status is RiskStatus.REJECTED and R.LIMIT_EVIDENCE_UNVERIFIED in rej_tampered.rejection_reasons

    forged_ev_ok = RiskAssessment.from_dict(rehash_assessment(
        no_ev, status="APPROVED", rejection_reasons=[], evidence_verification="VERIFIED",
    ))
    with pytest.raises(RiskAssessmentContractError) as e_reverify:
        verify_risk_assessment(
            forged_ev_ok, p, st, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
            label_resolver=LABELS, evidence_resolver=None,
        )
    forged_ev_ok = RiskAssessment.from_dict(rehash_assessment(
        no_ev, status="APPROVED", rejection_reasons=[], evidence_verification="VERIFIED",
    ))
    with pytest.raises(RiskAssessmentContractError) as e_reverify:
        verify_risk_assessment(
            forged_ev_ok, p, st, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
            label_resolver=LABELS, evidence_resolver=None, policy_resolver=POLICIES,
        )
    assert _code(e_reverify) == V.PREDICTION_MISMATCH.value


# ================================================================================================
# Section 11: Authoritative risk-policy binding (P1)
# ================================================================================================

def test_final_4_authoritative_risk_policy_binding() -> None:
    p = make(long_kw())
    st = state_at(p, T10)

    # 1. Custom policy using maximum permitted freshness ceilings & custom evidence version ("2.1.0")
    max_rules = tuple(
        LimitEvidenceRule(kind, "2.1.0", MAX_LIMIT_EVIDENCE_AGE_CEILINGS[kind])
        for kind in LimitKind
    )
    custom_ep = RiskEvidencePolicy(policy_id="ceiling_v2_policy", policy_version="1.0.0", rules=max_rules)
    custom_trusted = TrustedRiskPolicy.create(
        risk_policy_id="us_max_ceiling", risk_policy_version="2.1.0", evidence_policy=custom_ep,
    )
    custom_pol_res = StaticRiskPolicyResolver((custom_trusted,))

    # Observations at max ceiling age (e.g. kill_switch=60s, exposure=60s) under custom version 2.1.0
    ceiling_checks = [
        dataclasses.replace(
            c,
            evidence_version="2.1.0",
            max_evidence_age_seconds=MAX_LIMIT_EVIDENCE_AGE_CEILINGS[c.limit_kind],
            observed_at_utc=T10 - timedelta(seconds=MAX_LIMIT_EVIDENCE_AGE_CEILINGS[c.limit_kind]),
        )
        for c in _hard_checks(T10)
    ]
    ceiling_ev = _ev_for(ceiling_checks)

    ok = assess_prediction(
        p, st,
        risk_policy_id="us_max_ceiling", risk_policy_version="2.1.0",
        assessed_at_utc=T10, limit_checks=ceiling_checks,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ceiling_ev, policy_resolver=custom_pol_res,
        artifact_resolver=build_artifact_resolver_for(p),
    )
    assert ok.status is RiskStatus.APPROVED and ok.policy_verification is VerificationStatus.VERIFIED
    assert ok.risk_policy_sha256 == custom_trusted.policy_sha256
    assert is_execution_eligible(
        p, st, ok,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ceiling_ev, policy_resolver=custom_pol_res,
        artifact_resolver=build_artifact_resolver_for(p),
    )
    # Direct expected_policy also satisfies authoritative policy check
    assert is_execution_eligible(
        p, st, ok,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ceiling_ev, expected_policy=custom_trusted,
        artifact_resolver=build_artifact_resolver_for(p),
    )

    # 2. Missing policy_resolver and expected_policy -> FAIL CLOSED (never APPROVED / eligible)
    no_pol = assess(p, st, checks=ceiling_checks, evidence_resolver=ceiling_ev,
                    risk_policy_id="us_max_ceiling", risk_policy_version="2.1.0",
                    evidence_policy=custom_ep, policy_resolver=None)
    assert no_pol.status is RiskStatus.REJECTED and R.RISK_POLICY_UNVERIFIED in no_pol.rejection_reasons
    assert no_pol.policy_verification is VerificationStatus.UNVERIFIED
    assert not is_execution_eligible(
        p, st, ok,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ceiling_ev, policy_resolver=None,
    )
    with pytest.raises(RiskAssessmentContractError):
        verify_risk_assessment(
            ok, p, st,
            calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
            label_resolver=LABELS, evidence_resolver=ceiling_ev, policy_resolver=None,
        )

    # 3. Caller attempting to widen freshness limits via custom embedded RiskEvidencePolicy without trusted policy -> REJECTED
    widened = assess(
        p, st, checks=ceiling_checks, evidence_resolver=ceiling_ev,
        evidence_policy=custom_ep, policy_resolver=POLICIES,
    )
    assert widened.status is RiskStatus.REJECTED and R.RISK_POLICY_UNVERIFIED in widened.rejection_reasons

    # 4. Wrong risk_policy_id -> rejected & ineligible
    bad_id = assess(
        p, st, checks=ceiling_checks, evidence_resolver=ceiling_ev,
        risk_policy_id="unknown_policy", risk_policy_version="2.1.0",
        evidence_policy=custom_ep, policy_resolver=custom_pol_res,
    )
    assert bad_id.status is RiskStatus.REJECTED and R.RISK_POLICY_UNVERIFIED in bad_id.rejection_reasons

    # 5. Wrong risk_policy_version -> rejected & ineligible
    bad_ver = assess(
        p, st, checks=ceiling_checks, evidence_resolver=ceiling_ev,
        risk_policy_id="us_max_ceiling", risk_policy_version="9.9.9",
        evidence_policy=custom_ep, policy_resolver=custom_pol_res,
    )
    assert bad_ver.status is RiskStatus.REJECTED and R.RISK_POLICY_UNVERIFIED in bad_ver.rejection_reasons

    # 6. Modified evidence rules after assessment creation (both raw and rehashed JSON) -> caught!
    raw_ok = json.loads(ok.to_json())
    raw_ok["evidence_policy"]["rules"][-1]["max_age_seconds"] = 5
    with pytest.raises(RiskAssessmentContractError) as e_sha:
        RiskAssessment.from_dict({**raw_ok, "risk_assessment_id": "0" * 64})
    assert _code(e_sha) == V.RISK_POLICY_MISMATCH.value

    altered_ep = RiskEvidencePolicy(
        policy_id=custom_ep.policy_id,
        policy_version=custom_ep.policy_version,
        rules=tuple(
            dataclasses.replace(r, max_age_seconds=5) if r.limit_kind is LimitKind.MAX_TRADES_PER_DAY else r
            for r in custom_ep.rules
        ),
    )
    recomputed_policy_sha = TrustedRiskPolicy.create(
        risk_policy_id="us_max_ceiling", risk_policy_version="2.1.0", evidence_policy=altered_ep,
    ).policy_sha256
    forged_rule_ra = RiskAssessment.from_dict(rehash_assessment(
        ok, evidence_policy=json.loads(altered_ep.to_json()), risk_policy_sha256=recomputed_policy_sha,
    ))
    with pytest.raises(RiskAssessmentContractError) as e_rule_verify:
        verify_risk_assessment(
            forged_rule_ra, p, st,
            calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
            label_resolver=LABELS, evidence_resolver=ceiling_ev, policy_resolver=custom_pol_res,
        )
    assert _code(e_rule_verify) == V.PREDICTION_MISMATCH.value
    assert not is_execution_eligible(
        p, st, forged_rule_ra,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ceiling_ev, policy_resolver=custom_pol_res,
    )

    # 7. Re-verification with a different trusted policy -> rejected
    other_trusted = TrustedRiskPolicy.create(
        risk_policy_id="us_max_ceiling",
        risk_policy_version="2.1.0",
        evidence_policy=RiskEvidencePolicy(
            policy_id="different", policy_version="1.0.0",
            rules=tuple(dataclasses.replace(r, max_age_seconds=2) for r in custom_ep.rules),
        ),
    )
    assert not is_execution_eligible(
        p, st, ok,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ceiling_ev, expected_policy=other_trusted,
    )
    with pytest.raises(RiskAssessmentContractError):
        verify_risk_assessment(
            ok, p, st,
            calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
            label_resolver=LABELS, evidence_resolver=ceiling_ev, expected_policy=other_trusted,
        )

    # 8. RiskAssessment.is_approved stored status alone is not execution authorization
    # Even a valid deserialized APPROVED record without authoritative policy_resolver cannot be execution-eligible
    deserialized = RiskAssessment.from_json(ok.to_json())
    assert deserialized.is_approved is True
    assert not is_execution_eligible(
        p, st, deserialized,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ceiling_ev,
    )


# ================================================================================================
# Section 12: Instrument scope of risk evidence (P2)
# ================================================================================================

def test_final_5_risk_evidence_instrument_scope() -> None:
    p = make(long_kw())   # AAPL
    st = state_at(p, T10)
    spy_id = FIXTURES["spy"].instrument_id

    max_spread = LimitCheck.evaluate(
        "max_spread", LimitKind.MAX_SPREAD, "1",
        observed_value=D("0.01"), limit_value=D("0.02"),
        observed_at_utc=T10, evidence_source_id="quote_obs",
        evidence_reference="ref:spread:aapl", evidence_version="1.0.0", max_evidence_age_seconds=10,
    )
    base_checks = _hard_checks(T10)
    checks_with_spread = base_checks + [max_spread]

    # 1. Correct instrument-scoped evidence (MAX_SPREAD & RESTRICTED_INSTRUMENT bound to AAPL;
    #    portfolio/engine limits unscoped None) -> APPROVED & eligible
    valid_ev = StaticRiskEvidenceResolver()
    for c in checks_with_spread:
        valid_ev.add(ResolvedLimitEvidence.from_limit_check(
            c,
            instrument_id=AAPL if c.limit_kind in (LimitKind.RESTRICTED_INSTRUMENT, LimitKind.MAX_SPREAD) else None,
        ))
    ok = assess(p, st, checks=checks_with_spread, evidence_resolver=valid_ev)
    assert ok.status is RiskStatus.APPROVED
    assert is_execution_eligible(
        p, st, ok, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=valid_ev, policy_resolver=POLICIES,
        artifact_resolver=build_artifact_resolver_for(p),
    )

    # 2. MAX_SPREAD evidence without instrument_id -> fails closed
    spread_no_inst = StaticRiskEvidenceResolver()
    for c in checks_with_spread:
        spread_no_inst.add(ResolvedLimitEvidence.from_limit_check(
            c, instrument_id=AAPL if c.limit_kind is LimitKind.RESTRICTED_INSTRUMENT else None,
        ))
    rej_spread_none = assess(p, st, checks=checks_with_spread, evidence_resolver=spread_no_inst)
    assert rej_spread_none.status is RiskStatus.REJECTED and R.LIMIT_EVIDENCE_UNVERIFIED in rej_spread_none.rejection_reasons

    # 3. MAX_SPREAD evidence for another instrument (SPY) -> fails closed
    spread_other_inst = StaticRiskEvidenceResolver()
    for c in checks_with_spread:
        spread_other_inst.add(ResolvedLimitEvidence.from_limit_check(
            c, instrument_id=spy_id if c.limit_kind is LimitKind.MAX_SPREAD else (AAPL if c.limit_kind is LimitKind.RESTRICTED_INSTRUMENT else None),
        ))
    rej_spread_other = assess(p, st, checks=checks_with_spread, evidence_resolver=spread_other_inst)
    assert rej_spread_other.status is RiskStatus.REJECTED and R.LIMIT_EVIDENCE_UNVERIFIED in rej_spread_other.rejection_reasons
    assert not is_execution_eligible(
        p, st, ok, calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=spread_other_inst, policy_resolver=POLICIES,
    )

    # 4. RESTRICTED_INSTRUMENT evidence without instrument_id -> fails closed
    rest_no_inst = StaticRiskEvidenceResolver()
    for c in base_checks:
        rest_no_inst.add(ResolvedLimitEvidence.from_limit_check(c, instrument_id=None))
    rej_rest_none = assess(p, st, checks=base_checks, evidence_resolver=rest_no_inst)
    assert rej_rest_none.status is RiskStatus.REJECTED and R.LIMIT_EVIDENCE_UNVERIFIED in rej_rest_none.rejection_reasons

    # 5. RESTRICTED_INSTRUMENT evidence for another instrument (SPY) -> fails closed
    rest_other_inst = StaticRiskEvidenceResolver()
    for c in base_checks:
        rest_other_inst.add(ResolvedLimitEvidence.from_limit_check(
            c, instrument_id=spy_id if c.limit_kind is LimitKind.RESTRICTED_INSTRUMENT else None,
        ))
    rej_rest_other = assess(p, st, checks=base_checks, evidence_resolver=rest_other_inst)
    assert rej_rest_other.status is RiskStatus.REJECTED and R.LIMIT_EVIDENCE_UNVERIFIED in rej_rest_other.rejection_reasons


# Regression: the p1_2 results must not depend on the actual wall-clock date / time.
@pytest.mark.parametrize("wall_clock", [
    datetime(2020, 1, 2, 0, 0, tzinfo=UTC),                 # long before every fixture timestamp
    datetime(2026, 12, 1, 15, 0, 1, tzinfo=UTC),            # between registration and DEC_LIVE
    datetime(2026, 12, 1, 15, 0, 3, tzinfo=UTC),            # just after DEC_LIVE (the original failure mode)
    datetime(2035, 6, 30, 23, 59, 59, tzinfo=UTC),          # far future
])
def test_p1_2_results_independent_of_wall_clock(monkeypatch: pytest.MonkeyPatch, wall_clock: datetime) -> None:
    from ml_data.instruments import repository as repo_mod

    monkeypatch.setattr(repo_mod, "_utc_now", lambda: wall_clock)
    reg, aapl, _spy, _opt = _live_registry_with_aapl_and_spy_option()
    try:
        assert reg.get_spec_history(aapl.instrument_id)[-1].recorded_at == LIVE_REGISTERED_AT
    finally:
        reg.close()
    test_p1_2_authoritative_instrument_registry_binding()
    test_p1_2_forged_and_mismatched_instrument_specifications_fail_closed()


def test_registry_default_clock_is_the_wall_clock_and_injected_clock_must_be_aware(monkeypatch: pytest.MonkeyPatch) -> None:
    from ml_data.instruments import repository as repo_mod

    wall = datetime(2031, 3, 4, 5, 6, 7, tzinfo=UTC)
    monkeypatch.setattr(repo_mod, "_utc_now", lambda: wall)
    reg = InstrumentRegistry(":memory:")
    reg.register(FIXTURES["aapl"])
    assert reg.get_spec_history(FIXTURES["aapl"].instrument_id)[-1].recorded_at == wall
    reg.close()
    naive = InstrumentRegistry.__new__(InstrumentRegistry)
    with pytest.raises(Exception, match="timezone-aware"):
        naive.__init__(":memory:", clock=lambda: datetime(2026, 1, 1))
