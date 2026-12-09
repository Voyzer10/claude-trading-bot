"""R-03 remediation: the Gate 2C orchestrator contract forces verified session bounds and fails closed.

Synthetic in-memory unit fixtures only (2024-06-12 AAPL bars from the Gate 2B suite). No market data, no scans, no
historical runs. Gate 2C is NOT authorised: the positive execution path uses a throw-away owner record created under
a monkeypatched governance root in ``tmp_path``; the real governance root is only read, never written.
"""
from __future__ import annotations

import dataclasses
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ml_data.strategy_h5_research import gate2c_orchestrator as G
from ml_data.strategy_h5_research.models import ExecutionState, SyntheticContractValidationError
from ml_data.strategy_h5_research.synthetic_execution import evaluate_single_candidate_contract
from ml_data.tests.strategy_h5_research.test_h5_gate2b_quarantine_and_execution import (
    BASE_T0,
    DEV_END_UTC,
    FLAT_UTC,
    _bar,
    _cand,
)

UTC = timezone.utc


def _bars():
    return [
        _bar(BASE_T0, "101.00", "102.20", "100.80", "102.00"),
        _bar(BASE_T0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10"),
        _bar(BASE_T0 + timedelta(minutes=10), "99.40", "100.20", "99.00", "99.60"),
    ]


def _call():
    return dict(day_bars=_bars(), flat_ts_utc=FLAT_UTC, dev_data_end_utc=DEV_END_UTC)


def _authorize(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contract, **overrides) -> Path:
    root = tmp_path / "gov"
    d = root / "owner_resolution_v3_10_test_only"
    d.mkdir(parents=True)
    doc = {
        "resolution_id": "TEST-ONLY-NOT-A-REAL-AUTHORISATION",
        "authorizes": [G.GATE2C_AUTHORIZATION_SCOPE],
        "does_not_authorize": ["GATE_2D"],
        "owner_approved": True,
        "gate2c_execution_contract_sha256": contract.sha256,
        **overrides,
    }
    rec = d / "GATE2C_AUTH.json"
    rec.write_text(json.dumps(doc), "utf-8")
    monkeypatch.setattr(G, "GOVERNANCE_ROOT", root)
    return rec


# ------------------------------------------------------------------ repository state
V3_10_RECORD = ("owner_resolution_v3_10_gate2c_d1_exploratory", "H5_GATE2C_D1_EXPLORATORY_OWNER_APPROVAL.json")
V3_10_RECORD_SHA256 = "9defc1c17811826ac08d7b6cbabb5c5493804db6bd52b6617a4d7c4e03e412c0"


def test_only_the_v3_10_d1_authorisation_exists_in_real_governance_root() -> None:
    """Owner approved v3_10 (Gate 2C D1, 2026-12-08). The governance tree is git-ignored, so CI sees none."""
    hits = G.find_gate2c_owner_authorizations()
    if not hits:
        return
    assert len(hits) == 1
    p = Path(hits[0])
    assert (p.parent.name, p.name) == V3_10_RECORD
    auth = G.load_gate2c_owner_authorization(p, G.default_gate2c_execution_contract())
    assert auth.record_sha256 == V3_10_RECORD_SHA256
    assert auth.resolution_id == "H5-GATE2C-D1-EXPLORATORY-AUTH-V1"


def test_unauthorised_orchestrator_refuses_execution() -> None:
    orch = G.Gate2COrchestrator(G.default_gate2c_execution_contract())
    assert orch.authorized is False
    with pytest.raises(G.Gate2CNotAuthorizedError, match="NOT AUTHORIZED"):
        orch.evaluate_candidate(_cand(), **_call())


# ------------------------------------------------------------------ positive
def test_default_contract_is_valid_and_hash_stable() -> None:
    c = G.default_gate2c_execution_contract()
    assert G.validate_gate2c_execution_contract(c) is c
    assert c.use_verified_session_book is True and c.allow_caller_session_intervals is False
    assert c.sha256 == G.default_gate2c_execution_contract().sha256


def test_call_kwargs_force_verified_session_book() -> None:
    kw = G.Gate2COrchestrator(G.default_gate2c_execution_contract()).build_candidate_call_kwargs(**_call())
    assert kw["use_verified_session_book"] is True
    assert kw["expected_session_intervals_utc"] is None
    assert kw["session_calendar_verified"] is True


def test_authorised_path_passes_forced_kwargs_to_evaluator(tmp_path, monkeypatch) -> None:
    c = G.default_gate2c_execution_contract()
    auth = G.load_gate2c_owner_authorization(_authorize(tmp_path, monkeypatch, c), c)
    seen = {}

    def fake_eval(**kw):
        seen.update(kw)
        return "SENTINEL"

    orch = G.Gate2COrchestrator(c, authorization=auth, evaluator=fake_eval)
    assert orch.evaluate_candidate(_cand(), **_call()) == "SENTINEL"
    assert seen["use_verified_session_book"] is True and seen["expected_session_intervals_utc"] is None


def _full_session_bars():
    """All 78 regular 5m bars of 2024-06-12 (13:30-20:00 UTC) with the Gate 2B STOP_GAP pattern at 15:00 UTC."""
    special = {b.start: b for b in _bars()}
    t, out = datetime(2024, 6, 12, 13, 30, tzinfo=UTC), []
    while t < datetime(2024, 6, 12, 20, 0, tzinfo=UTC):
        out.append(special.get(t) or _bar(t, "102.00", "102.30", "101.70", "102.00"))
        t += timedelta(minutes=5)
    return out


def test_authorised_path_with_real_evaluator_uses_verified_session_book(tmp_path, monkeypatch) -> None:
    c = G.default_gate2c_execution_contract()
    auth = G.load_gate2c_owner_authorization(_authorize(tmp_path, monkeypatch, c), c)
    kw = dict(day_bars=_full_session_bars(), flat_ts_utc=FLAT_UTC, dev_data_end_utc=DEV_END_UTC)
    res = G.Gate2COrchestrator(c, authorization=auth).evaluate_candidate(_cand(), **kw)
    direct = evaluate_single_candidate_contract(candidate=_cand(), use_verified_session_book=True, **kw)
    assert res.execution_state == ExecutionState.EXITED
    assert res == direct


def test_partial_session_quarantined_under_orchestrator_but_not_bare_default(tmp_path, monkeypatch) -> None:
    """R-03 value: a 3-bar partial session EXITs under the bare default, but the verified book quarantines it."""
    bare = evaluate_single_candidate_contract(candidate=_cand(), **_call())
    assert bare.execution_state == ExecutionState.EXITED
    c = G.default_gate2c_execution_contract()
    auth = G.load_gate2c_owner_authorization(_authorize(tmp_path, monkeypatch, c), c)
    res = G.Gate2COrchestrator(c, authorization=auth).evaluate_candidate(_cand(), **_call())
    assert res.execution_state == ExecutionState.QUARANTINED
    assert res.quarantine_decision["category"] == "DATA_COVERAGE_GAP"


# ------------------------------------------------------------------ negative: contract
@pytest.mark.parametrize(
    "field,value,match",
    [
        ("use_verified_session_book", False, "use_verified_session_book=True"),
        ("session_calendar_verified", False, "session_calendar_verified=True"),
        ("allow_caller_session_intervals", True, "caller-supplied"),
        ("spec_id", "OTHER", "spec_id"),
        ("simulator_version", "h5-candidate-sim-9.9.9", "simulator_version"),
        ("price_policy_id", "OTHER", "price_policy_id"),
        ("partition", "FINAL_HOLDOUT", "partition"),
        ("exchanges", frozenset(), "non-empty"),
        ("exchanges", frozenset({"XLON"}), "unsupported"),
        ("window_end_date", date(2026, 1, 2), "2026\\+ sealed"),
        ("window_start_date", date(2019, 6, 3), "development window"),
        ("window_start_date", date(2025, 6, 1), "after window_end_date"),
        ("orchestrator_contract_version", "x", "orchestrator_contract_version"),
    ],
)
def test_invalid_contract_rejected(field, value, match) -> None:
    c = dataclasses.replace(G.default_gate2c_execution_contract(), **{field: value})
    if field == "window_start_date" and value == date(2025, 6, 1):
        c = dataclasses.replace(c, window_end_date=date(2025, 5, 1))
    with pytest.raises(G.Gate2CContractError, match=match):
        G.validate_gate2c_execution_contract(c)
    with pytest.raises(G.Gate2CContractError):
        G.Gate2COrchestrator(c)


@pytest.mark.parametrize("field", [f.name for f in dataclasses.fields(G.Gate2CExecutionContract)])
def test_incomplete_contract_rejected(field) -> None:
    c = dataclasses.replace(G.default_gate2c_execution_contract(), **{field: None})
    with pytest.raises(G.Gate2CContractError, match="incomplete"):
        G.validate_gate2c_execution_contract(c)


def test_unverified_calendar_year_rejected(monkeypatch) -> None:
    monkeypatch.setattr(G, "_verified_years", lambda ex: frozenset({2020, 2022, 2023, 2024, 2025}))
    with pytest.raises(G.Gate2CContractError, match="not verified for years \\[2021\\]"):
        G.validate_gate2c_execution_contract(G.default_gate2c_execution_contract())


# ------------------------------------------------------------------ adversarial
@pytest.mark.parametrize("truthy", [1, "True", "yes", 1.0])
def test_truthy_non_bool_flags_rejected(truthy) -> None:
    c = dataclasses.replace(G.default_gate2c_execution_contract(), use_verified_session_book=truthy)
    with pytest.raises(G.Gate2CContractError, match="exact bool"):
        G.validate_gate2c_execution_contract(c)
    c2 = dataclasses.replace(G.default_gate2c_execution_contract(), allow_caller_session_intervals=0)
    with pytest.raises(G.Gate2CContractError, match="exact bool"):
        G.validate_gate2c_execution_contract(c2)


@pytest.mark.parametrize(
    "bad",
    [
        {"window_start_date": datetime(2020, 1, 2, tzinfo=UTC)},
        {"window_end_date": "2025-12-31"},
        {"exchanges": {"XNAS"}},
        {"exchanges": ("XNAS",)},
    ],
)
def test_wrong_types_rejected(bad) -> None:
    with pytest.raises(G.Gate2CContractError):
        G.validate_gate2c_execution_contract(dataclasses.replace(G.default_gate2c_execution_contract(), **bad))


def test_lookalike_contract_object_rejected() -> None:
    class Fake:
        use_verified_session_book = True

    with pytest.raises(G.Gate2CContractError, match="Gate2CExecutionContract required"):
        G.validate_gate2c_execution_contract(Fake())
    with pytest.raises(G.Gate2CContractError):
        G.validate_gate2c_execution_contract(G.default_gate2c_execution_contract().to_canonical_dict())


@pytest.mark.parametrize(
    "override",
    [
        {"use_verified_session_book": False},
        {"use_verified_session_book": True},
        {"expected_session_intervals_utc": [(datetime(2024, 6, 12, 13, 30, tzinfo=UTC), datetime(2024, 6, 12, 20, 0, tzinfo=UTC))]},
        {"expected_session_intervals_utc": None},
        {"session_calendar_verified": False},
        {"candidate": {}},
    ],
)
def test_caller_cannot_override_orchestrator_owned_kwargs(override) -> None:
    orch = G.Gate2COrchestrator(G.default_gate2c_execution_contract())
    with pytest.raises(G.Gate2CContractError, match="orchestrator-owned"):
        orch.build_candidate_call_kwargs(**_call(), **override)


def test_unknown_and_missing_call_kwargs_rejected() -> None:
    orch = G.Gate2COrchestrator(G.default_gate2c_execution_contract())
    with pytest.raises(G.Gate2CContractError, match="unknown evaluator arguments"):
        orch.build_candidate_call_kwargs(**_call(), use_verified_sessionbook=False)
    for k in ("day_bars", "flat_ts_utc", "dev_data_end_utc"):
        kw = _call()
        kw.pop(k)
        with pytest.raises(G.Gate2CContractError, match=f"{k} is required"):
            orch.build_candidate_call_kwargs(**kw)


def test_holiday_bars_rejected_by_verified_book_through_orchestrator(tmp_path, monkeypatch) -> None:
    """2024-07-04 (NYSE/Nasdaq holiday): accepted by the bare evaluator default, refused under R-03."""
    t0 = datetime(2024, 7, 4, 15, 0, tzinfo=UTC)
    bars = [_bar(t0, "101.00", "102.20", "100.80", "102.00"), _bar(t0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10")]
    cand = _cand(trading_date=date(2024, 7, 4), dec_start=t0)
    flat = datetime(2024, 7, 4, 19, 55, tzinfo=UTC)
    loose = evaluate_single_candidate_contract(candidate=cand, day_bars=bars, flat_ts_utc=flat, dev_data_end_utc=DEV_END_UTC)
    assert loose is not None  # bare evaluator default never consults the calendar: the R-03 gap
    c = G.default_gate2c_execution_contract()
    auth = G.load_gate2c_owner_authorization(_authorize(tmp_path, monkeypatch, c), c)
    with pytest.raises(SyntheticContractValidationError):
        G.Gate2COrchestrator(c, authorization=auth).evaluate_candidate(
            cand, day_bars=bars, flat_ts_utc=flat, dev_data_end_utc=DEV_END_UTC)


def test_pre_market_bars_rejected_by_verified_book_through_orchestrator(tmp_path, monkeypatch) -> None:
    t0 = datetime(2024, 6, 12, 12, 0, tzinfo=UTC)  # 08:00 ET, before the 09:30 ET regular open
    bars = [_bar(t0, "101.00", "102.20", "100.80", "102.00"), _bar(t0 + timedelta(minutes=5), "102.00", "102.50", "101.00", "102.10")]
    c = G.default_gate2c_execution_contract()
    auth = G.load_gate2c_owner_authorization(_authorize(tmp_path, monkeypatch, c), c)
    orch = G.Gate2COrchestrator(c, authorization=auth)
    with pytest.raises(SyntheticContractValidationError):
        orch.evaluate_candidate(_cand(dec_start=t0), day_bars=bars, flat_ts_utc=FLAT_UTC, dev_data_end_utc=DEV_END_UTC)


def test_candidate_outside_contract_scope_rejected(tmp_path, monkeypatch) -> None:
    c = dataclasses.replace(G.default_gate2c_execution_contract(), exchanges=frozenset({"XNYS"}))
    auth = G.load_gate2c_owner_authorization(_authorize(tmp_path, monkeypatch, c), c)
    orch = G.Gate2COrchestrator(c, authorization=auth)
    with pytest.raises(G.Gate2CContractError, match="exchange"):
        orch.evaluate_candidate(_cand(), **_call())  # XNAS candidate
    c2 = dataclasses.replace(G.default_gate2c_execution_contract(), window_end_date=date(2023, 12, 31))
    auth2 = G.Gate2COwnerAuthorization("x", "y", "z", c2.sha256)
    with pytest.raises(G.Gate2CContractError, match="outside contract window"):
        G.Gate2COrchestrator(c2, authorization=auth2).evaluate_candidate(_cand(), **_call())
    with pytest.raises(G.Gate2CContractError, match="partition"):
        G.Gate2COrchestrator(G.default_gate2c_execution_contract(),
                             authorization=G.Gate2COwnerAuthorization("x", "y", "z", G.default_gate2c_execution_contract().sha256)
                             ).evaluate_candidate({**_cand(), "partition": "FINAL_HOLDOUT"}, **_call())


def test_contract_mutation_after_construction_is_rechecked(tmp_path, monkeypatch) -> None:
    c = G.default_gate2c_execution_contract()
    auth = G.load_gate2c_owner_authorization(_authorize(tmp_path, monkeypatch, c), c)
    orch = G.Gate2COrchestrator(c, authorization=auth)
    object.__setattr__(orch.contract, "use_verified_session_book", False)  # bypass frozen dataclass
    with pytest.raises((G.Gate2CNotAuthorizedError, G.Gate2CContractError)):
        orch.evaluate_candidate(_cand(), **_call())


# ------------------------------------------------------------------ adversarial: authorisation records
@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"authorizes": ["GATE_2D"]}, "does not authorise"),
        ({"authorizes": "GATE_2C_EXPLORATORY"}, "does not authorise"),
        ({"does_not_authorize": ["GATE_2C_EXPLORATORY"]}, "explicitly excludes"),
        ({"owner_approved": "true"}, "owner_approved"),
        ({"owner_approved": False}, "owner_approved"),
        ({"gate2c_execution_contract_sha256": "0" * 64}, "sha256 mismatch"),
        ({"resolution_id": ""}, "resolution_id"),
    ],
)
def test_invalid_authorisation_records_rejected(tmp_path, monkeypatch, overrides, match) -> None:
    c = G.default_gate2c_execution_contract()
    rec = _authorize(tmp_path, monkeypatch, c, **overrides)
    with pytest.raises(G.Gate2CNotAuthorizedError, match=match):
        G.load_gate2c_owner_authorization(rec, c)


