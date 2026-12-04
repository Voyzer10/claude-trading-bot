"""Phase 2 execution rules on synthetic bars: timing, collision, gaps, costs, R, timeout, censoring, data gaps."""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest

from ml_data.phase2 import execution as X
from ml_data.phase2.bars import GapIndex
from ml_data.phase2.spec import (OUTCOME_SOURCE_COUNTERFACTUAL, ExecutionSpec, SpecError, approved_cost_profile,
                                 verify_against_owner_record)
from ml_data.tests.phase2.helpers import CLOSE, UTC, FakeSessions, candidate, flat_day, put

D = Decimal
SPEC = ExecutionSpec()
NOGAPS = GapIndex([])
DEC = 40                                  # decision bar 17:50-17:55Z; entry bar 41 opens 17:55Z


def sim(bars, cand, dec=DEC, sessions=None, gaps=NOGAPS, data_end=None):
    return X.simulate(cand, bars, dec, spec=SPEC, sessions=sessions or FakeSessions(), gaps=gaps,
                      data_end=data_end or datetime(2030, 1, 1, tzinfo=UTC))


def test_entry_is_next_bar_open_after_decision_close() -> None:
    bars = flat_day()
    put(bars, DEC + 1, "100.00", "100.10", "99.90", "100.05")
    put(bars, DEC + 3, "100.50", "102.05", "100.40", "101.90")
    o, cf = sim(bars, candidate(bars, DEC))
    assert cf is None
    assert o["entry_ts_utc"] == bars[DEC + 1].start.isoformat() == o["decision_ts_utc"]
    assert D(o["entry_price"]) == D("100.00") == D(o["executable_entry_price"])
    assert o["exit_reason"] == "TARGET" and D(o["exit_price"]) == D("102.00")
    assert o["label_available_ts_utc"] == o["exit_ts_utc"] == bars[DEC + 3].end.isoformat()
    assert o["bars_held"] == 3 and o["holding_minutes"] == 15


def test_costs_and_gross_net_r_exact() -> None:
    bars = flat_day()
    put(bars, DEC + 2, "100.00", "102.05", "100.00", "102.00")
    o, _ = sim(bars, candidate(bars, DEC))
    # entry 100.00, exit 102.00, risk 1.00; each fill pays spread_half 1 bps + slippage 1 bps of its price
    assert D(o["gross_r"]) == D("2")
    assert D(o["spread_cost_r"]) == D("0.0100") + D("0.0102")
    assert D(o["slippage_cost_r"]) == D("0.0100") + D("0.0102")
    assert D(o["commission_r"]) == 0 and D(o["other_fees_r"]) == 0
    assert D(o["cost_r"]) == D("0.0404")
    assert D(o["net_r"]) == D("2") - D("0.0404")
    assert o["outcome_state"] == "POSITIVE"
    assert D(o["mfe_r"]) == D("2.05") and D(o["mae_r"]) == 0


def test_cost_profile_is_owner_approved_and_never_zero_spread() -> None:
    p = approved_cost_profile()
    assert (p.spread_half_bps, p.slippage_bps, p.fee_bps, p.tax_bps) == (D("1"), D("1"), D("0"), D("0"))
    with pytest.raises(SpecError):
        ExecutionSpec(cost_profile=type(p)(**{**p.__dict__, "spread_half_bps": D("0")}))


def test_same_bar_stop_and_target_is_ambiguous_stop_first() -> None:
    bars = flat_day()
    put(bars, DEC + 2, "100.00", "102.10", "98.90", "101.00")
    o, _ = sim(bars, candidate(bars, DEC))
    assert o["outcome_state"] == "AMBIGUOUS" and o["exit_reason"] == "AMBIGUOUS_STOP_FIRST"
    assert D(o["exit_price"]) == D("99.00") and D(o["gross_r"]) == D("-1")


def test_stop_gap_fills_at_worse_open_and_target_gap_at_level() -> None:
    bars = flat_day()
    put(bars, DEC + 2, "98.50", "98.60", "98.40", "98.55")
    o, _ = sim(bars, candidate(bars, DEC))
    assert o["exit_reason"] == "STOP_GAP" and D(o["exit_price"]) == D("98.50") and D(o["gross_r"]) == D("-1.5")
    bars = flat_day()
    put(bars, DEC + 2, "102.50", "102.60", "102.40", "102.55")
    o, _ = sim(bars, candidate(bars, DEC))
    assert o["exit_reason"] == "TARGET_GAP_AT_LEVEL" and D(o["exit_price"]) == D("102.00")


