"""Offline tests for the B4 strategy research harness (synthetic in-memory bars only)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from typing import Optional

import pytest

from ml_data.providers import BarsRequest
from ml_data.providers.fake import FakeBarsProvider
from ml_data.strategy_harness import (
    CLOSED_HYPOTHESES,
    EXECUTION_MODEL_ID,
    AcceptanceRule,
    BarSeries,
    Candidate,
    CandidateError,
    CausalBarView,
    CostAssumption,
    CostClassification,
    DataRequirements,
    EntryRule,
    ExitRule,
    HarnessBar,
    HarnessDataError,
    HarnessRunError,
    HoldoutDataError,
    HypothesisRegistry,
    LookaheadError,
    RegistryError,
    RiskRule,
    SessionRule,
    SizingRule,
    SpecValidationError,
    SplitPlan,
    StopRule,
    StrategySpec,
    clustered_ci,
    freeze_spec,
    plan_folds,
    run_frozen_hypothesis,
    simulate_candidate,
)

UTC = timezone.utc
D = Decimal
DAY = date(2024, 3, 5)                       # Tuesday, EST: regular session 14:30-21:00 UTC
OPEN = datetime(2024, 3, 5, 14, 30, tzinfo=UTC)
STEP = timedelta(minutes=5)
EVAL_END = date(2024, 12, 31)


def make_spec(**kw) -> StrategySpec:
    exit_kw = {k: kw.pop(k) for k in ("target_r", "timeout_bars", "session_flat_local") if k in kw}
    entry_kw = {k: kw.pop(k) for k in ("max_adverse_gap_r", "exclude_first_bar_of_session") if k in kw}
    base = dict(
        strategy_id="TEST_SESSION_BAR_LONG", version="1.0.0", hypothesis="synthetic test hypothesis",
        entry=EntryRule(order_type="NEXT_BAR_OPEN", signal_definition="session bar k closes", max_adverse_gap_r=None,
                        exclude_first_bar_of_session=False),
        stop=StopRule(definition="signal bar low minus 0.10", trigger="CANDLE_TOUCH", gap_fill="GAP_AWARE_OPEN"),
        exit=ExitRule(target_r=None, timeout_bars=None, session_flat_local=dt_time(15, 55), same_bar_stop_and_target="STOP_FIRST"),
        risk=RiskRule(max_open_positions_per_symbol=1, risk_unit="R"),
        sizing=SizingRule(method="FIXED_FRACTIONAL_R", risk_per_trade_fraction=D("0.0025")),
        session=SessionRule(exchanges=("XNYS",), regular_session_only=True),
        costs=(CostAssumption("P1", D("2"), D("0"), CostClassification.SYNTHETIC_PARAMETER, "owner-approved 2bps/side"),
               CostAssumption("P2", D("5"), D("2"), CostClassification.SYNTHETIC_PARAMETER, "stress")),
        data=DataRequirements(timeframe="5m", adjustment="raw", min_history_bars=3),
        splits=SplitPlan(evaluation_start=date(2024, 2, 1), evaluation_end=EVAL_END, train_days=20, val_days=10,
                         test_days=30, step_days=30, embargo_days=1),
        acceptance=AcceptanceRule(primary_cost_profile="P1", stress_cost_profile="P2", min_trades=30,
                                  min_mean_net_r_primary=D("0.05"), min_mean_net_r_stress=D("0"),
                                  require_day_ci_lo_positive=True, require_symbol_ci_lo_positive=False, ci_z=D("1.96"),
                                  fold_min_trades=5, fold_min_eligible=2, fold_positive_numerator=2, fold_positive_denominator=3),
        execution_model_id=EXECUTION_MODEL_ID,
        parameters=(("session_bar_index", "3"),),
    )
    base.update(kw)
    spec = StrategySpec(**base)
    if exit_kw:
        spec = replace(spec, exit=replace(spec.exit, **exit_kw))
    if entry_kw:
        spec = replace(spec, entry=replace(spec.entry, **entry_kw))
    return spec


def bar(i: int, o, h, l, c, sym="AAPL", start=OPEN) -> HarnessBar:
    t = start + i * STEP
    return HarnessBar(symbol=sym, exchange="XNYS", timeframe="5m", adjustment="raw", start_utc=t, end_utc=t + STEP,
                      open=D(str(o)), high=D(str(h)), low=D(str(l)), close=D(str(c)), volume=D(100), source_record_id=f"t{i}")


def day_series(overrides=None, n=78, skip=(), sym="AAPL") -> BarSeries:
    overrides = overrides or {}
    rows = [bar(i, *overrides.get(i, (100, 100.2, 99.8, 100)), sym=sym) for i in range(n) if i not in skip]
    return BarSeries(sym, "XNYS", "5m", "raw", rows, data_end_exclusive_utc=datetime(2025, 1, 1, tzinfo=UTC))


def cand(series, i=1, direction="LONG", stop="99"):
    return Candidate(symbol=series.symbol, signal_bar_start_utc=series.bars[i].start_utc, direction=direction,
                     stop_price=D(stop), reason="test")


# ------------------------------------------------------------------ spec
def test_spec_validates_and_hash_is_stable():
    s = make_spec()
    f = freeze_spec(s, frozen_by="test")
    assert f.sha256 == make_spec().sha256 and len(f.sha256) == 64
    assert make_spec(version="1.0.1").sha256 != f.sha256
    f.verify()
    assert s.param("session_bar_index") == "3"
    with pytest.raises(SpecValidationError):
        s.param("undeclared")


@pytest.mark.parametrize("mut", [
    dict(entry=EntryRule("LIMIT", "x", None, False)),
    dict(stop=StopRule("x", "CLOSE_BELOW", "GAP_AWARE_OPEN")),
    dict(risk=RiskRule(2, "R")),
    dict(sizing=SizingRule("FIXED_FRACTIONAL_R", D("0.10"))),
    dict(session=SessionRule(("XLON",), True)),
    dict(session=SessionRule(("XNYS",), False)),
    dict(costs=()),
    dict(execution_model_id="SOMETHING_ELSE"),
    dict(data=DataRequirements("1d", "raw", 3)),
    dict(hypothesis=""),
    dict(parameters=(("a", "1"), ("a", "2"))),
    dict(splits=SplitPlan(date(2024, 1, 1), date(2026, 3, 1), 20, 10, 30, 30, 1)),
    dict(acceptance=AcceptanceRule("P9", "P2", 30, D("0"), D("0"), True, False, D("1.96"), 5, 2, 2, 3)),
    dict(strategy_id="H5_CONTINUATION_BOS"),
])
def test_spec_rejects_missing_or_unsupported_assumptions(mut):
    with pytest.raises(SpecValidationError):
        make_spec(**mut).validate()


def test_spec_rejects_float_parameters_and_same_bar_policy():
    with pytest.raises(SpecValidationError):
        make_spec(target_r=1.5).validate()  # float, not Decimal
    with pytest.raises(SpecValidationError):
        make_spec(exit=ExitRule(None, None, dt_time(15, 55), "TARGET_FIRST")).validate()


def test_frozen_spec_detects_change():
    f = freeze_spec(make_spec(), frozen_by="test")
    tampered = replace(f, spec=make_spec(target_r=D("3")))
    with pytest.raises(SpecValidationError):
        tampered.verify()


# ------------------------------------------------------------------ data / causality
def test_series_rejects_bad_data():
    with pytest.raises(HarnessDataError):  # out of order
        BarSeries("AAPL", "XNYS", "5m", "raw", [bar(1, 1, 1, 1, 1), bar(0, 1, 1, 1, 1)], data_end_exclusive_utc=datetime(2025, 1, 1, tzinfo=UTC))
    with pytest.raises(HarnessDataError):  # pre-market bar
        BarSeries("AAPL", "XNYS", "5m", "raw", [bar(-1, 1, 1, 1, 1)], data_end_exclusive_utc=datetime(2025, 1, 1, tzinfo=UTC))
    with pytest.raises(HarnessDataError):  # weekend
        BarSeries("AAPL", "XNYS", "5m", "raw", [bar(0, 1, 1, 1, 1, start=datetime(2024, 3, 9, 14, 30, tzinfo=UTC))],
                  data_end_exclusive_utc=datetime(2025, 1, 1, tzinfo=UTC))
    with pytest.raises(HarnessDataError):  # identity mismatch
        BarSeries("MSFT", "XNYS", "5m", "raw", [bar(0, 1, 1, 1, 1)], data_end_exclusive_utc=datetime(2025, 1, 1, tzinfo=UTC))
    with pytest.raises(HarnessDataError):
        bar(0, 1, 0.5, 1, 1)  # high < open
    with pytest.raises(HarnessDataError):
        HarnessBar("AAPL", "XNYS", "5m", "raw", OPEN, OPEN + STEP, 1.0, D(1), D(1), D(1), D(1), "x")  # type: ignore[arg-type]


def test_series_refuses_holdout():
    with pytest.raises(HoldoutDataError):
        BarSeries("AAPL", "XNYS", "5m", "raw", [], data_end_exclusive_utc=datetime(2026, 1, 2, tzinfo=UTC))
    b = bar(0, 1, 1, 1, 1, start=datetime(2026, 1, 2, 14, 30, tzinfo=UTC))
    with pytest.raises(HoldoutDataError):
        BarSeries("AAPL", "XNYS", "5m", "raw", [b], data_end_exclusive_utc=datetime(2026, 1, 1, tzinfo=UTC))


def test_causal_view_blocks_lookahead():
    s = day_series()
    v = CausalBarView(s, 5)
    assert v.current is s.bars[5] and v[-1] is s.bars[5] and v[0] is s.bars[0] and len(v) == 6
    assert len(v.history(3)) == 3 and v.history(3)[-1] is s.bars[5]
    assert len(v.session_bars()) == 6
    with pytest.raises(LookaheadError):
        v[6]
    with pytest.raises(TypeError):
        v[0:10]  # type: ignore[index]


def test_from_provider_bar_roundtrip():
    r = FakeBarsProvider().fetch_bars(BarsRequest(symbols=("AAPL",), timeframe="5m", start_utc=OPEN, end_utc=OPEN + 3 * STEP,
                                                  feed="synthetic"))
    hb = [HarnessBar.from_provider_bar(b, exchange="XNYS") for b in r.bars_by_symbol["AAPL"]]
    s = BarSeries("AAPL", "XNYS", "5m", "raw", hb, data_end_exclusive_utc=datetime(2025, 1, 1, tzinfo=UTC))
    assert len(s) == 3 and s.fingerprint() == BarSeries("AAPL", "XNYS", "5m", "raw", hb,
                                                         data_end_exclusive_utc=datetime(2025, 1, 1, tzinfo=UTC)).fingerprint()


def test_candidate_validation():
    with pytest.raises(CandidateError):
        Candidate("AAPL", OPEN, "UP", D(1), "x")
    with pytest.raises(CandidateError):
        Candidate("AAPL", OPEN, "LONG", D(0), "x")
    with pytest.raises(CandidateError):
        Candidate("AAPL", OPEN, "LONG", 1.0, "x")  # type: ignore[arg-type]


# ------------------------------------------------------------------ execution model
def test_stop_touch_and_costs():
    s = day_series({3: (100, 100.1, 98.9, 99.2)})
    o = simulate_candidate(s, 1, cand(s), make_spec())
    assert o.status == "TRADE" and o.reason == "STOP" and o.exit_price == D("99") and o.gross_r == D("-1")
    # P1: (100 + 99) * 2bps = 0.0398 ; P2: (100 + 99) * 5bps + 99 * 2bps = 0.0995 + 0.0198
    assert o.net("P1") == D("-1.0398") and o.net("P2") == D("-1.1193")


def test_stop_gap_fills_at_open():
    s = day_series({3: (98.5, 98.7, 98.2, 98.4)})
    o = simulate_candidate(s, 1, cand(s), make_spec())
    assert o.reason == "STOP_GAP" and o.exit_price == D("98.5") and o.gross_r == D("-1.5")


def test_target_and_same_bar_ambiguity():
    s = day_series({3: (100, 102.5, 99.9, 102)})
    o = simulate_candidate(s, 1, cand(s), make_spec(target_r=D("2")))
    assert o.reason == "TARGET" and o.exit_price == D("102") and o.gross_r == D("2")
    assert o.net("P1") == D("1.9596")
    s2 = day_series({3: (100, 102.5, 98.5, 101)})
    o2 = simulate_candidate(s2, 1, cand(s2), make_spec(target_r=D("2")))
    assert o2.reason == "STOP" and o2.gross_r == D("-1")
    s3 = day_series({3: (102.4, 102.6, 102.1, 102.5)})
    assert simulate_candidate(s3, 1, cand(s3), make_spec(target_r=D("2"))).reason == "TARGET_GAP"


def test_short_direction():
    s = day_series({3: (100, 101.2, 99.9, 101)})
    o = simulate_candidate(s, 1, cand(s, direction="SHORT", stop="101"), make_spec())
    assert o.reason == "STOP" and o.exit_price == D("101") and o.gross_r == D("-1")
    s2 = day_series({3: (100, 100.1, 97.5, 98)})
    o2 = simulate_candidate(s2, 1, cand(s2, direction="SHORT", stop="101"), make_spec(target_r=D("2")))
    assert o2.reason == "TARGET" and o2.gross_r == D("2")


def test_timeout_and_session_flat():
    s = day_series({3: (100, 100.4, 99.9, 100.3)})
    o = simulate_candidate(s, 1, cand(s), make_spec(timeout_bars=2))
    assert o.reason == "TIMEOUT" and o.exit_price == D("100.3") and o.bars_held == 2 and o.exit_bar_index == 3
    s2 = day_series({76: (100, 100.6, 99.9, 100.5)})
    o2 = simulate_candidate(s2, 1, cand(s2), make_spec())
    # flat 15:55 NY = 20:55 UTC: last bar ending at/before flat is index 76 (20:50-20:55)
    assert o2.reason == "SESSION_FLAT" and o2.exit_bar_index == 76 and o2.exit_price == D("100.5")


def test_exclusions_and_incomplete():
    s = day_series()
    assert simulate_candidate(s, 1, cand(s, stop="100.5"), make_spec()).reason == "STOP_ON_WRONG_SIDE_AT_ENTRY"
    assert simulate_candidate(s, 0, cand(s, i=0), make_spec(exclude_first_bar_of_session=True)).reason == "FIRST_BAR_OF_SESSION"
    assert simulate_candidate(s, 77, cand(s, i=77), make_spec()).status == "INCOMPLETE"  # last bar of data
    assert simulate_candidate(s, 76, cand(s, i=76), make_spec()).reason == "ENTRY_AT_OR_AFTER_SESSION_FLAT"
    last = simulate_candidate(s, 75, cand(s, i=75), make_spec())  # entry bar ends exactly at flat: one-bar trade
    assert last.reason == "SESSION_FLAT" and last.entry_bar_index == last.exit_bar_index == 76
    gap = day_series({2: (100.6, 100.8, 100.5, 100.7)})
    o = simulate_candidate(gap, 1, cand(gap), make_spec(max_adverse_gap_r=D("0.5")))
    assert o.status == "EXCLUDED" and o.reason == "ADVERSE_ENTRY_GAP"
    miss = day_series(skip=(4,))
    o = simulate_candidate(miss, 1, cand(miss), make_spec())
    assert o.status == "INCOMPLETE" and o.reason == "MISSING_BAR_IN_POSITION"
    miss_entry = day_series(skip=(2,))
    assert simulate_candidate(miss_entry, 1, cand(miss_entry), make_spec()).reason == "MISSING_ENTRY_BAR"


# ------------------------------------------------------------------ splits / acceptance
def test_folds_are_chronological_and_sealed():
    folds = plan_folds(make_spec().splits)
    assert folds and all(f.test_end <= datetime(2025, 1, 1, tzinfo=UTC) for f in folds)
    assert all(a.test_end <= b.test_start for a, b in zip(folds, folds[1:]))
    assert all(f.train_end <= f.val_start and f.val_end <= f.test_start for f in folds)


def test_clustered_ci():
    ci = clustered_ci([D(1), D(1), D(-1), D(-1)], ["a", "a", "b", "b"], D("1.96"))
    assert ci["mean"] == "0E-8" or D(ci["mean"]) == 0
    assert D(ci["se"]) > 0
    one = clustered_ci([D(1), D(2)], ["a", "a"], D("1.96"))
    assert one["se"] is None and one["ci_lo"] is None
    assert clustered_ci([], [], D("1.96"))["mean"] is None


# ------------------------------------------------------------------ end-to-end runs
class SessionBarStrategy:
    def __init__(self, strategy_id="TEST_SESSION_BAR_LONG", version="1.0.0", direction="LONG"):
        self.strategy_id, self.version, self.direction = strategy_id, version, direction

    def on_bar(self, view: CausalBarView, spec: StrategySpec) -> Optional[Candidate]:
        k = int(spec.param("session_bar_index"))
        if len(view.session_bars()) - 1 != k:
            return None
        b = view.current
        stop = b.low - D("0.10") if self.direction == "LONG" else b.high + D("0.10")
        return Candidate(view.symbol, b.start_utc, self.direction, stop, f"session bar {k}")


class PeekingStrategy(SessionBarStrategy):
    def on_bar(self, view, spec):
        _ = view[view.index + 1]
        return None


def fake_series(symbols=("AAPL", "MSFT"), start=date(2024, 1, 2), end=date(2024, 6, 29)):
    p = FakeBarsProvider(seed=11)
    r = p.fetch_bars(BarsRequest(symbols=symbols, timeframe="5m", start_utc=datetime.combine(start, dt_time(0), tzinfo=UTC),
                                 end_utc=datetime.combine(end, dt_time(0), tzinfo=UTC), feed="synthetic"))
    return [BarSeries(s, "XNYS", "5m", "raw", [HarnessBar.from_provider_bar(b, exchange="XNYS") for b in r.bars_by_symbol[s]],
                      data_end_exclusive_utc=datetime(2025, 1, 1, tzinfo=UTC)) for s in symbols]


@pytest.fixture(scope="module")
def series():
    return fake_series()


def _run(spec, strat, series, reg=None, out_dir=None):
    reg = reg or HypothesisRegistry()
    f = freeze_spec(spec, frozen_by="test")
    reg.register(f)
    return run_frozen_hypothesis(f, strat, series, registry=reg, out_dir=out_dir), reg


def test_run_is_reproducible_and_accounts_for_every_candidate(series, tmp_path):
    spec = make_spec(target_r=D("1.5"), timeout_bars=12)
    r1, _ = _run(spec, SessionBarStrategy(), series, out_dir=tmp_path / "e1")
    r2, _ = _run(spec, SessionBarStrategy(), series)
    assert r1["run_id"] == r2["run_id"] and r1["acceptance"] == r2["acceptance"]
    assert r1["acceptance"]["verdict"] in ("ACCEPTED", "REJECTED", "INSUFFICIENT_EVIDENCE")
    a = r1["accounting"]
    assert a["simulated"] == sum(a["by_status"].values())
    assert a["trades_all_evaluation"] == a["by_status"].get("TRADE", 0) > 0
    assert a["trades_oos_test_windows"] <= a["trades_all_evaluation"]
    assert a["skipped"]["BEFORE_EVALUATION_START"] > 0  # January is warm-up only
    assert r1["boundaries"]["holdout_accessed"] is False and r1["spec_sha256"] == spec.sha256
    assert r1["execution_model_id"] == EXECUTION_MODEL_ID
    files = sorted(p.name for p in (tmp_path / "e1").iterdir())
    assert files == ["manifest.json", "outcomes.jsonl", "report.json"]
    m = json.loads((tmp_path / "e1" / "manifest.json").read_text())
    assert m["run_id"] == r1["run_id"]
    with pytest.raises(HarnessRunError):
        _run(spec, SessionBarStrategy(), series, out_dir=tmp_path / "e1")  # append-only evidence


def test_run_ids_change_with_spec_or_data(series):
    r1, _ = _run(make_spec(), SessionBarStrategy(), series)
    r2, _ = _run(make_spec(version="1.0.1"), SessionBarStrategy(version="1.0.1"), series)
    r3, _ = _run(make_spec(), SessionBarStrategy(), series[:1])
    assert len({r1["run_id"], r2["run_id"], r3["run_id"]}) == 3


def test_multiple_hypotheses_and_disclosure(series):
    reg = HypothesisRegistry()
    _run(make_spec(), SessionBarStrategy(), series, reg)
    short = make_spec(strategy_id="TEST_SESSION_BAR_SHORT")
    r, _ = _run(short, SessionBarStrategy("TEST_SESSION_BAR_SHORT", direction="SHORT"), series, reg)
    assert r["multiple_testing_disclosure"]["all_runs_recorded"] == 2
    assert len(reg.to_dict()["specs"]) == 2


def test_registry_refuses_conflicts_closed_and_unregistered():
    reg = HypothesisRegistry()
    f = freeze_spec(make_spec(), frozen_by="test")
    reg.register(f)
    reg.register(f)  # idempotent
    with pytest.raises(RegistryError):
        reg.register(freeze_spec(make_spec(target_r=D("2")), frozen_by="test"))  # same id/version, new hash
    with pytest.raises(RegistryError):
        HypothesisRegistry().assert_runnable(f)
    assert "H5_CONTINUATION_BOS" in CLOSED_HYPOTHESES
    with pytest.raises(SpecValidationError):
        freeze_spec(make_spec(strategy_id="H5_CONTINUATION_BOS"), frozen_by="test")


def test_run_refusals(series):
    reg = HypothesisRegistry()
    f = freeze_spec(make_spec(), frozen_by="test")
    reg.register(f)
    with pytest.raises(HarnessRunError):
        run_frozen_hypothesis(f, SessionBarStrategy(version="9"), series, registry=reg)
    with pytest.raises(HarnessRunError):
        run_frozen_hypothesis(f, SessionBarStrategy(), [], registry=reg)
    with pytest.raises(HarnessRunError):
        run_frozen_hypothesis(f, SessionBarStrategy(), [series[0], series[0]], registry=reg)
    with pytest.raises(LookaheadError):
        run_frozen_hypothesis(f, PeekingStrategy(), series, registry=reg)
    other_tf = make_spec(data=DataRequirements(timeframe="15m", adjustment="raw", min_history_bars=3), version="2")
    f2 = freeze_spec(other_tf, frozen_by="test")
    reg.register(f2)
    with pytest.raises(HarnessDataError):
        run_frozen_hypothesis(f2, SessionBarStrategy(version="2"), series, registry=reg)
    short_window = make_spec(splits=SplitPlan(date(2024, 2, 1), date(2024, 3, 31), 20, 10, 30, 30, 1), version="3")
    f3 = freeze_spec(short_window, frozen_by="test")
    reg.register(f3)
    with pytest.raises(HarnessDataError):  # data beyond the frozen evaluation window
        run_frozen_hypothesis(f3, SessionBarStrategy(version="3"), series, registry=reg)


def test_strategy_must_emit_candidate_for_current_bar(series):
    class Wrong(SessionBarStrategy):
        def on_bar(self, view, spec):
            if view.index == 10:
                return Candidate(view.symbol, view[0].start_utc, "LONG", D("1"), "stale")
            return None
    reg = HypothesisRegistry()
    f = freeze_spec(make_spec(), frozen_by="test")
    reg.register(f)
    with pytest.raises(HarnessRunError):
        run_frozen_hypothesis(f, Wrong(), series, registry=reg)


def test_one_position_per_symbol(series):
    class EveryBar(SessionBarStrategy):
        def on_bar(self, view, spec):
            b = view.current
            return Candidate(view.symbol, b.start_utc, "LONG", b.low - D("5"), "every bar")
    r, _ = _run(make_spec(timeout_bars=6), EveryBar(), series[:1])
    assert r["accounting"]["skipped"]["POSITION_OPEN"] > 0
