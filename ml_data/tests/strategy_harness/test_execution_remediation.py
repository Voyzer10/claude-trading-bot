"""Regression tests for the execution remediation of findings F-01..F-06 (synthetic in-memory bars only).

Each test names the finding it guards. Fixtures are reused from ``test_strategy_harness`` unchanged (apart from the
documented ``execution=`` fixture extension made there).
"""
from __future__ import annotations

import copy
import json
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional

import pytest

from ml_data.strategy_harness import (
    EXECUTION_MODEL_ID,
    HARNESS_VERSION,
    LIFECYCLES,
    BarSeries,
    Candidate,
    CausalBarView,
    CrossSectionalStrategy,
    DecisionBatch,
    ExecutionConstraints,
    HarnessBar,
    HarnessDataError,
    HarnessRunError,
    HypothesisRegistry,
    LookaheadError,
    RiskRule,
    SpecValidationError,
    Strategy,
    TickBand,
    TickSizeRule,
    TickSizeSchedule,
    TradeOutcome,
    completeness_record,
    decision_time_check,
    evaluate,
    freeze_spec,
    latest_exit_bound_utc,
    min_stop_distance,
    prepare_stop,
    run_frozen_hypothesis,
    simulate_candidate,
)
from ml_data.tests.strategy_harness.test_strategy_harness import (
    END25,
    EXEC,
    OPEN,
    PROV,
    STEP,
    SYNTH_TICKS,
    SessionBarStrategy,
    cand,
    day_series,
    fake_series,
    make_spec,
)

UTC = timezone.utc
D = Decimal
DAY = date(2024, 3, 5)
DAY2 = date(2024, 3, 6)
OPEN2 = datetime(2024, 3, 6, 14, 30, tzinfo=UTC)


def vbar(i, o, h, l, c, vol=100, sym="AAPL", start=OPEN) -> HarnessBar:
    t = start + i * STEP
    return HarnessBar(symbol=sym, exchange="XNYS", timeframe="5m", adjustment="raw", start_utc=t, end_utc=t + STEP,
                      open=D(str(o)), high=D(str(h)), low=D(str(l)), close=D(str(c)), volume=D(str(vol)),
                      source_record_id=f"r{i}")


def vseries(overrides=None, n=78, skip=(), sym="AAPL", days=(OPEN,)) -> BarSeries:
    """overrides: {(day_no, i): (o, h, l, c[, vol])}; one or more full sessions of 5m bars."""
    overrides = overrides or {}
    rows = []
    for dn, start in enumerate(days):
        for i in range(n):
            if (dn, i) in skip:
                continue
            rows.append(vbar(i, *overrides.get((dn, i), (100, 100.2, 99.8, 100)), sym=sym, start=start))
    return BarSeries(sym, "XNYS", "5m", "raw", rows, data_end_exclusive_utc=END25, provenance=PROV)


class Scripted:
    """Single-symbol strategy that signals at declared (symbol, day_no, session bar k) with a declared stop."""

    def __init__(self, plan: Dict[tuple, tuple], strategy_id="TEST_SESSION_BAR_LONG", version="1.0.0"):
        self.strategy_id, self.version, self.plan = strategy_id, version, plan

    def on_bar(self, view, spec):
        k = len(view.session_bars()) - 1
        dn = 0 if view.current.session_date == DAY else 1
        p = self.plan.get((view.symbol, dn, k))
        if p is None:
            return None
        direction, stop = p
        return Candidate(view.symbol, view.current.start_utc, direction, D(stop), "scripted")


def run_out(tmp_path, spec, strat, series, name="e"):
    reg = HypothesisRegistry()
    f = freeze_spec(spec, frozen_by="test")
    reg.register(f)
    r = run_frozen_hypothesis(f, strat, series, registry=reg, out_dir=tmp_path / name)
    outs = [json.loads(x) for x in (tmp_path / name / "outcomes.jsonl").read_text().splitlines()]
    return r, outs


def t_at(i, start=OPEN):
    return (start + i * STEP).isoformat()


# ====================================================================== versions
def test_execution_model_and_harness_versions_bumped():
    # version pin updated by execution remediation V2 (execution model V3: F-08 changes the target-gap fill price)
    assert EXECUTION_MODEL_ID == "HARNESS_NEXT_OPEN_STOP_TARGET_TIMEOUT_FLAT_V3"
    assert HARNESS_VERSION == "strategy-harness-1.3.0"
    assert LIFECYCLES == ("CLOSED", "CANCELLED_BEFORE_ENTRY", "ENTRY_UNRESOLVED", "UNRESOLVED_AFTER_ENTRY")


# ====================================================================== F-01 chronological processing
def _shared_state_strategy():
    """Leaks through *class-level* state shared by every deep copy: the strongest single-symbol cheat."""
    class Leaky:
        strategy_id, version = "TEST_SESSION_BAR_LONG", "1.0.0"
        SHARED: Dict[str, object] = {"max_start": None, "violations": [], "aapl_close": None, "msft": []}

        def on_bar(self, view, spec):
            sh = type(self).SHARED
            cur = view.current.start_utc
            if sh["max_start"] is not None and sh["max_start"] > cur:
                sh["violations"].append((view.symbol, cur, sh["max_start"]))
            sh["max_start"] = cur if sh["max_start"] is None else max(sh["max_start"], cur)
            if view.symbol == "AAPL":
                sh["aapl_close"] = view.current.close
            else:
                sh["msft"].append((cur, sh["aapl_close"]))
            return None
    return Leaky


