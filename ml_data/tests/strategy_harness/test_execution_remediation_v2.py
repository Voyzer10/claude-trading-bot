"""Regression tests for execution remediation V2 (execution model V3): F-07, F-08, F-09, F-11, M-01, M-02, M-03,
OD-1, OD-2 and the F-10 disclosure. Synthetic in-memory bars only; no network, no stored data."""
from __future__ import annotations

import time
from dataclasses import replace
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Dict, List

import pytest

from ml_data.strategy_harness import (
    BarSeries,
    BarSnapshot,
    Candidate,
    CausalBarView,
    ExecutionConstraints,
    HarnessBar,
    HarnessDataError,
    HarnessRunError,
    LookaheadError,
    RiskRule,
    SpecValidationError,
    SplitPlan,
    TickBand,
    TickSizeRule,
    TickSizeSchedule,
    TickSource,
    UniverseMember,
    UniverseSpec,
    freeze_spec,
    latest_exit_bound_utc,
    round_to_grid,
    simulate_candidate,
)
from ml_data.strategy_harness.data import SNAPSHOT_CHUNK, VisibleHistory
from ml_data.tests.strategy_harness.test_execution_remediation import (
    CAP1,
    DAY,
    OPEN,
    OPEN2,
    RULE,
    STEP,
    Scripted,
    TopMover,
    run_out,
    vbar,
    vseries,
)
from ml_data.tests.strategy_harness.test_strategy_harness import DATA, END25, EXEC, PROV, SessionBarStrategy, cand, fake_series, make_spec

UTC = timezone.utc
D = Decimal


def _exec(**kw) -> ExecutionConstraints:
    return replace(EXEC, **kw)


def series_from(rows, sym="AAPL") -> BarSeries:
    return BarSeries(sym, "XNYS", "5m", "raw", rows, data_end_exclusive_utc=END25, provenance=PROV)


def day_rows(start, n, overrides=None, skip=(), sym="AAPL", base=(100, 100.2, 99.8, 100)):
    overrides = overrides or {}
    return [vbar(i, *overrides.get(i, base), sym=sym, start=start) for i in range(n) if i not in skip]


# ====================================================================== F-07 flat-time semantics
def _flat_trade(flat_local, start=OPEN, n=78, overrides=None, skip=()):
    s = series_from(day_rows(start, n, overrides, skip))
    return s, simulate_candidate(s, 1, cand(s), make_spec(session_flat_local=flat_local))


@pytest.mark.parametrize("flat_local, exit_idx, requested, delay", [
    (dt_time(15, 55), 76, datetime(2024, 3, 5, 20, 55, tzinfo=UTC), 0),             # exactly on a bar end
    (dt_time(15, 57), 77, datetime(2024, 3, 5, 20, 57, tzinfo=UTC), 180),           # inside a bar
    (dt_time(15, 54, 59), 76, datetime(2024, 3, 5, 20, 54, 59, tzinfo=UTC), 1),     # just before a bar end
    (dt_time(15, 55, 1), 77, datetime(2024, 3, 5, 20, 55, 1, tzinfo=UTC), 299),     # just after a bar end
])
def test_f07_first_bar_close_at_or_after_cutoff(flat_local, exit_idx, requested, delay):
    s, o = _flat_trade(flat_local)
    assert (o.reason, o.exit_bar_index) == ("SESSION_FLAT", exit_idx)
    assert o.exit_utc == s.bars[exit_idx].end_utc and o.exit_fill_utc == o.exit_utc
    assert o.flat_requested_utc == requested and o.flat_exit_delay_seconds == delay
    assert o.exit_utc - o.flat_requested_utc == timedelta(seconds=delay)
    assert latest_exit_bound_utc(s.session_bounds(DAY), make_spec(session_flat_local=flat_local), DAY, STEP) == o.exit_utc


def test_f07_early_close_session():
    start = datetime(2024, 11, 29, 14, 30, tzinfo=UTC)    # XNYS closes 13:00 ET = 18:00 UTC
    s, o = _flat_trade(dt_time(15, 55), start=start, n=42)
    assert (o.reason, o.exit_bar_index) == ("SESSION_FLAT", 41)
    assert o.exit_utc == o.flat_requested_utc == datetime(2024, 11, 29, 18, 0, tzinfo=UTC) and o.flat_exit_delay_seconds == 0


def test_f07_dst_transition():
    start = datetime(2024, 3, 11, 13, 30, tzinfo=UTC)     # first EDT session: 09:30 ET = 13:30 UTC
    s, o = _flat_trade(dt_time(15, 55), start=start)
    assert o.flat_requested_utc == datetime(2024, 3, 11, 19, 55, tzinfo=UTC)
    assert (o.exit_bar_index, o.exit_utc, o.flat_exit_delay_seconds) == (76, datetime(2024, 3, 11, 19, 55, tzinfo=UTC), 0)


