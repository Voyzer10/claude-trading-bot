"""Batch 2 P0 regression tests: portfolio shadow contamination (BUG-04), daily-loss recovery (BUG-05),
and US trader-risk notional order risk gate (BUG-06)."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
V6_TESTS = os.path.join(ROOT, "tests", "v6_runtime")
E_TESTS = os.path.join(ROOT, "tests", "scanner_v6")
for p in (ROOT, V6_TESTS, E_TESTS):
    if p not in sys.path:
        sys.path.insert(0, p)


def _load_mod(mod_name: str, *parts: str):
    path = os.path.join(ROOT, *parts)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_fx = _load_mod("_fx_batch2", "tests", "v6_runtime", "_fx.py")
T = _load_mod("test_execution_batch2", "tests", "scanner_v6", "test_execution.py")
from scanner_v6.data.candle_models import Candle, CandleSeries  # noqa: E402
from scanner_v6.data.market_config import MarketDataConfig  # noqa: E402
from scanner_v6.entry import confirmation as D  # noqa: E402
from scanner_v6.exit import execution as E  # noqa: E402
from v6_runtime.ledger import BookLedger  # noqa: E402
from v6_runtime.paths import DataRoot  # noqa: E402
from v6_runtime.portfolio import (  # noqa: E402
    BOOK_DAILY_LOSS,
    BOOK_MTM_UNSCORABLE,
    BOOK_POSITION_LIMIT,
    BOOK_RISK_EXCEEDED,
    InstrumentSpec,
    Portfolio,
)


RISK = _load_mod("trader_risk_check", "us", "trader-risk", "check.py")


def _series_from_t0(rows, iid, t0=T.T0):
    return CandleSeries.from_rows(
        [(t0 + timedelta(minutes=5 * i), o, h, l, c) for i, (o, h, l, c) in enumerate(rows)],
        iid,
        "5m",
    )


# ------------------------------------------------------------------ BUG-04
def test_bug04_rejected_by_position_limit_leaves_no_shadow_contamination(tmp_path):
    """BOOK_POSITION_LIMIT rejection must not debit stream cash, leave an open position, or latch daily loss."""
    root, led = _fx.book(tmp_path)
    pf = Portfolio(root, led, [_fx.spec("AAA"), _fx.spec("BBB")])
    _fx.feed(pf, {
        "AAA": _fx.candles(_fx.OPEN_ROWS, "AAA"),
        "BBB": _fx.candles(_fx.OPEN_ROWS, "BBB"),
    })

    assert led.open_trade is not None and led.open_trade["instrument"] == "AAA"
    assert [(r["instrument"], r["code"]) for r in led.state["rejections"]] == [("BBB", BOOK_POSITION_LIMIT)]

    bbb = pf.streams["BBB"]
    assert bbb.account.position is None
    assert bbb.account.cash == Decimal("1000")
    assert bbb.account.cash_events == []
    assert bbb.account.intervals == []
    assert bbb.account.latched_days == {}
    assert [r.status for r in bbb.records] == [E.NO_TRADE]
    assert bbb.records[0].entry_fill is None and bbb.records[0].quantity is None
    led.reconcile()


def test_bug04_rejected_trade_followed_by_valid_trade_in_other_and_same_symbol(tmp_path):
    """After a rejection (BOOK_POSITION_LIMIT or BOOK_RISK_EXCEEDED), the next valid setup books cleanly."""
    # Case 1: BBB is rejected by BOOK_POSITION_LIMIT at bar 51 while AAA holds a trade.
    # AAA stops out at bar 58. BBB runs TWO_OPEN where setup 1 never touches SL before setup 2 confirms at bar 71;
    # without our fix, setup 1's lingering shadow position blocked setup 2 at bar 72 with POSITION_LIMIT_REACHED!
    bbb_rows = T.BASE + T.CONFIRM + T.TWO_OPEN
    aaa_rows = _fx.TWO_CLOSED_ROWS

    root, led = _fx.book(tmp_path / "case1")
    pf = Portfolio(root, led, [_fx.spec("AAA"), _fx.spec("BBB")])
    aaa_cs = _fx.candles(aaa_rows, "AAA")
    bbb_cs = _fx.candles(bbb_rows, "BBB")
    _fx.feed(pf, {"AAA": aaa_cs[:60], "BBB": bbb_cs[:60]})
    assert led.open_trade is None
    assert [t["instrument"] for t in led.state["closed_trades"]] == ["AAA"]
    assert [(r["instrument"], r["code"]) for r in led.state["rejections"]] == [("BBB", BOOK_POSITION_LIMIT)]
    assert pf.streams["BBB"].account.position is None
    assert pf.streams["BBB"].account.cash == Decimal("1000")

    # Now feed BBB's remaining bars (60..end): BBB takes setup 2 at bar 72 cleanly!
    _fx.feed(pf, {"BBB": bbb_cs[60:]})
    assert led.open_trade is not None and led.open_trade["instrument"] == "BBB"
    assert led.open_trade["entry_index"] == 72
    led.reconcile()

    # Case 2: AAA rejected by BOOK_RISK_EXCEEDED, followed by valid trade in BBB
    root2, led2 = _fx.book(tmp_path / "case2")
    pf2 = Portfolio(root2, led2, [_fx.spec("AAA", equity="100000"), _fx.spec("BBB", equity="1000")])
    _fx.feed(pf2, {
        "AAA": _fx.candles(_fx.OPEN_ROWS, "AAA"),
        "BBB": _fx.candles(_fx.OPEN_ROWS, "BBB"),
    })
    assert [(r["instrument"], r["code"]) for r in led2.state["rejections"]] == [("AAA", BOOK_RISK_EXCEEDED)]
    assert led2.open_trade is not None and led2.open_trade["instrument"] == "BBB"
    assert pf2.streams["AAA"].account.cash == Decimal("100000") and pf2.streams["AAA"].account.position is None
    led2.reconcile()


def test_bug04_multi_symbol_reconciliation_and_legitimate_loss_latch(tmp_path):
    """Multi-symbol cash/equity reconcile exactly; legitimate >=2% loss latches while rejected shadow loss does not."""
    root, led = _fx.book(tmp_path / "legit")
    # Force BBB's day_start_equity check and test legitimate 2% loss on AAA blocking BBB
    pf = Portfolio(root, led, [_fx.spec("AAA"), _fx.spec("BBB")])
    aaa_cs = _fx.candles(_fx.OPEN_ROWS, "AAA")
    # Feed bar 0 to initialize day_start_equity = 1000
    _fx.feed(pf, {"AAA": aaa_cs[:52], "BBB": _fx.candles(_fx.OPEN_ROWS, "BBB")[:52]})
    assert led.open_trade is not None and led.open_trade["instrument"] == "AAA"
    # Simulate a severe gap drop on AAA that realizes/marks >= 2% loss (equity <= 980)
    bar52_crash = Candle(52, aaa_cs[52].ts, 110.0, 110.1, 108.0, 108.5, 100.0)
    pf.on_candle("AAA", bar52_crash)
    day = pf._day("AAA", bar52_crash.ts)
    assert day in led.state["latched_days"]
    assert led.open_trade is None
    led.reconcile()

    # Subsequent setup on BBB same day is blocked by BOOK_DAILY_LOSS
    # Build BBB later on same day (using a second TWO_CLOSED sequence starting after bar 52 -> feed remaining TWO_CLOSED)
    bbb_cs2 = _fx.candles(_fx.TWO_CLOSED_ROWS, "BBB")[52:]
    for c in bbb_cs2:
        pf.on_candle("BBB", c)
    assert any(r["instrument"] == "BBB" and r["code"] == BOOK_DAILY_LOSS for r in led.state["rejections"])
    assert len(led.state["closed_trades"]) == 1  # only AAA's legitimate loss trade
    s = pf.summary()
    assert Decimal(s["cash"]) == Decimal("1000") + Decimal(s["realized_pnl"])
    assert Decimal(s["equity"]) == Decimal(s["cash"])


def test_bug04_rejected_losing_trade_never_triggers_false_daily_loss_latch(tmp_path):
    """A rejected trade that would have stopped out >=2% in shadow must never latch stream or book daily loss."""
    root, led = _fx.book(tmp_path)
    pf = Portfolio(root, led, [_fx.spec("AAA", equity="100000")])
    cs = _fx.candles(_fx.OPEN_ROWS, "AAA")
    # Up to bar 51 (rejected BOOK_RISK_EXCEEDED), then crash bar 52
    for c in cs[:52]:
        pf.on_candle("AAA", c)
    pf.on_candle("AAA", Candle(52, cs[52].ts, 100.0, 100.1, 90.0, 91.0, 100.0))
    day = pf._day("AAA", cs[52].ts)
    assert pf.streams["AAA"].account.latched_days == {}
    assert led.state["latched_days"] == {}
    assert pf.streams["AAA"].account.cash == Decimal("100000")
    assert led.cash() == Decimal("1000")
    assert day in led.state["day_start_equity"]


# ------------------------------------------------------------------ BUG-05
def test_bug05_recovery_day_start_and_idempotent_restarts(tmp_path):
    """Recovery preserves/establishes day_start_equity, enforces daily loss across restarts, and is idempotent."""
    root, led = _fx.book(tmp_path)
    specs = [_fx.spec("AAA"), _fx.spec("BBB")]
    pf = Portfolio(root, led, specs)
    day1_cs = _fx.candles(_fx.TWO_CLOSED_ROWS, "AAA")  # 2026-01-05
    # Run Day 1 through first closed loss (bar 58)
    for c in day1_cs[:60]:
        pf.on_candle("AAA", c)
    cash_after_day1 = led.cash()
    assert cash_after_day1 < Decimal("1000")
    day1 = "2026-01-05"
    assert led.state["day_start_equity"] == {day1: "1000"}

    # Restart and verify repeated recover() is idempotent
    led2 = BookLedger.load(root, "US")
    pf2 = Portfolio(root, led2, specs)
    n1 = pf2.recover()
    seq_after_r1 = led2.state["seq"]
    n2 = pf2.recover()
    assert n1 == n2 == 60
    assert led2.state["seq"] == seq_after_r1
    assert pf2.last_day == day1

    # Next trading day starts at Day 1 ending equity (cash_after_day1), NOT 1000
    t_day2 = datetime(2026, 1, 6, 9, 0, tzinfo=timezone.utc)
    day2_cs = list(_series_from_t0(_fx.OPEN_ROWS, "BBB", t0=t_day2))
    for c in day2_cs[:52]:
        pf2.on_candle("BBB", c)
    day2 = "2026-01-06"
    assert Decimal(led2.state["day_start_equity"][day2]) == cash_after_day1
    assert led2.open_trade is not None and led2.open_trade["instrument"] == "BBB"

    # Crash on open trade on Day 2 (>= 2% of cash_after_day1) -> latches Day 2 cleanly
    c_crash = Candle(52, day2_cs[52].ts, 110.0, 110.1, 108.0, 108.5, 100.0)
    pf2.on_candle("BBB", c_crash)
    assert day2 in led2.state["latched_days"]

    # Restart AFTER latch -> still latched on Day 2 and repeated recover stays idempotent
    led3 = BookLedger.load(root, "US")
    pf3 = Portfolio(root, led3, specs)
    assert pf3.recover() == pf3.recover()
    assert day2 in led3.state["latched_days"]


def test_bug05_recovery_when_crash_before_day_start_write(tmp_path):
    """If process crashes after journaling a new day's candle before DAY_START was saved, recover() establishes SOD."""
    root, led = _fx.book(tmp_path)
    pf = Portfolio(root, led, [_fx.spec("AAA")])
    cs = _fx.candles(_fx.OPEN_ROWS, "AAA")
    for c in cs[:10]:
        pf.on_candle("AAA", c)
    # Simulate a new day candle appended to journal BEFORE _day_rollover saved DAY_START to ledger
    c_day2 = Candle(10, datetime(2026, 1, 6, 9, 0, tzinfo=timezone.utc), 119.0, 119.2, 118.8, 119.0, 100.0)
    root.append_jsonl(
        {"kind": "candle", "instrument": "AAA",
         "candle": {"index": c_day2.index, "ts": c_day2.ts.isoformat(), "o": repr(c_day2.open),
                    "h": repr(c_day2.high), "l": repr(c_day2.low), "c": repr(c_day2.close), "v": repr(c_day2.volume)}},
        "journal", "US.jsonl",
    )
    led2 = BookLedger.load(root, "US")
    assert "2026-01-06" not in led2.state["day_start_equity"]
    pf2 = Portfolio(root, led2, [_fx.spec("AAA")])
    pf2.recover()
    assert led2.state["day_start_equity"]["2026-01-06"] == "1000"
    assert pf2.last_day == "2026-01-06"