def test_f01_future_aapl_bars_cannot_influence_earlier_msft_decision(tmp_path):
    cut = 40
    msft = vseries(sym="MSFT")
    base = vseries(sym="AAPL")
    changed = vseries({(0, i): (150, 150.2, 149.8, 150) for i in range(cut, 78)}, sym="AAPL")
    logs = []
    for k, aapl in enumerate((base, changed)):
        S = _shared_state_strategy()
        run_out(tmp_path, make_spec(), S(), [aapl, msft], name=f"r{k}")
        assert S.SHARED["violations"] == []          # no strategy call ever followed a later bar
        logs.append(S.SHARED["msft"])
    before = [x for x in logs[0] if x[0] < OPEN + cut * STEP]
    assert before == [x for x in logs[1] if x[0] < OPEN + cut * STEP] and len(before) == cut - 2  # warm-up = 3 bars
    # same-timestamp information (AAPL's bar at T, closed by T+step) is visible to the MSFT decision at T
    assert all(close == D("100") for _, close in before)
    assert [c for t, c in logs[1] if t >= OPEN + cut * STEP][0] == D("150")


def test_f01_reordering_symbols_does_not_change_outputs(tmp_path):
    s = fake_series()
    spec = make_spec(timeout_bars=24, risk=RiskRule(1, "R", 1))
    r1, _ = run_out(tmp_path, spec, SessionBarStrategy(), s, "a")
    r2, _ = run_out(tmp_path, spec, SessionBarStrategy(), list(reversed(s)), "b")
    assert r1["report_sha256"] == r2["report_sha256"]
    for n in ("report.json", "outcomes.jsonl", "manifest.json"):
        assert (tmp_path / "a" / n).read_bytes() == (tmp_path / "b" / n).read_bytes()


class TopMover:
    """Cross-sectional: at session bar 3 go long the symbol with the largest bar body (ties by symbol)."""
    strategy_id, version = "TEST_SESSION_BAR_LONG", "1.0.0"
    LOG: List[tuple] = []

    def __init__(self):
        self.calls = 0

    def on_batch(self, batch, spec):
        self.calls += 1
        for v in batch.latest.values():
            assert v.current.start_utc <= batch.bar_start_utc
        assert set(batch.views) <= set(batch.latest)
        TopMover.LOG.append((batch.bar_start_utc, tuple(batch.views)))
        ranked = sorted(batch.views.values(), key=lambda v: (-(v.current.close - v.current.open), v.symbol))
        top = ranked[0]
        if len(top.session_bars()) - 1 != 3:
            return []
        return [Candidate(top.symbol, batch.bar_start_utc, "LONG", top.current.low - D("0.10"), "top mover")]


def test_f01_same_timestamp_cross_sectional_is_deterministic(tmp_path):
    aapl = vseries({(0, 3): (100, 100.3, 99.9, 100.1)})
    msft = vseries({(0, 3): (100, 100.6, 99.9, 100.5)}, sym="MSFT", skip={(0, 10)})
    assert isinstance(TopMover(), CrossSectionalStrategy) and not isinstance(TopMover(), Strategy)
    proto = TopMover()
    TopMover.LOG = []
    r1, o1 = run_out(tmp_path, make_spec(), proto, [aapl, msft], "a")
    log1 = list(TopMover.LOG)
    TopMover.LOG = []
    r2, o2 = run_out(tmp_path, make_spec(), TopMover(), [msft, aapl], "b")
    assert log1 == TopMover.LOG and r1["report_sha256"] == r2["report_sha256"] and o1 == o2
    assert proto.calls == 0                                   # the prototype is never called; a run-owned copy is
    assert r1["diagnostics"]["strategy_mode"] == "CROSS_SECTIONAL"
    by_t = dict(log1)
    assert by_t[OPEN + 3 * STEP] == ("AAPL", "MSFT")           # the complete batch is offered at once
    assert by_t[OPEN + 10 * STEP] == ("AAPL",)                 # MSFT has no bar at T: not a decision symbol
    assert [o["symbol"] for o in o1] == ["MSFT"]               # cross-sectional choice used the full batch


def test_f01_no_future_access_through_shared_state_or_retained_views(tmp_path):
    seen: Dict[str, object] = {"retained": None, "checks": 0}

    class Retainer:
        strategy_id, version = "TEST_SESSION_BAR_LONG", "1.0.0"

        def on_bar(self, view, spec):
            assert not hasattr(view, "_series") and not hasattr(view, "__dict__")   # no BarSeries reachable
            if seen["retained"] is None:
                seen["retained"] = view
            old = seen["retained"]
            with pytest.raises(LookaheadError):
                old[old.index + 1]
            hidden = old._CausalBarView__bars                    # even private access reaches only visible bars
            assert hidden[-1].start_utc <= view.current.start_utc
            seen["checks"] += 1
            return None
    run_out(tmp_path, make_spec(), Retainer(), fake_series(end=date(2024, 2, 10)), "a")
    assert seen["checks"] > 100


def test_f01_instance_lifecycle_and_state_ownership(tmp_path):
    owners: List[tuple] = []

    class Owned(SessionBarStrategy):
        def __init__(self):
            super().__init__()
            self.calls, self.symbols = 0, set()

        def on_bar(self, view, spec):
            self.calls += 1
            self.symbols.add(view.symbol)
            owners.append((id(self), view.symbol))
            return super().on_bar(view, spec)
    proto = Owned()
    r, _ = run_out(tmp_path, make_spec(), proto, [vseries(), vseries(sym="MSFT")])
    assert proto.calls == 0 and proto.symbols == set()          # prototype untouched
    per_instance: Dict[int, set] = {}
    for i, s in owners:
        per_instance.setdefault(i, set()).add(s)
    assert len(per_instance) == 2 and all(len(v) == 1 for v in per_instance.values())
    assert r["diagnostics"]["strategy_mode"] == "SINGLE_SYMBOL"