def test_f07_missing_zero_volume_and_truncated_exit_bar_stay_unresolved():
    _, miss = _flat_trade(dt_time(15, 55), skip=(76,))
    assert (miss.status, miss.reason, miss.exit_price) == ("INCOMPLETE", "MISSING_BAR_IN_POSITION", None)
    _, zero = _flat_trade(dt_time(15, 55), overrides={76: (100, 100.2, 99.8, 100, 0)})
    assert (zero.status, zero.reason, zero.exit_price, zero.gross_r) == ("INCOMPLETE", "EXIT_CONDITION_ON_ZERO_VOLUME_BAR", None, None)
    assert zero.exit_trigger_bar_start_utc == datetime(2024, 3, 5, 20, 50, tzinfo=UTC)
    _, trunc = _flat_trade(dt_time(15, 55), n=76)
    assert (trunc.status, trunc.reason, trunc.exit_price) == ("INCOMPLETE", "DATA_END_BEFORE_EXIT", None)


def test_f07_no_later_bar_is_processed_after_the_flat_event():
    _, o = _flat_trade(dt_time(15, 55), overrides={77: (90, 90.2, 89, 90)})   # a crash after the flat bar
    assert (o.reason, o.exit_bar_index, o.exit_price) == ("SESSION_FLAT", 76, D("100"))


def test_f07_reservation_release_reconciles_with_actual_exit(tmp_path):
    plan = {("AAPL", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 5): ("LONG", "99.5")}
    spec = make_spec(session_flat_local=dt_time(15, 57))
    r, outs = run_out(tmp_path, spec, Scripted(plan), [vseries(), vseries(sym="MSFT", skip={(0, 9)})])
    a, m = outs
    assert a["reason"] == "SESSION_FLAT" and a["slot_release_utc"] == a["exit_utc"] == "2024-03-05T21:00:00+00:00"
    assert a["flat_requested_utc"] == "2024-03-05T20:57:00+00:00" and a["flat_exit_delay_seconds"] == 180
    assert m["lifecycle"] == "UNRESOLVED_AFTER_ENTRY" and m["slot_release_utc"] == a["exit_utc"]   # same bound


def test_f07_bars_off_the_session_grid_are_refused(tmp_path):
    t = OPEN + timedelta(minutes=2)    # 77 complete in-session bars shifted 2 minutes off the session-open grid
    rows = [HarnessBar("AAPL", "XNYS", "5m", "raw", t + i * STEP, t + (i + 1) * STEP, D(100), D(100), D(100), D(100), D(1), f"x{i}")
            for i in range(77)]
    s = series_from(rows)
    assert s.missing_fraction() <= DATA.max_missing_bar_fraction      # only the grid check can refuse it
    with pytest.raises(HarnessDataError, match="not aligned to the session-open grid"):
        run_out(tmp_path, make_spec(), SessionBarStrategy(), [s])


# ====================================================================== F-08 fill semantics
def test_f08_long_stop_adverse_gap_fills_at_the_open():
    s = vseries({(0, 3): (98.5, 98.7, 98.2, 98.4)})
    o = simulate_candidate(s, 1, cand(s), make_spec())
    assert (o.reason, o.exit_price, o.gross_r, o.exit_fill_time_basis) == ("STOP_GAP", D("98.5"), D("-1.5"), "BAR_OPEN")
    assert o.exit_fill_utc == o.exit_trigger_bar_start_utc == s.bars[3].start_utc and o.exit_utc == s.bars[3].end_utc


def test_f08_short_stop_adverse_gap_fills_at_the_open():
    s = vseries({(0, 3): (101.5, 101.8, 101.4, 101.6)})
    o = simulate_candidate(s, 1, cand(s, direction="SHORT", stop="101"), make_spec())
    assert (o.reason, o.exit_price, o.gross_r) == ("STOP_GAP", D("101.5"), D("-1.5"))


def test_f08_stop_touched_without_gap():
    s = vseries({(0, 3): (100, 100.1, 98.9, 99.2)})
    o = simulate_candidate(s, 1, cand(s), make_spec())
    assert (o.reason, o.exit_price, o.exit_fill_time_basis, o.exit_fill_utc) == ("STOP", D("99"), "INTRABAR_UNKNOWN_TIME", None)
    assert o.exit_trigger_bar_start_utc == s.bars[3].start_utc and o.exit_utc == s.bars[3].end_utc


def test_f08_stop_and_target_same_bar_is_stop_first():
    s = vseries({(0, 3): (100, 102.5, 98.5, 101)})
    assert simulate_candidate(s, 1, cand(s), make_spec(target_r=D("2"))).reason == "STOP"