def test_bug05_unscorable_candle_never_marks_day_initialized_and_fails_closed(tmp_path):
    """An UNSCORABLE rollover must leave day_start_equity unset, keep last_day unset, and fail closed all day."""
    root, led = _fx.book(tmp_path)
    # Missing mtm_exit_slippage_ticks makes MTM UNSCORABLE whenever a position is open
    sp = InstrumentSpec("AAA", "US", "5m", T.market("AAA"), T.cfg(starting_equity="1000", mtm_exit_slippage_ticks=None))
    pf = Portfolio(root, led, [sp])
    cs1 = _fx.candles(_fx.OPEN_ROWS, "AAA")  # 2026-01-05, opens position at bar 51
    for c in cs1:
        pf.on_candle("AAA", c)
    assert led.open_trade is not None
    assert pf.mtm is not None and pf.mtm["status"] == E.UNSCORABLE

    # Day 2 candle 0 arrives while open trade is UNSCORABLE -> must NOT mark 2026-01-06 initialized!
    idx = len(cs1)
    t_d2 = datetime(2026, 1, 6, 9, 0, tzinfo=timezone.utc)
    pf.on_candle("AAA", Candle(idx, t_d2, 116.5, 116.7, 116.4, 116.6, 100.0))
    assert "2026-01-06" not in led.state["day_start_equity"]
    assert pf.last_day == "2026-01-05"
    assert "2026-01-06" in pf.unscorable_days

    # Close the open trade at a loss on Day 2 candle 1 -> equity becomes scorable ("OK"),
    # yet Day 2 MUST NOT be retroactively marked initialized with post-loss equity!
    pf.on_candle("AAA", Candle(idx + 1, t_d2 + timedelta(minutes=5), 115.0, 115.1, 114.9, 115.0, 100.0))
    assert led.open_trade is None
    pf.on_candle("AAA", Candle(idx + 2, t_d2 + timedelta(minutes=10), 115.1, 115.2, 115.0, 115.1, 100.0))
    assert "2026-01-06" not in led.state["day_start_equity"]

    # Attempting to evaluate a new entry directly on 2026-01-06 must fail closed
    rec = pf.streams["AAA"].records[0]
    fake_rec = replace(
        rec,
        setup_id="test-fail-closed-d2",
        history=rec.history[:-1] + (D.Transition(E.ENTERED, idx + 3, t_d2 + timedelta(minutes=15), None, None, "NORMAL"),),
    )
    decision, detail = pf._entry("AAA", fake_rec)
    assert decision == "REJECTED" and detail is not None and BOOK_MTM_UNSCORABLE in detail

    # Day 3 starts flat and scorable -> Day 3 initializes cleanly
    t_d3 = datetime(2026, 1, 7, 9, 0, tzinfo=timezone.utc)
    pf.on_candle("AAA", Candle(idx + 3, t_d3, 115.2, 115.3, 115.1, 115.2, 100.0))
    assert led.state["day_start_equity"]["2026-01-07"] == str(led.cash())
    assert pf.last_day == "2026-01-07"