def test_f01_ambiguous_uncopyable_and_invalid_batch_strategies_refused(tmp_path):
    class Both(SessionBarStrategy):
        def on_batch(self, batch, spec):
            return []

    class Uncopyable(SessionBarStrategy):
        def __init__(self):
            super().__init__()
            self.lock = threading.Lock()

    class BadSymbol(TopMover):
        def on_batch(self, batch, spec):
            return [Candidate("ZZZZ", batch.bar_start_utc, "LONG", D("1"), "x")]

    class Dup(TopMover):
        def on_batch(self, batch, spec):
            v = next(iter(batch.views.values()))
            c = Candidate(v.symbol, batch.bar_start_utc, "LONG", v.current.low - D("0.10"), "x")
            return [c, c]

    class Stale(TopMover):
        def on_batch(self, batch, spec):
            v = next(iter(batch.views.values()))
            return [Candidate(v.symbol, batch.bar_start_utc - STEP, "LONG", D("1"), "x")]

    class NotSeq(TopMover):
        def on_batch(self, batch, spec):
            return None
    s = [vseries(), vseries(sym="MSFT")]
    for k, strat in enumerate((Both(), Uncopyable(), BadSymbol(), Dup(), Stale(), NotSeq())):
        with pytest.raises(HarnessRunError):
            run_out(tmp_path, make_spec(), strat, s, f"x{k}")


def test_f01_decision_batch_is_read_only(tmp_path):
    class Mutator(TopMover):
        def on_batch(self, batch, spec):
            batch.views["AAPL"] = None   # type: ignore[index]
            return []
    with pytest.raises(TypeError):
        run_out(tmp_path, make_spec(), Mutator(), [vseries(), vseries(sym="MSFT")])
    assert DecisionBatch.__dataclass_params__.frozen  # type: ignore[attr-defined]


# ====================================================================== F-02 slot reservation
CAP1 = RiskRule(1, "R", 1)


def test_f02_two_candidates_one_slot(tmp_path):
    plan = {("AAPL", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 5): ("LONG", "99.5")}
    r, outs = run_out(tmp_path, make_spec(risk=CAP1), Scripted(plan), [vseries(), vseries(sym="MSFT")])
    assert [(o["symbol"], o["lifecycle"]) for o in outs] == [("AAPL", "CLOSED")]
    assert r["accounting"]["rejected_before_simulation"] == {"MAX_CONCURRENT_POSITIONS": 1}
    assert r["diagnostics"]["portfolio_policy"]["tie_break"] == "SYMBOL_ASCENDING"


def test_f02_gap_cancellation_does_not_give_the_slot_to_the_second_candidate(tmp_path):
    plan = {("AAPL", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 5): ("LONG", "99.5")}
    aapl = vseries({(0, 6): (100.2, 100.3, 100.1, 100.2)})          # adverse gap at the next open
    spec = make_spec(risk=CAP1, max_adverse_gap_r=D("0.1"))
    r, outs = run_out(tmp_path, spec, Scripted(plan), [aapl, vseries(sym="MSFT")])
    assert [(o["symbol"], o["reason"], o["lifecycle"]) for o in outs] == [("AAPL", "ADVERSE_ENTRY_GAP", "CANCELLED_BEFORE_ENTRY")]
    assert r["accounting"]["rejected_before_simulation"] == {"MAX_CONCURRENT_POSITIONS": 1}
    assert outs[0]["slot_release_utc"] == t_at(6)                  # released at the entry bar start (decision time)


def test_f02_later_decision_can_use_the_freed_slot(tmp_path):
    plan = {("AAPL", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 6): ("LONG", "99.5")}
    aapl = vseries({(0, 6): (100.2, 100.3, 100.1, 100.2)})
    r, outs = run_out(tmp_path, make_spec(risk=CAP1, max_adverse_gap_r=D("0.1")), Scripted(plan), [aapl, vseries(sym="MSFT")])
    assert [(o["symbol"], o["signal_bar_start_utc"], o["lifecycle"]) for o in outs] == [
        ("AAPL", t_at(5), "CANCELLED_BEFORE_ENTRY"), ("MSFT", t_at(6), "CLOSED")]
    assert r["accounting"]["rejected_before_simulation"] == {"MAX_CONCURRENT_POSITIONS": 1}


def test_f02_deterministic_ordering(tmp_path):
    plan = {("AAPL", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 5): ("LONG", "99.5")}
    aapl = vseries({(0, 6): (100.2, 100.3, 100.1, 100.2)})
    spec = make_spec(risk=CAP1, max_adverse_gap_r=D("0.1"))
    r1, o1 = run_out(tmp_path, spec, Scripted(plan), [aapl, vseries(sym="MSFT")], "a")
    r2, o2 = run_out(tmp_path, spec, Scripted(plan), [vseries(sym="MSFT"), aapl], "b")
    assert o1 == o2 and r1["report_sha256"] == r2["report_sha256"] and o1[0]["symbol"] == "AAPL"


def test_f02_decision_time_rejections_never_reserve(tmp_path):
    # AAPL's stop is on the wrong side at the signal close: refused at decision time, so MSFT legitimately gets the slot
    plan = {("AAPL", 0, 5): ("LONG", "100.5"), ("MSFT", 0, 5): ("LONG", "99.5")}
    r, outs = run_out(tmp_path, make_spec(risk=CAP1), Scripted(plan), [vseries(), vseries(sym="MSFT")])
    assert [o["symbol"] for o in outs] == ["MSFT"]
    assert r["accounting"]["rejected_before_simulation"] == {"STOP_ON_WRONG_SIDE_AT_SIGNAL": 1}