def test_f08_long_target_gap_fills_at_the_limit_not_the_better_open():
    s = vseries({(0, 3): (102.4, 102.6, 102.1, 102.5)})
    o = simulate_candidate(s, 1, cand(s), make_spec(target_r=D("2")))
    assert (o.reason, o.exit_price, o.gross_r, o.exit_fill_time_basis) == ("TARGET_GAP", D("102"), D("2"), "BAR_OPEN")
    assert o.net("P1") == D("1.9596")      # (100 + 102) * 2 bps / 1.00 risk


def test_f08_short_target_gap_fills_at_the_limit_not_the_better_open():
    s = vseries({(0, 3): (97.6, 97.8, 97.4, 97.5)})
    o = simulate_candidate(s, 1, cand(s, direction="SHORT", stop="101"), make_spec(target_r=D("2")))
    assert (o.reason, o.exit_price, o.gross_r) == ("TARGET_GAP", D("98"), D("2"))


def test_f08_target_touch_with_positive_and_zero_volume_and_missing_volume():
    s = vseries({(0, 3): (100, 102.5, 99.9, 102)})
    o = simulate_candidate(s, 1, cand(s), make_spec(target_r=D("2")))
    assert (o.reason, o.exit_price, o.exit_fill_time_basis) == ("TARGET", D("102"), "INTRABAR_UNKNOWN_TIME")
    z = vseries({(0, 3): (100, 102.5, 99.9, 102, 0)})
    oz = simulate_candidate(z, 1, cand(z), make_spec(target_r=D("2")))
    assert (oz.status, oz.reason, oz.exit_price) == ("INCOMPLETE", "EXIT_CONDITION_ON_ZERO_VOLUME_BAR", None)
    with pytest.raises(HarnessDataError):
        HarnessBar("AAPL", "XNYS", "5m", "raw", OPEN, OPEN + STEP, D(100), D(102.5), D(99.9), D(102), None, "x")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [
    dict(partial_fills_required=True), dict(partial_fills_required=None),
    dict(fill_quantity_policy="PARTICIPATION_10PCT"), dict(target_fill_policy="LIMIT_WITH_PRICE_IMPROVEMENT"),
    dict(stop_fill_policy="STOP_AT_STOP_PRICE_ALWAYS"), dict(signal_exit_policy="NEXT_BAR_OPEN"),
    dict(signal_exit_policy="SAME_BAR_CLOSE"), dict(timed_exit_fill_policy="NEXT_BAR_OPEN"),
    dict(flat_time_policy="REQUESTED_CUTOFF"), dict(tie_break_policy="RANDOM"), dict(tie_break_policy=""),
    dict(tie_break_policy=None),
])
def test_f08_f09_unsupported_execution_policies_are_refused(bad):
    with pytest.raises(SpecValidationError):
        freeze_spec(make_spec(execution=_exec(**bad)), frozen_by="test")


def test_f08_timeout_is_predetermined_and_signal_exits_are_not_available():
    # the TIMEOUT bar is fixed at entry: its own prices do not decide it (only stop/target precedence applies)
    for close in ("100.3", "99.6", "100"):
        s = vseries({(0, 3): (100, 100.4, 99.5, float(close))})
        o = simulate_candidate(s, 1, cand(s), make_spec(timeout_bars=2))
        assert (o.reason, o.exit_bar_index, o.exit_price, o.exit_fill_time_basis) == ("TIMEOUT", 3, D(close), "BAR_CLOSE")
    assert not hasattr(Candidate, "exit_price") and "exit" not in Candidate.__dataclass_fields__
    assert not any(hasattr(cls, "on_exit") for cls in (SessionBarStrategy, TopMover))


def test_f08_trigger_and_fill_times_are_distinct_and_recorded_in_reports(tmp_path):
    s, o = _flat_trade(dt_time(15, 57))
    assert o.flat_requested_utc != o.exit_fill_utc and o.exit_trigger_bar_start_utc == s.bars[77].start_utc
    r, _ = run_out(tmp_path, make_spec(timeout_bars=12), SessionBarStrategy(), fake_series(end=date(2024, 3, 1)))
    ea = r["execution_assumptions"]
    assert "never at a better gapped open" in ea["target"] and ea["fill_quantity"].startswith("ALL_OR_NONE")
    assert ea["signal_exits"] == "not supported" and r["spec"]["execution"]["partial_fills_required"] is False


# ====================================================================== F-09 frozen tie-break
PLAN2 = {("AAPL", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 5): ("LONG", "99.5")}


