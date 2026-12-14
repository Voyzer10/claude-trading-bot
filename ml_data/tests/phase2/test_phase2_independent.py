"""The independent verification path agrees with the simulator on randomized synthetic sessions."""
from __future__ import annotations

import random
from datetime import datetime
from decimal import Decimal

from ml_data.phase2 import execution as X
from ml_data.phase2 import independent_check as I
from ml_data.phase2.bars import GapIndex
from ml_data.phase2.spec import ExecutionSpec
from ml_data.tests.phase2.helpers import CLOSE, UTC, FakeSessions, bar, candidate, flat_day

D = Decimal
SPEC = ExecutionSpec()
BPS = D("2")


def _random_day(rng: random.Random):
    bars = flat_day()
    px = D("100.00")
    for i in range(len(bars)):
        o = px + D(rng.randint(-6, 6)) / 100
        c = o + D(rng.randint(-40, 40)) / 100
        h = max(o, c) + D(rng.randint(0, 30)) / 100
        low = min(o, c) - D(rng.randint(0, 30)) / 100
        if rng.random() < 0.05:
            o = o + D(rng.choice([-1, 1]) * rng.randint(50, 150)) / 100       # opening gaps
            h, low = max(h, o), min(low, o)
        b = bars[i]
        bars[i] = bar(b.start, str(o), str(h), str(low), str(c))
        px = c
    return bars


def _raw(bars):
    return [{"timestamp_start_utc": b.start, "timestamp_end_utc": b.end, "trading_date": b.trading_date,
             "open": b.open, "high": b.high, "low": b.low, "close": b.close, "exchange": b.exchange} for b in bars]


def test_independent_walk_costs_and_levels_match_simulator() -> None:
    rng = random.Random(20261203)
    checked = 0
    for trial in range(400):
        bars = _random_day(rng)
        dec = rng.randint(34, 70)
        side = rng.choice(["long", "short"])
        p = bars[dec].close
        pools = [{"pool_id": f"p{k}", "side": "BSL" if side == "long" else "SSL",
                  "price": str(p + (1 if side == "long" else -1) * D(rng.randint(30, 300)) / 100), "formed_index": k,
                  "status": "ACTIVE"} for k in range(rng.randint(0, 3))]
        sweep_low = str(p - D(rng.randint(20, 120)) / 100)
        sweep_high = str(p + D(rng.randint(20, 120)) / 100)
        stop = str(D(sweep_low) - D("0.02")) if side == "long" else str(D(sweep_high) + D("0.02"))
        cand = candidate(bars, dec, side=side, signal=str(p), stop=stop, target=str(p), sweep_low=sweep_low,
                         sweep_high=sweep_high, pools=pools, cid=f"t{trial}")
        o, cf = X.simulate(cand, bars, dec, spec=SPEC, sessions=FakeSessions(), gaps=GapIndex([]),
                           data_end=datetime(2030, 1, 1, tzinfo=UTC))
        raw = _raw(bars)
        exec_px = bars[dec + 1].open
        for rec, min_rr in ((o, D("1.0")), (cf, D("0"))):
            if rec is None or rec["outcome_state"] not in I.EXECUTED:
                continue
            lv, why = I.levels_independent(cand, exec_px, min_rr)
            assert lv is not None, why
            assert lv["stop"] == D(rec["stop_loss"]) and lv["target"] == D(rec["take_profit"])
            w = I.walk_independent(raw, dec + 1, side == "long", lv["stop"], lv["target"], I.flat_of(bars[0].trading_date, CLOSE),
                                   datetime(2030, 1, 1, tzinfo=UTC))
            assert w["reason"] == rec["exit_reason"] and w["px"] == D(rec["exit_price"])
            rv = I.r_values(side == "long", exec_px, lv["stop"], w["px"], BPS)
            assert I._close(rv["gross_r"], rec["gross_r"]) and I._close(rv["net_r"], rec["net_r"])
            checked += 1
        if o["outcome_state"] == "EXCLUDED" and o["outcome_reason"] in ("RR_BELOW_MIN_AT_ENTRY", "LEVEL_REVALIDATION_FAILED"):
            lv, why = I.levels_independent(cand, exec_px, D("1.0"))
            assert lv is None and (why == "RR_BELOW_MIN") == (o["outcome_reason"] == "RR_BELOW_MIN_AT_ENTRY")
    assert checked > 150
