"""Batch D1 runtime-safety regression tests for live trading and market-data paths."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _load_mod(mod_name: str, *parts: str):
    path = os.path.join(ROOT, *parts)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


import auto_crypto as AC  # noqa: E402
import fno as FNO  # noqa: E402
import kite_ticker as KT  # noqa: E402
import live as LIVE  # noqa: E402
import pov as POV  # noqa: E402
import scan_crypto as SC  # noqa: E402
import scanner_v4 as SV4  # noqa: E402
import scanner_v6_bridge as V6B  # noqa: E402

US_EXIT = _load_mod("us_trader_exit_d1", "us", "trader-exit", "exit.py")
US_TM = _load_mod("us_trader_tm_d1", "us", "trader-timemachine", "timemachine.py")


# ------------------------------------------------------------------ Issue 1: fno.quote() -> delta() shadowing
def test_issue1_fno_quote_reaches_delta_on_live_kite_and_preserves_bs(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 11, 10, 9, 30, tzinfo=timezone.utc)

    class _FakeKite:
        def quotes(self, keys: List[str]) -> Dict[str, Any]:
            return {keys[0]: (152.5, now, {"oi": 1200, "volume": 340})}

        def tick_price(self, key: str):
            return None

    monkeypatch.setattr(FNO, "yahoo_last", lambda sym: (24800.0, now, 24750.0) if "NSE" in sym else (14.5, now, 14.0))
    inst = "NIFTY-20261124-25000-CE"
    expected_delta = round(FNO.delta(inst, now), 3)

    monkeypatch.setattr(FNO, "_kite", lambda: _FakeKite())
    px_live, qt_live, src_live, extra_live = FNO.quote(inst, now_utc=now)
    assert px_live == 152.5 and qt_live == now and src_live == "Zerodha live"
    assert extra_live["oi"] == 1200 and extra_live["volume"] == 340
    assert extra_live["delta"] == expected_delta

    monkeypatch.setattr(FNO, "_kite", lambda: None)
    px_bs, _, src_bs, extra_bs = FNO.quote(inst, now_utc=now, prefer_nse=False)
    assert src_bs.startswith("model (Black-Scholes")
    assert px_bs >= 0.05 and extra_bs["delta"] == expected_delta


# ------------------------------------------------------------------ Issue 2: pov.charts() tuple unpacking
def test_issue2_pov_charts_handles_multi_symbol_and_empty_crypto_universe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(POV, "LEDGER", str(tmp_path / "missing_ledger.json"))
    monkeypatch.setattr(SC, "universe", lambda: (["BTC", "ETH", "SOL"], "test"))
    multi = POV.charts()
    crypto_multi = [item for item in multi if item[1] == "CRYPTO"]
    assert crypto_multi == [
        ("CRYPTO:BTC", "CRYPTO", "BTC"),
        ("CRYPTO:ETH", "CRYPTO", "ETH"),
        ("CRYPTO:SOL", "CRYPTO", "SOL"),
    ]

    monkeypatch.setattr(SC, "universe", lambda: ([], "empty"))
    empty = POV.charts()
    assert [item for item in empty if item[1] == "CRYPTO"] == []
    assert ("NSE:NIFTY50", "INDEX", "NIFTY50") in empty


# ------------------------------------------------------------------ Issue 3: kite_ticker.resubscribe()
def test_issue3_kite_ticker_resubscribe_removes_stale_and_preserves_retained_and_remapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeWS:
        def __init__(self) -> None:
            self.sent: List[Dict[str, Any]] = []

        def send(self, payload: str) -> None:
            self.sent.append(json.loads(payload))

    desired: Dict[int, str] = {101: "NSE:AAA", 102: "NSE:BBB", 103: "NFO:OPT1"}
    monkeypatch.setattr(KT, "wanted", lambda: dict(desired))
    monkeypatch.setattr(KT, "log", lambda *_a, **_kw: None)

    tk = KT.Ticker()
    ws = _FakeWS()
    monkeypatch.setattr(tk, "ws", ws)
    tk.resubscribe()
    tk.ticks = {
        "NSE:AAA": {"ltp": 100.0},
        "NSE:BBB": {"ltp": 200.0},
        "NFO:OPT1": {"ltp": 50.0},
    }

    # Retain 101 ("NSE:AAA"), remove 102 ("NSE:BBB"), replace 103->105 ("NFO:OPT1"), add 104 ("NSE:CCC")
    ws.sent.clear()
    desired = {101: "NSE:AAA", 104: "NSE:CCC", 105: "NFO:OPT1"}
    tk.resubscribe()

    assert tk.sub == {101, 104, 105}
    assert {"a": "subscribe", "v": [104, 105]} in ws.sent
    assert {"a": "unsubscribe", "v": [102, 103]} in ws.sent
    assert "NSE:BBB" not in tk.ticks
    assert tk.ticks["NSE:AAA"] == {"ltp": 100.0}
    assert tk.ticks["NFO:OPT1"] == {"ltp": 50.0}


# ------------------------------------------------------------------ Issue 4: live.py cold start + run_now
def test_issue4_live_positions_only_and_run_now_state_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LIVE, "paper_snapshot", lambda: {"open": [], "closed": []})
    fresh_state: Dict[str, Any] = {}
    LIVE.positions_only(fresh_state)
    assert fresh_state["markets"] == {}
    assert fresh_state["errors"] == []

    null_markets: Dict[str, Any] = {"markets": None}
    LIVE.positions_only(null_markets)
    assert null_markets["markets"] == {}

    monkeypatch.setattr(LIVE, "load_state", lambda: {})
    monkeypatch.setattr(LIVE, "save_state", lambda _st: None)
    monkeypatch.setattr(LIVE, "notify", lambda _st: None)
    monkeypatch.setattr(LIVE, "log", lambda *_a, **_kw: None)
    monkeypatch.setattr(LIVE, "heartbeat", lambda *_a, **_kw: "hb")
    monkeypatch.setattr(LIVE, "read_control", lambda: {"paused": True})
    monkeypatch.setattr(LIVE, "crypto_wake", lambda now, _a: now + LIVE.timedelta(seconds=5))

    cmd_flag = tmp_path / "commands.jsonl"
    cmd_flag.write_text('{"action":"run_now"}\n', encoding="utf-8")
    monkeypatch.setattr(LIVE, "COMMANDS", str(cmd_flag))
    monkeypatch.setattr(LIVE.os.path, "exists", lambda p: str(p) == str(cmd_flag) if p == LIVE.COMMANDS else False)

    calls = {"n": 0}

    def _run_commands(state: Dict[str, Any]) -> bool:
        calls["n"] += 1
        if calls["n"] == 2:
            return True
        if calls["n"] >= 3:
            raise KeyboardInterrupt()
        return False

    monkeypatch.setattr(LIVE, "run_commands", _run_commands)
    monkeypatch.setattr(LIVE.time, "sleep", lambda _s: None)
    rc = LIVE.main(["--markets", "CRYPTO", "--interval", "300"])
    assert rc == 0

    # Recovered state with intraday CRYPTO dict resets as_of on run_now
    recovered: Dict[str, Any] = {"markets": {"CRYPTO": {"intraday": {"as_of": "2026-11-10T09:15:00+00:00"}}}}
    calls["n"] = 0
    monkeypatch.setattr(LIVE, "load_state", lambda: recovered)
    rc2 = LIVE.main(["--markets", "CRYPTO", "--interval", "300"])
    assert rc2 == 0
    assert recovered["markets"]["CRYPTO"]["intraday"]["as_of"] is None


# ------------------------------------------------------------------ Issue 5: scanner_v4._latest() secondary BOS
def test_issue5_scanner_v4_latest_and_replace_use_prim_bos_for_secondary_trades() -> None:
    secondary_tr: Dict[str, Any] = {"i": 30, "kind": "secondary", "prim_bos": 12}
    primary_tr: Dict[str, Any] = {"i": 15, "kind": "primary", "bos": 10}
    fallback_tr: Dict[str, Any] = {"i": 22, "kind": "secondary", "prim_bos": None}
    assert SV4._open_bos(secondary_tr) == 12
    assert SV4._open_bos(primary_tr) == 10
    assert SV4._open_bos(fallback_tr) == 22

    class _Side:
        def __init__(self, trig: List[Dict[str, Any]]) -> None:
            self.trig = trig

    class _Ctx:
        def __init__(self) -> None:
            self.bars = [(0, 100.0, 102.0, 99.0, 101.0, 1.0)] * 40
            self.sh_known: List[List[Any]] = [[] for _ in range(40)]
            self.sl_known: List[List[Any]] = [[] for _ in range(40)]
            self.high = [102.0] * 40
            self.low = [99.0] * 40

    class _Src:
        def __init__(self, ctx: _Ctx) -> None:
            self.bars = ctx.bars
            self.ctx = ctx

    fake_ctx = _Ctx()
    fake_src = _Src(fake_ctx)
    trig_mid = {"i": 25, "bos": 20, "side": "long", "entry": 101.0, "stop": 99.0, "target": 105.0}
    orig_fill = SV4._fill
    try:
        SV4._fill = lambda *_a, **_kw: (None, "pending")
        res_latest = SV4._latest(
            [secondary_tr], [_Side([trig_mid]), _Side([])], [fake_src, fake_src],
            [1] * 40, 31, False, {"latest_bos": True, "max_open": 2},
        )
        assert res_latest is not None and res_latest[1]["bos"] == 20

        # Candidate older than prim_bos (11 <= 12) must not trigger
        trig_old = dict(trig_mid, bos=11)
        res_skip = SV4._latest(
            [secondary_tr], [_Side([trig_old]), _Side([])], [fake_src, fake_src],
            [1] * 40, 31, False, {"latest_bos": True, "max_open": 2},
        )
        assert res_skip is None

        # Primary trade keeps exact same behavior
        res_prim = SV4._latest(
            [primary_tr], [_Side([trig_old]), _Side([])], [fake_src, fake_src],
            [1] * 40, 31, False, {"latest_bos": True, "max_open": 2},
        )
        assert res_prim is not None and res_prim[1]["bos"] == 11
    finally:
        SV4._fill = orig_fill


# ------------------------------------------------------------------ Issue 6: us/trader-exit/exit.py atr_bars validation
def test_issue6_us_trader_exit_validates_atr_bars_and_preserves_valid_atr() -> None:
    with pytest.raises(US_EXIT.PlanError, match="atr_bars"):
        US_EXIT.compute(100.0, "atr", Decimal("1.5"), "r", Decimal("2"), atr=1.25, atr_bars=None)
    with pytest.raises(US_EXIT.PlanError, match="atr_bars"):
        US_EXIT.compute(100.0, "atr", Decimal("1.5"), "r", Decimal("2"), atr=1.25, atr_bars=0)

    short_bars = US_EXIT.compute(100.0, "atr", Decimal("2"), "r", Decimal("2"), atr=1.25, atr_bars=5)
    assert short_bars["stop"] == Decimal("97.50")
    assert short_bars["target"] == Decimal("105.00")
    assert "fewer than 14 so far" in short_bars["stop_detail"]


# ------------------------------------------------------------------ Issue 7: us/trader-timemachine/timemachine.py verdict=None
def test_issue7_us_timemachine_handles_none_verdict_in_report_and_chart(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = {
        "plan": {
            "symbol": "AAPL", "side": "buy", "date": "2026-11-10", "entry": 200.0,
            "entry_time": "10:15 AM", "entry_bar": 8, "stop": 198.0, "target": 204.0,
            "target_r": 2.0, "risk_per_share": 2.0,
        },
        "mc": {
            "until": "15:55", "replays": 1000, "bars_left": 10, "seed": 19, "window": 2,
            "pool_sessions": 20, "pool_from": "2026-10-01", "pool_to": "2026-11-09",
            "p_target": 0.45, "p_stop": 0.35, "p_neither": 0.20, "p_green": 0.55,
            "median_close": 201.0, "p5_close": 197.0, "p95_close": 205.0,
            "avg_R": 0.35, "r_at_target": 2.0,
            "bands": [[198.5, 199.5, 200.5, 201.5, 202.5], [199.0, 200.0, 201.0, 202.0, 203.0]],
            "band_times": ["10:20", "10:25"],
        },
        "history": {"rule": None, "note": "skipped."},
        "data": {"short_sessions_left_out": []},
        "verdict": None,
        "verdict_notes": ["Keep size normal."],
        "warnings": [],
        "note": "Replay summary.",
    }
    report_lines = US_TM.report(doc)
    assert all(isinstance(line, str) for line in report_lines)
    assert "Keep size normal." in report_lines

    f = tmp_path / "tm.json"
    f.write_text(json.dumps(doc), encoding="utf-8")
    rc = US_TM.cmd_chart(argparse.Namespace(from_file=str(f)))
    assert rc == 0
    captured = capsys.readouterr().out
    assert "Keep size normal." in captured

    doc["verdict"] = "EDGE"
    assert "EDGE" in US_TM.report(doc)


# ------------------------------------------------------------------ Issue 8: scanner_v6_bridge.tick_for() non-finite guard
def test_issue8_scanner_v6_bridge_tick_for_rejects_non_finite_and_preserves_precision() -> None:
    t0 = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
    assert V6B.tick_for("US", []) == Decimal("0.01")
    assert V6B.tick_for("NSE", []) == Decimal("0.05")
    assert V6B.tick_for("CRYPTO", [(t0, 0.0, 0.0, 0.0, 0.0)]) == Decimal("1")
    assert V6B.tick_for("CRYPTO", [(t0, 1.234, 1.235, 1.230, 1.2345)]) == Decimal("0.0001")

    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="non-finite"):
            V6B.tick_for("CRYPTO", [(t0, 100.0, bad, 99.0, 100.0)])


# ------------------------------------------------------------------ Issue 9: auto_crypto.py data quality hardening
def _synthetic_chart(n: int = 420) -> Dict[str, Any]:
    t0 = int(datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc).timestamp())
    ts = [t0 + 900 * i for i in range(n)]
    closes = [200.0 - 0.1 * i + (0.6 if i % 19 == 0 else 0.0) for i in range(n)]
    highs = [c + 1.0 for c in closes]
    lows = [c - 1.0 for c in closes]
    return {"t": ts, "o": list(closes), "h": highs, "l": lows, "c": closes, "meta": {"source": "test"}}


def test_issue9_auto_crypto_data_quality_hardening_and_baseline_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    assert AC._as_num(float("nan")) is None
    assert AC._as_num(float("inf")) is None
    assert AC._as_num(float("-inf")) is None
    assert AC._as_num(True) is None
    assert AC._as_num(12.5) == 12.5

    # Baseline parity on valid 420-bar history (including an in-progress off-grid trailing tick)
    valid = _synthetic_chart(420)
    cut = datetime.fromtimestamp(valid["t"][-1] + 900, timezone.utc).isoformat()
    with_live_tick = {
        "t": valid["t"] + [valid["t"][-1] + 300],
        "o": valid["o"] + [158.0],
        "h": valid["h"] + [159.0],
        "l": valid["l"] + [157.0],
        "c": valid["c"] + [158.2],
    }
    AC._btc_cache.clear()
    AC._trend_cache.clear()
    monkeypatch.setattr(SC, "crypto_chart", lambda _sym, _rng, _tf: valid)
    rows_v = AC.candles(valid)
    assert len(rows_v) == 420
    assert AC.atr15("SOL", cut) == 2.0
    assert AC.btc_regime() is False
    assert AC.downtrend("SOL", cut) == "ema+slope"

    monkeypatch.setattr(SC, "crypto_chart", lambda _sym, _rng, _tf: with_live_tick)
    assert AC.candles(with_live_tick) == rows_v
    assert AC.atr15("SOL_LIVE", cut) == 2.0

    # Unequal column lengths detected and observable
    unequal = {k: list(v) for k, v in valid.items() if k != "meta"}
    unequal["c"] = unequal["c"][:-1]
    monkeypatch.setattr(SC, "crypto_chart", lambda _sym, _rng, _tf: unequal)
    AC._btc_cache.clear()
    AC._trend_cache.clear()
    assert AC.candles(unequal) == []
    dq_unequal = AC.last_data_quality("candles")
    assert dq_unequal is not None and dq_unequal["unequal_lengths"] is True
    assert AC.atr15("SOL_UNEQUAL", cut) is None
    assert AC.btc_regime() is None
    assert AC.downtrend("SOL_UNEQUAL", cut) == "unknown"

    # Corrupt interior row -> observable invalid_rows AND discontinuous gap prevents compressed ATR/EMA
    gapped = {k: list(v) for k, v in valid.items() if k != "meta"}
    gapped["c"][410] = float("nan")
    gapped["h"][100] = None
    monkeypatch.setattr(SC, "crypto_chart", lambda _sym, _rng, _tf: gapped)
    AC._btc_cache.clear()
    AC._trend_cache.clear()
    assert AC.candles(gapped) == []
    dq_c = AC.last_data_quality("candles")
    assert dq_c is not None and dq_c["invalid_rows"] == 2 and dq_c["discontinuous"] is True and dq_c["gap_count"] == 2
    assert AC.atr15("SOL_GAP", cut) is None
    dq_atr = AC.last_data_quality("atr15:SOL_GAP")
    assert dq_atr is not None and dq_atr["invalid_rows"] == 2 and dq_atr["discontinuous"] is True
    assert AC.btc_regime() is None
    assert AC.downtrend("SOL_GAP", cut) == "unknown"
    dq_tr = AC.last_data_quality("downtrend:SOL_GAP")
    assert dq_tr is not None and dq_tr["invalid_rows"] == 1 and dq_tr["discontinuous"] is True

    # Insufficient usable history -> safe returns, never fabricated zeros
    short_chart = _synthetic_chart(5)
    monkeypatch.setattr(SC, "crypto_chart", lambda _sym, _rng, _tf: short_chart)
    AC._btc_cache.clear()
    AC._trend_cache.clear()
    assert AC.atr15("SOL_SHORT", cut) is None
    assert AC.btc_regime() is None
    assert AC.downtrend("SOL_SHORT", cut) == "unknown"


# ------------------------------------------------------------------ Batch D1.1 edge-case closure
def test_d1_1_atr_of_empty_insufficient_and_valid_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(US_EXIT.PlanError, match="empty bars"):
        US_EXIT.atr_of([])
    sample = [{"h": 102.0, "l": 98.0, "c": 100.0}]
    for bad_n in (0, -2, True):
        with pytest.raises(US_EXIT.PlanError, match="positive integer"):
            US_EXIT.atr_of(sample, n=bad_n)  # type: ignore[arg-type]

    # Single bar uses h - l (no fabricated zero)
    atr_one, cnt_one = US_EXIT.atr_of(sample)
    assert atr_one == pytest.approx(4.0)
    assert cnt_one == 1

    # Gap-up second bar includes |h - prev_c|
    two_bars = [
        {"h": 102.0, "l": 98.0, "c": 100.0},   # TR = 4.0
        {"h": 106.0, "l": 104.0, "c": 105.0},  # max(2, |106-100|=6, |104-100|=4) = 6.0
    ]
    atr_two, cnt_two = US_EXIT.atr_of(two_bars)
    assert atr_two == pytest.approx(5.0)
    assert cnt_two == 2

    # More than n=14 bars only averages the trailing 14 TRs
    many_bars = [{"h": 101.0, "l": 99.0, "c": 100.0} for _ in range(3)] + [
        {"h": 103.0, "l": 99.0, "c": 100.0} for _ in range(14)
    ]
    atr_many, cnt_many = US_EXIT.atr_of(many_bars)
    assert atr_many == pytest.approx(4.0)
    assert cnt_many == 14

    # build_plan enforces at least 3 closed bars for ATR stops (insufficient bars rejected cleanly)
    missing_cfg = str(tmp_path / "missing_cfg.json")
    now = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
    args = argparse.Namespace(
        symbol="AAPL", entry=100.0, setup="orb", date="2026-11-10", time="10:00",
        entry_bar=None, interval="5m", or_high=101.0, or_low=99.0, or_minutes=15,
        stop="atr:1.5", target="2R", flat_by=None, now=None, offline=True,
        config=missing_cfg, from_path=None, side="buy",
    )
    monkeypatch.setattr(US_EXIT, "load_chart", lambda *_a: {})
    monkeypatch.setattr(US_EXIT, "session_bars", lambda *_a: two_bars)
    with pytest.raises(US_EXIT.PlanError, match="at least 3"):
        US_EXIT.build_plan(args, now)


def test_d1_1_fno_quote_makes_missing_delta_observable_and_preserves_quote_and_bs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 11, 10, 9, 30, tzinfo=timezone.utc)
    inst = "NIFTY-20261124-25000-CE"

    class _FakeKite:
        def quotes(self, keys: List[str]) -> Dict[str, Any]:
            return {keys[0]: (152.5, now, {"oi": 1200, "volume": 340})}

        def tick_price(self, key: str):
            return None

    monkeypatch.setattr(FNO, "_kite", lambda: _FakeKite())

    # 1. Successful delta lookup populates delta without delta_error
    monkeypatch.setattr(FNO, "yahoo_last", lambda sym: (24800.0, now, 24750.0) if "NSE" in sym else (14.5, now, 14.0))
    expected_delta = round(FNO.delta(inst, now), 3)
    px_ok, qt_ok, src_ok, extra_ok = FNO.quote(inst, now_utc=now)
    assert px_ok == 152.5 and qt_ok == now and src_ok == "Zerodha live"
    assert extra_ok["delta"] == expected_delta
    assert "delta_error" not in extra_ok

    # 2. Failed external lookup keeps live quote recoverable and surfaces delta_error + stderr diagnostic
    def _fail_yahoo(_sym: str):
        raise FNO.FnoError("yahoo unavailable")

    monkeypatch.setattr(FNO, "yahoo_last", _fail_yahoo)
    capsys.readouterr()
    px_err, qt_err, src_err, extra_err = FNO.quote(inst, now_utc=now)
    assert px_err == 152.5 and qt_err == now and src_err == "Zerodha live"
    assert extra_err["oi"] == 1200 and extra_err["volume"] == 340
    assert extra_err.get("delta") is None
    assert "yahoo unavailable" in extra_err["delta_error"]
    stderr_out = capsys.readouterr().err
    assert "delta lookup failed" in stderr_out and inst in stderr_out and "yahoo unavailable" in stderr_out

    # 3. Black-Scholes fallback remains intact
    monkeypatch.setattr(FNO, "_kite", lambda: None)
    monkeypatch.setattr(FNO, "yahoo_last", lambda sym: (24800.0, now, 24750.0) if "NSE" in sym else (14.5, now, 14.0))
    px_bs, _, src_bs, extra_bs = FNO.quote(inst, now_utc=now, prefer_nse=False)
    assert src_bs.startswith("model (Black-Scholes")
    assert px_bs >= 0.05 and extra_bs["delta"] == expected_delta