def test_f09_tie_break_frozen_in_spec_hash_and_reported(tmp_path):
    assert make_spec().canonical_dict()["execution"]["tie_break_policy"] == "SYMBOL_ASCENDING"
    assert make_spec(execution=_exec(tie_break_policy="OTHER")).sha256 != make_spec().sha256
    with pytest.raises(TypeError):   # no hidden default
        ExecutionConstraints(**{k: v for k, v in EXEC.__dict__.items() if k != "tie_break_policy"})
    r, _ = run_out(tmp_path, make_spec(risk=CAP1), Scripted(PLAN2), [vseries(), vseries(sym="MSFT")])
    pp = r["diagnostics"]["portfolio_policy"]
    assert (pp["tie_break"], pp["tie_break_declared_in_frozen_spec"]) == ("SYMBOL_ASCENDING", True)
    assert r["execution_assumptions"]["tie_break"] == "SYMBOL_ASCENDING"
    assert {c["tie_break_policy"] for c in r["candidate_decisions"]} == {"SYMBOL_ASCENDING"}


def test_f09_simultaneous_reverse_and_repeated_inputs_order_identically(tmp_path):
    runs = [run_out(tmp_path, make_spec(risk=CAP1), Scripted(PLAN2), s_, f"r{k}")[0]
            for k, s_ in enumerate(([vseries(), vseries(sym="MSFT")], [vseries(sym="MSFT"), vseries()], [vseries(), vseries(sym="MSFT")]))]
    recs = [r["candidate_decisions"] for r in runs]
    assert recs[0] == recs[1] == recs[2] and len({r["report_sha256"] for r in runs}) == 1
    assert [(c["symbol"], c["tie_break_position"], c["terminal_state"]) for c in recs[0]] == [
        ("AAPL", 0, "CLOSED"), ("MSFT", 1, "REJECTED_BEFORE_SIMULATION")]


def test_f09_duplicate_candidates_for_one_symbol_are_refused(tmp_path):
    class Dup(TopMover):
        def on_batch(self, batch, spec):
            v = batch.views.get("AAPL")
            if v is None or len(v.session_bars()) - 1 != 5:
                return []
            c = Candidate("AAPL", batch.bar_start_utc, "LONG", D("99.5"), "a")
            return [c, replace(c, stop_price=D("99.4"), reason="b")]
    with pytest.raises(HarnessRunError):
        run_out(tmp_path, make_spec(), Dup(), [vseries(), vseries(sym="MSFT")])


# ====================================================================== F-11 candidate decision records
TWO_DAYS = (OPEN, OPEN2)


def _scenario(tmp_path, name, plan, spec, series):
    r, outs = run_out(tmp_path, spec, Scripted(plan), series, name)
    recs = r["candidate_decisions"]
    s = r["accounting"]["candidate_decision_summary"]
    assert s["total_candidates_generated"] == len(recs) == r["accounting"]["candidates_emitted"]
    assert s["total_candidates_generated"] == s["admitted_candidates"] + s["rejected_candidates"]
    assert len({c["candidate_id"] for c in recs}) == len(recs)
    assert [c["candidate_sequence"] for c in recs] == list(range(len(recs)))
    assert all(c["terminal_state"] and c["reason_code"] and c["reason_text"] for c in recs)
    return r, outs, recs


LOW_BAND_ONLY = TickSizeSchedule("T", "1", "test", (TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("1"), D("0.01")),)),))