def test_bug05_missing_recovery_info_fails_closed(tmp_path):
    """If ledger has trades on a day without day_start_equity (missing recovery info), new entries fail closed."""
    root, led = _fx.book(tmp_path)
    # Book and close a trade on 2026-01-05 WITHOUT calling _day_rollover (simulating missing day_start_equity)
    t_str = "2026-01-05T10:00:00+00:00"
    led.book_entry({
        "setup_id": "S1", "instrument": "AAA", "market": "US_EQUITY", "timeframe": "5m", "side": "BUY",
        "entry_index": 1, "entry_ts": t_str, "entry_open": "100", "entry_fill": "100", "quantity": "1",
        "contract_multiplier": "1", "sl": "95", "tp": "110", "entry_fee": "1", "loss_estimate": "5",
        "required_margin": "20",
    })
    led.book_exit("S1", {
        "status": E.STOPPED_OUT, "exit_index": 2, "exit_ts": t_str, "exit_fill": "95", "exit_gap": False,
        "exit_fee": "1", "gross_pnl": "-5", "realized_pnl": "-7",
    })
    assert "2026-01-05" not in led.state["day_start_equity"]

    pf = Portfolio(root, led, [_fx.spec("AAA")])
    cs = _fx.candles(_fx.TWO_CLOSED_ROWS, "AAA")
    for c in cs[:60]:
        pf.on_candle("AAA", c)
    assert "2026-01-05" not in led.state["day_start_equity"]
    assert led.state["closed_trades"][-1]["setup_id"] == "S1"
    assert [r["code"] for r in led.state["rejections"]] == [BOOK_MTM_UNSCORABLE]