# ====================================================================== F-03 incomplete exposure
def test_f03_incomplete_position_blocks_an_additional_entry_at_the_cap(tmp_path):
    plan = {("AAPL", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 10): ("LONG", "99.5"), ("AAPL", 0, 12): ("LONG", "99.5"),
            ("MSFT", 1, 5): ("LONG", "99.5")}
    aapl = vseries(skip={(0, 8)}, days=(OPEN, OPEN2))              # data gap after entry
    msft = vseries(sym="MSFT", days=(OPEN, OPEN2))
    r, outs = run_out(tmp_path, make_spec(risk=CAP1), Scripted(plan), [aapl, msft])
    a = outs[0]
    assert (a["symbol"], a["status"], a["reason"], a["lifecycle"]) == ("AAPL", "INCOMPLETE", "MISSING_BAR_IN_POSITION", "UNRESOLVED_AFTER_ENTRY")
    assert a["exit_price"] is None and a["gross_r"] is None and a["net_r"] == {}          # nothing invented
    assert a["slot_release_utc"] == datetime(2024, 3, 5, 20, 55, tzinfo=UTC).isoformat()  # latest possible exit
    rej = r["accounting"]["rejected_before_simulation"]
    assert rej == {"MAX_CONCURRENT_POSITIONS": 1, "POSITION_STATE_UNKNOWN": 1}
    assert [(o["symbol"], o["lifecycle"]) for o in outs[1:]] == [("MSFT", "CLOSED")]      # next session: released
    c = r["accounting"]["completeness_all_evaluation"]
    assert (c["initiated_trades"], c["completed_trades"], c["incomplete_trades"]) == (2, 1, 1)
    assert r["diagnostics"]["data_gaps"]["per_symbol"]["AAPL"]["unresolved_outcomes"] == {"MISSING_BAR_IN_POSITION": 1}
    assert r["diagnostics"]["portfolio_policy"]["max_concurrent_reserved_post_hoc"] == 1


def test_f03_entry_unresolved_also_holds_capacity(tmp_path):
    plan = {("AAPL", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 10): ("LONG", "99.5")}
    r, outs = run_out(tmp_path, make_spec(risk=CAP1), Scripted(plan), [vseries(skip={(0, 6)}), vseries(sym="MSFT")])
    assert [(o["symbol"], o["reason"], o["lifecycle"]) for o in outs] == [("AAPL", "MISSING_ENTRY_BAR", "ENTRY_UNRESOLVED")]
    assert r["accounting"]["rejected_before_simulation"] == {"MAX_CONCURRENT_POSITIONS": 1}


def test_f03_states_are_separate_and_consistent():
    s = vseries({(0, 3): (100, 100.1, 98.9, 99.2)})
    assert simulate_candidate(s, 1, cand(s), make_spec()).lifecycle == "CLOSED"
    assert simulate_candidate(s, 1, cand(s, stop="100.5"), make_spec()).lifecycle == "CANCELLED_BEFORE_ENTRY"
    assert simulate_candidate(s, 77, cand(s, i=77), make_spec()).lifecycle == "ENTRY_UNRESOLVED"
    gap = vseries(skip={(0, 4)})
    assert simulate_candidate(gap, 1, cand(gap), make_spec()).lifecycle == "UNRESOLVED_AFTER_ENTRY"
    with pytest.raises(ValueError):   # an unresolved outcome may never carry R or an exit price
        TradeOutcome("INCOMPLETE", "X", "AAPL", "LONG", OPEN, entry_bar_index=1, gross_r=D("1"), lifecycle="UNRESOLVED_AFTER_ENTRY")
    with pytest.raises(ValueError):
        TradeOutcome("TRADE", "STOP", "AAPL", "LONG", OPEN, lifecycle="ENTRY_UNRESOLVED")


def test_f03_latest_exit_bound_respects_flat_and_early_close():
    sb = (datetime(2024, 3, 5, 14, 30, tzinfo=UTC), datetime(2024, 3, 5, 21, 0, tzinfo=UTC))
    assert latest_exit_bound_utc(sb, make_spec(), DAY, STEP) == datetime(2024, 3, 5, 20, 55, tzinfo=UTC)
    from datetime import time as dt_time
    # flat not on a bar boundary (F-07 behaviour): the bound is the end of the first bar ending at/after the flat
    assert latest_exit_bound_utc(sb, make_spec(session_flat_local=dt_time(15, 57)), DAY, STEP) == sb[1]
    early = (datetime(2024, 11, 29, 14, 30, tzinfo=UTC), datetime(2024, 11, 29, 18, 0, tzinfo=UTC))
    assert latest_exit_bound_utc(early, make_spec(), date(2024, 11, 29), STEP) == early[1]


# ====================================================================== F-04 zero volume
def test_f04_zero_volume_entry_bar_is_not_filled():
    s = vseries({(0, 2): (100, 100.2, 99.8, 100, 0)})
    o = simulate_candidate(s, 1, cand(s), make_spec())
    assert (o.status, o.reason, o.lifecycle) == ("EXCLUDED", "NO_VOLUME_AT_ENTRY", "CANCELLED_BEFORE_ENTRY")
    assert o.entry_bar_index is None and o.entry_utc is None and o.gross_r is None


def test_f04_zero_volume_stop_bar_is_not_an_exit():
    s = vseries({(0, 3): (100, 100.1, 98.9, 99.2, 0)})
    o = simulate_candidate(s, 1, cand(s), make_spec())
    assert (o.status, o.reason, o.lifecycle) == ("INCOMPLETE", "EXIT_CONDITION_ON_ZERO_VOLUME_BAR", "UNRESOLVED_AFTER_ENTRY")
    assert o.exit_price is None and o.gross_r is None and o.net_r == () and o.entry_bar_index == 2


