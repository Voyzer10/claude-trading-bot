"""Phase 2.4 (R4-01, R4-02): the pilot plan is bound to the budget ledger and the enforcing stack (offline only)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ml_data.providers.account_rate_limit import AccountLimitConfig, AlpacaAccountRateGate
from ml_data.providers.alpaca_adapter import AlpacaBarsAdapter, alpaca_basic_descriptor
from ml_data.providers.alpaca_rate_limit import SharedAlpacaRateLimiter, alpaca_basic_budget
from ml_data.providers.contracts import LicenceError, ProviderPolicyError
from ml_data.providers.pilot_wiring import (
    chunk_request,
    open_plan_budget,
    plan_budget_path,
    plan_run_id,
    verify_pilot_stack,
)
from ml_data.providers.pilot_roster import NEGATIVE_CONTROLS, pilot_identities, pilot_resolver
from ml_data.providers.rate_limit import RateLimiterRegistry
from ml_data.providers.request_budget import PersistentRequestBudget, RequestBudgetError
from ml_data.providers.request_plan import build_pilot_plan, phase2_4_pilot_windows
from ml_data.tests.providers.test_request_budget_and_plan import CAL, Clock
from ml_data.tests.us.fixtures import TEST_CRED
from ml_data.us import AlpacaDataClient, AlpacaHistoricalStocks

UTC = timezone.utc
ROSTER = ["AAPL", "ABBV", "FB", "LIN"]


def _plan(symbols=ROSTER):
    return build_pilot_plan(symbols, phase2_4_pilot_windows(), calendar=CAL, calendar_id="XNYS")


def _stack(tmp_path, plan, *, budget=None, max_retries=None, page_cap=None, network=True, verified_o2=True):
    from ml_data.tests.providers.test_o2_storage_authorization import NOW as O2_NOW, write_o2_bundle

    c = Clock()
    reg = RateLimiterRegistry(clock=c, sleeper=c.sleep)
    gate = AlpacaAccountRateGate(AccountLimitConfig(), tmp_path / "gate", wall_clock=lambda: 1.8e9 + c.t,
                                 sleeper=c.sleep)
    bud = budget if budget is not None else open_plan_budget(plan, tmp_path / "ledger")
    lim = SharedAlpacaRateLimiter(reg.limiter(alpaca_basic_budget(jitter_max_s=0.0)), wall_clock=lambda: 1.8e9 + c.t,
                                  account_gate=gate, request_budget=bud)
    client = AlpacaDataClient(credential=TEST_CRED, transport=None if network else (lambda *a: None),
                              sleeper=c.sleep, rate_limiter=lim,
                              max_retries=plan.max_retries if max_retries is None else max_retries)
    hist = AlpacaHistoricalStocks(client=client, calendar=CAL)
    desc = None
    if verified_o2:
        jp = write_o2_bundle(tmp_path / "o2", feeds=["sip", "iex"], intervals=["5m"], date_start="2016-01-01", date_end="2019-12-31")
        desc = alpaca_basic_descriptor(
            o2_authorization_path=jp,
            evidence_base_dir=tmp_path / "o2",
            now_utc=O2_NOW,
            feeds=("sip", "iex"),
            timeframes=("5m",),
        )
    return AlpacaBarsAdapter(hist, descriptor=desc, max_pages_per_request=page_cap or max(ch.page_cap for ch in plan.chunks),
                             now_fn=lambda: O2_NOW)


def test_correct_stack_is_verified_and_the_record_names_the_plan(tmp_path):
    plan = _plan()
    rec = verify_pilot_stack(plan, _stack(tmp_path, plan), tmp_path / "ledger", identities=pilot_resolver(),
                             evidence_base_dir=tmp_path / "o2")
    assert rec["plan_sha256"] == plan.sha256 and rec["budget_ledger"] == plan_budget_path(plan, tmp_path).name
    assert rec["budget_run_id"] == plan_run_id(plan) and rec["budget_consumed_at_start"] == 0
    assert rec["client_max_retries"] == plan.max_retries and rec["worst_case_requests"] <= rec["budget_cap"] <= 150
    assert rec["o2_authorization"]["storage_rights"] == "APPROVED"
    with pytest.raises(LicenceError):
        verify_pilot_stack(plan, _stack(tmp_path / "no_o2", plan, verified_o2=False), tmp_path / "no_o2" / "ledger",
                           identities=pilot_resolver())


def test_reopening_resumes_and_never_resets(tmp_path):
    plan = _plan()
    b = open_plan_budget(plan, tmp_path)
    b.consume("bars", "x")
    assert open_plan_budget(plan, tmp_path).consumed == 1


def test_a_second_plan_in_the_same_ledger_directory_is_refused(tmp_path):
    open_plan_budget(_plan(), tmp_path)
    with pytest.raises(ProviderPolicyError, match="R4-02"):
        open_plan_budget(_plan(["AAPL", "ABBV"]), tmp_path)


def test_tampered_plan_pin_is_refused(tmp_path):
    plan = _plan()
    open_plan_budget(plan, tmp_path)
    pin = next(tmp_path.glob("pilot_*.plan.json"))
    pin.write_text(pin.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ProviderPolicyError):
        open_plan_budget(plan, tmp_path)


def test_stack_mismatches_fail_closed(tmp_path):
    plan = _plan()
    with pytest.raises(ProviderPolicyError, match="max_retries"):
        verify_pilot_stack(plan, _stack(tmp_path / "a", plan, max_retries=3), tmp_path / "a" / "ledger", identities=pilot_resolver())
    stray = PersistentRequestBudget(tmp_path / "b" / "other.json", run_id="x", mode="create")
    with pytest.raises(ProviderPolicyError, match="plan-bound"):
        verify_pilot_stack(plan, _stack(tmp_path / "b", plan, budget=stray), tmp_path / "b" / "ledger", identities=pilot_resolver())
    with pytest.raises(ProviderPolicyError, match="page cap"):
        verify_pilot_stack(plan, _stack(tmp_path / "c", plan, page_cap=500), tmp_path / "c" / "ledger", identities=pilot_resolver())
    with pytest.raises(ProviderPolicyError):
        verify_pilot_stack(plan, object(), tmp_path / "d", identities=pilot_resolver())


def test_chunk_request_sets_the_chunk_page_cap_and_asof(tmp_path):
    plan = _plan()
    a = _stack(tmp_path, plan)
    ch = plan.chunks[-1]
    req = chunk_request(plan, ch.chunk_id, a)
    assert a.max_pages_per_request == ch.page_cap and req.asof == ch.window.asof and req.require_asof
    assert req.symbols == (ch.symbol,)
    with pytest.raises(ProviderPolicyError):
        chunk_request(plan, "nope", a)


def test_budget_cap_cannot_exceed_150():
    with pytest.raises(RequestBudgetError):
        PersistentRequestBudget("unused.json", run_id="x", max_requests=151, mode="create")


def test_roster_identities_are_frozen_ticker_scoped_and_lin_is_absent(tmp_path):
    from ml_data.ingestion.identity import StaticIdentityResolver, SymbolIdentity
    ids = pilot_identities()
    assert sorted(i.symbol for i in ids) == ["AAPL", "ABBV", "FB"] and NEGATIVE_CONTROLS == ("LIN",)
    assert all(i.identity_status == "LEGACY_TICKER_SCOPED" for i in ids)
    plan = _plan()
    rec = verify_pilot_stack(plan, _stack(tmp_path, plan), tmp_path / "ledger", identities=pilot_resolver())
    assert rec["roster"]["identity_mapping_sha256"] == pilot_resolver().version_sha256
    lin = SymbolIdentity("LIN", "X:LIN", "m", "LEGACY_TICKER_SCOPED", datetime(2016, 1, 1, tzinfo=UTC), None, "s")
    with pytest.raises(ProviderPolicyError, match="negative control"):
        verify_pilot_stack(plan, _stack(tmp_path / "b", plan), tmp_path / "b" / "ledger",
                           identities=StaticIdentityResolver(ids + (lin,)))
    with pytest.raises(ProviderPolicyError, match="roster"):
        p2 = _plan(["AAPL", "ABBV", "FB"])
        verify_pilot_stack(p2, _stack(tmp_path / "c", p2), tmp_path / "c" / "ledger", identities=pilot_resolver())
    with pytest.raises(ProviderPolicyError, match="no single identity"):
        verify_pilot_stack(plan, _stack(tmp_path / "d", plan), tmp_path / "d" / "ledger",
                           identities=StaticIdentityResolver(ids[:2]))