def test_bug05_timezone_and_trading_day_boundaries(tmp_path):
    """Trading-day keys respect exchange timezone and custom CONTINUOUS trading_day_start across UTC midnight."""
    root, led = _fx.book(tmp_path)
    mkt = MarketDataConfig.from_fixture({
        "instrument_id": "AAA",
        "timeframe_seconds": 300,
        "tick_size": 0.01,
        "session": {"kind": "continuous_24_7", "timezone": "America/New_York"},
    })
    # Trading day rolls at 18:00 America/New_York (= 23:00 UTC in January EST)
    ex = T.cfg(starting_equity="1000", trading_day_start="18:00", mtm_exit_slippage_ticks=2)
    pf = Portfolio(root, led, [InstrumentSpec("AAA", "US", "5m", mkt, ex)])

    # 2026-01-05 23:30Z = 18:30 ET on 2026-01-05 -> day "2026-01-05"
    # 2026-01-06 01:00Z = 20:00 ET on 2026-01-05 -> STILL trading day "2026-01-05"
    # 2026-01-06 23:00Z = 18:00 ET on 2026-01-06 -> rolls to trading day "2026-01-06"
    c0 = Candle(0, datetime(2026, 1, 5, 23, 30, tzinfo=timezone.utc), 100.0, 100.5, 99.5, 100.2, 10.0)
    c1 = Candle(1, datetime(2026, 1, 6, 1, 0, tzinfo=timezone.utc), 100.2, 100.6, 99.9, 100.3, 10.0)
    c2 = Candle(2, datetime(2026, 1, 6, 23, 0, tzinfo=timezone.utc), 100.3, 100.7, 100.0, 100.4, 10.0)
    pf.on_candle("AAA", c0)
    pf.on_candle("AAA", c1)
    assert list(led.state["day_start_equity"].keys()) == ["2026-01-05"]
    pf.on_candle("AAA", c2)
    assert list(led.state["day_start_equity"].keys()) == ["2026-01-05", "2026-01-06"]