def test_f04_zero_volume_target_bar_is_not_an_exit():
    s = vseries({(0, 3): (100, 102.5, 99.9, 102, 0)})
    o = simulate_candidate(s, 1, cand(s), make_spec(target_r=D("2")))
    assert (o.status, o.reason) == ("INCOMPLETE", "EXIT_CONDITION_ON_ZERO_VOLUME_BAR") and o.exit_price is None


def test_f04_zero_volume_timeout_and_flat_bars_are_not_exits():
    s = vseries({(0, 3): (100, 100.4, 99.9, 100.3, 0)})
    assert simulate_candidate(s, 1, cand(s), make_spec(timeout_bars=2)).reason == "EXIT_CONDITION_ON_ZERO_VOLUME_BAR"
    s2 = vseries({(0, 76): (100, 100.6, 99.9, 100.5, 0)})
    assert simulate_candidate(s2, 1, cand(s2), make_spec()).reason == "EXIT_CONDITION_ON_ZERO_VOLUME_BAR"


def test_f04_zero_volume_bar_without_exit_condition_keeps_the_position():
    s = vseries({(0, 3): (100, 100.1, 99.9, 100, 0), (0, 4): (100, 100.1, 98.9, 99.2)})
    o = simulate_candidate(s, 1, cand(s), make_spec())
    assert (o.status, o.reason, o.exit_bar_index, o.gross_r) == ("TRADE", "STOP", 4, D("-1"))


def test_f04_missing_or_invalid_volume_is_not_liquidity():
    for bad in (None, 100, 1.0, D("NaN"), D("Infinity"), D("-1")):
        with pytest.raises(HarnessDataError):
            HarnessBar("AAPL", "XNYS", "5m", "raw", OPEN, OPEN + STEP, D(100), D(100), D(100), D(100), bad, "x")  # type: ignore[arg-type]


def test_f04_zero_volume_cancellation_reconciles_with_f02_and_f03(tmp_path):
    plan = {("AAPL", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 5): ("LONG", "99.5"), ("MSFT", 0, 10): ("LONG", "99.5"),
            ("AAPL", 0, 20): ("LONG", "99.5"), ("MSFT", 0, 25): ("LONG", "99.5")}
    aapl = vseries({(0, 6): (100, 100.2, 99.8, 100, 0), (0, 22): (100, 100.1, 99.4, 99.5, 0)})
    r, outs = run_out(tmp_path, make_spec(risk=CAP1), Scripted(plan), [aapl, vseries(sym="MSFT")])
    got = [(o["symbol"], o["reason"], o["lifecycle"]) for o in outs]
    assert got == [("AAPL", "NO_VOLUME_AT_ENTRY", "CANCELLED_BEFORE_ENTRY"),          # same-batch MSFT not admitted
                   ("MSFT", "SESSION_FLAT", "CLOSED")]                                   # later MSFT (k=10) admitted
    rej = r["accounting"]["rejected_before_simulation"]
    assert rej == {"MAX_CONCURRENT_POSITIONS": 2, "POSITION_OPEN": 1}
    assert r["accounting"]["excluded_by_execution_model"] == {"NO_VOLUME_AT_ENTRY": 1}


# ====================================================================== F-05 incomplete accounting and acceptance
RULE = replace(make_spec().acceptance, max_incomplete_outcome_rate=D("0.10"))


def _closed(k: int, net: str) -> TradeOutcome:
    t = datetime(2024, 3, 1, 15, tzinfo=UTC) + timedelta(days=k)
    return TradeOutcome("TRADE", "TARGET", "AAPL" if k % 2 else "MSFT", "LONG", t, entry_bar_index=1, exit_bar_index=2,
                        entry_utc=t, exit_utc=t + STEP, entry_price=D(100), exit_price=D(101), stop_price=D(99),
                        initial_risk=D(1), bars_held=1, gross_r=D(net) + D("0.04"),
                        net_r=(("P1", D(net)), ("P2", D(net) - D("0.1"))), cost_r=(("P1", D("0.04")), ("P2", D("0.14"))),
                        fold_id=f"fold-{k // 10:02d}", lifecycle="CLOSED")


def _unresolved(k: int, after_entry=True) -> TradeOutcome:
    t = datetime(2024, 3, 1, 15, tzinfo=UTC) + timedelta(days=k)
    kw = dict(entry_bar_index=1, entry_utc=t, entry_price=D(100), stop_price=D(99), initial_risk=D(1)) if after_entry else {}
    return TradeOutcome("INCOMPLETE", "MISSING_BAR_IN_POSITION" if after_entry else "MISSING_ENTRY_BAR", "AAPL", "LONG", t,
                        lifecycle="UNRESOLVED_AFTER_ENTRY" if after_entry else "ENTRY_UNRESOLVED", fold_id="fold-00", **kw)


def _cancelled(k: int) -> TradeOutcome:
    t = datetime(2024, 3, 1, 15, tzinfo=UTC) + timedelta(days=k)
    return TradeOutcome("EXCLUDED", "ADVERSE_ENTRY_GAP", "AAPL", "LONG", t, lifecycle="CANCELLED_BEFORE_ENTRY")


TRADES = [_closed(k, "0.5" if k % 2 else "0.7") for k in range(40)]
FOLD = lambda t: int(t.fold_id.split("-")[1])  # noqa: E731


def _eval(outcomes, rule=RULE, miss=D("0"), limit=D("0.05")):
    comp = completeness_record(outcomes, data_missing_fraction=miss, data_missing_limit=limit)
    return evaluate([o for o in outcomes if o.lifecycle == "CLOSED"], FOLD, 4, rule, completeness=comp)


