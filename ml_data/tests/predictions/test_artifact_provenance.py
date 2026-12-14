"""Adversarial tests for Phase 0 Step 3 ML Artifact Provenance (PredictionArtifactResolver)."""
from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import timedelta
from decimal import Decimal as D

import pytest

from ml_data.predictions import (
    CalibrationArtifact,
    CostModelArtifact,
    DecisionPolicyArtifact,
    DynamicCostEvidenceRecord,
    DynamicCostEvidenceResolver,
    DynamicCostFreshnessPolicy,
    DynamicCostInput,
    FeaturePayloadResolver,
    FeatureSetArtifact,
    FeatureSnapshotArtifact,
    ModelArtifact,
    Prediction,
    PredictionContractError,
    RiskAssessment,
    RiskAssessmentContractError,
    RiskLevels,
    RiskRejectionCode,
    RiskStatus,
    StaticDynamicCostEvidenceResolver,
    StaticFeaturePayloadResolver,
    StaticPredictionArtifactResolver,
    StaticRiskEvidenceResolver,
    VerificationStatus,
    assess_prediction,
    canonical_feature_payload_bytes,
    compute_cost_profile_sha256,
    compute_dynamic_cost_evidence_sha256,
    compute_feature_snapshot_id,
    derive_round_trip_costs_from_profile,
    is_execution_eligible,
    verify_prediction_artifacts,
    verify_risk_assessment,
)
from ml_data.charts.hashing import sha256_of_payload
from ml_data.simulator import CostProfile

from .test_prediction_contract import (
    DEC,
    HARD,
    LABELS,
    POLICIES,
    REGISTRY,
    SNAPSHOTS,
    XNYS,
    assess,
    build_artifact_resolver_for,
    inputs,
    long_kw,
    make,
    no_trade_kw,
    state_at,
)


def _ev(checks, iid: str) -> StaticRiskEvidenceResolver:
    r = StaticRiskEvidenceResolver()
    r.add_from_checks(checks, instrument_id=iid)
    return r


def _full_eligible_check(p, st, a, art_res) -> bool:
    checks = [dataclasses.replace(c, observed_at_utc=st.evaluated_at_utc) for c in HARD]
    return is_execution_eligible(
        p, st, a,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=_ev(checks, p.instrument_id),
        policy_resolver=POLICIES, artifact_resolver=art_res,
    )