@pytest.mark.parametrize("name, plan, spec_kw, series_kw, sym, k, state, reason", [
    ("first_bar", {("AAPL", 1, 0): ("LONG", "99.5")}, dict(exclude_first_bar_of_session=True), {}, "AAPL", (1, 0),
     "REJECTED_BEFORE_SIMULATION", "FIRST_BAR_OF_SESSION"),
    ("no_entry_bar", {("AAPL", 0, 77): ("LONG", "99.5")}, {}, {}, "AAPL", (0, 77), "REJECTED_BEFORE_SIMULATION", "NO_ENTRY_BAR_IN_SESSION"),
    ("after_flat", {("AAPL", 0, 76): ("LONG", "99.5")}, {}, {}, "AAPL", (0, 76), "REJECTED_BEFORE_SIMULATION", "ENTRY_AT_OR_AFTER_SESSION_FLAT"),
    ("off_tick", {("AAPL", 0, 5): ("LONG", "99.505")}, {}, {}, "AAPL", (0, 5), "REJECTED_BEFORE_SIMULATION", "STOP_NOT_ON_TICK"),
    ("wrong_side", {("AAPL", 0, 5): ("LONG", "100.5")}, {}, {}, "AAPL", (0, 5), "REJECTED_BEFORE_SIMULATION", "STOP_ON_WRONG_SIDE_AT_SIGNAL"),
    ("below_min", {("AAPL", 0, 5): ("LONG", "99.97")}, dict(execution=_exec(min_stop_distance_ticks=5)), {}, "AAPL", (0, 5),
     "REJECTED_BEFORE_SIMULATION", "STOP_DISTANCE_BELOW_MINIMUM_AT_SIGNAL"),
    ("tick_unknown", {("AAPL", 0, 5): ("LONG", "0.5")}, dict(execution=_exec(tick_schedule=LOW_BAND_ONLY)), {}, "AAPL", (0, 5),
     "REJECTED_BEFORE_SIMULATION", "TICK_SIZE_UNKNOWN"),
    ("universe", {("AAPL", 0, 5): ("LONG", "99.5")},
     dict(universe=UniverseSpec("U", "1", (UniverseMember("AAPL", date(2024, 3, 6), None), UniverseMember("MSFT", date(2016, 1, 1), None)), "t")),
     {}, "AAPL", (0, 5), "REJECTED_BEFORE_SIMULATION", "NOT_IN_UNIVERSE_AT_SIGNAL"),
    ("position_open", {("AAPL", 0, 5): ("LONG", "99.5"), ("AAPL", 0, 10): ("LONG", "99.5")}, {}, {}, "AAPL", (0, 10),
     "REJECTED_BEFORE_SIMULATION", "POSITION_OPEN"),
    # bar 8 is missing, so session-bar index 11 is the bar starting at OPEN + 12 * STEP
    ("state_unknown", {("AAPL", 0, 5): ("LONG", "99.5"), ("AAPL", 0, 11): ("LONG", "99.5")}, {}, dict(skip={(0, 8)}), "AAPL", (0, 12),
     "REJECTED_BEFORE_SIMULATION", "POSITION_STATE_UNKNOWN"),
    ("capacity", PLAN2, dict(risk=CAP1), {}, "MSFT", (0, 5), "REJECTED_BEFORE_SIMULATION", "MAX_CONCURRENT_POSITIONS"),
    ("before_start", {("AAPL", 0, 5): ("LONG", "99.5")},
     dict(splits=SplitPlan(date(2024, 3, 6), date(2024, 12, 31), 20, 10, 30, 30, 1)), {}, "AAPL", (0, 5),
     "REJECTED_BEFORE_EVALUATION_START", "BEFORE_EVALUATION_START"),
    ("cancelled", {("AAPL", 0, 5): ("LONG", "99.5")}, dict(max_adverse_gap_r=D("0.1")), dict(overrides={(0, 6): (100.2, 100.3, 100.1, 100.2)}),
     "AAPL", (0, 5), "CANCELLED_BEFORE_ENTRY", "ADVERSE_ENTRY_GAP"),
    ("entry_unresolved", {("AAPL", 0, 5): ("LONG", "99.5")}, {}, dict(skip={(0, 6)}), "AAPL", (0, 5), "ENTRY_UNRESOLVED", "MISSING_ENTRY_BAR"),
    ("unresolved", {("AAPL", 0, 5): ("LONG", "99.5")}, {}, dict(skip={(0, 8)}), "AAPL", (0, 5), "UNRESOLVED_AFTER_ENTRY", "MISSING_BAR_IN_POSITION"),
    ("closed", {("AAPL", 0, 5): ("LONG", "99.5")}, {}, {}, "AAPL", (0, 5), "CLOSED", "SESSION_FLAT"),
])
def test_f11_every_reason_has_an_individual_record(tmp_path, name, plan, spec_kw, series_kw, sym, k, state, reason):
    aapl = vseries(days=TWO_DAYS, **series_kw)
    _, outs, recs = _scenario(tmp_path, name, plan, make_spec(**spec_kw), [aapl, vseries(sym="MSFT", days=TWO_DAYS)])
    start = (OPEN if k[0] == 0 else OPEN2) + k[1] * STEP
    mine = [c for c in recs if c["symbol"] == sym and c["signal_bar_start_utc"] == start.isoformat()]
    assert len(mine) == 1
    c = mine[0]
    assert (c["terminal_state"], c["reason_code"]) == (state, reason)
    simulated = state in ("CANCELLED_BEFORE_ENTRY", "ENTRY_UNRESOLVED", "UNRESOLVED_AFTER_ENTRY", "CLOSED")
    assert c["reservation_status"] == ("RESERVED" if simulated else "NOT_RESERVED")
    assert c["simulation_status"] == ("SIMULATED" if simulated else "NOT_SIMULATED")
    assert c["admission_status"] == ("ADMITTED" if simulated else "REJECTED")
    if simulated:
        assert [o["candidate_id"] for o in outs if o["candidate_id"] == c["candidate_id"]] == [c["candidate_id"]]
        assert c["slot_release_utc"] is not None
    if name == "capacity":
        assert c["capacity_at_decision"] == {"active_reservations": 1, "cap": 1}
    if name == "before_start":
        assert c["universe_member_at_signal"] is None and c["capacity_at_decision"] is None