def test_fill_is_the_actual_sub_penny_open_not_the_grid_price() -> None:
    bars = flat_day()
    put(bars, DEC + 1, "100.0049", "100.10", "99.90", "100.05")
    put(bars, DEC + 3, "100.50", "102.05", "100.40", "101.90")
    o, _ = sim(bars, candidate(bars, DEC))
    assert D(o["entry_price"]) == D("100.0049") and D(o["revalidation_entry_price"]) == D("100.00")
    assert D(o["gross_r"]) == (D("102.00") - D("100.0049")) / (D("100.0049") - D("99.00"))


def test_entry_bar_can_stop_out_intrabar() -> None:
    bars = flat_day()
    put(bars, DEC + 1, "100.00", "100.10", "98.95", "99.50")
    o, _ = sim(bars, candidate(bars, DEC))
    assert o["exit_reason"] == "STOP" and o["bars_held"] == 1 and o["outcome_state"] == "NEGATIVE"


def test_short_side_mirror() -> None:
    bars = flat_day()
    put(bars, DEC + 2, "99.90", "99.95", "97.95", "98.10")
    o, _ = sim(bars, candidate(bars, DEC, side="short", stop="100.52", target="98.00"))
    assert D(o["stop_loss"]) == D("100.52") and D(o["take_profit"]) == D("98.00")
    assert o["exit_reason"] == "TARGET" and D(o["gross_r"]) == D("2.00") / D("0.52")


def test_timeout_exits_at_close_of_bar_ending_1555_et() -> None:
    bars = flat_day()
    put(bars, 76, "100.00", "100.20", "99.80", "100.10")        # 20:50-20:55Z = 15:50-15:55 ET
    o, _ = sim(bars, candidate(bars, DEC))
    assert o["outcome_state"] == "TIMEOUT" and o["exit_reason"] == "TIMEOUT"
    assert o["exit_ts_utc"] == "2021-01-05T20:55:00+00:00" and D(o["exit_price"]) == D("100.10")
    assert D(o["net_r"]) < D(o["gross_r"])


def test_early_close_session_flattens_at_close() -> None:
    bars = flat_day(n=42)                                     # 14:30Z-18:00Z (13:00 ET early close)
    o, _ = sim(bars, candidate(bars, 30), dec=30, sessions=FakeSessions((18, 0)))
    assert o["outcome_state"] == "TIMEOUT" and o["exit_ts_utc"] == "2021-01-05T18:00:00+00:00"


def test_no_entry_after_flat_time_or_at_close() -> None:
    bars = flat_day()
    o, cf = sim(bars, candidate(bars, 76), dec=76)            # decision 20:55Z = flat time
    assert (o["outcome_state"], o["outcome_reason"], cf) == ("EXCLUDED", "ENTRY_AT_OR_AFTER_FLAT_TIME", None)
    o, _ = sim(bars, candidate(bars, 77), dec=77)             # decision at the close
    assert o["outcome_reason"] == "NO_NEXT_BAR_IN_SESSION"


def test_adverse_gap_excluded_with_separate_counterfactual() -> None:
    bars = flat_day()
    put(bars, DEC + 1, "100.60", "100.70", "100.50", "100.60")
    put(bars, DEC + 3, "101.00", "102.10", "100.90", "102.00")
    o, cf = sim(bars, candidate(bars, DEC))
    assert (o["outcome_state"], o["outcome_reason"]) == ("EXCLUDED", "ADVERSE_GAP_EXCEEDS_MAX")
    assert D(o["adverse_gap_r"]) == D("0.6") and "net_r" not in o
    assert cf is not None and cf["source"] == OUTCOME_SOURCE_COUNTERFACTUAL
    assert cf["counterfactual_of"] == "ADVERSE_GAP_EXCEEDS_MAX" and cf["outcome_state"] == "POSITIVE"
    assert D(cf["entry_price"]) == D("100.60")


def test_rr_below_min_and_revalidation_failure() -> None:
    bars = flat_day()
    near = [{"pool_id": "bsl1", "side": "BSL", "price": "100.81", "formed_index": 3, "status": "ACTIVE"}]
    o, cf = sim(bars, candidate(bars, DEC, pools=near))
    assert o["outcome_reason"] == "RR_BELOW_MIN_AT_ENTRY" and o["outcome_state"] == "EXCLUDED"
    assert cf is not None and cf["counterfactual_min_rr"] == "0" and D(cf["take_profit"]) == D("100.80")
    o, cf = sim(bars, candidate(bars, DEC, pools=[]))
    assert o["outcome_reason"] == "LEVEL_REVALIDATION_FAILED"
    assert cf is not None and cf["outcome_state"] == "NOT_SIMULATABLE"