# ------------------------------------------------------------------ BUG-06
def _us_cfg(**over):
    cfg = {
        "budget": 5000,
        "cash_buffer_pct": 10,
        "max_position_pct": 75,
        "max_order_usd": 4000,
        "min_order_usd": 5,
        "max_loss_per_trade_usd": 50,
        "max_daily_loss_usd": 150,
        "max_trades_per_day": 5,
        "max_orders_per_day": 10,
        "min_reward_risk": 1.0,
        "require_stop": True,
        "no_entries_before": "09:45",
        "no_entries_after": "15:30",
        "allow_short": False,
        "paper": True,
    }
    cfg.update(over)
    return cfg


_NY_NOW = RISK.parse_now("2026-10-19 10:15")


def test_bug06_notional_order_with_valid_reference_price_passes():
    order = {
        "symbol": "AAPL", "side": "buy", "notional": "500", "type": "market", "time_in_force": "day",
        "plan": {"stop": 96.0, "target": 108.0},
    }
    res = RISK.check([order], _us_cfg(), portfolio={"cash": 5000, "positions": []}, prices={"AAPL": 100.0}, now=_NY_NOW)
    assert res["pass"] == 1 and res["block"] == 0
    r = res["results"][0]
    assert r["verdict"] == "PASS"
    assert r["entry_ref"] == 100.0
    assert r["max_loss"] == 20.0
    assert r["reward_risk"] == 2.0


def test_bug06_notional_order_missing_or_invalid_reference_price_blocked(tmp_path):
    order = {
        "symbol": "AAPL", "side": "buy", "notional": "500", "type": "market", "time_in_force": "day",
        "plan": {"stop": 96.0, "target": 108.0},
    }
    # No prices and no plan.entry -> must BLOCK with explicit price reason
    res = RISK.check([order], _us_cfg(), portfolio={"cash": 5000, "positions": []}, prices={}, now=_NY_NOW)
    assert res["block"] == 1 and res["pass"] == 0
    assert any(reason.startswith("price:") for reason in res["results"][0]["reasons"])

    # NaN / zero / negative prices must not act as reference prices
    for bad_px in (0, -10.0, float("nan")):
        res_bad = RISK.check(
            [order], _us_cfg(), portfolio={"cash": 5000, "positions": []}, prices={"AAPL": bad_px}, now=_NY_NOW
        )
        assert res_bad["block"] == 1
        assert any(reason.startswith("price:") for reason in res_bad["results"][0]["reasons"])

    # CLI check exits non-zero (1) on blocked notional order
    orders_p = tmp_path / "orders.json"
    cfg_p = tmp_path / "cfg.json"
    port_p = tmp_path / "port.json"
    orders_p.write_text(json.dumps({"orders": [order]}), encoding="utf-8")
    cfg_p.write_text(json.dumps(_us_cfg()), encoding="utf-8")
    port_p.write_text(json.dumps({"cash": 5000, "positions": []}), encoding="utf-8")
    rc = RISK.main([
        "--orders", str(orders_p), "--config", str(cfg_p), "--portfolio", str(port_p),
        "--prices", str(tmp_path / "missing_prices.json"), "--state", str(tmp_path / "missing_state.json"),
        "--now", "2026-10-19 10:15", "--no-write",
    ])
    assert rc == 1


