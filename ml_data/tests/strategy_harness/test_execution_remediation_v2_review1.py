"""Regression tests for the iteration-01 independent review findings R1-01 .. R1-14 (execution remediation V2).
Synthetic in-memory bars only; no network, no stored data."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from types import MappingProxyType

import pytest

from ml_data.strategy_harness import (
    AcceptanceRule,
    BarSeries,
    BarSnapshot,
    Candidate,
    CausalBarView,
    HarnessBar,
    HarnessDataError,
    HarnessRunError,
    SpecValidationError,
    TickBand,
    TickSizeRule,
    TickSizeSchedule,
    freeze_spec,
    round_to_grid,
    simulate_candidate,
)
from ml_data.strategy_harness import run as run_mod
from ml_data.strategy_harness.data import VisibleHistory, session_bounds_lookup
from ml_data.strategy_harness.run import _freeze_record, decision_record_identities
from ml_data.strategy_harness.spec import ExitRule
from ml_data.tests.strategy_harness.test_execution_remediation import CAP1, DAY, OPEN, RULE, Scripted, TopMover, run_out, vseries
from ml_data.tests.strategy_harness.test_execution_remediation_v2 import REAL_PROV, SRC, _exec, _verified
from ml_data.tests.strategy_harness.test_strategy_harness import DATA, END25, EXEC, PROV, cand, make_spec

UTC = timezone.utc
D = Decimal


# ====================================================================== R1-01 real-data gate keyed on supplied data
MIXED_OK = replace(DATA, accepted_quality_statuses=("SYNTHETIC_TEST", "VERIFIED"), allow_synthetic=True)


def _real(sym="AAPL"):
    return BarSeries(sym, "XNYS", "5m", "raw", vseries(sym=sym).bars, data_end_exclusive_utc=END25, provenance=REAL_PROV)


@pytest.mark.parametrize("series_fn", [lambda: [_real()], lambda: [vseries(), _real("MSFT")]],
                         ids=["all_real", "mixed_synthetic_and_real"])
def test_r1_01_non_synthetic_series_trigger_the_gate_even_when_synthetic_is_allowed(tmp_path, series_fn):
    spec = make_spec(data=MIXED_OK, acceptance=RULE)                       # UNVERIFIED synthetic tick schedule
    with pytest.raises(HarnessRunError, match="real-data run refused.*tick_schedule verified"):
        run_out(tmp_path, spec, Scripted({}), series_fn())
    ok = make_spec(data=MIXED_OK, acceptance=RULE, execution=_exec(tick_schedule=_verified()), version="2")
    r, _ = run_out(tmp_path, ok, Scripted({}, version="2"), series_fn(), "ok")
    assert r["acceptance"]["fail_closed_reasons"] == []


def test_r1_01_all_synthetic_series_with_synthetic_allowed_still_run(tmp_path):
    r, _ = run_out(tmp_path, make_spec(data=MIXED_OK), Scripted({}), [vseries()])
    assert r["report_type"] == "STRATEGY_HARNESS_RUN"


# ====================================================================== R1-02 incomplete-rate mandatory at freeze
def test_r1_02_max_incomplete_outcome_rate_has_no_default_and_none_is_refused():
    base = {k: getattr(RULE, k) for k in RULE.__dataclass_fields__ if k != "max_incomplete_outcome_rate"}
    with pytest.raises(TypeError):
        AcceptanceRule(**base)                                    # no hidden default
    for bad in (None, D("-0.01"), D("1.01"), D("NaN"), 0.1, True):
        with pytest.raises(SpecValidationError):
            freeze_spec(make_spec(acceptance=replace(RULE, max_incomplete_outcome_rate=bad)), frozen_by="test")
    assert freeze_spec(make_spec(acceptance=RULE), frozen_by="test").spec.acceptance.max_incomplete_outcome_rate == D("0.10")


# ====================================================================== R1-03 tie-break sort is load-bearing
class Unsorted(TopMover):
    """Cross-sectional: returns MSFT before AAPL at session bar 5 (both qualify)."""

    def on_batch(self, batch, spec):
        if any(len(v.session_bars()) - 1 != 5 for v in batch.views.values()) or set(batch.views) != {"AAPL", "MSFT"}:
            return []
        t = batch.bar_start_utc
        return [Candidate("MSFT", t, "LONG", D("99.5"), "m"), Candidate("AAPL", t, "LONG", D("99.5"), "a")]


def test_r1_03_cross_sectional_unsorted_candidates_are_admitted_in_frozen_order(tmp_path):
    r, outs = run_out(tmp_path, make_spec(risk=CAP1), Unsorted(), [vseries(), vseries(sym="MSFT")])
    assert [(o["symbol"], o["lifecycle"]) for o in outs] == [("AAPL", "CLOSED")]
    recs = r["candidate_decisions"]
    assert [(c["symbol"], c["tie_break_position"], c["terminal_state"], c["reason_code"]) for c in recs] == [
        ("AAPL", 0, "CLOSED", outs[0]["reason"]), ("MSFT", 1, "REJECTED_BEFORE_SIMULATION", "MAX_CONCURRENT_POSITIONS")]
    assert r["accounting"]["rejected_before_simulation"] == {"MAX_CONCURRENT_POSITIONS": 1}


# ====================================================================== R1-04 reconciliation is not tautological
PLAN_MIX = {("AAPL", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 5): ("LONG", "99.5"), ("AAPL", 0, 6): ("LONG", "99.5")}


def _mixed_run(tmp_path, name="m"):
    # AAPL CLOSED; MSFT UNRESOLVED_AFTER_ENTRY (missing bar in position); AAPL bar 6 rejected (POSITION_OPEN)
    r, outs = run_out(tmp_path, make_spec(), Scripted(PLAN_MIX), [vseries(), vseries(sym="MSFT", skip={(0, 9)})], name)
    return r, outs


def _ident(r, recs, outs):
    a = r["accounting"]
    return decision_record_identities(recs, outs, rejected_counts=a["rejected_before_simulation"],
                                      emitted=a["candidates_emitted"], before_start=a["candidates_before_evaluation_start"],
                                      lifecycle_counts=a["lifecycle"], executed_trades=a["executed_trades"])


def test_r1_04_identities_hold_on_a_consistent_run(tmp_path):
    r, outs = _mixed_run(tmp_path)
    states = sorted(c["terminal_state"] for c in r["candidate_decisions"])
    assert states == ["CLOSED", "REJECTED_BEFORE_SIMULATION", "UNRESOLVED_AFTER_ENTRY"]
    assert all(_ident(r, r["candidate_decisions"], outs).values())


def _corrupt(recs, outs, how):
    recs = [dict(c) for c in recs]
    outs = [dict(o) for o in outs]
    adm = [c for c in recs if c["admission_status"] == "ADMITTED"]
    if how == "relabel_all_admitted_closed":            # reviewer mutation A
        for c in adm:
            c["terminal_state"] = "CLOSED"
    elif how == "swap_reason":
        adm[0]["reason_code"] = "TIMEOUT" if adm[0]["reason_code"] != "TIMEOUT" else "STOP"
    elif how == "wrong_release":
        adm[0]["slot_release_utc"] = "2024-03-05T15:00:00+00:00"
    elif how == "drop_outcome":
        outs = outs[1:]
    elif how == "duplicate_outcome":
        outs = outs + [outs[0]]
    elif how == "rejected_record_with_outcome":
        rej = next(c for c in recs if c["admission_status"] == "REJECTED")
        outs = outs[:-1] + [dict(outs[-1], candidate_id=rej["candidate_id"])]
    elif how == "unknown_state":
        recs[0]["terminal_state"] = "SOMETHING"
    elif how == "sequence_gap":
        recs[-1]["candidate_sequence"] = 99
    return recs, outs


@pytest.mark.parametrize("how", ["relabel_all_admitted_closed", "swap_reason", "wrong_release", "drop_outcome",
                                 "duplicate_outcome", "rejected_record_with_outcome", "unknown_state", "sequence_gap"])
def test_r1_04_corrupted_records_or_outcomes_break_an_identity(tmp_path, how):
    r, outs = _mixed_run(tmp_path)
    recs, outs2 = _corrupt(r["candidate_decisions"], outs, how)
    ident = _ident(r, recs, outs2)
    assert not all(ident.values()), how


def test_r1_04_run_raises_when_a_record_disagrees_with_its_outcome(tmp_path, monkeypatch):
    real = run_mod._freeze_record

    def relabel(rec):   # in-memory corruption of the record path only (reviewer mutation A)
        if rec.get("admission_status") == "ADMITTED":
            rec = dict(rec, terminal_state="CLOSED")
        return real(rec)
    monkeypatch.setattr(run_mod, "_freeze_record", relabel)
    with pytest.raises(HarnessRunError, match="count reconciliation failed"):
        _mixed_run(tmp_path)


# ====================================================================== R1-05 (timeframe, session) flat-bound grid
H1 = timedelta(hours=1)


def _h1_series(start, n, sym="AAPL"):
    rows = [HarnessBar(symbol=sym, exchange="XNYS", timeframe="1h", adjustment="raw", start_utc=start + i * H1,
                       end_utc=start + (i + 1) * H1, open=D("100"), high=D("100.2"), low=D("99.8"), close=D("100"),
                       volume=D("100"), source_record_id=f"h{i}") for i in range(n)]
    return BarSeries(sym, "XNYS", "1h", "raw", rows, data_end_exclusive_utc=END25, provenance=PROV)


H1_DATA = replace(DATA, timeframe="1h")


def test_r1_05_1h_bars_with_a_flat_bound_off_the_bar_grid_are_refused(tmp_path):
    # 09:30-16:00 is 6.5 h: with flat 15:55 the bound is the 16:00 close, which is not a 1h bar close
    with pytest.raises(HarnessDataError, match="cannot reach the session-flat bound"):
        run_out(tmp_path, make_spec(data=H1_DATA), Scripted({}), [_h1_series(OPEN, 6)])


def test_r1_05_1h_bars_with_an_on_grid_flat_run_and_exit_session_flat(tmp_path):
    spec = make_spec(data=H1_DATA, session_flat_local=dt_time(15, 30))   # bound 15:30 ET = bar close
    r, outs = run_out(tmp_path, spec, Scripted({("AAPL", 0, 3): ("LONG", "99.5")}), [_h1_series(OPEN, 6)])
    assert [(o["reason"], o["exit_utc"], o["flat_exit_delay_seconds"]) for o in outs] == [
        ("SESSION_FLAT", "2024-03-05T20:30:00+00:00", 0)]


def test_r1_05_early_close_session_is_checked_too(tmp_path):
    early = datetime(2024, 11, 29, 14, 30, tzinfo=UTC)   # closes 13:00 ET: 3.5 h, not a 1h multiple
    spec = make_spec(data=H1_DATA, session_flat_local=dt_time(15, 30))
    with pytest.raises(HarnessDataError, match="2024-11-29"):
        run_out(tmp_path, spec, Scripted({}), [_h1_series(early, 3)])


# ====================================================================== R1-06 no BarSeries reachable from a view
def _reachable_series(fn):
    seen = [getattr(fn, "__self__", None)]
    for cell in (getattr(fn, "__closure__", None) or ()):
        v = cell.cell_contents
        seen.append(v)
        if isinstance(v, (dict, MappingProxyType)):
            seen.extend(v.values())
    return any(isinstance(x, (BarSeries, HarnessBar)) for x in seen)


def test_r1_06_views_hold_no_bound_method_and_no_series(tmp_path):
    views = []

    class Grab(Scripted):
        def on_bar(self, view, spec):
            views.append(view)
            return None
    run_out(tmp_path, make_spec(), Grab({}), [vseries()])
    s = vseries()
    for v in (views[2], CausalBarView(s, 2)):
        fn = v._CausalBarView__sessions
        assert getattr(fn, "__self__", None) is None and not _reachable_series(fn)
        assert v.session_open_utc() == s.session_bounds(DAY)[0]
    with pytest.raises(TypeError, match="bound method"):
        CausalBarView._over_visible("AAPL", BarSnapshot.of(s.bars[:3]), 2, s.session_bounds)
    table = session_bounds_lookup(s).__closure__[0].cell_contents
    assert isinstance(table, MappingProxyType)
    with pytest.raises(TypeError):
        table[DAY] = None


# ====================================================================== R1-07 venue precedence
def test_r1_07_venue_specific_rule_beats_venue_agnostic_rule():
    sched = TickSizeSchedule("V", "1", "t", (
        TickSizeRule(("X",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.01")),)),
        TickSizeRule(("X",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.05")),), primary_venues=("XNAS",))))
    sched.validate()
    assert sched.tick_for("X", DAY, D("5"), "XNAS") == D("0.05")
    assert sched.tick_for("X", DAY, D("5"), "XNYS") == D("0.01")
    assert sched.tick_for("X", DAY, D("5"), None) == D("0.01")


# ====================================================================== R1-08 no sub-penny at >= $1 before the guard
@pytest.mark.parametrize("bands, start, ok", [
    ((TickBand(D("0"), D("0.0001")), TickBand(D("1"), D("0.005"))), date(2016, 1, 1), False),
    ((TickBand(D("0"), D("0.005")),), date(2016, 1, 1), False),                         # one band covers >= $1
    ((TickBand(D("0"), D("0.0001")), TickBand(D("1"), D("0.005"))), date(2027, 10, 31), False),
    ((TickBand(D("0"), D("0.0001")), TickBand(D("1"), D("0.005"))), date(2027, 11, 1), True),
    ((TickBand(D("0"), D("0.0001")), TickBand(D("1"), D("0.01"))), date(2016, 1, 1), True),   # sub-penny below $1 only
    ((TickBand(D("0"), D("0.005")), TickBand(D("1"), D("0.01"))), date(2016, 1, 1), True),
])
def test_r1_08_sub_penny_at_or_above_one_dollar_refused_before_guard_date(bands, start, ok):
    for status, srcs, sid in (("UNVERIFIED", (), None), ("VERIFIED_PRIMARY_SOURCE", (SRC,), SRC.source_id)):
        sched = TickSizeSchedule("H", "1", "t", (TickSizeRule(("*",), start, None, bands, source_id=sid),),
                                 sources=srcs, verification_status=status)
        if ok:
            sched.validate()
        else:
            with pytest.raises(SpecValidationError, match="sub-penny"):
                sched.validate()


# ====================================================================== R1-09 per-venue overlap
def test_r1_09_overlap_is_checked_per_individual_venue():
    def sched(v1, v2, start2=date(2016, 1, 1)):
        return TickSizeSchedule("O", "1", "t", (
            TickSizeRule(("X",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.01")),), primary_venues=v1),
            TickSizeRule(("X",), start2, None, (TickBand(D("0"), D("0.05")),), primary_venues=v2)))
    for v1, v2 in ((("XNAS", "XNYS"), ("XNYS", "XNAS")), (("XNAS",), ("XNYS", "XNAS")), ((), ())):
        with pytest.raises(SpecValidationError, match="overlapping"):
            sched(v1, v2).validate()
    sched(("XNAS",), ("XNYS",)).validate()                     # disjoint venues
    sched((), ("XNAS",)).validate()                            # different precedence levels (resolved by precedence)


# ====================================================================== R1-10 snapshots cannot be re-initialised
def test_r1_10_snapshot_has_no_mutator_and_cannot_be_reinitialised():
    s = vseries()
    h = VisibleHistory()
    for b in s.bars[:5]:
        h.append(b)
    snap = h.snapshot()
    assert not hasattr(snap, "_set")
    with pytest.raises(AttributeError):
        BarSnapshot.__init__(snap, (), s.bars[:1])
    with pytest.raises(AttributeError):
        snap._n = 1
    assert len(snap) == 5 and h.snapshot() is snap and snap[4] is s.bars[4]


# ====================================================================== R1-11 whole-second cutoff
@pytest.mark.parametrize("t", [dt_time(15, 55, 0, 1), dt_time(15, 55, tzinfo=UTC)])
def test_r1_11_sub_second_or_aware_flat_cutoff_refused(t):
    with pytest.raises(SpecValidationError, match="whole seconds"):
        ExitRule(None, None, t, "STOP_FIRST").validate()
    ExitRule(None, None, dt_time(15, 55, 1), "STOP_FIRST").validate()


# ====================================================================== R1-12 exit precedence pinned and disclosed
def test_r1_12_open_through_target_and_low_through_stop_is_booked_stop_first_and_disclosed(tmp_path):
    s = vseries({(0, 3): (102.4, 102.6, 98.5, 102)})
    o = simulate_candidate(s, 1, cand(s), make_spec(target_r=D("2")))
    assert (o.reason, o.exit_price, o.exit_fill_time_basis) == ("STOP", D("99"), "INTRABAR_UNKNOWN_TIME")
    r, _ = run_out(tmp_path, make_spec(), Scripted({}), [vseries()])
    text = r["execution_assumptions"]["exit_precedence"]
    assert text.index("STOP_GAP") < text.index("(STOP)") < text.index("TARGET_GAP") < text.index("(TARGET)")
    assert "opens through the target and also trades through the stop is booked as STOP" in text


# ====================================================================== R1-13 accurate reason for invalid inputs
@pytest.mark.parametrize("price, reason", [(0.995, "PRICE_NOT_A_FINITE_DECIMAL"), (True, "PRICE_NOT_A_FINITE_DECIMAL"),
                                           (D("NaN"), "PRICE_NOT_A_FINITE_DECIMAL"), (D("0"), "PRICE_NOT_POSITIVE"),
                                           (D("-1"), "PRICE_NOT_POSITIVE")])
def test_r1_13_round_to_grid_input_reasons(price, reason):
    assert round_to_grid(EXEC.tick_schedule, "AAPL", DAY, price, ROUND_CEILING) == (reason, None)


# ====================================================================== R1-14 frozen decision records
def test_r1_14_records_are_frozen_after_their_terminal_state(tmp_path):
    rec = _freeze_record({"candidate_id": "c", "capacity_at_decision": {"active_reservations": 0, "cap": None}})
    with pytest.raises(TypeError):
        rec["terminal_state"] = "CLOSED"
    with pytest.raises(TypeError):
        rec["capacity_at_decision"]["cap"] = 5
    r1, _ = _mixed_run(tmp_path, "a")
    r2, _ = _mixed_run(tmp_path, "b")
    assert r1["candidate_decisions"] == r2["candidate_decisions"] and r1["report_sha256"] == r2["report_sha256"]
    json.dumps(r1["candidate_decisions"])                       # the report copy is plain JSON