def test_f05_increasing_incomplete_outcomes_fail_acceptance_despite_positive_completed_trades():
    assert _eval(TRADES)["verdict"] == "ACCEPTED"
    verdicts = []
    for n in (0, 2, 4, 5, 8, 20):
        r = _eval(TRADES + [_unresolved(k) for k in range(n)])
        verdicts.append((n, r["verdict"], r["completeness"]["incomplete_outcome_rate"]))
        assert D(r["statistics"]["primary"]["by_day"]["mean"]) > D("0.5")    # completed trades stay positive
    assert [v for _, v, _ in verdicts] == ["ACCEPTED", "ACCEPTED", "ACCEPTED", "INSUFFICIENT_EVIDENCE",
                                           "INSUFFICIENT_EVIDENCE", "INSUFFICIENT_EVIDENCE"]
    assert verdicts[3][2] == str((D(5) / D(45)).quantize(D("0.00000001")))   # 0.111... > 0.10
    r = _eval(TRADES + [_unresolved(k) for k in range(8)])
    assert r["data_sufficient_for_conclusion"] is False
    assert {c["name"]: c["pass"] for c in r["criteria"]}["incomplete_outcome_rate_within_frozen_limit"] is False


def test_f05_entry_unresolved_counts_in_the_outcome_rate():
    r = _eval(TRADES + [_unresolved(k, after_entry=False) for k in range(5)])
    assert r["verdict"] == "INSUFFICIENT_EVIDENCE" and r["completeness"]["incomplete_trade_rate"] == "0E-8"


def test_f05_zero_initiated_trades():
    r = _eval([])
    assert r["verdict"] == "INSUFFICIENT_EVIDENCE" and r["fail_closed_reasons"] == []
    c = r["completeness"]
    assert c["initiated_trades"] == 0 and c["incomplete_trade_rate"] is None and c["incomplete_outcome_rate"] is None
    r2 = _eval([_cancelled(k) for k in range(5)])
    assert r2["verdict"] == "INSUFFICIENT_EVIDENCE" and r2["completeness"]["cancelled_before_entry"] == 5
    assert r2["completeness"]["incomplete_outcome_rate"] is None


def test_f05_all_trades_incomplete():
    r = _eval([_unresolved(k) for k in range(40)])
    c = r["completeness"]
    assert r["verdict"] == "INSUFFICIENT_EVIDENCE" and c["completed_trades"] == 0 and c["incomplete_trades"] == 40
    assert D(c["incomplete_trade_rate"]) == 1 and D(c["incomplete_outcome_rate"]) == 1
    assert r["statistics"]["primary"]["by_day"]["mean"] is None              # no R invented


def test_f05_mixed_outcomes():
    mixed = TRADES + [_unresolved(0), _unresolved(1), _unresolved(2, after_entry=False)] + [_cancelled(k) for k in range(3)]
    r = _eval(mixed)
    c = r["completeness"]
    assert (c["reserved_outcomes"], c["initiated_trades"], c["completed_trades"], c["incomplete_trades"],
            c["entry_unresolved"], c["cancelled_before_entry"]) == (46, 42, 40, 2, 1, 3)
    assert D(c["incomplete_trade_rate"]) == (D(2) / D(42)).quantize(D("0.00000001"))
    assert D(c["incomplete_outcome_rate"]) == (D(3) / D(43)).quantize(D("0.00000001"))
    assert r["verdict"] == "ACCEPTED"


def test_f05_missing_threshold_or_record_fails_closed():
    no_limit = replace(RULE, max_incomplete_outcome_rate=None)
    r = _eval(TRADES, rule=no_limit)
    assert r["verdict"] == "REJECTED" and r["fail_closed_reasons"] == ["MAX_INCOMPLETE_OUTCOME_RATE_NOT_DECLARED_IN_FROZEN_SPEC"]
    r2 = evaluate(TRADES, FOLD, 4, RULE)
    assert r2["verdict"] == "REJECTED" and r2["fail_closed_reasons"] == ["COMPLETENESS_RECORD_NOT_SUPPLIED"]
    for bad in (D("-0.01"), D("1.01"), 0.1, D("NaN"), True):
        with pytest.raises(SpecValidationError):
            freeze_spec(make_spec(acceptance=replace(RULE, max_incomplete_outcome_rate=bad)), frozen_by="test")
    for ok in (D("0"), D("1"), D("0.10")):
        freeze_spec(make_spec(acceptance=replace(RULE, max_incomplete_outcome_rate=ok)), frozen_by="test")


def test_f05_data_completeness_outside_limit_blocks_acceptance():
    r = _eval(TRADES, miss=D("0.06"), limit=D("0.05"))
    assert r["verdict"] == "INSUFFICIENT_EVIDENCE" and r["data_sufficient_for_conclusion"] is False


def test_f05_run_reports_completeness_and_fails_closed_without_threshold(tmp_path):
    s = fake_series()
    # V2 remediation R1-02 / OD-2: the threshold is now mandatory at freeze, so a spec without it fails closed one
    # step earlier (it cannot be frozen, hence cannot run). The acceptance-level fail-closed reason for an undeclared
    # threshold is still covered by test_f05_missing_threshold_or_record_fails_closed (defence in depth).
    with pytest.raises(SpecValidationError, match="max_incomplete_outcome_rate"):
        freeze_spec(make_spec(timeout_bars=12, acceptance=replace(RULE, max_incomplete_outcome_rate=None)), frozen_by="test")
    r, _ = run_out(tmp_path, make_spec(timeout_bars=12), SessionBarStrategy(), s, "a")
    a = r["accounting"]
    for key in ("completeness_all_evaluation", "completeness_oos_test_windows"):
        c = a[key]
        assert c["initiated_trades"] == c["completed_trades"] + c["incomplete_trades"]
    assert a["completeness_all_evaluation"]["completed_trades"] == a["executed_trades"]
    assert sum(a["lifecycle"].values()) == a["accepted_for_simulation"]
    assert "data_gaps" in r["diagnostics"] and "incomplete_by_fold" in r["diagnostics"]
    spec2 = make_spec(timeout_bars=12, version="2", acceptance=RULE)
    r2, _ = run_out(tmp_path, spec2, SessionBarStrategy(version="2"), s, "b")
    assert r2["acceptance"]["fail_closed_reasons"] == [] and r2["acceptance"]["max_incomplete_outcome_rate"] == "0.10"