def test_adversarial_artifact_provenance_rejections() -> None:
    p = make(long_kw())
    st = state_at(p, DEC + timedelta(seconds=10))
    base_art = build_artifact_resolver_for(p)

    # 1. Valid authoritative artifact references permit approval
    ok = assess(p, st, artifact_resolver=base_art)
    assert ok.status is RiskStatus.APPROVED
    assert ok.artifact_verification is VerificationStatus.VERIFIED
    assert _full_eligible_check(p, st, ok, base_art) is True

    # 2. Missing artifact resolver -> UNVERIFIED + REJECTED
    no_res = assess(p, st, artifact_resolver=None)
    assert no_res.artifact_verification is VerificationStatus.UNVERIFIED
    assert no_res.status is RiskStatus.REJECTED
    assert RiskRejectionCode.ARTIFACT_PROVENANCE_UNVERIFIED in no_res.rejection_reasons
    assert _full_eligible_check(p, st, no_res, None) is False

    # 3. Fake model SHA with valid-looking timestamp
    bad_sha = dataclasses.replace(
        base_art,
        models=(dataclasses.replace(base_art.models[0], artifact_sha256="9" * 64),),
    )
    r_sha = assess(p, st, artifact_resolver=bad_sha)
    assert r_sha.artifact_verification is VerificationStatus.UNVERIFIED
    assert RiskRejectionCode.ARTIFACT_PROVENANCE_UNVERIFIED in r_sha.rejection_reasons

    # 4. Model unavailable at decision time (resolved artifact available_at > decision_ts)
    late_mod = dataclasses.replace(
        base_art,
        models=(dataclasses.replace(base_art.models[0], available_at_utc=DEC + timedelta(seconds=1)),),
    )
    assert verify_prediction_artifacts(p, late_mod).status is VerificationStatus.UNVERIFIED

    # 5. Unknown feature set
    no_fs = dataclasses.replace(base_art, feature_sets=())
    assert assess(p, st, artifact_resolver=no_fs).artifact_verification is VerificationStatus.UNVERIFIED

    # 6. Feature snapshot ID mismatch (wrong data_snapshot_ids in resolved snapshot)
    bad_fsnap = dataclasses.replace(
        base_art,
        feature_snapshots=(dataclasses.replace(base_art.feature_snapshots[0], data_snapshot_ids=("0" * 64,)),),
    )
    assert assess(p, st, artifact_resolver=bad_fsnap).artifact_verification is VerificationStatus.UNVERIFIED

    # 7. Decision-policy hash mismatch (policy_spec does not hash to artifact_sha256)
    bad_dp = dataclasses.replace(
        base_art,
        decision_policies=(
            DecisionPolicyArtifact(
                decision_policy_id=p.model.decision_policy_id,
                decision_policy_version=p.model.decision_policy_version,
                artifact_sha256="d" * 64,
                effective_from_utc=p.model.decision_policy_effective_from_utc,
                policy_spec={"threshold": "0.99"},
            ),
        ),
    )
    assert assess(p, st, artifact_resolver=bad_dp).artifact_verification is VerificationStatus.UNVERIFIED

    # 8. Missing direction calibrator
    no_dcal = dataclasses.replace(base_art, direction_calibrators=())
    assert assess(p, st, artifact_resolver=no_dcal).artifact_verification is VerificationStatus.UNVERIFIED

    # 9. Missing outcome calibrator
    no_ocal = dataclasses.replace(base_art, outcome_calibrators=())
    assert assess(p, st, artifact_resolver=no_ocal).artifact_verification is VerificationStatus.UNVERIFIED

    # 10. Calibrator available after decision
    late_cal = dataclasses.replace(
        base_art,
        direction_calibrators=(
            CalibrationArtifact(
                method=base_art.direction_calibrators[0].method,
                method_version=base_art.direction_calibrators[0].method_version,
                artifact_sha256=base_art.direction_calibrators[0].artifact_sha256,
                fitted_on_dataset_id=base_art.direction_calibrators[0].fitted_on_dataset_id,
                fitted_until_utc=base_art.direction_calibrators[0].fitted_until_utc,
                available_at_utc=DEC + timedelta(minutes=1),
            ),
        ),
    )
    assert verify_prediction_artifacts(p, late_cal).status is VerificationStatus.UNVERIFIED

    # 11. Wrong CostProfile version
    bad_cp_ver = dataclasses.replace(
        base_art,
        cost_models=(
            CostModelArtifact(
                cost_model_id=p.costs.cost_model_id,
                cost_model_version=p.costs.cost_model_version,
                cost_profile=CostProfile(profile_id=p.costs.cost_model_id, version="9.9.9"),
                config_sha256=base_art.cost_models[0].config_sha256,
                effective_from_utc=base_art.cost_models[0].effective_from_utc,
            ),
        ),
    )
    assert assess(p, st, artifact_resolver=bad_cp_ver).artifact_verification is VerificationStatus.UNVERIFIED

    # 12. Wrong CostProfile hash
    bad_cp_hash = dataclasses.replace(
        base_art,
        cost_models=(dataclasses.replace(base_art.cost_models[0], config_sha256="8" * 64),),
    )
    assert assess(p, st, artifact_resolver=bad_cp_hash).artifact_verification is VerificationStatus.UNVERIFIED

    # 13. Serialized APPROVED assessment without artifact verification cannot bypass verify/eligibility
    tampered_dict = ok.to_dict()
    tampered_dict["artifact_verification"] = "UNVERIFIED"
    with pytest.raises(RiskAssessmentContractError):
        RiskAssessment.from_dict(tampered_dict)
    # Even a valid serialized APPROVED assessment fails verification if resolver is missing on verify_risk_assessment
    loaded = RiskAssessment.from_json(ok.to_json())
    assert _full_eligible_check(p, st, loaded, None) is False
    with pytest.raises(RiskAssessmentContractError):
        verify_risk_assessment(
            loaded, p, st,
            calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
            label_resolver=LABELS, evidence_resolver=_ev([dataclasses.replace(c, observed_at_utc=st.evaluated_at_utc) for c in HARD], p.instrument_id),
            policy_resolver=POLICIES, artifact_resolver=None,
        )

    # 14. Research retrospective prediction remains non-approvable & NO_TRADE remains NOT_APPLICABLE
    p_res = make(long_kw(inputs=inputs(availability_mode="EVENT_TIME")))
    st_res = state_at(p_res, DEC + timedelta(seconds=10))
    rej_res = assess(p_res, st_res, artifact_resolver=build_artifact_resolver_for(p_res))
    assert rej_res.status is RiskStatus.REJECTED
    assert RiskRejectionCode.RESEARCH_ONLY_PREDICTION in rej_res.rejection_reasons

    p_nt = make(no_trade_kw())
    st_nt = state_at(p_nt, DEC + timedelta(seconds=10))
    na = assess(p_nt, st_nt, artifact_resolver=None)
    assert na.status is RiskStatus.NOT_APPLICABLE


