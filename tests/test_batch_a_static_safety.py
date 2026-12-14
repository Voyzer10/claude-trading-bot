"""Batch A static-analysis & Optional-safety regression tests for paper.py, v6_runtime/portfolio.py,
and us/trader-risk/check.py."""
from __future__ import annotations

import datetime as dt
import importlib.util
import os
import sys
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
V6_TESTS = os.path.join(ROOT, "tests", "v6_runtime")
for p in (ROOT, V6_TESTS):
    if p not in sys.path:
        sys.path.insert(0, p)


def _load_mod(mod_name: str, *parts: str):
    path = os.path.join(ROOT, *parts)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_fx = _load_mod("_fx_batch_a", "tests", "v6_runtime", "_fx.py")
import paper as P  # noqa: E402
import scanner_v4 as V4  # noqa: E402
import scanner_v6_bridge as V6B  # noqa: E402
from scanner_v6.data.candle_models import Candle  # noqa: E402
from scanner_v6.entry import confirmation as D  # noqa: E402
from scanner_v6.exit import execution as E  # noqa: E402
from v6_runtime.ledger import BookLedger, LedgerCorrupt  # noqa: E402
from v6_runtime.paths import DataRoot  # noqa: E402
from v6_runtime.portfolio import Portfolio  # noqa: E402


RISK = _load_mod("trader_risk_check_batch_a", "us", "trader-risk", "check.py")


# ------------------------------------------------------------------ paper.py
def test_batch_a_option_setup_trace_args_independent_and_honest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """trace_st / trace_rs / trace_lvl work independently, and Agents 6/7 are not marked PASS unless checks ran."""
    monkeypatch.chdir(tmp_path)
    cfg = P.load_config()
    acc = dict(cfg["accounts"]["USFNO"], trade_setups=False, scanner_version="v6")
    op = {
        "name": "QQQ261127C00500000", "kind": "CE", "premium": 2.0, "stop": 1.5,
        "target": 3.5, "lot": 100, "iv": 0.22, "delta": 0.5, "expiry": "2026-11-27",
    }
    setup = {"setup": "v6_smc_long", "side": "long", "price": 500.0, "stop": 495.0, "target": 510.0}
    monkeypatch.setattr(P, "v4_timemachine", lambda *a, **kw: "mock_tm")

    # 1. trace_st only (trace_rs=None, trace_lvl=None) with trade_setups=False
    st_only: Dict[int, str] = {}
    calls: list[tuple[object, ...]] = []
    res = P._option_setup(
        {}, lambda r, w, stopped_agent=None: calls.append((r, w, stopped_agent)) or r,
        cfg, acc, "QQQ", setup, op, "v6", None, {}, mk="USOPT",
        trace_st=st_only, trace_rs=None, trace_lvl=None,
    )
    assert res == "LOG ONLY"
    assert st_only[4] == "PASS" and st_only[5] == "PASS"
    assert st_only[6] == "NOT_EVALUATED" and st_only[7] == "NOT_EVALUATED"
    assert st_only[8] == "NOT_EVALUATED" and st_only[9] == "NO_POSITION"

    # 2. trace_rs only (trace_st=None, trace_lvl=None) with broker PaperError -> stopped_agent=8 still forwarded
    rs_only: Dict[int, str] = {}
    acc_live = dict(acc, trade_setups=True)
    monkeypatch.setattr(P, "cmd_buy", lambda *a, **kw: (_ for _ in ()).throw(P.PaperError("daily loss")))
    calls.clear()
    res_blk = P._option_setup(
        {}, lambda r, w, stopped_agent=None: calls.append((r, w, stopped_agent)) or r,
        cfg, acc_live, "QQQ", setup, op, "v6", None, {}, mk="USOPT",
        trace_st=None, trace_rs=rs_only, trace_lvl=None,
    )
    assert res_blk == "blocked" and calls[-1][2] == 8
    assert 4 in rs_only and 5 in rs_only and 6 not in rs_only and 7 not in rs_only