def test_authorisation_outside_governance_root_or_dir_rejected(tmp_path, monkeypatch) -> None:
    c = G.default_gate2c_execution_contract()
    rec = _authorize(tmp_path, monkeypatch, c)
    outside = tmp_path / "elsewhere.json"
    outside.write_bytes(rec.read_bytes())
    with pytest.raises(G.Gate2CNotAuthorizedError, match="outside the owner governance root"):
        G.load_gate2c_owner_authorization(outside, c)
    wrong_dir = G.GOVERNANCE_ROOT / "proposals" / "a.json"
    wrong_dir.parent.mkdir(parents=True)
    wrong_dir.write_bytes(rec.read_bytes())
    with pytest.raises(G.Gate2CNotAuthorizedError, match="owner_resolution_"):
        G.load_gate2c_owner_authorization(wrong_dir, c)
    with pytest.raises(G.Gate2CNotAuthorizedError, match="does not exist"):
        G.load_gate2c_owner_authorization(rec.parent / "missing.json", c)
    bad = rec.parent / "bad.json"
    bad.write_text("{not json", "utf-8")
    with pytest.raises(G.Gate2CNotAuthorizedError, match="valid JSON"):
        G.load_gate2c_owner_authorization(bad, c)


def test_authorisation_bound_to_other_contract_cannot_run(tmp_path, monkeypatch) -> None:
    c = G.default_gate2c_execution_contract()
    auth = G.load_gate2c_owner_authorization(_authorize(tmp_path, monkeypatch, c), c)
    other = dataclasses.replace(c, exchanges=frozenset({"XNYS"}))
    orch = G.Gate2COrchestrator(other, authorization=auth)
    assert orch.authorized is False
    with pytest.raises(G.Gate2CNotAuthorizedError):
        orch.evaluate_candidate(_cand(exchange="XNYS"), **_call())