def test_p1a_feature_set_and_decision_policy_hash_binding() -> None:
    p = make(long_kw())
    st = state_at(p, DEC + timedelta(seconds=10))
    base_art = build_artifact_resolver_for(p)

    # 1. Wrong feature-set SHA
    bad_fs_sha = dataclasses.replace(
        base_art,
        feature_sets=(dataclasses.replace(base_art.feature_sets[0], artifact_sha256="9" * 64),),
    )
    assert verify_prediction_artifacts(p, bad_fs_sha).status is VerificationStatus.UNVERIFIED
    assert assess(p, st, artifact_resolver=bad_fs_sha).artifact_verification is VerificationStatus.UNVERIFIED

    # 2. Wrong decision-policy SHA with policy_spec absent (None)
    bad_dp_sha_none = dataclasses.replace(
        base_art,
        decision_policies=(dataclasses.replace(base_art.decision_policies[0], artifact_sha256="8" * 64, policy_spec=None),),
    )
    assert verify_prediction_artifacts(p, bad_dp_sha_none).status is VerificationStatus.UNVERIFIED
    assert assess(p, st, artifact_resolver=bad_dp_sha_none).artifact_verification is VerificationStatus.UNVERIFIED

    # 3. Wrong decision-policy SHA with policy_spec present (even if policy_spec self-hashes to resolver SHA)
    spec = {"threshold": "0.55", "max_holding_minutes": 30}
    spec_sha = sha256_of_payload(spec)
    bad_dp_sha_spec = dataclasses.replace(
        base_art,
        decision_policies=(
            dataclasses.replace(base_art.decision_policies[0], artifact_sha256=spec_sha, policy_spec=spec),
        ),
    )
    assert verify_prediction_artifacts(p, bad_dp_sha_spec).status is VerificationStatus.UNVERIFIED

    # 4. Matching decision-policy SHA with policy_spec present passes, but tampered policy_spec fails
    p_spec = make(long_kw(model=dataclasses.replace(p.model, decision_policy_artifact_sha256=spec_sha)))
    art_spec_ok = dataclasses.replace(
        build_artifact_resolver_for(p_spec),
        decision_policies=(
            dataclasses.replace(base_art.decision_policies[0], artifact_sha256=spec_sha, policy_spec=spec),
        ),
    )
    assert verify_prediction_artifacts(p_spec, art_spec_ok).status is VerificationStatus.VERIFIED
    art_spec_tampered = dataclasses.replace(
        art_spec_ok,
        decision_policies=(
            dataclasses.replace(art_spec_ok.decision_policies[0], policy_spec={"threshold": "0.10"}),
        ),
    )
    assert verify_prediction_artifacts(p_spec, art_spec_tampered).status is VerificationStatus.UNVERIFIED

    # 5. Tampered serialized prediction JSON fails content-id check, and re-hashed tampered JSON fails resolver check
    payload = p.to_dict()
    payload["model"]["feature_set_artifact_sha256"] = "0" * 64
    with pytest.raises(PredictionContractError):
        Prediction.from_json(json.dumps(payload))
    tampered_fs_p = Prediction.from_json(
        make(long_kw(model=dataclasses.replace(p.model, feature_set_artifact_sha256="0" * 64))).to_json()
    )
    assert verify_prediction_artifacts(tampered_fs_p, base_art).status is VerificationStatus.UNVERIFIED

    payload2 = p.to_dict()
    payload2["model"]["decision_policy_artifact_sha256"] = "0" * 64
    with pytest.raises(PredictionContractError):
        Prediction.from_json(json.dumps(payload2))
    tampered_dp_p = Prediction.from_json(
        make(long_kw(model=dataclasses.replace(p.model, decision_policy_artifact_sha256="0" * 64))).to_json()
    )
    assert verify_prediction_artifacts(tampered_dp_p, base_art).status is VerificationStatus.UNVERIFIED


def test_p1b_p1c_feature_snapshot_timestamps_and_digest_attestation() -> None:
    p = make(long_kw())
    st = state_at(p, DEC + timedelta(seconds=10))
    base_art = build_artifact_resolver_for(p)
    fsnap = base_art.feature_snapshots[0]

    # P1-B: Missing as_of_utc for LIVE_FAITHFUL -> UNVERIFIED (even with matching digest)
    no_as_of_id = compute_feature_snapshot_id(
        feature_set_id=fsnap.feature_set_id,
        feature_set_version=fsnap.feature_set_version,
        feature_payload_sha256=fsnap.feature_payload_sha256,
        data_snapshot_ids=fsnap.data_snapshot_ids,
        chart_snapshot_ids=fsnap.chart_snapshot_ids,
        as_of_utc=None,
        available_at_utc=fsnap.available_at_utc,
    )
    p_no_as_of = make(long_kw(model=dataclasses.replace(p.model, feature_snapshot_id=no_as_of_id)))
    no_as_of = dataclasses.replace(
        build_artifact_resolver_for(p_no_as_of),
        feature_snapshots=(dataclasses.replace(fsnap, feature_snapshot_id=no_as_of_id, as_of_utc=None),),
    )
    res_no_as_of = verify_prediction_artifacts(p_no_as_of, no_as_of)
    assert res_no_as_of.status is VerificationStatus.UNVERIFIED
    assert "FEATURE_SNAPSHOT_TIMESTAMPS_MISSING" in res_no_as_of.issues
    assert assess(p_no_as_of, state_at(p_no_as_of, DEC + timedelta(seconds=10)), artifact_resolver=no_as_of).artifact_verification is VerificationStatus.UNVERIFIED

    # P1-B: Missing available_at_utc for LIVE_FAITHFUL -> UNVERIFIED (even with matching digest)
    no_avail_id = compute_feature_snapshot_id(
        feature_set_id=fsnap.feature_set_id,
        feature_set_version=fsnap.feature_set_version,
        feature_payload_sha256=fsnap.feature_payload_sha256,
        data_snapshot_ids=fsnap.data_snapshot_ids,
        chart_snapshot_ids=fsnap.chart_snapshot_ids,
        as_of_utc=fsnap.as_of_utc,
        available_at_utc=None,
    )
    p_no_avail = make(long_kw(model=dataclasses.replace(p.model, feature_snapshot_id=no_avail_id)))
    no_avail = dataclasses.replace(
        build_artifact_resolver_for(p_no_avail),
        feature_snapshots=(dataclasses.replace(fsnap, feature_snapshot_id=no_avail_id, available_at_utc=None),),
    )
    res_no_avail = verify_prediction_artifacts(p_no_avail, no_avail)
    assert res_no_avail.status is VerificationStatus.UNVERIFIED
    assert "FEATURE_SNAPSHOT_TIMESTAMPS_MISSING" in res_no_avail.issues

    # P1-B: Future as_of_utc / available_at_utc -> UNVERIFIED
    future_as_of = dataclasses.replace(
        base_art,
        feature_snapshots=(dataclasses.replace(fsnap, as_of_utc=DEC + timedelta(minutes=1)),),
    )
    assert verify_prediction_artifacts(p, future_as_of).status is VerificationStatus.UNVERIFIED
    future_avail = dataclasses.replace(
        base_art,
        feature_snapshots=(dataclasses.replace(fsnap, available_at_utc=DEC + timedelta(minutes=1)),),
    )
    assert verify_prediction_artifacts(p, future_avail).status is VerificationStatus.UNVERIFIED

    # P1-C: Tampered feature_payload_sha256 with unchanged feature_snapshot_id -> UNVERIFIED (payload digest mismatch)
    tampered_payload = dataclasses.replace(
        base_art,
        feature_snapshots=(dataclasses.replace(fsnap, feature_payload_sha256="9" * 64),),
    )
    res_tampered_payload = verify_prediction_artifacts(p, tampered_payload)
    assert res_tampered_payload.status is VerificationStatus.UNVERIFIED
    assert "FEATURE_PAYLOAD_DIGEST_MISMATCH" in res_tampered_payload.issues
    assert assess(p, st, artifact_resolver=tampered_payload).artifact_verification is VerificationStatus.UNVERIFIED

    # P1-C: Tampered data_snapshot_ids with unchanged feature_snapshot_id -> UNVERIFIED
    tampered_inputs = dataclasses.replace(
        base_art,
        feature_snapshots=(dataclasses.replace(fsnap, data_snapshot_ids=("7" * 64,)),),
    )
    res_tampered_inputs = verify_prediction_artifacts(p, tampered_inputs)
    assert res_tampered_inputs.status is VerificationStatus.UNVERIFIED
    assert "FEATURE_SNAPSHOT_DIGEST_MISMATCH" in res_tampered_inputs.issues


