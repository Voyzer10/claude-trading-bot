"""Gate 2C D1 runner: pure helpers, frozen decision rule and authorisation gating (no market data)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from ml_data.strategy_h5_research import gate2c_d1 as D
from ml_data.strategy_h5_research.gate2c_orchestrator import Gate2COrchestrator, default_gate2c_execution_contract

UTC = timezone.utc


def test_cost_profiles_are_owner_approved_values() -> None:
    assert D.COST_PROFILES_BPS == {"P0": Decimal("0"), "P1": Decimal("2"), "P2": Decimal("3")}


def test_cost_r_matches_preregistration_formula() -> None:
    # (entry + exit) * 0.0002 / R at 2 bps per fill
    assert D.cost_r(Decimal("100"), Decimal("101"), Decimal("0.5"), Decimal("2")) == Decimal("201") * Decimal("0.0002") / Decimal("0.5")
    assert D.cost_r(Decimal("100"), Decimal("99"), Decimal("1"), Decimal("0")) == 0
    with pytest.raises(ValueError):
        D.cost_r(Decimal("100"), Decimal("99"), Decimal("0"), Decimal("2"))


def test_flat_is_min_1555_and_close() -> None:
    d = date(2024, 3, 12)  # EDT
    regular_close = datetime(2024, 3, 12, 20, 0, tzinfo=UTC)
    assert D.flat_ts_utc(d, regular_close) == datetime(2024, 3, 12, 19, 55, tzinfo=UTC)
    early_close = datetime(2024, 3, 12, 17, 0, tzinfo=UTC)
    assert D.flat_ts_utc(d, early_close) == early_close
    assert D.flat_ts_utc(date(2024, 1, 10), datetime(2024, 1, 10, 21, 0, tzinfo=UTC)) == datetime(2024, 1, 10, 20, 55, tzinfo=UTC)


def test_clustered_ci_basic_properties() -> None:
    vals = [1.0, 1.0, -1.0, -1.0]
    r = D.clustered_mean_ci(vals, ["a", "a", "b", "b"])
    assert r["mean"] == 0 and r["clusters"] == 2 and r["ci95_lo"] < 0 < r["ci95_hi"]
    single = D.clustered_mean_ci([1.0, 2.0], ["a", "a"])
    assert single["ci95_lo"] is None  # one cluster: no CI, never PROMISING
    assert D.clustered_mean_ci([], [])["n"] == 0


def test_fold_rule_hq20d() -> None:
    ids = list(range(6))
    good = {i: [0.1] * 10 for i in range(5)}
    assert D.fold_rule(good, ids)["passes"] is True
    few = {i: [0.1] * 9 for i in range(6)}
    assert D.fold_rule(few, ids)["passes"] is False  # no eligible folds
    mixed = {0: [0.1] * 10, 1: [0.1] * 10, 2: [0.1] * 10, 3: [-0.1] * 10, 4: [-0.1] * 10, 5: [0.1] * 10}
    r = D.fold_rule(mixed, ids)
    assert r["eligible_folds"] == 6 and r["positive_folds"] == 4 and r["positive_required"] == 4 and r["passes"]


def _decide(**kw):
    base = dict(n_clean=500, mean_gross_p1=0.2, mean_cost_p1=0.05, mean_net_p1=0.15, mean_net_p2=0.1,
                ci_day_lo_p1=0.01, ci_sym_lo_p1=0.01, folds_pass=True)
    base.update(kw)
    return D.decide(**base)


def test_decision_rule_frozen_outcomes() -> None:
    assert _decide()[0] == "PROMISING"
    assert _decide(n_clean=99)[0] == "INCONCLUSIVE"
    assert _decide(mean_gross_p1=0.04, mean_net_p1=-0.01)[0] == "REJECTED"
    assert _decide(mean_net_p1=0.0)[0] == "REJECTED"
    assert _decide(mean_net_p1=0.049)[0] == "INCONCLUSIVE"
    assert _decide(mean_net_p2=0.0)[0] == "INCONCLUSIVE"
    assert _decide(ci_day_lo_p1=-0.001)[0] == "INCONCLUSIVE"
    assert _decide(ci_sym_lo_p1=None)[0] == "INCONCLUSIVE"
    assert _decide(folds_pass=False)[0] == "INCONCLUSIVE"


def test_fold_of_half_open() -> None:
    s = datetime(2022, 7, 8, 17, 15, tzinfo=UTC)
    w = [(0, s, s + timedelta(days=182))]
    assert D.fold_of(s, w) == 0 and D.fold_of(s + timedelta(days=182), w) is None


def test_run_d1_refuses_unauthorised_orchestrator() -> None:
    orch = Gate2COrchestrator(default_gate2c_execution_contract())
    assert orch.authorized is False
    with pytest.raises(PermissionError):
        D.run_d1(orch, symbols=[])


def test_aggregate_on_synthetic_trades() -> None:
    w = [(i, datetime(2022, 1, 1, tzinfo=UTC) + timedelta(days=30 * i), datetime(2022, 1, 1, tzinfo=UTC) + timedelta(days=30 * (i + 1)))
         for i in range(6)]
    trades = []
    for i in range(120):
        ts = datetime(2022, 1, 2, 15, 0, tzinfo=UTC) + timedelta(days=i)
        trades.append(D.TradeRow(symbol=f"S{i % 7}", trading_date=ts.date(), entry_ts=ts, decision_ts=ts,
                                 exit_reason="STOP" if i % 2 else "TIMEOUT", gross_r=-1.0 if i % 2 else 1.5,
                                 r_initial=Decimal("1"), entry=Decimal("100"), exit_fill=Decimal("100"),
                                 entry_bar_stop_touch=False, stop_and_flat_same_bar=False, bars_held=3))
    r = D.aggregate(trades, w)
    assert r["n_clean"] == 120
    assert r["profiles"]["P0"]["mean_cost_r"] == 0
    assert abs(r["profiles"]["P1"]["mean_cost_r"] - 0.04) < 1e-12
    assert r["payoff_classes"] == {"TIMEOUT": 60, "STOP": 60}
    assert r["verdict"] in ("REJECTED", "INCONCLUSIVE", "PROMISING")