def test_unsupported_ca_period_is_excluded() -> None:
    bars = flat_day()
    o, cf = sim(bars, candidate(bars, DEC, unsupported=["2021-01-04"]))
    assert (o["outcome_state"], o["outcome_reason"], cf) == ("EXCLUDED", "UNSUPPORTED_CA_PERIOD", None)


def test_missing_entry_bar_and_missing_path_bar_are_invalid_data_with_gap_class() -> None:
    bars = flat_day()
    t = bars[DEC + 1].start
    gaps = GapIndex([(t, t + timedelta(minutes=5), "VENDOR_DATA_GAP")])
    o, _ = sim(bars[:DEC + 1] + bars[DEC + 2:], candidate(bars, DEC), gaps=gaps)
    assert (o["outcome_state"], o["outcome_reason"]) == ("INVALID_DATA", "MISSING_ENTRY_BAR")
    assert o["detail"]["gap_classes"] == ["VENDOR_DATA_GAP"]
    o, _ = sim(bars[:DEC + 3] + bars[DEC + 4:], candidate(bars, DEC))
    assert (o["outcome_state"], o["outcome_reason"]) == ("INVALID_DATA", "MISSING_BAR_IN_PATH")
    assert o["detail"]["gap_classes"] == ["UNCLASSIFIED"]


def test_right_censored_when_dataset_ends() -> None:
    bars = flat_day()[:DEC + 6]
    o, _ = sim(bars, candidate(bars, DEC), data_end=bars[-1].end)
    assert o["outcome_state"] == "RIGHT_CENSORED" and o["outcome_reason"] == "DATASET_ENDS_BEFORE_OUTCOME"
    bars = flat_day()[:DEC + 1]
    o, _ = sim(bars, candidate(bars, DEC), data_end=bars[-1].end)
    assert o["outcome_reason"] == "DATASET_ENDS_BEFORE_ENTRY"


def test_outcome_ignores_bars_before_decision_and_after_exit() -> None:
    bars = flat_day()
    put(bars, DEC + 2, "100.00", "102.05", "100.00", "102.00")
    o1, _ = sim(bars, candidate(bars, DEC))
    b2 = list(bars)
    for i in list(range(0, DEC + 1)) + list(range(DEC + 3, 78)):
        put(b2, i, "50.00", "150.00", "40.00", "60.00")
    o2, _ = sim(b2, candidate(bars, DEC))
    assert o1 == o2


def test_simulation_is_deterministic() -> None:
    bars = flat_day()
    put(bars, DEC + 4, "100.20", "100.30", "98.90", "99.10")
    a = [sim(bars, candidate(bars, DEC)) for _ in range(3)]
    assert len({json.dumps(x, sort_keys=True, default=str) for x in a}) == 1


def test_decision_bar_mismatch_is_rejected() -> None:
    bars = flat_day()
    with pytest.raises(ValueError):
        X.simulate(candidate(bars, DEC), bars, DEC + 1, spec=SPEC, sessions=FakeSessions(), gaps=NOGAPS,
                   data_end=CLOSE)


def test_flat_time_is_1555_new_york_in_summer_and_winter() -> None:
    s = FakeSessions()
    w, _ = X.flat_time_utc(SPEC, s, "XNAS", datetime(2021, 1, 5).date())
    assert w.hour == 20 and w.minute == 55
    summer = type("S", (), {"bounds": lambda self, e, d: (datetime(2021, 7, 6, 13, 30, tzinfo=UTC),
                                                            datetime(2021, 7, 6, 20, 0, tzinfo=UTC))})()
    f, _ = X.flat_time_utc(SPEC, summer, "XNAS", datetime(2021, 7, 6).date())
    assert (f.hour, f.minute) == (19, 55) and SPEC.flat_by_ny == time(15, 55)


def test_spec_matches_owner_record(tmp_path) -> None:
    from ml_data.phase2 import run as R

    if not (R.REPO / R.OWNER_RECORD).exists():
        pytest.skip("owner decision record not present")
    verify_against_owner_record(SPEC, R.REPO / R.OWNER_RECORD)
    rec = json.loads((R.REPO / R.OWNER_RECORD).read_text(encoding="utf-8"))
    rec["decisions"]["D1_cost_profile"]["cost_profile"]["slippage_bps"] = "2"
    p = tmp_path / "rec.json"
    p.write_text(json.dumps(rec), encoding="utf-8")
    with pytest.raises(SpecError):
        verify_against_owner_record(SPEC, p)
