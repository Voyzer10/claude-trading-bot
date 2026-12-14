"""Phase 2.4 Workstream E (R2-01, R2-02): a cause is CONFIRMED only with per-interval evidence of every required kind."""
from __future__ import annotations

import pytest

from ml_data.quality.missing_bar_evidence import (
    PHASE1_RECLASSIFICATION,
    REQUIRED_EVIDENCE,
    EvidenceError,
    classify_gap,
    sessions_to_quarantine,
)

PDG = "PROVIDER_DATA_GAP"


def test_provider_gap_needs_all_three_evidence_kinds_per_interval():
    full = REQUIRED_EVIDENCE[PDG]
    assert classify_gap(PDG, full, per_interval=True).confidence == "CONFIRMED"
    assert classify_gap(PDG, full, per_interval=False).confidence == "PROBABLE"          # aggregates never confirm
    for drop in full:
        c = classify_gap(PDG, full - {drop}, per_interval=True)
        assert c.confidence == "PROBABLE" and c.missing_evidence == (drop,)
    assert classify_gap(PDG, {"rules_validation_passed"}, per_interval=True).confidence == "UNRESOLVED"


def test_zero_prints_never_confirm_a_provider_gap():
    ev = {"rules_validation_passed", "zero_eligible_prints", "authoritative_provider_or_exchange_ack"}
    c = classify_gap(PDG, ev, per_interval=True)
    assert c.confidence == "PROBABLE" and "zero prints" in c.notes[0]
    assert classify_gap(PDG, {"zero_eligible_prints"}, per_interval=True).confidence == "UNRESOLVED"
    # R5D-03: two required kinds missing is never PROBABLE, even with rule validation
    assert classify_gap(PDG, {"rules_validation_passed", "zero_eligible_prints"}, per_interval=True).confidence \
        == "UNRESOLVED"


def test_other_causes_and_input_validation():
    assert classify_gap("HALTED_OR_SUSPENDED", {"authoritative_halt_record", "zero_eligible_prints"},
                        per_interval=True).confidence == "CONFIRMED"
    # zero prints alone never make a cause PROBABLE (R5D-02)
    for cause in ("HALTED_OR_SUSPENDED", "NO_TRADE_POSSIBLE", "LISTING_BOUNDARY"):
        assert classify_gap(cause, {"zero_eligible_prints"}, per_interval=True).confidence == "UNRESOLVED"
        assert classify_gap(cause, {"zero_eligible_prints"}, per_interval=False).confidence == "UNRESOLVED"
    assert classify_gap("HALTED_OR_SUSPENDED", {"authoritative_halt_record"}, per_interval=True).confidence == "PROBABLE"
    assert classify_gap(None, (), per_interval=True).confidence == "UNRESOLVED"
    with pytest.raises(EvidenceError):
        classify_gap(PDG, {"eligible_prints_inside_interval", "zero_eligible_prints"}, per_interval=True)
    with pytest.raises(EvidenceError):
        classify_gap(PDG, {"vendor_said_so"}, per_interval=True)
    with pytest.raises(EvidenceError):
        classify_gap("TAPE_A_OUTAGE", (), per_interval=True)


def test_phase1_reclassification_matches_the_reviewer_table():
    by = {r["cluster"]: r for r in PHASE1_RECLASSIFICATION}
    f55 = by["2022-03-08 F55 reported eligible prints"]
    assert f55["bars"] == 2320 and f55["confidence"] == "PROBABLE" and f55["label"] == "PROBABLE_PROVIDER_GAP"
    assert all(r["confidence"] != "CONFIRMED" for r in PHASE1_RECLASSIFICATION if r["cause"] == PDG)
    confirmed = sorted(r["bars"] for r in PHASE1_RECLASSIFICATION if r["confidence"] == "CONFIRMED")
    assert confirmed == [763, 2642, 10295]
    zp = by["2022-03-08 C1 + C2 zero-print"]          # R2-02 / R6-18: UNRESOLVED, as classify_gap gives
    assert zp["confidence"] == "UNRESOLVED" and classify_gap(
        PDG, {"rules_validation_passed", "zero_eligible_prints"}, per_interval=True).confidence == "UNRESOLVED"
    resid = by["F55 PDG FULL_WINDOW 145; F55 UNRESOLVED 56"]
    assert resid["bars"] == 145 + 56 and "NOT INDEPENDENTLY VERIFIABLE" in resid["note"]


def test_session_quarantine_is_stricter_than_the_chunk_ratio():
    assert sessions_to_quarantine({"2016-02-01": 11, "2016-02-02": 12, "2016-02-03": 78}) == ["2016-02-02",
                                                                                              "2016-02-03"]
    with pytest.raises(EvidenceError):
        sessions_to_quarantine({"d": -1})
    with pytest.raises(EvidenceError):
        sessions_to_quarantine({"d": 1}, threshold=0)