def test_f11_records_reconcile_and_are_deterministic_on_a_long_run(tmp_path):
    spec = make_spec(timeout_bars=12, risk=RiskRule(1, "R", 1), max_adverse_gap_r=D("0.2"))
    s = fake_series()
    r1, o1 = run_out(tmp_path, spec, SessionBarStrategy(), s, "a")
    r2, _ = run_out(tmp_path, spec, SessionBarStrategy(), list(reversed(s)), "b")
    assert r1["candidate_decisions"] == r2["candidate_decisions"] and r1["report_sha256"] == r2["report_sha256"]
    sm = r1["accounting"]["candidate_decision_summary"]
    a = r1["accounting"]
    assert sm["rejected_before_evaluation_start"] == a["candidates_before_evaluation_start"]
    assert sm["rejected_before_simulation"] == sum(a["rejected_before_simulation"].values())
    assert sm["admitted_candidates"] == sm["reserved"] == sm["simulated"] == a["accepted_for_simulation"] == len(o1)
    assert sm["simulated"] == sm["cancelled_before_entry"] + sm["entry_unresolved"] + sm["entries_resolved"]
    assert sm["entries_resolved"] == sm["trades_completed"] + sm["trades_incomplete"]
    assert sm["trades_completed"] == a["executed_trades"] and sm["rejected_for_portfolio_capacity"] > 0
    seq = [(c["signal_bar_start_utc"], c["tie_break_position"]) for c in r1["candidate_decisions"]]
    assert seq == sorted(seq)
    assert all(c["candidate_id"] for c in o1)