def test_p1a_cost_assumptions_bound_to_cost_profile() -> None:
    from .test_prediction_contract import DEFAULT_COST_PROFILE, costs, short_kw

    # 1. Valid CostProfile with fixed_fee_per_order + explicit assumed_order_quantity
    cp_fixed = CostProfile(
        profile_id="us_equity_fixed",
        version="1.0.0",
        fee_bps=D("0.25"),
        fixed_fee_per_order=D("1.00"),
        slippage_bps=D("0.5"),
        spread_half_bps=D("1"),
    )
    cp_fixed_sha = compute_cost_profile_sha256(cp_fixed)
    derived_fixed = derive_round_trip_costs_from_profile(
        cp_fixed,
        expected_entry_price=D("100"),
        segment="US_EQUITY",
        assumed_order_quantity=D("100"),
    )
    p_fixed = make(
        long_kw(
            costs=costs(
                cost_model_id="us_equity_fixed",
                cost_profile_config_sha256=cp_fixed_sha,
                assumed_order_quantity=D("100"),
                spread_cost_per_unit=derived_fixed["spread_cost_per_unit"],
                slippage_cost_per_unit=derived_fixed["slippage_cost_per_unit"],
                fee_cost_per_unit=derived_fixed["fee_cost_per_unit"],
            )
        )
    )
    art_fixed = dataclasses.replace(
        build_artifact_resolver_for(p_fixed),
        cost_models=(
            CostModelArtifact(
                cost_model_id="us_equity_fixed",
                cost_model_version="1.0.0",
                cost_profile=cp_fixed,
                config_sha256=cp_fixed_sha,
                effective_from_utc=p_fixed.costs.cost_model_effective_from_utc,
            ),
        ),
    )
    assert verify_prediction_artifacts(p_fixed, art_fixed).status is VerificationStatus.VERIFIED
    assert assess(p_fixed, state_at(p_fixed, DEC + timedelta(seconds=10)), artifact_resolver=art_fixed).status is RiskStatus.APPROVED

    # Missing assumed_order_quantity when fixed_fee_per_order > 0 -> UNVERIFIED (never silently assumes qty)
    p_no_qty = make(long_kw(costs=dataclasses.replace(p_fixed.costs, assumed_order_quantity=None)))
    assert verify_prediction_artifacts(p_no_qty, dataclasses.replace(build_artifact_resolver_for(p_no_qty), cost_models=art_fixed.cost_models)).status is VerificationStatus.UNVERIFIED

    # 2. Understated fee amount -> UNVERIFIED
    p = make(long_kw())
    base_art = build_artifact_resolver_for(p)
    p_low_fee = make(long_kw(costs=costs(fee_cost_per_unit=D("0.001"))))
    res_low_fee = verify_prediction_artifacts(p_low_fee, dataclasses.replace(build_artifact_resolver_for(p_low_fee), cost_models=base_art.cost_models))
    assert res_low_fee.status is VerificationStatus.UNVERIFIED
    assert "COST_FEE_MISMATCH" in res_low_fee.issues
    assert assess(p_low_fee, state_at(p_low_fee, DEC + timedelta(seconds=10)), artifact_resolver=dataclasses.replace(build_artifact_resolver_for(p_low_fee), cost_models=base_art.cost_models)).artifact_verification is VerificationStatus.UNVERIFIED

    # 3. Understated slippage amount -> UNVERIFIED
    p_low_slip = make(long_kw(costs=costs(slippage_cost_per_unit=D("0.001"))))
    res_low_slip = verify_prediction_artifacts(p_low_slip, dataclasses.replace(build_artifact_resolver_for(p_low_slip), cost_models=base_art.cost_models))
    assert res_low_slip.status is VerificationStatus.UNVERIFIED
    assert "COST_SLIPPAGE_MISMATCH" in res_low_slip.issues

    # 4. Changed profile configuration under the same ID/version -> UNVERIFIED
    cp_changed = dataclasses.replace(DEFAULT_COST_PROFILE, fee_bps=D("5.0"))
    art_changed = dataclasses.replace(
        base_art,
        cost_models=(
            CostModelArtifact(
                cost_model_id=DEFAULT_COST_PROFILE.profile_id,
                cost_model_version=DEFAULT_COST_PROFILE.version,
                cost_profile=cp_changed,
                config_sha256=compute_cost_profile_sha256(cp_changed),
                effective_from_utc=p.costs.cost_model_effective_from_utc,
            ),
        ),
    )
    assert verify_prediction_artifacts(p, art_changed).status is VerificationStatus.UNVERIFIED

    # 5. Wrong expected profile hash -> UNVERIFIED
    p_bad_hash = make(long_kw(costs=costs(cost_profile_config_sha256="9" * 64)))
    assert verify_prediction_artifacts(p_bad_hash, dataclasses.replace(build_artifact_resolver_for(p_bad_hash), cost_models=base_art.cost_models)).status is VerificationStatus.UNVERIFIED

    # 6. Valid US_EQUITY SHORT with borrow_cost_per_unit + DynamicCostInput passes; missing/future borrow evidence fails
    from .test_prediction_contract import AAPL
    borrow_obs = DEC - timedelta(seconds=5)
    borrow_sha = compute_dynamic_cost_evidence_sha256(
        evidence_id="ev-borrow_cost_per_unit-0",
        evidence_version="1.0.0",
        instrument_id=AAPL,
        cost_field="borrow_cost_per_unit",
        source="BROKER_BORROW_FEED",
        observed_at_utc=borrow_obs,
        currency="USD",
        units="USD_PER_UNIT",
        value_per_unit=D("0.01"),
        source_payload={"field": "borrow_cost_per_unit", "source": "BROKER_BORROW_FEED", "seq": 0},
    )
    borrow_ev = DynamicCostInput(
        cost_field="borrow_cost_per_unit",
        source="BROKER_BORROW_FEED",
        observed_at_utc=borrow_obs,
        units="USD_PER_UNIT",
        value_per_unit=D("0.01"),
        evidence_sha256=borrow_sha,
    )
    p_short_ok = make(short_kw(costs=costs(borrow_cost_per_unit=D("0.01"), dynamic_inputs=(borrow_ev,))))
    assert verify_prediction_artifacts(p_short_ok, build_artifact_resolver_for(p_short_ok)).status is VerificationStatus.VERIFIED

    p_short_no_ev = make(short_kw(costs=costs(borrow_cost_per_unit=D("0.01"))))
    res_short_no_ev = verify_prediction_artifacts(p_short_no_ev, build_artifact_resolver_for(p_short_no_ev))
    assert res_short_no_ev.status is VerificationStatus.UNVERIFIED
    assert "COST_BORROW_EVIDENCE_MISSING" in res_short_no_ev.issues

    with pytest.raises(PredictionContractError):
        make(short_kw(costs=costs(borrow_cost_per_unit=D("0.01"), dynamic_inputs=(dataclasses.replace(borrow_ev, observed_at_utc=DEC + timedelta(seconds=5)),))))

    # 7. JSON tampering of cost_profile_config_sha256 or fee_cost_per_unit is rejected
    raw = p.to_dict()
    raw["costs"]["fee_cost_per_unit"] = "0.0001"
    with pytest.raises(PredictionContractError):
        Prediction.from_json(json.dumps(raw))
    raw2 = p.to_dict()
    raw2["costs"]["cost_profile_config_sha256"] = "0" * 64
    with pytest.raises(PredictionContractError):
        Prediction.from_json(json.dumps(raw2))


