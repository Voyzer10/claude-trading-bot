"""Regression tests for the cycle-2 independent review findings R2-01 .. R2-03 (execution remediation V2).
Synthetic in-memory bars only; no network, no stored data."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import date, timezone
from decimal import Decimal
from types import MappingProxyType
from zoneinfo import ZoneInfo

import pytest

from ml_data.strategy_harness import (
    CausalBarView,
    HarnessRunError,
    SpecValidationError,
    TickBand,
    TickSizeRule,
    TickSizeSchedule,
    freeze_spec,
)
from ml_data.strategy_harness.run import finish_record
from ml_data.tests.strategy_harness.test_execution_remediation import CAP1, DAY, OPEN, OPEN2, Scripted, run_out, vseries
from ml_data.tests.strategy_harness.test_execution_remediation_v2_review1 import Unsorted
from ml_data.tests.strategy_harness.test_strategy_harness import make_spec

D = Decimal
NY = ZoneInfo("America/New_York")
PLAN = {("AAPL", 0, 5): ("LONG", "99.5")}


class Retimed(Scripted):
    """Scripted, but re-expresses each candidate's signal time with another tzinfo (same instant) or none."""

    def __init__(self, plan, tz, **kw):
        super().__init__(plan, **kw)
        self.tz = tz

    def on_bar(self, view, spec):
        c = super().on_bar(view, spec)
        if c is None:
            return None
        t = c.signal_bar_start_utc
        return replace(c, signal_bar_start_utc=t.replace(tzinfo=None) if self.tz is None else t.astimezone(self.tz))


# ====================================================================== R2-01 candidate signal time must be UTC
@pytest.mark.parametrize("tz", [NY, None], ids=["new_york_same_instant", "naive"])
def test_r2_01_non_utc_candidate_time_is_refused_explicitly(tmp_path, tz):
    with pytest.raises(HarnessRunError, match=r"in UTC \(R2-01\)"):
        run_out(tmp_path, make_spec(), Retimed(PLAN, tz), [vseries()])


def test_r2_01_cross_sectional_non_utc_candidate_time_is_refused(tmp_path):
    class NYUnsorted(Unsorted):
        def on_batch(self, batch, spec):
            return [replace(c, signal_bar_start_utc=c.signal_bar_start_utc.astimezone(NY)) for c in super().on_batch(batch, spec)]
    with pytest.raises(HarnessRunError, match=r"in UTC \(R2-01\)"):
        run_out(tmp_path, make_spec(risk=CAP1), NYUnsorted(), [vseries(), vseries(sym="MSFT")])


def test_r2_01_record_outcome_and_cid_share_the_canonical_decision_bar_time(tmp_path):
    spec = make_spec()
    runs = [run_out(tmp_path, spec, s_, [vseries()], n)
            for n, s_ in (("utc", Scripted(PLAN)), ("zoneinfo_utc", Retimed(PLAN, ZoneInfo("UTC"))))]
    (r1, o1), (r2, o2) = runs
    assert r1["report_sha256"] == r2["report_sha256"] and o1 == o2           # UTC spelled two ways: identical run
    rec, out = r1["candidate_decisions"][0], o1[0]
    t = (OPEN + 5 * (vseries().bars[1].start_utc - vseries().bars[0].start_utc)).isoformat()
    assert rec["signal_bar_start_utc"] == out["signal_bar_start_utc"] == t == "2024-03-05T14:55:00+00:00"
    sha = freeze_spec(spec, frozen_by="test").sha256
    want = "cand-" + hashlib.sha256(json.dumps([sha, "AAPL", t], sort_keys=True, separators=(",", ":"),
                                               ensure_ascii=True).encode()).hexdigest()[:24]
    assert rec["candidate_id"] == out["candidate_id"] == want


# ====================================================================== R2-02 guard boundary and finish-once
@pytest.mark.parametrize("start, ok", [(date(2016, 1, 1), False), (date(2027, 11, 1), True)])
def test_r2_02_sub_penny_band_whose_upper_bound_is_between_one_and_two_dollars(start, ok):
    bands = (TickBand(D("0"), D("0.0001")), TickBand(D("0.5"), D("0.005")), TickBand(D("1.5"), D("0.01")))
    sched = TickSizeSchedule("B", "1", "t", (TickSizeRule(("*",), start, None, bands),))
    if ok:
        sched.validate()
    else:
        with pytest.raises(SpecValidationError, match="sub-penny"):
            sched.validate()


def test_r2_02_a_decision_record_is_finished_exactly_once():
    final = {}
    rec = {"candidate_id": "cand-x", "capacity_at_decision": {"active_reservations": 1, "cap": 1}}
    finish_record(final, rec, "REJECTED_BEFORE_SIMULATION", "MAX_CONCURRENT_POSITIONS")
    frozen = final["cand-x"]
    assert isinstance(frozen, MappingProxyType) and frozen["terminal_state"] == "REJECTED_BEFORE_SIMULATION"
    assert frozen["reason_text"] == "portfolio position cap reached at decision time"
    with pytest.raises(HarnessRunError, match="already has a terminal state"):
        finish_record(final, rec, "CLOSED", "TARGET")
    assert final["cand-x"] is frozen and frozen["terminal_state"] == "REJECTED_BEFORE_SIMULATION"
    with pytest.raises(HarnessRunError, match="unknown terminal state"):
        finish_record({}, {"candidate_id": "cand-y"}, "SOMETHING", "X")


# ====================================================================== R2-03 view sees only its own session's bounds
def _table(view):
    return view._CausalBarView__sessions.__closure__[0].cell_contents


def test_r2_03_view_session_table_holds_only_the_decision_session(tmp_path):
    seen = []

    class Grab(Scripted):
        def on_bar(self, view, spec):
            seen.append((view.current.session_date, view))
            return None
    two = vseries(days=(OPEN, OPEN2))
    run_out(tmp_path, make_spec(), Grab({}), [two])
    for sd, v in (seen[0], seen[-1]):
        t = _table(v)
        assert isinstance(t, MappingProxyType) and set(t) == {sd}
        assert v.session_open_utc() == two.session_bounds(sd)[0]
    day1_view = seen[0][1]
    assert seen[0][0] == DAY and two.bars[-1].session_date not in _table(day1_view)   # later session not revealed
    pub = CausalBarView(two, 3)
    assert set(_table(pub)) == {DAY}
    with pytest.raises(KeyError):
        pub._CausalBarView__sessions(two.bars[-1].session_date)