def test_batch_a_missing_datetime_and_missing_reval_fail_safely(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing first_trigger timestamp or None reval result never raises TypeError/NoneType errors."""
    monkeypatch.chdir(tmp_path)
    cfg = P.load_config()
    cfg["accounts"]["US"].update({"scanner_version": "v4", "trade_setups": False})
    cfg["accounts"]["INDIA"].update({"scanner_version": "v6", "trade_setups": False, "v6_max_adverse_gap_r": 2.0})
    P.save_json(P.CONFIG, cfg)

    monkeypatch.setattr(V4, "chart_state", lambda *a, **kw: (None, None))
    monkeypatch.setattr(V4, "chart_open", lambda *a, **kw: [])
    monkeypatch.setattr(P, "first_trigger", lambda *a, **kw: None)
    rec_v4 = P.setup_decision("US", "AAPL", {
        "setup": "v4_primary_long", "side": "long", "price": 100.0, "stop": 98.0, "target": 104.0,
        "v4_signal_at": "2026-11-26T10:00:00+00:00", "bar_end": "not-an-iso-bar-end",
    }, news=[])
    assert rec_v4["result"] == "LOG ONLY"

    monkeypatch.setattr(V6B, "revalidate_v6_levels", lambda *a, **kw: (None, None))
    rec_v6 = P.setup_decision("NSE", "RELIANCE", {
        "setup": "v6_smc_long", "side": "long", "price": 100.0, "stop": 98.0, "target": 104.0,
        "_exec_price": 100.2,
        "details": {"sweep_low": 98.0, "sweep_high": 100.0, "tick": "0.05", "pools_snapshot": []},
    }, news=[])
    assert rec_v6["result"] == "skipped"
    tr = {t["agent_id"]: t for t in rec_v6["trace"]}
    assert tr[4]["status"] == "REJECT"


# ------------------------------------------------------------------ v6_runtime/portfolio.py
def _sample_trade_record(
    *,
    setup_id: str = "S-A1",
    entry_fill: Decimal | None = Decimal("100"),
    required_margin: Decimal | None = Decimal("20"),
) -> E.TradeRecord:
    ts = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    hist = (D.Transition(E.ENTERED, 51, ts, "conf:1", None, D.NORMAL),)
    return E.TradeRecord(
        setup_id=setup_id, setup_key=("BUY", "51"), side="BUY", group_id="G1", pattern_id="P1",
        confirmation_id="C1", sweep_index=47, confirmation_index=50, status=E.ENTERED, history=hist,
        entry_index=51, entry_open=Decimal("100"), entry_fill=entry_fill,
        quantity=Decimal("1"), sl=Decimal("95"), tp=Decimal("110"),
        entry_fee=Decimal("1"), loss_estimate=Decimal("5"), net_rr=Decimal("2"),
        required_margin=required_margin, risk_budget=Decimal("10"),
    )


def test_batch_a_portfolio_guards_against_unbound_reason_and_missing_fields(tmp_path: Path) -> None:
    """Missing TradeRecord fill fields or EOD_FLATTEN with c=None raise LedgerCorrupt cleanly."""
    root, led = _fx.book(tmp_path)
    pf = Portfolio(root, led, [_fx.spec("AAA")])
    led.mark_day_start("2026-01-05", Decimal("1000"))

    # Normal rejection records a well-defined reason string
    bad_margin_rec = _sample_trade_record(required_margin=Decimal("50000"))
    decision, detail = pf._entry("AAA", bad_margin_rec)
    assert decision == "REJECTED" and detail is not None and "required margin" in detail

    # Entry with missing required fill field fails closed with LedgerCorrupt instead of TypeError
    missing_fill_rec = _sample_trade_record(setup_id="S-MISS-FILL", entry_fill=None)
    with pytest.raises(LedgerCorrupt, match="missing required fill fields"):
        pf._entry("AAA", missing_fill_rec)

    # Book a valid open trade, then verify EOD_FLATTEN with c=None fails closed with LedgerCorrupt
    valid_rec = _sample_trade_record(setup_id="S-VALID")
    assert pf._entry("AAA", valid_rec) == ("BOOKED", None)

    ts_exit = datetime(2026, 1, 5, 15, 55, tzinfo=timezone.utc)
    eod_rec = replace(
        valid_rec,
        status=E.EOD_FLATTEN,
        history=valid_rec.history + (D.Transition(E.EOD_FLATTEN, 70, ts_exit, None, None, D.NORMAL),),
        exit_index=70, exit_fill=Decimal("101"), exit_gap=False,
        exit_fee=Decimal("0"), gross_pnl=Decimal("1"), realized_pnl=Decimal("0"),
    )
    with pytest.raises(LedgerCorrupt, match="requires a candle"):
        pf._exit("AAA", None, eod_rec)

    # STOPPED_OUT missing sl (exit reference) fails closed cleanly
    stop_no_sl = replace(
        valid_rec,
        status=E.STOPPED_OUT, sl=None,
        history=valid_rec.history + (D.Transition(E.STOPPED_OUT, 70, ts_exit, None, None, D.NORMAL),),
        exit_index=70, exit_fill=Decimal("95"), exit_gap=False,
        exit_fee=Decimal("0"), gross_pnl=Decimal("-5"), realized_pnl=Decimal("-6"),
    )
    with pytest.raises(LedgerCorrupt, match="missing exit reference price"):
        pf._exit("AAA", Candle(70, ts_exit, 96.0, 96.5, 94.5, 95.0, 10.0), stop_no_sl)


# ------------------------------------------------------------------ us/trader-risk/check.py
def test_batch_a_risk_check_utcoffset_none_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    """parse_now and parse_utc do not crash if dt.tzinfo.utcoffset() returns None."""
    class _NullOffsetTz(dt.tzinfo):
        def utcoffset(self, dt_obj):
            return None

        def dst(self, dt_obj):
            return None

        def tzname(self, dt_obj):
            return "NULL"

    class _FakeDateTime(dt.datetime):
        @classmethod
        def fromisoformat(cls, date_string: str, /) -> "_FakeDateTime":
            return cls(2026, 10, 19, 10, 15, tzinfo=_NullOffsetTz())

    monkeypatch.setattr(RISK.datetime, "datetime", _FakeDateTime)
    parsed_now = RISK.parse_now("2026-10-19 10:15")
    assert parsed_now == dt.datetime(2026, 10, 19, 14, 15)  # 10:15 EDT -> 14:15 UTC
    assert RISK.parse_utc("2026-10-19 10:15") is None