def test_p1b_actual_feature_payload_integrity() -> None:
    p = make(long_kw())
    st = state_at(p, DEC + timedelta(seconds=10))
    base_art = build_artifact_resolver_for(p)
    fsnap = base_art.feature_snapshots[0]

    # 1. Valid actual feature payload via separate FeaturePayloadResolver
    payload_bytes = canonical_feature_payload_bytes({"close": "100", "rsi_14": "55.2"})
    separate_pr = StaticFeaturePayloadResolver(payloads={fsnap.feature_snapshot_id: payload_bytes})
    assert verify_prediction_artifacts(p, base_art, payload_resolver=separate_pr).status is VerificationStatus.VERIFIED

    # 2. Wrong payload bytes with unchanged digest -> UNVERIFIED
    wrong_bytes = canonical_feature_payload_bytes({"close": "999", "rsi_14": "10.0"})
    bad_bytes_art = dataclasses.replace(base_art, feature_payloads={fsnap.feature_snapshot_id: wrong_bytes})
    res_bad_bytes = verify_prediction_artifacts(p, bad_bytes_art)
    assert res_bad_bytes.status is VerificationStatus.UNVERIFIED
    assert "FEATURE_PAYLOAD_DIGEST_MISMATCH" in res_bad_bytes.issues
    assert assess(p, st, artifact_resolver=bad_bytes_art).artifact_verification is VerificationStatus.UNVERIFIED

    # 3. Attacker changes payload digest AND recomputes snapshot ID without changing authoritative payload bytes -> UNVERIFIED
    forged_digest = hashlib.sha256(wrong_bytes).hexdigest()
    forged_id = compute_feature_snapshot_id(
        feature_set_id=fsnap.feature_set_id,
        feature_set_version=fsnap.feature_set_version,
        feature_payload_sha256=forged_digest,
        data_snapshot_ids=fsnap.data_snapshot_ids,
        chart_snapshot_ids=fsnap.chart_snapshot_ids,
        as_of_utc=fsnap.as_of_utc,
        available_at_utc=fsnap.available_at_utc,
    )
    p_forged = make(long_kw(model=dataclasses.replace(p.model, feature_snapshot_id=forged_id)))
    art_forged = dataclasses.replace(
        build_artifact_resolver_for(p_forged),
        feature_snapshots=(dataclasses.replace(fsnap, feature_snapshot_id=forged_id, feature_payload_sha256=forged_digest),),
        feature_payloads={forged_id: payload_bytes},  # authoritative bytes do NOT match forged_digest
    )
    res_forged = verify_prediction_artifacts(p_forged, art_forged)
    assert res_forged.status is VerificationStatus.UNVERIFIED
    assert "FEATURE_PAYLOAD_DIGEST_MISMATCH" in res_forged.issues

    # 4. Tampered feature-set version on snapshot -> UNVERIFIED
    bad_fs_ver = dataclasses.replace(
        base_art,
        feature_snapshots=(dataclasses.replace(fsnap, feature_set_version="999"),),
    )
    assert verify_prediction_artifacts(p, bad_fs_ver).status is VerificationStatus.UNVERIFIED

    # 5. Missing payload bytes / missing payload resolver -> UNVERIFIED
    no_payload_art = dataclasses.replace(base_art, feature_payloads={})
    res_no_payload = verify_prediction_artifacts(p, no_payload_art)
    assert res_no_payload.status is VerificationStatus.UNVERIFIED
    assert "FEATURE_PAYLOAD_UNAVAILABLE" in res_no_payload.issues
    assert verify_prediction_artifacts(p, base_art, payload_resolver="not_a_resolver").status is VerificationStatus.UNVERIFIED


