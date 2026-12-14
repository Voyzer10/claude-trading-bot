"""Batch B static-analysis & lifecycle-safety regression tests for scanner_v6/exit/execution.py."""
from __future__ import annotations

import importlib.util
import os
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scanner_v6.data.candle_models import Candle  # noqa: E402
from scanner_v6.entry import confirmation as D  # noqa: E402
from scanner_v6.exit import execution as E  # noqa: E402
from scanner_v6.exit.execution_config import ExecutionConfig  # noqa: E402
from scanner_v6.models import EventStamp, LiquidityPool, PoolSide  # noqa: E402


def _load_test_execution():
    path = os.path.join(ROOT, "tests", "scanner_v6", "test_execution.py")
    spec = importlib.util.spec_from_file_location("scanner_v6_test_execution_batch_b", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_TX = _load_test_execution()
MTM_CFG = _TX.MTM_CFG
T0 = _TX.T0
TF = _TX.TF
TWO_CLOSED = _TX.TWO_CLOSED
cfg = _TX.cfg
market = _TX.market
run = _TX.run


def _make_stream(conf: ExecutionConfig | None = None, tick: float | None = 0.01) -> E.ExecutionStream:
    return E.ExecutionStream("TEST-BUY", TF, market("TEST-BUY", tick=tick), conf or cfg(**MTM_CFG))


def _make_record(
    status: str = E.ENTERED,
    *,
    entry_fill: Decimal | None = Decimal("100.00"),
    quantity: Decimal | None = Decimal("10"),
    entry_fee: Decimal | None = Decimal("1.00"),
    sl: Decimal | None = Decimal("95.00"),
    tp: Decimal | None = Decimal("110.00"),
    confirmation_close: Decimal | None = Decimal("100.00"),
    max_adverse_gap: Decimal | None = Decimal("1.00"),
    expected_entry_ts: datetime | None = None,
    realized_pnl: Decimal | None = None,
) -> E.TradeRecord:
    exp_ts = expected_entry_ts if expected_entry_ts is not None else T0 + timedelta(minutes=5)
    return E.TradeRecord(
        setup_id="setup:1",
        setup_key=("bos:1", "sweep:1"),
        side=E.BUY,
        group_id="sweep:1",
        pattern_id="pat:1",
        confirmation_id="conf:1",
        sweep_index=0,
        confirmation_index=1,
        status=status,
        history=(D.Transition(status, 1, T0),),
        sl=sl,
        tp=tp,
        confirmation_close=confirmation_close,
        max_adverse_gap=max_adverse_gap,
        expected_entry_ts=exp_ts,
        entry_index=2 if status == E.ENTERED else None,
        entry_fill=entry_fill,
        quantity=quantity,
        entry_fee=entry_fee,
        realized_pnl=realized_pnl,
    )


def _register_open(st: E.ExecutionStream, rec: E.TradeRecord) -> E.TradeRecord:
    st._pos[rec.setup_id] = len(st.records)
    st.records.append(rec)
    st.account.position = rec.setup_id
    st.account.intervals.append((T0, None, rec.setup_id))
    return rec


# 1. estimate_exit on non-entered TradeRecord
@pytest.mark.parametrize("bad_status", [E.CONFIRMED, E.NO_TRADE, E.EXPIRED, E.INVALIDATED])
def test_batch_b_estimate_exit_non_entered_record_returns_unscorable(bad_status: str) -> None:
    st = _make_stream()
    rec = _make_record(status=bad_status)
    status, est, reason = st.estimate_exit(rec, Decimal("102.00"), at=T0)
    assert status == E.UNSCORABLE
    assert est is None
    assert reason is not None and "entered TradeRecord" in reason


# 2. Missing entry_fill
def test_batch_b_estimate_exit_missing_entry_fill_returns_unscorable() -> None:
    st = _make_stream()
    rec = _make_record(status=E.ENTERED, entry_fill=None, quantity=Decimal("5"))
    status, est, reason = st.estimate_exit(rec, Decimal("102.00"), at=T0)
    assert status == E.UNSCORABLE
    assert est is None
    assert reason is not None and "entry_fill" in reason


# 3. Missing quantity
def test_batch_b_estimate_exit_missing_quantity_returns_unscorable() -> None:
    st = _make_stream()
    rec = _make_record(status=E.ENTERED, entry_fill=Decimal("100.00"), quantity=None)
    status, est, reason = st.estimate_exit(rec, Decimal("102.00"), at=T0)
    assert status == E.UNSCORABLE
    assert est is None
    assert reason is not None and "quantity" in reason


# 4. Incomplete configuration
def test_batch_b_incomplete_configuration_raises_lifecycle_error() -> None:
    st_no_entry = _make_stream(conf=cfg(entry_ticks=None))
    assert "entry_ticks" in st_no_entry.missing
    with pytest.raises(E.LifecycleError, match="incomplete execution configuration"):
        st_no_entry._ready()

    st_no_stop = _make_stream(conf=cfg(stop_exit_ticks=None))
    _register_open(st_no_stop, _make_record())
    c = Candle(2, T0 + timedelta(minutes=10), 100.0, 101.0, 94.0, 99.0)
    with pytest.raises(E.LifecycleError, match="stop_exit_ticks"):
        st_no_stop._exit(c)
    with pytest.raises(E.LifecycleError, match="stop_exit_ticks"):
        st_no_stop._flat_fill(E.BUY, Decimal("100.00"))

    st_no_fee = _make_stream(conf=cfg(fee_schedule=None))
    rec2 = _register_open(st_no_fee, _make_record())
    with pytest.raises(E.LifecycleError, match="fee_schedule"):
        st_no_fee._close(rec2, c, E.STOPPED_OUT, Decimal("94.99"), False, T0 + timedelta(minutes=15), None, ())


# 5. Unscorable market data / MTM config
def test_batch_b_estimate_exit_unscorable_market_or_mtm_config() -> None:
    rec = _make_record()
    st_ok = _make_stream(conf=cfg(**MTM_CFG))
    st, est, why = st_ok.estimate_exit(rec, None, at=T0)
    assert st == E.UNSCORABLE and est is None and why is not None and "mark" in why

    st_no_slip = _make_stream(conf=cfg(mtm_exit_slippage_ticks=None))
    st, est, why = st_no_slip.estimate_exit(rec, Decimal("101.00"), at=T0)
    assert st == E.UNSCORABLE and est is None and why is not None and "mtm_exit_slippage_ticks" in why

    st_no_tick = _make_stream(conf=cfg(**MTM_CFG), tick=None)
    st, est, why = st_no_tick.estimate_exit(rec, Decimal("101.00"), at=T0)
    assert st == E.UNSCORABLE and est is None and why is not None and "tick_size" in why


# 6. Missing realized_pnl during finalize_end_of_data
def test_batch_b_finalize_end_of_data_missing_realized_pnl_raises_lifecycle_error() -> None:
    st = _make_stream()
    broken_closed = _make_record(status=E.STOPPED_OUT, realized_pnl=None)
    st._pos[broken_closed.setup_id] = 0
    st.records.append(broken_closed)
    with pytest.raises(E.LifecycleError, match="realized_pnl"):
        st.finalize_end_of_data()


# 7. Optional confirmation/setup IDs & expected_entry_ts / confirmed_index missing
def test_batch_b_optional_ids_and_phase2_entry_ts_and_pool_confirmed_index_guards() -> None:
    st = _make_stream()
    missing_id_setup = cast(
        D.SetupRecord,
        type(
            "_DummySetup",
            (),
            {
                "setup_id": "",
                "confirmed_pattern_id": "pat:1",
                "confirmation_id": "conf:1",
                "status": D.CONFIRMED,
                "key": ("bos:1", "sweep:1"),
                "setup_side": E.BUY,
                "group_id": "sweep:1",
                "sweep_index": 0,
                "history": (D.Transition(D.CONFIRMED, 5, T0),),
                "data_state": D.NORMAL,
            },
        )(),
    )
    assert st.intake(missing_id_setup, 5) is None
    assert len(st.intake_diagnostics) == 1
    assert st.intake_diagnostics[0].code == E.INTAKE_MISSING_SETUP_ID

    rec_no_ts = E.TradeRecord(
        setup_id="setup:no_ts",
        setup_key=("bos:1", "sweep:1"),
        side=E.BUY,
        group_id="sweep:1",
        pattern_id="pat:1",
        confirmation_id="conf:1",
        sweep_index=0,
        confirmation_index=1,
        status=E.CONFIRMED,
        history=(D.Transition(E.CONFIRMED, 1, T0),),
        expected_entry_ts=None,
    )
    st._pos[rec_no_ts.setup_id] = len(st.records)
    st.records.append(rec_no_ts)
    c = Candle(2, T0 + timedelta(minutes=10), 100.0, 101.0, 99.0, 100.5)
    with pytest.raises(E.LifecycleError, match="expected_entry_ts"):
        st._phase2(rec_no_ts.setup_id, c)

    bad_pool = LiquidityPool(id="pool:bad", stamp=EventStamp(1, T0), side=PoolSide.ABOVE, price=105.0)
    st.d.setup_stream.liquidity.pools.append(bad_pool)
    with pytest.raises(E.LifecycleError, match="confirmed_index"):
        st._pools()


# 8. Optional stop/gap fields missing + entry_ticks=None exit path
def test_batch_b_optional_stop_gap_fields_and_entry_ticks_none_exit_path() -> None:
    st = _make_stream()
    rec_no_sl = _make_record(status=E.CONFIRMED, sl=None)
    st._pos[rec_no_sl.setup_id] = len(st.records)
    st.records.append(rec_no_sl)
    c_entry = Candle(2, T0 + timedelta(minutes=5), 100.0, 101.0, 99.0, 100.5)
    with pytest.raises(E.LifecycleError, match="phase-1 SL or gap levels"):
        st._phase2(rec_no_sl.setup_id, c_entry)

    c = Candle(2, T0 + timedelta(minutes=10), 100.0, 101.0, 99.0, 100.5)

    rec_open_no_tp = _make_record(status=E.ENTERED, tp=None)
    st2 = _make_stream()
    _register_open(st2, rec_open_no_tp)
    with pytest.raises(E.LifecycleError, match="missing SL/TP"):
        st2._exit(c)

    rec_open_no_fee = _make_record(status=E.ENTERED, entry_fee=None)
    st3 = _make_stream()
    _register_open(st3, rec_open_no_fee)
    with pytest.raises(E.LifecycleError, match="entry fill, quantity, or fee"):
        st3._close(rec_open_no_fee, c, E.STOPPED_OUT, Decimal("94.99"), False, T0 + timedelta(minutes=15), None, ())

    # Open position still exits cleanly even if non-exit field entry_ticks is None
    st_exit_only = _make_stream(conf=cfg(entry_ticks=None))
    rec_valid = _register_open(st_exit_only, _make_record())
    exit_c = Candle(2, T0 + timedelta(minutes=10), 100.0, 100.5, 94.0, 99.0)
    closed = st_exit_only._exit(exit_c)
    assert closed is not None
    assert closed.setup_id == rec_valid.setup_id
    assert closed.status == E.STOPPED_OUT
    assert closed.realized_pnl is not None


# 9. Daily-loss behavior after lifecycle validation
def test_batch_b_daily_loss_unscorable_reason_and_missing_trading_day() -> None:
    st_no_day = _make_stream(conf=cfg(trading_day_start=None, **MTM_CFG))
    status, why = st_no_day._daily_loss(T0 + timedelta(minutes=5), 1)
    assert status == E.UNSCORABLE
    assert why is not None and "trading day unavailable" in why

    st = _make_stream()
    res, reason = st._measure("2026-01-05", T0, 5, E.UNSCORABLE, None, None)
    assert res == E.UNSCORABLE
    assert reason == "equity measurement is UNSCORABLE"
    assert st.account.unscorable_days["2026-01-05"] == (5, "equity measurement is UNSCORABLE")

    res2, reason2 = st._measure("2026-01-05", T0, 6, "OK", Decimal("100000"), None)
    assert res2 == E.UNSCORABLE
    assert reason2 is not None and "equity measurement is UNSCORABLE" in reason2


# 10. Existing valid BUY/SELL financial output parity against baseline
def test_batch_b_financial_output_parity_buy_and_sell_two_closed() -> None:
    expected = {
        "BUY": {
            "records": [
                (
                    "setup:sweep:SSL:47:pattern:T-BUY:5m:48:ENGULFING",
                    "STOPPED_OUT", "116.46", "115.26", "119.69", "810",
                    "9.43", "115.25", "9.34", "-980.10", "-998.87",
                ),
                (
                    "setup:sweep:BSL:68:pattern:T-BUY:5m:69:ENGULFING",
                    "TARGET_HIT", "115.64", "116.07", "114.51", "2137",
                    "24.71", "114.51", "24.47", "2414.81", "2365.63",
                ),
            ],
            "eod": (2, "1366.76", "101366.76"),
        },
        "SELL": {
            "records": [
                (
                    "setup:sweep:BSL:47:pattern:T-SELL:5m:48:ENGULFING",
                    "STOPPED_OUT", "83.54", "84.74", "80.31", "815",
                    "6.81", "84.75", "6.91", "-986.15", "-999.87",
                ),
                (
                    "setup:sweep:SSL:68:pattern:T-SELL:5m:69:ENGULFING",
                    "TARGET_HIT", "84.36", "83.93", "85.49", "2167",
                    "18.28", "85.49", "18.53", "2448.71", "2411.90",
                ),
            ],
            "eod": (2, "1412.03", "101412.03"),
        },
    }
    for side in ("BUY", "SELL"):
        rows = _TX.BASE + _TX.CONFIRM + list(TWO_CLOSED)
        if side == "SELL":
            rows = _TX.mirror(rows)
        ins = f"T-{side}"
        rep = E.analyze_execution(_TX.series(rows, ins), ins, TF, market(ins), cfg(**MTM_CFG))
        got_recs = [
            (
                r.setup_id, r.status, str(r.entry_fill), str(r.sl), str(r.tp),
                str(r.quantity), str(r.entry_fee), str(r.exit_fill), str(r.exit_fee),
                str(r.gross_pnl), str(r.realized_pnl),
            )
            for r in rep.records
        ]
        e = rep.end_of_data
        got_eod = (e.closed_trades, str(e.realized_pnl), str(e.cash))
        assert got_recs == expected[side]["records"]
        assert got_eod == expected[side]["eod"]