def test_bug06_notional_order_invalid_stop_direction_blocked():
    buy_bad_stop = {
        "symbol": "AAPL", "side": "buy", "notional": "500", "type": "market", "time_in_force": "day",
        "plan": {"stop": 102.0, "target": 110.0},
    }
    res_b = RISK.check([buy_bad_stop], _us_cfg(), portfolio={"cash": 5000, "positions": []},
                       prices={"AAPL": 100.0}, now=_NY_NOW)
    assert res_b["block"] == 1 and any(r.startswith("stop:") for r in res_b["results"][0]["reasons"])

    sell_bad_stop = {
        "symbol": "AAPL", "side": "sell", "notional": "500", "type": "market", "time_in_force": "day",
        "plan": {"stop": 98.0, "target": 90.0},
    }
    res_s = RISK.check([sell_bad_stop], _us_cfg(allow_short=True), portfolio={"cash": 5000, "positions": []},
                       prices={"AAPL": 100.0}, now=_NY_NOW)
    assert res_s["block"] == 1 and any(r.startswith("stop:") for r in res_s["results"][0]["reasons"])


def test_bug06_notional_order_excessive_per_trade_risk_blocked():
    # $2,000 @ $100 = 20 shares, stop $96 -> $4/share * 20 = $80 > $50 max_loss_per_trade_usd
    order = {
        "symbol": "AAPL", "side": "buy", "notional": "2000", "type": "market", "time_in_force": "day",
        "plan": {"stop": 96.0, "target": 108.0},
    }
    res = RISK.check([order], _us_cfg(), portfolio={"cash": 5000, "positions": []}, prices={"AAPL": 100.0}, now=_NY_NOW)
    assert res["block"] == 1 and any(r.startswith("loss:") for r in res["results"][0]["reasons"])


def test_bug06_notional_order_insufficient_reward_risk_blocked():
    # entry=100, stop=96 (risk=4), target=102 (reward=2) -> RR=0.5 < min_reward_risk 1.0
    order = {
        "symbol": "AAPL", "side": "buy", "notional": "500", "type": "market", "time_in_force": "day",
        "plan": {"stop": 96.0, "target": 102.0},
    }
    res = RISK.check([order], _us_cfg(), portfolio={"cash": 5000, "positions": []}, prices={"AAPL": 100.0}, now=_NY_NOW)
    assert res["block"] == 1 and any(r.startswith("reward:risk:") for r in res["results"][0]["reasons"])


def test_bug06_notional_order_daily_loss_already_breached_blocked():
    state = {
        "orders": [
            {"status": "placed", "date": "2026-10-19", "symbol": "MSFT", "side": "buy",
             "kind": "entry", "max_loss": 150.0},
        ],
    }
    order = {
        "symbol": "AAPL", "side": "buy", "notional": "500", "type": "market", "time_in_force": "day",
        "plan": {"stop": 96.0, "target": 108.0},
    }
    res = RISK.check([order], _us_cfg(), portfolio={"cash": 5000, "positions": []},
                       prices={"AAPL": 100.0}, state=state, now=_NY_NOW)
    assert res["block"] == 1 and any(r.startswith("daily loss:") for r in res["results"][0]["reasons"])

    # Even with require_stop=False (no stop on order), already-breached daily loss must still BLOCK
    no_stop = {"symbol": "NVDA", "side": "buy", "notional": "500", "type": "market", "time_in_force": "day"}
    res_ns = RISK.check([no_stop], _us_cfg(require_stop=False), portfolio={"cash": 5000, "positions": []},
                          prices={"NVDA": 100.0}, state=state, now=_NY_NOW)
    assert res_ns["block"] == 1 and any(r.startswith("daily loss:") for r in res_ns["results"][0]["reasons"])