# ====================================================================== M-01 target tick-band revalidation
ODD = TickSizeSchedule("ODD", "1", "non-commensurate test bands",
                       (TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.03")), TickBand(D("1"), D("0.07")))),))
STD = EXEC.tick_schedule


@pytest.mark.parametrize("sched, price, rnd, want", [
    (STD, "0.999951", ROUND_CEILING, "1.0000"),     # just below the $1.00 boundary, rounds onto it
    (STD, "1.00", ROUND_CEILING, "1.00"),           # exactly on the boundary
    (STD, "1.004", ROUND_CEILING, "1.01"),          # just above
    (STD, "1.004", ROUND_FLOOR, "1.00"),
    (STD, "0.9999", ROUND_FLOOR, "0.9999"),         # already on the sub-dollar grid
    (STD, "0.99995", ROUND_FLOOR, "0.9999"),        # off the 0.0001 grid: floor
    (ODD, "0.995", ROUND_CEILING, "1.05"),          # 0.995 -> 1.02 (0.03 grid) -> 1.05 (0.07 grid)
    (ODD, "1.02", ROUND_FLOOR, "0.96"),             # 1.02 -> 0.98 (0.07 grid) -> 0.96 (0.03 grid)
    (ODD, "1.00", ROUND_CEILING, "1.05"),           # band floor not on the band's grid
])
def test_m01_round_to_grid_revalidates_in_the_final_band(sched, price, rnd, want):
    reason, p = round_to_grid(sched, "AAPL", DAY, D(price), rnd)
    assert reason is None and p == D(want) and str(p) == want
    assert p % sched.tick_for("AAPL", DAY, p) == 0
    assert round_to_grid(sched, "AAPL", DAY, D(price), rnd) == (None, p)   # deterministic


def test_m01_nonconvergent_unknown_and_nonpositive_fail_closed():
    assert round_to_grid(ODD, "AAPL", DAY, D("0.995"), ROUND_CEILING, max_iter=1) == ("TICK_GRID_NONCONVERGENT", None)
    assert round_to_grid(LOW_BAND_ONLY, "AAPL", DAY, D("0.995"), ROUND_CEILING) == ("TICK_SIZE_UNKNOWN", None)
    coarse = TickSizeSchedule("C", "1", "t", (TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.07")),)),))
    assert round_to_grid(coarse, "AAPL", DAY, D("0.05"), ROUND_FLOOR) == ("PRICE_NOT_POSITIVE_AFTER_ROUNDING", None)


def _penny(rows_open, n=20):
    return series_from([vbar(i, *rows_open.get(i, (0.98, 0.99, 0.97, 0.98))) for i in range(n)])


def test_m01_long_and_short_targets_revalidated_in_simulation():
    spec = make_spec(target_r=D("0.1875"), execution=_exec(tick_schedule=ODD))
    s = _penny({})
    o = simulate_candidate(s, 1, cand(s, stop="0.90"), spec)               # entry 0.98, risk 0.08, raw target 0.995
    assert o.target_price == D("1.05") and o.target_price % D("0.07") == 0
    spec_s = make_spec(target_r=D("1"), execution=_exec(tick_schedule=ODD))
    s2 = _penny({i: (1.10, 1.11, 1.09, 1.10) for i in range(20)})
    o2 = simulate_candidate(s2, 1, cand(s2, direction="SHORT", stop="1.19"), spec_s)   # raw 1.01 -> 0.98 -> 0.96
    assert o2.target_price == D("0.96") and o2.target_price % D("0.03") == 0


# ====================================================================== M-02 immutable causal views
def test_m02_retained_view_never_grows_and_cannot_be_mutated(tmp_path):
    seen: Dict[str, object] = {}

    class Retainer(SessionBarStrategy):
        def on_bar(self, view, spec):
            if "v" not in seen:
                seen["v"], seen["n"], seen["last"] = view, len(view._CausalBarView__bars), view.current
                seen["hist"] = view.history(3)
            return None
    run_out(tmp_path, make_spec(), Retainer(), fake_series(end=date(2024, 2, 10)))
    v = seen["v"]
    snap = v._CausalBarView__bars
    assert len(snap) == seen["n"] == 3 and snap[-1] is seen["last"] and v.history(3) == seen["hist"]
    assert v.current is seen["last"] and len(v.session_bars()) <= 3
    with pytest.raises(LookaheadError):
        v[v.index + 1]
    for target, attr in ((v, "_CausalBarView__bars"), (v, "_CausalBarView__index"), (v, "x"), (snap, "_tail"), (snap, "_n")):
        with pytest.raises(AttributeError):
            setattr(target, attr, None)
    with pytest.raises(AttributeError):
        snap._tail.append(None)   # tuples: no mutation path


def test_m02_snapshots_share_chunks_and_scale_linearly():
    vh = VisibleHistory()
    rows = day_rows(OPEN, 78)
    snaps = []
    for b in rows * 3:
        vh.append(b)
        snaps.append(vh.snapshot())
    assert [len(x) for x in snaps] == list(range(1, 3 * 78 + 1))
    late = snaps[-1]
    assert snaps[SNAPSHOT_CHUNK]._chunks[0] is late._chunks[0]          # structural sharing, no copying of history
    assert all(len(x._tail) < SNAPSHOT_CHUNK for x in snaps)            # private part is bounded
    assert BarSnapshot.of(rows)[77] is rows[77] and BarSnapshot.of(rows).range(75, 99) == tuple(rows[75:])
    big = VisibleHistory()
    t0 = time.perf_counter()
    for i in range(20000):
        big.append(rows[i % 78])
        big.snapshot()
    assert time.perf_counter() - t0 < 10        # generous bound; measured figures are in M02_IMMUTABLE_CAUSAL_VIEWS.md


def test_m02_public_constructor_snapshot_is_bounded():
    s = vseries()
    v = CausalBarView(s, 5)
    assert len(v._CausalBarView__bars) == 6 and v.history(100) == s.bars[:6]


# ====================================================================== M-03 warm-up eligibility in DecisionBatch.latest
def test_m03_latest_excludes_symbols_still_in_warmup(tmp_path):
    log: List[tuple] = []

    class Watch(TopMover):
        def on_batch(self, batch, spec):
            log.append((batch.bar_start_utc, tuple(batch.latest), tuple(batch.views)))
            assert set(batch.views) <= set(batch.latest)
            return []
    msft = series_from(day_rows(OPEN, 78, sym="MSFT")[3:], sym="MSFT")      # MSFT starts at bar 3 (gap at session start)
    for order in ([vseries(), msft], [msft, vseries()]):
        log.clear()
        run_out(tmp_path, make_spec(), Watch(), order, f"o{len(order)}{order[0].symbol}")
        by_t = {t: lat for t, lat, _ in log}
        assert by_t[OPEN + 2 * STEP] == ("AAPL",)            # AAPL eligible at its 3rd bar
        assert by_t[OPEN + 4 * STEP] == ("AAPL",)            # MSFT has 2 bars: still warming up, invisible
        assert by_t[OPEN + 5 * STEP] == ("AAPL", "MSFT")     # MSFT eligible exactly at its 3rd bar
        assert all(t >= OPEN + 2 * STEP for t, _, _ in log)  # no batch before any symbol is eligible


# ====================================================================== OD-1 tick schedule architecture
SRC = TickSource("SEC-612", "U.S. SEC", "17 CFR 242.612 (test reference)", date(2005, 6, 29), "test evidence", "a" * 64,
                 "VERIFIED_PRIMARY_SOURCE", "test only")


def _verified(**kw):
    rule = TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.0001")), TickBand(D("1"), D("0.01"))), source_id="SEC-612")
    base = dict(schedule_id="V", version="1", source="test", rules=(rule,), sources=(SRC,), verification_status="VERIFIED_PRIMARY_SOURCE")
    base.update(kw)
    return TickSizeSchedule(**base)


def test_od1_schedule_provenance_validation():
    _verified().validate()
    assert _verified().is_verified_for_real_data() and not EXEC.tick_schedule.is_verified_for_real_data()
    for bad in (dict(sources=(replace(SRC, evidence_sha256="short"),)), dict(sources=(replace(SRC, publication_date=None),)),
                dict(sources=(SRC, SRC)), dict(verification_status="TRUST_ME"),
                dict(rules=(TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.01")),), source_id="NOPE"),)),
                dict(rules=(TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.01")),), scope="TRADE_PRINTS"),))):
        with pytest.raises(SpecValidationError):
            _verified(**bad).validate()
    unsourced = _verified(rules=(TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.01")),)),))
    assert not unsourced.is_verified_for_real_data()
    assert not _verified(verification_status="UNVERIFIED").is_verified_for_real_data()        # schedule-level status
    weak = replace(SRC, verification_status="UNVERIFIED")
    assert not _verified(sources=(weak,)).is_verified_for_real_data()                        # source-level status


def test_od1_resolution_by_security_venue_and_effective_date():
    pilot = TickSizeRule(("SMALLCO",), date(2016, 10, 3), date(2018, 9, 28), (TickBand(D("0"), D("0.05")),), primary_venues=("XNAS",))
    base = TickSizeRule(("*",), date(2006, 1, 1), None, (TickBand(D("0"), D("0.0001")), TickBand(D("1"), D("0.01"))))
    sched = TickSizeSchedule("S", "1", "t", (base, pilot))
    sched.validate()
    assert sched.tick_for("SMALLCO", date(2017, 5, 1), D("5"), "XNAS") == D("0.05")      # effective-dated, venue-specific
    assert sched.tick_for("SMALLCO", date(2017, 5, 1), D("5"), "XNYS") == D("0.01")      # other venue: base rule
    assert sched.tick_for("SMALLCO", date(2019, 1, 2), D("5"), "XNAS") == D("0.01")      # after the pilot ended
    assert sched.tick_for("AAPL", date(2005, 12, 30), D("5"), "XNAS") is None            # before any rule: unknown
    amb = TickSizeSchedule("A", "1", "t", (
        TickSizeRule(("X",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.01")),), primary_venues=("XNAS",)),
        TickSizeRule(("X",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.05")),), primary_venues=("XNAS", "XNYS"))))
    with pytest.raises(SpecValidationError, match="overlapping tick rules for 'X' on venue XNAS"):
        amb.validate()                                    # R1-09: overlap checked per individual venue
    assert amb.tick_for("X", DAY, D("5"), "XNAS") is None  # unvalidated: ambiguity still fails closed (defence in depth)


# ====================================================================== OD-2 frozen acceptance contract / real-data gate
REAL_PROV = replace(PROV, quality_status="VERIFIED", is_synthetic=False)
REAL_DATA = replace(DATA, accepted_quality_statuses=("VERIFIED",), allow_synthetic=False)


def test_od2_fields_change_the_frozen_hash():
    h = make_spec().sha256
    assert make_spec(acceptance=RULE).sha256 != h
    assert make_spec(acceptance=replace(RULE, max_incomplete_outcome_rate=D("0.05"))).sha256 != make_spec(acceptance=RULE).sha256
    assert make_spec(execution=_exec(min_stop_distance_ticks=3)).sha256 != h
    assert make_spec(execution=_exec(min_stop_distance_price=D("0.05"))).sha256 != h


def test_od2_real_data_run_fails_closed_without_every_frozen_contract(tmp_path):
    s = [BarSeries("AAPL", "XNYS", "5m", "raw", vseries().bars, data_end_exclusive_utc=END25, provenance=REAL_PROV)]
    with pytest.raises(SpecValidationError, match="max_incomplete_outcome_rate is mandatory"):   # R1-02: at freeze
        freeze_spec(make_spec(data=REAL_DATA, acceptance=replace(RULE, max_incomplete_outcome_rate=None),
                              execution=_exec(tick_schedule=_verified())), frozen_by="test")
    spec = make_spec(data=REAL_DATA, acceptance=RULE, execution=_exec(tick_schedule=EXEC.tick_schedule), version="9.1")
    with pytest.raises(HarnessRunError, match="real-data run refused"):
        run_out(tmp_path, spec, SessionBarStrategy(version="9.1"), s, "x1")
    ok = make_spec(data=REAL_DATA, acceptance=RULE, execution=_exec(tick_schedule=_verified()), version="9.9")
    r, _ = run_out(tmp_path, ok, SessionBarStrategy(version="9.9"), s, "ok")
    assert r["acceptance"]["fail_closed_reasons"] == []


# ====================================================================== F-10 limitation disclosure
def test_f10_capital_model_limitation_disclosed(tmp_path):
    r, _ = run_out(tmp_path, make_spec(), SessionBarStrategy(), [vseries()])
    assert r["limitations"]["F-10_capital_model"].startswith("NOT MODELLED")
    assert not any(k in r["performance"]["all_evaluation_trades"] for k in ("equity_curve", "cagr", "portfolio_drawdown"))