# ====================================================================== F-06 stop and tick validation
def _exec(**kw) -> ExecutionConstraints:
    return replace(EXEC, **kw)


def test_f06_minimum_stop_distance_below_equal_above():
    spec = make_spec(execution=_exec(min_stop_distance_ticks=5))
    s = vseries()
    sig, bounds = s.bars[5], s.session_bounds(DAY)
    for stop, want in (("99.97", "STOP_DISTANCE_BELOW_MINIMUM_AT_SIGNAL"), ("99.95", None), ("99.90", None)):
        c = Candidate("AAPL", sig.start_utc, "LONG", D(stop), "t")
        assert decision_time_check(sig, c, spec, bounds)[0] == want
    short = Candidate("AAPL", sig.start_utc, "SHORT", D("100.04"), "t")
    assert decision_time_check(sig, short, spec, bounds)[0] == "STOP_DISTANCE_BELOW_MINIMUM_AT_SIGNAL"
    price_min = make_spec(execution=_exec(min_stop_distance_price=D("0.10")))
    assert decision_time_check(sig, Candidate("AAPL", sig.start_utc, "LONG", D("99.95"), "t"), price_min, bounds)[0] == \
        "STOP_DISTANCE_BELOW_MINIMUM_AT_SIGNAL"
    assert min_stop_distance("AAPL", DAY, D("100"), price_min) == D("0.10")
    assert min_stop_distance("AAPL", DAY, D("100"), spec) == D("0.05")


def test_f06_stop_distance_below_one_tick():
    s = vseries()
    sig, bounds = s.bars[5], s.session_bounds(DAY)
    sub_tick = Candidate("AAPL", sig.start_utc, "LONG", D("99.995"), "t")
    assert decision_time_check(sig, sub_tick, make_spec(), bounds)[0] == "STOP_NOT_ON_TICK"
    reason, stop = decision_time_check(sig, sub_tick, make_spec(execution=_exec(stop_rounding="ROUND_AWAY_FROM_ENTRY")), bounds)
    assert reason is None and stop == D("99.99")           # rounded away from the entry: risk = exactly one tick


def test_f06_minimum_distance_rechecked_at_the_fill():
    spec = make_spec(execution=_exec(min_stop_distance_ticks=5))
    s = vseries({(0, 6): (99.93, 100, 99.92, 99.95)})
    c = Candidate("AAPL", s.bars[5].start_utc, "LONG", D("99.90"), "t")
    assert decision_time_check(s.bars[5], c, spec, s.session_bounds(DAY))[0] is None
    o = simulate_candidate(s, 5, c, spec)
    assert (o.status, o.reason) == ("EXCLUDED", "STOP_DISTANCE_BELOW_MINIMUM_AT_ENTRY")