def _make_dyn_record(
    *,
    instrument_id: str,
    cost_field: str,
    source: str,
    observed_at_utc,
    currency: str,
    value_per_unit: D,
    evidence_id: str = "ev-1",
    evidence_version: str = "1.0.0",
    source_payload: dict | None = None,
) -> DynamicCostEvidenceRecord:
    units = f"{currency}_PER_UNIT"
    payload = source_payload if source_payload is not None else {"field": cost_field, "source": source}
    sha = compute_dynamic_cost_evidence_sha256(
        evidence_id=evidence_id,
        evidence_version=evidence_version,
        instrument_id=instrument_id,
        cost_field=cost_field,
        source=source,
        observed_at_utc=observed_at_utc,
        currency=currency,
        units=units,
        value_per_unit=value_per_unit,
        source_payload=payload,
    )
    return DynamicCostEvidenceRecord(
        evidence_id=evidence_id,
        evidence_version=evidence_version,
        instrument_id=instrument_id,
        cost_field=cost_field,
        source=source,
        observed_at_utc=observed_at_utc,
        currency=currency,
        units=units,
        value_per_unit=value_per_unit,
        source_payload=payload,
        evidence_sha256=sha,
    )


def test_p1a_p1b_dynamic_cost_evidence_and_zero_spread_enforcement() -> None:
    from .test_prediction_contract import (
        AAPL,
        BTC_PERP,
        HARD,
        LABELS,
        POLICIES,
        REGISTRY,
        SNAPSHOTS,
        XNYS,
        costs,
        short_kw,
    )
    from .test_prediction_remediation import perp_kw

    def _ev(checks, inst_id):
        r = StaticRiskEvidenceResolver()
        r.add_from_checks(checks, instrument_id=inst_id)
        return r

    # 1. Fake evidence SHA (no authoritative record) -> UNVERIFIED & REJECTED
    fake_borrow_ev = DynamicCostInput(
        cost_field="borrow_cost_per_unit",
        source="BROKER_BORROW_FEED",
        observed_at_utc=DEC - timedelta(seconds=5),
        units="USD_PER_UNIT",
        value_per_unit=D("0.01"),
        evidence_sha256="f" * 64,
    )
    p_fake = make(short_kw(costs=costs(borrow_cost_per_unit=D("0.01"), dynamic_inputs=(fake_borrow_ev,))))
    st_fake = state_at(p_fake, DEC + timedelta(seconds=10))
    art_fake = build_artifact_resolver_for(p_fake)
    assert verify_prediction_artifacts(p_fake, art_fake).status is VerificationStatus.UNVERIFIED
    assert assess(p_fake, st_fake, artifact_resolver=art_fake).status is RiskStatus.REJECTED

    # 2. Correct SHA on record, but resolved value differs from DynamicCostInput -> UNVERIFIED
    rec_valid = _make_dyn_record(
        instrument_id=AAPL,
        cost_field="borrow_cost_per_unit",
        source="BROKER_BORROW_FEED",
        observed_at_utc=DEC - timedelta(seconds=5),
        currency="USD",
        value_per_unit=D("0.01"),
    )
    rec_diff_val = _make_dyn_record(
        instrument_id=AAPL,
        cost_field="borrow_cost_per_unit",
        source="BROKER_BORROW_FEED",
        observed_at_utc=DEC - timedelta(seconds=5),
        currency="USD",
        value_per_unit=D("0.05"),
    )
    di_valid = DynamicCostInput(
        cost_field="borrow_cost_per_unit",
        source="BROKER_BORROW_FEED",
        observed_at_utc=DEC - timedelta(seconds=5),
        units="USD_PER_UNIT",
        value_per_unit=D("0.01"),
        evidence_sha256=rec_valid.evidence_sha256,
    )
    p_short = make(short_kw(costs=costs(borrow_cost_per_unit=D("0.01"), dynamic_inputs=(di_valid,))))
    art_short = dataclasses.replace(build_artifact_resolver_for(p_short), dynamic_cost_evidence=(rec_valid,))
    assert verify_prediction_artifacts(p_short, art_short).status is VerificationStatus.VERIFIED

    # Resolver returns a record with different value_per_unit (even if tampered SHA matches caller or mismatched)
    tampered_rec_val = dataclasses.replace(rec_diff_val, evidence_sha256=rec_valid.evidence_sha256)
    res_diff_val = verify_prediction_artifacts(
        p_short,
        art_short,
        dynamic_cost_resolver=StaticDynamicCostEvidenceResolver((tampered_rec_val,)),
    )
    assert res_diff_val.status is VerificationStatus.UNVERIFIED
    assert "COST_DYNAMIC_EVIDENCE_DIGEST_MISMATCH:borrow_cost_per_unit" in res_diff_val.issues

    # 3. Wrong source/reference -> UNVERIFIED
    rec_wrong_src = _make_dyn_record(
        instrument_id=AAPL,
        cost_field="borrow_cost_per_unit",
        source="OTHER_SOURCE",
        observed_at_utc=DEC - timedelta(seconds=5),
        currency="USD",
        value_per_unit=D("0.01"),
    )
    class _FixedReturnResolver:
        def __init__(self, r):
            self._r = r
        def resolve_dynamic_cost_evidence(self, **kw):
            return self._r
    res_wrong_src = verify_prediction_artifacts(p_short, art_short, dynamic_cost_resolver=_FixedReturnResolver(rec_wrong_src))
    assert res_wrong_src.status is VerificationStatus.UNVERIFIED
    assert "COST_DYNAMIC_EVIDENCE_DIGEST_MISMATCH:borrow_cost_per_unit" in res_wrong_src.issues

    # 4. Wrong instrument -> UNVERIFIED
    rec_wrong_inst = _make_dyn_record(
        instrument_id=BTC_PERP,
        cost_field="borrow_cost_per_unit",
        source="BROKER_BORROW_FEED",
        observed_at_utc=DEC - timedelta(seconds=5),
        currency="USD",
        value_per_unit=D("0.01"),
    )
    res_wrong_inst = verify_prediction_artifacts(p_short, art_short, dynamic_cost_resolver=_FixedReturnResolver(rec_wrong_inst))
    assert res_wrong_inst.status is VerificationStatus.UNVERIFIED

    # 5. Wrong currency/units -> rejected on CostAssumptions or resolver mismatch
    with pytest.raises(PredictionContractError):
        costs(
            borrow_cost_per_unit=D("0.01"),
            dynamic_inputs=(
                DynamicCostInput(
                    cost_field="borrow_cost_per_unit",
                    source="BROKER_BORROW_FEED",
                    observed_at_utc=DEC - timedelta(seconds=5),
                    units="INR_PER_UNIT",
                    value_per_unit=D("0.01"),
                    evidence_sha256=rec_valid.evidence_sha256,
                ),
            ),
        )
    rec_wrong_ccy = _make_dyn_record(
        instrument_id=AAPL,
        cost_field="borrow_cost_per_unit",
        source="BROKER_BORROW_FEED",
        observed_at_utc=DEC - timedelta(seconds=5),
        currency="INR",
        value_per_unit=D("0.01"),
    )
    assert verify_prediction_artifacts(p_short, art_short, dynamic_cost_resolver=_FixedReturnResolver(rec_wrong_ccy)).status is VerificationStatus.UNVERIFIED

    # 6. Stale borrow cost (older than 86400s) -> UNVERIFIED
    stale_borrow_obs = DEC - timedelta(seconds=86401)
    rec_stale_borrow = _make_dyn_record(
        instrument_id=AAPL,
        cost_field="borrow_cost_per_unit",
        source="BROKER_BORROW_FEED",
        observed_at_utc=stale_borrow_obs,
        currency="USD",
        value_per_unit=D("0.01"),
    )
    di_stale_borrow = dataclasses.replace(di_valid, observed_at_utc=stale_borrow_obs, evidence_sha256=rec_stale_borrow.evidence_sha256)
    p_stale_borrow = make(short_kw(costs=costs(borrow_cost_per_unit=D("0.01"), dynamic_inputs=(di_stale_borrow,))))
    art_stale_borrow = dataclasses.replace(build_artifact_resolver_for(p_stale_borrow), dynamic_cost_evidence=(rec_stale_borrow,))
    res_stale_borrow = verify_prediction_artifacts(p_stale_borrow, art_stale_borrow)
    assert res_stale_borrow.status is VerificationStatus.UNVERIFIED
    assert "COST_DYNAMIC_EVIDENCE_STALE:borrow_cost_per_unit" in res_stale_borrow.issues

    # 7. Future borrow observation -> PredictionContractError on LIVE_FAITHFUL
    with pytest.raises(PredictionContractError):
        make(short_kw(costs=costs(borrow_cost_per_unit=D("0.01"), dynamic_inputs=(dataclasses.replace(di_valid, observed_at_utc=DEC + timedelta(seconds=1)),))))

    # 8. Stale funding estimate (older than 28800s) -> UNVERIFIED
    stale_fund_obs = DEC - timedelta(seconds=28801)
    rec_stale_fund = _make_dyn_record(
        instrument_id=BTC_PERP,
        cost_field="funding_cost_per_unit",
        source="BINANCE_FUNDING_RATE",
        observed_at_utc=stale_fund_obs,
        currency="USDT",
        value_per_unit=D("0.001"),
    )
    di_stale_fund = DynamicCostInput(
        cost_field="funding_cost_per_unit",
        source="BINANCE_FUNDING_RATE",
        observed_at_utc=stale_fund_obs,
        units="USDT_PER_UNIT",
        value_per_unit=D("0.001"),
        evidence_sha256=rec_stale_fund.evidence_sha256,
    )
    p_stale_fund = make(perp_kw(costs=costs(price_currency="USDT", funding_cost_per_unit=D("0.001"), dynamic_inputs=(di_stale_fund,))))
    art_stale_fund = dataclasses.replace(build_artifact_resolver_for(p_stale_fund), dynamic_cost_evidence=(rec_stale_fund,))
    res_stale_fund = verify_prediction_artifacts(p_stale_fund, art_stale_fund)
    assert res_stale_fund.status is VerificationStatus.UNVERIFIED
    assert "COST_DYNAMIC_EVIDENCE_STALE:funding_cost_per_unit" in res_stale_fund.issues

    # 9. Fake dynamic spread evidence -> UNVERIFIED
    cp_zero_spread = CostProfile(profile_id="us_zero_spread", version="1.0.0", fee_bps=D("0.25"), slippage_bps=D("0.5"), spread_half_bps=D("0"))
    cp_zero_sha = compute_cost_profile_sha256(cp_zero_spread)
    fake_spread_di = DynamicCostInput(
        cost_field="spread_cost_per_unit",
        source="L1_QUOTE",
        observed_at_utc=DEC - timedelta(seconds=5),
        units="USD_PER_UNIT",
        value_per_unit=D("0.02"),
        evidence_sha256="e" * 64,
    )
    p_fake_spread = make(long_kw(costs=costs(cost_model_id="us_zero_spread", cost_profile_config_sha256=cp_zero_sha, spread_cost_per_unit=D("0.02"), dynamic_inputs=(fake_spread_di,))))
    art_zero = dataclasses.replace(
        build_artifact_resolver_for(p_fake_spread),
        cost_models=(CostModelArtifact("us_zero_spread", "1.0.0", cp_zero_spread, cp_zero_sha, p_fake_spread.costs.cost_model_effective_from_utc),),
    )
    assert verify_prediction_artifacts(p_fake_spread, art_zero).status is VerificationStatus.UNVERIFIED

    # 10. Zero static spread with zero assumed dynamic spread but missing dynamic spread evidence -> UNVERIFIED
    p_zero_no_ev = make(long_kw(costs=costs(cost_model_id="us_zero_spread", cost_profile_config_sha256=cp_zero_sha, spread_cost_per_unit=D("0"))))
    art_zero_no_ev = dataclasses.replace(build_artifact_resolver_for(p_zero_no_ev), cost_models=art_zero.cost_models)
    res_zero_no_ev = verify_prediction_artifacts(p_zero_no_ev, art_zero_no_ev)
    assert res_zero_no_ev.status is VerificationStatus.UNVERIFIED
    assert "COST_SPREAD_EVIDENCE_MISSING" in res_zero_no_ev.issues

    # 11. Valid resolver-backed zero spread -> VERIFIED
    rec_zero_spread = _make_dyn_record(
        instrument_id=AAPL,
        cost_field="spread_cost_per_unit",
        source="ALPACA_L1_QUOTE",
        observed_at_utc=DEC - timedelta(seconds=5),
        currency="USD",
        value_per_unit=D("0"),
    )
    di_zero_spread = DynamicCostInput(
        cost_field="spread_cost_per_unit",
        source="ALPACA_L1_QUOTE",
        observed_at_utc=DEC - timedelta(seconds=5),
        units="USD_PER_UNIT",
        value_per_unit=D("0"),
        evidence_sha256=rec_zero_spread.evidence_sha256,
    )
    p_zero_ok = make(long_kw(costs=costs(cost_model_id="us_zero_spread", cost_profile_config_sha256=cp_zero_sha, spread_cost_per_unit=D("0"), dynamic_inputs=(di_zero_spread,))))
    art_zero_ok = dataclasses.replace(
        build_artifact_resolver_for(p_zero_ok),
        cost_models=art_zero.cost_models,
        dynamic_cost_evidence=(rec_zero_spread,),
    )
    assert verify_prediction_artifacts(p_zero_ok, art_zero_ok).status is VerificationStatus.VERIFIED

    # 12. Re-verification after evidence record changes fails closed in verify_risk_assessment & is_execution_eligible
    st_short = state_at(p_short, DEC + timedelta(seconds=10))
    ok_short = assess(p_short, st_short, artifact_resolver=art_short)
    assert ok_short.status is RiskStatus.APPROVED
    ev_short = _ev([dataclasses.replace(c, observed_at_utc=st_short.evaluated_at_utc) for c in HARD], p_short.instrument_id)
    assert is_execution_eligible(
        p_short, st_short, ok_short,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ev_short, policy_resolver=POLICIES,
        artifact_resolver=art_short,
    ) is True
    art_short_removed = dataclasses.replace(art_short, dynamic_cost_evidence=())
    assert is_execution_eligible(
        p_short, st_short, ok_short,
        calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
        label_resolver=LABELS, evidence_resolver=ev_short, policy_resolver=POLICIES,
        artifact_resolver=art_short_removed,
    ) is False
    with pytest.raises(RiskAssessmentContractError):
        verify_risk_assessment(
            ok_short, p_short, st_short,
            calendar=XNYS, registry=REGISTRY, snapshot_resolver=SNAPSHOTS,
            label_resolver=LABELS, evidence_resolver=ev_short, policy_resolver=POLICIES,
            artifact_resolver=art_short_removed,
        )

    # 13. JSON tampering of dynamic_inputs evidence_sha256 is rejected
    raw_short = p_short.to_dict()
    raw_short["costs"]["dynamic_inputs"][0]["evidence_sha256"] = "0" * 64
    with pytest.raises(PredictionContractError):
        Prediction.from_json(json.dumps(raw_short))