def test_f06_missing_tick_metadata_fails_closed(tmp_path):
    only_msft = TickSizeSchedule("T", "1", "test", (TickSizeRule(("MSFT",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.01")),)),))
    spec = make_spec(execution=_exec(tick_schedule=only_msft))
    assert prepare_stop("AAPL", DAY, "LONG", D("99"), spec) == ("TICK_SIZE_UNKNOWN", None)
    assert prepare_stop("MSFT", DAY, "LONG", D("99"), spec) == (None, D("99"))
    s = vseries()
    o = simulate_candidate(s, 1, cand(s), spec)
    assert (o.status, o.reason) == ("EXCLUDED", "TICK_SIZE_UNKNOWN")
    with pytest.raises(HarnessDataError):   # the run refuses series whose sessions the schedule does not cover
        run_out(tmp_path, spec, SessionBarStrategy(), [s], "a")
    late = TickSizeSchedule("T", "1", "test", (TickSizeRule(("*",), date(2025, 1, 1), None, (TickBand(D("0"), D("0.01")),)),))
    with pytest.raises(HarnessDataError):
        run_out(tmp_path, make_spec(execution=_exec(tick_schedule=late)), SessionBarStrategy(), [s], "b")
    above_one = TickSizeSchedule("T", "1", "test", (TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("1"), D("0.01")),)),))
    assert prepare_stop("AAPL", DAY, "LONG", D("0.5"), make_spec(execution=_exec(tick_schedule=above_one)))[0] == "TICK_SIZE_UNKNOWN"
    with pytest.raises(TypeError):
        ExecutionConstraints(min_stop_distance_ticks=1)  # type: ignore[call-arg]


def test_f06_wrong_increment_rejected():
    spec = make_spec()
    assert prepare_stop("AAPL", DAY, "LONG", D("99.993"), spec) == ("STOP_NOT_ON_TICK", None)
    assert prepare_stop("AAPL", DAY, "LONG", D("0.50005"), spec) == ("STOP_NOT_ON_TICK", None)   # sub-dollar tick 0.0001
    assert prepare_stop("AAPL", DAY, "LONG", D("0.5001"), spec) == (None, D("0.5001"))
    assert prepare_stop("AAPL", DAY, "LONG", D("99.990"), spec) == (None, D("99.990"))           # trailing zero is on tick


def test_f06_long_and_short_rounding_is_away_from_entry():
    spec = make_spec(execution=_exec(stop_rounding="ROUND_AWAY_FROM_ENTRY"))
    assert prepare_stop("AAPL", DAY, "LONG", D("99.237"), spec) == (None, D("99.23"))
    assert prepare_stop("AAPL", DAY, "SHORT", D("100.763"), spec) == (None, D("100.77"))
    assert prepare_stop("AAPL", DAY, "LONG", D("1.004"), spec) == (None, D("1.00"))
    assert prepare_stop("AAPL", DAY, "SHORT", D("0.999951"), spec) == (None, D("1.0000"))       # crosses into the 0.01 band
    assert prepare_stop("AAPL", DAY, "LONG", D("0.00005"), spec) == ("STOP_INVALID_AFTER_ROUNDING", None)
    s = vseries({(0, 3): (100, 101.2, 99.9, 101)})
    o = simulate_candidate(s, 1, cand(s, stop="99.33"), make_spec(target_r=D("1.5")))
    assert o.target_price == D("101.01") and o.initial_risk == D("0.67")        # 101.005 rounded away from the entry
    s2 = vseries({(0, 3): (100, 100.1, 98.9, 99)})
    o2 = simulate_candidate(s2, 1, cand(s2, direction="SHORT", stop="100.67"), make_spec(target_r=D("1.5")))
    assert o2.target_price == D("98.99")


def test_f06_zero_negative_and_tiny_risk_denominators():
    s = vseries()
    sig, bounds = s.bars[5], s.session_bounds(DAY)
    for stop in ("100", "100.01"):   # zero and negative distance at the signal close
        assert decision_time_check(sig, Candidate("AAPL", sig.start_utc, "LONG", D(stop), "t"), make_spec(), bounds)[0] == \
            "STOP_ON_WRONG_SIDE_AT_SIGNAL"
    eq = vseries({(0, 2): (99, 100, 99, 100)})          # entry open == stop: zero risk at the fill
    assert simulate_candidate(eq, 1, cand(eq, stop="99"), make_spec()).reason == "STOP_ON_WRONG_SIDE_AT_ENTRY"
    tiny = Candidate("AAPL", s.bars[1].start_utc, "LONG", D("99.9999"), "t")   # review probe E14: sub-tick risk
    assert simulate_candidate(s, 1, tiny, make_spec()).reason == "STOP_NOT_ON_TICK"
    o = simulate_candidate(s, 1, tiny, make_spec(execution=_exec(stop_rounding="ROUND_AWAY_FROM_ENTRY")))
    assert o.initial_risk == D("0.01") and o.initial_risk > 0 and o.gross_r.is_finite()  # type: ignore[union-attr]
    assert all(v.is_finite() for _, v in o.net_r)


def test_f06_decimal_reproducibility():
    spec = make_spec(execution=_exec(stop_rounding="ROUND_AWAY_FROM_ENTRY"))
    a = [prepare_stop("AAPL", DAY, "LONG", D(x), spec)[1] for x in ("99.237", "99.2370", "99.23700")]
    assert len({str(x) for x in a}) == 1 and a[0] == D("99.23")
    assert make_spec().sha256 == make_spec().sha256 == copy.deepcopy(make_spec()).sha256
    assert make_spec(execution=_exec(min_stop_distance_ticks=2)).sha256 != make_spec().sha256
    assert "execution" in make_spec().canonical_dict() and make_spec().canonical_dict()["execution"]["min_stop_distance_ticks"] == 1


@pytest.mark.parametrize("bad", [
    dict(min_stop_distance_ticks=0), dict(min_stop_distance_ticks=True), dict(min_stop_distance_ticks=1.5),
    dict(min_stop_distance_price=D("0")), dict(min_stop_distance_price=0.1), dict(stop_rounding="NEAREST"),
    dict(zero_volume_policy="FILL_AT_STALE_PRICE"), dict(unresolved_exposure_release="NEVER"),
    dict(tick_schedule=TickSizeSchedule("T", "1", "s", ())),
    dict(tick_schedule=TickSizeSchedule("T", "1", "", SYNTH_TICKS.rules)),
    dict(tick_schedule=TickSizeSchedule("T", "1", "s", (TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("0"), D("0")),)),))),
    dict(tick_schedule=TickSizeSchedule("T", "1", "s", (TickSizeRule(("*",), date(2016, 1, 1), None,
                                                                     (TickBand(D("1"), D("0.01")), TickBand(D("0"), D("0.0001")))),))),
    dict(tick_schedule=TickSizeSchedule("T", "1", "s", (TickSizeRule(("*", "AAPL"), date(2016, 1, 1), None, (TickBand(D("0"), D("0.01")),)),))),
    dict(tick_schedule=TickSizeSchedule("T", "1", "s", (TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.01")),)),
                                                        TickSizeRule(("*",), date(2020, 1, 1), None, (TickBand(D("0"), D("0.05")),))))),
])
def test_f06_execution_constraints_validated(bad):
    with pytest.raises(SpecValidationError):
        freeze_spec(make_spec(execution=_exec(**bad)), frozen_by="test")


def test_f06_execution_constraints_required():
    with pytest.raises(SpecValidationError):
        make_spec(execution=None).validate()


def test_f06_symbol_rule_overrides_wildcard_and_dated_rules():
    sched = TickSizeSchedule("T", "1", "s", (
        TickSizeRule(("*",), date(2016, 1, 1), None, (TickBand(D("0"), D("0.01")),)),
        TickSizeRule(("AAPL",), date(2024, 1, 1), date(2024, 6, 30), (TickBand(D("0"), D("0.05")),)),
    ))
    sched.validate()
    assert sched.tick_for("AAPL", DAY, D("100")) == D("0.05")
    assert sched.tick_for("AAPL", date(2024, 7, 1), D("100")) == D("0.01")
    assert sched.tick_for("MSFT", DAY, D("100")) == D("0.01")
    assert sched.tick_for("MSFT", DAY, D("0")) is None and sched.tick_for("MSFT", date(2015, 1, 2), D("1")) is None
