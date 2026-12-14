"""Batch 1 P0 regression tests: V6 revalidated option levels/traces, crypto V4/V5/V6 time stops, and naive timestamp safety."""
from __future__ import annotations

import ast
import os
import sys
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Self

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import auto_crypto as AC
import fno_stock as FS
import paper as P
import us_options as UO
from api import _ops as OPS
from tests.scanner_v6 import test_candlesticks as TC


def _v6_pools_for_long():
    return [
        {"pool_id": "p_stale", "side": "BSL", "price": "100.80", "formed_index": 5, "status": "ACTIVE"},
        {"pool_id": "p_valid", "side": "BSL", "price": "108.05", "formed_index": 12, "status": "ACTIVE"},
    ]


def _freeze_paper_clock(monkeypatch: pytest.MonkeyPatch, frozen_utc: datetime) -> datetime:
    """Freeze paper.py's wall clock (its module-level `datetime` name) at `frozen_utc`.

    paper.cmd_buy reads datetime.now(timezone.utc) and feeds it to past_flat_by(), so an unfrozen test depends on
    the hour it runs at. Only `now()` is pinned; every other datetime behaviour is unchanged, and production rules
    (flat_by, session) still run for real against the frozen instant."""
    assert frozen_utc.tzinfo is not None

    frozen_ts = frozen_utc.timestamp()

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(frozen_ts, tz)   # same semantics as datetime.now(tz), at the frozen instant

    monkeypatch.setattr(P, "datetime", _FrozenDatetime)
    return frozen_utc


# Thu 26 Nov 2026 05:00 UTC = 10:30 IST (before NSE flat_by 15:15) = 00:00 ET (before US flat_by 15:50/15:55)
_BEFORE_FLAT_BY_UTC = datetime(2026, 11, 26, 5, 0, tzinfo=timezone.utc)
# Thu 26 Nov 2026 09:50 UTC = 15:20 IST: past the NSE/F&O flat_by of 15:15
_AFTER_NSE_FLAT_BY_UTC = datetime(2026, 11, 26, 9, 50, tzinfo=timezone.utc)
# US cutoff checks use Wed 25 Nov 2026, a regular NYSE/Nasdaq day (Thu 26 Nov 2026 is Thanksgiving, markets closed)
# Wed 25 Nov 2026 20:45 UTC = 15:45 ET (EST): before the US options flat_by of 15:50
_BEFORE_US_FLAT_BY_UTC = datetime(2026, 11, 25, 20, 45, tzinfo=timezone.utc)
# Wed 25 Nov 2026 20:56 UTC = 15:56 ET (EST): past the US options flat_by of 15:50
_AFTER_US_FLAT_BY_UTC = datetime(2026, 11, 25, 20, 56, tzinfo=timezone.utc)


def test_bug01_v6_revalidated_levels_and_traces_for_fno_and_us_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """V6 revalidated entry/stop/target propagate to F&O and US option planning and populate Agents 1-9 traces."""
    monkeypatch.chdir(tmp_path)
    frozen = _freeze_paper_clock(monkeypatch, _BEFORE_FLAT_BY_UTC)
    assert not P.past_flat_by("NFO", P.load_config()["accounts"]["FNO"], frozen)
    assert not P.past_flat_by("USOPT", P.load_config()["accounts"]["USFNO"], frozen)
    cfg = P.load_config()
    cfg["accounts"]["FNO"].update({"scanner_version": "v6", "trade_setups": True, "v6_max_adverse_gap_r": 2.0})
    cfg["accounts"]["USFNO"].update({
        "scanner_version": "v6", "trade_setups": True, "v6_max_adverse_gap_r": 2.0,
        "usopt_underlyings": ["QQQ", "SPY"],
    })
    P.save_json(P.CONFIG, cfg)

    captured_fno = []
    captured_us = []

    def _fake_fs_plan(symbol, setup, *args, **kwargs):
        captured_fno.append(dict(setup))
        return {
            "name": "NIFTY-20261126-25000-CE", "kind": "CE", "premium": 40.0, "stop": 25.0,
            "target": 85.0, "lot": 25, "iv": 0.18, "delta": 0.52, "expiry": "2026-11-26", "strike": 25000,
        }

    def _fake_uo_plan(symbol, setup, *args, **kwargs):
        captured_us.append(dict(setup))
        return {
            "name": "QQQ261127C00500000", "kind": "CE", "premium": 1.0, "stop": 0.80,
            "target": 1.60, "lot": 100, "iv": 0.22, "delta": 0.50, "expiry": "2026-11-27", "strike": 500,
        }

    monkeypatch.setattr(FS, "plan", _fake_fs_plan)
    monkeypatch.setattr(UO, "plan", _fake_uo_plan)
    monkeypatch.setattr(P, "session", lambda *a, **kw: "open")
    monkeypatch.setattr(P, "fetch_price", lambda m, t: (40.0 if "NIFTY-" in t else 1.0, frozen))
    monkeypatch.setattr(P, "v4_timemachine", lambda *a, **kw: "mock_tm")

    base_details = {
        "sweep_low": 97.90,
        "sweep_high": 99.50,
        "tick": "0.05",
        "sl_buffer_ticks": 2,
        "tp_offset_ticks": 1,
        "pools_snapshot": _v6_pools_for_long(),
        "v6_setup_id": "v6-opt-1",
    }
    base_v6 = {
        "setup": "v6_smc_long",
        "name": "v6 SMC long",
        "side": "long",
        "price": 100.0,
        "stop": 98.0,
        "target": 104.0,  # stale target
        "bar_end": "2026-11-26T10:30:00+05:30",
        "_exec_price": 101.0,  # executable entry moves -> target must revalidate to 108.05 - 0.05 = 108.0, stop = 97.90 - 0.10 = 97.80
        "details": base_details,
    }

    # 1. Successful NSE F&O option trade uses EXACT revalidated levels and marks Agents 1..9
    orig_s = dict(base_v6)
    rec_fno = P.setup_decision("NSE", "NIFTY", orig_s, news=[])
    assert rec_fno["result"] == "PAPER BUY", rec_fno["why"]
    assert orig_s["price"] == 100.0 and orig_s["stop"] == 98.0 and orig_s["target"] == 104.0  # input not mutated
    assert len(captured_fno) == 1
    assert captured_fno[0]["price"] == 101.0
    assert captured_fno[0]["stop"] == pytest.approx(97.80)
    assert captured_fno[0]["target"] == pytest.approx(108.00)
    tr_fno = {t["agent_id"]: t for t in rec_fno["trace"]}
    for aid in (1, 2, 3, 4, 5, 6, 7, 9):
        assert tr_fno[aid]["status"] == "PASS"
    assert tr_fno[8]["status"] == "TRADED"
    assert rec_fno["steps"]["4_exit"]["stock_entry"] == 101.0
    assert rec_fno["steps"]["4_exit"]["stock_stop"] == pytest.approx(97.80)
    assert rec_fno["steps"]["4_exit"]["stock_target"] == pytest.approx(108.00)
    led = P.load_ledger(cfg)
    fno_pos = next(p for p in led["open"] if p["key"] == "NFO:NIFTY-20261126-25000-CE")
    assert fno_pos["underlying_plan"]["stop"] == pytest.approx(97.80)
    assert fno_pos["underlying_plan"]["target"] == pytest.approx(108.00)

    # 2. Successful US option (QQQ) uses EXACT revalidated levels and marks Agents 1..9
    us_s = dict(base_v6, details={**base_details, "v6_setup_id": "v6-usopt-1"})
    rec_us = P.setup_decision("US", "QQQ", us_s, news=[])
    assert rec_us["result"] == "PAPER BUY", rec_us["why"]
    assert len(captured_us) == 1
    assert captured_us[0]["price"] == 101.0
    assert captured_us[0]["stop"] == pytest.approx(97.80)
    assert captured_us[0]["target"] == pytest.approx(108.00)
    tr_us = {t["agent_id"]: t for t in rec_us["trace"]}
    assert tr_us[8]["status"] == "TRADED" and tr_us[9]["status"] == "PASS"
    us_pos = next(p for p in P.load_ledger(cfg)["open"] if p["key"] == "USOPT:QQQ261127C00500000")
    assert us_pos["underlying_plan"]["stop"] == pytest.approx(97.80)
    assert us_pos["underlying_plan"]["target"] == pytest.approx(108.00)

    # 3. Blocked at broker (Agent 8) -> Agents 4-7 PASS, Agent 8 REJECT, Agent 9 NOT_EVALUATED
    def _blocked_buy(*a, **kw):
        raise P.PaperError("daily loss limit reached")

    monkeypatch.setattr(P, "cmd_buy", _blocked_buy)
    rec_blk = P.setup_decision("US", "QQQ", dict(us_s, details={**base_details, "v6_setup_id": "v6-blk"}), news=[])
    assert rec_blk["result"] == "blocked"
    tr_blk = {t["agent_id"]: t for t in rec_blk["trace"]}
    assert tr_blk[4]["status"] == "PASS" and tr_blk[5]["status"] == "PASS"
    assert tr_blk[6]["status"] == "NOT_EVALUATED" and tr_blk[7]["status"] == "NOT_EVALUATED"
    assert tr_blk[8]["status"] == "REJECT" and tr_blk[9]["status"] == "NOT_EVALUATED"
    assert OPS._stopped_at(rec_blk) == 8

    # 4. LOG ONLY (trade_setups off) -> Agents 4-5 PASS, 6-8 NOT_EVALUATED, 9 NO_POSITION
    cfg["accounts"]["USFNO"]["trade_setups"] = False
    P.save_json(P.CONFIG, cfg)
    rec_log = P.setup_decision("US", "QQQ", dict(us_s, details={**base_details, "v6_setup_id": "v6-log"}), news=[])
    assert rec_log["result"] == "LOG ONLY"
    tr_log = {t["agent_id"]: t for t in rec_log["trace"]}
    assert tr_log[4]["status"] == "PASS" and tr_log[5]["status"] == "PASS"
    assert tr_log[6]["status"] == "NOT_EVALUATED" and tr_log[7]["status"] == "NOT_EVALUATED"
    assert tr_log[8]["status"] == "NOT_EVALUATED" and tr_log[9]["status"] == "NO_POSITION"

    # 5. Rejected option lookup (UO.NoOption) -> Agent 4 REJECT, 5-9 NOT_EVALUATED
    monkeypatch.setattr(UO, "plan", lambda *a, **kw: (_ for _ in ()).throw(UO.NoOption("no contract")))
    rec_noopt = P.setup_decision("US", "QQQ", dict(us_s, details={**base_details, "v6_setup_id": "v6-noopt"}), news=[])
    assert rec_noopt["result"] == "skipped"
    tr_noopt = {t["agent_id"]: t for t in rec_noopt["trace"]}
    assert tr_noopt[4]["status"] == "REJECT" and tr_noopt[5]["status"] == "NOT_EVALUATED"
    assert OPS._stopped_at(rec_noopt) == 4

    # 6. Agent 1 version-mismatch rejection -> Agent 1 REJECT
    rec_v_off = P.setup_decision("US", "QQQ", {"setup": "v4_primary_long", "side": "long", "price": 100.0}, news=[])
    assert rec_v_off["result"] == "skipped"
    assert OPS._stopped_at(rec_v_off) == 1


def test_bug01_flat_by_still_blocks_new_option_entries_after_cutoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The flat-by rule is untouched: past 15:15 IST no new F&O entry, past 15:50 ET no new US option entry (Agent 8)."""
    monkeypatch.chdir(tmp_path)
    cfg = P.load_config()
    cfg["accounts"]["FNO"].update({"scanner_version": "v6", "trade_setups": True, "v6_max_adverse_gap_r": 2.0})
    cfg["accounts"]["USFNO"].update({
        "scanner_version": "v6", "trade_setups": True, "v6_max_adverse_gap_r": 2.0,
        "usopt_underlyings": ["QQQ", "SPY"],
    })
    P.save_json(P.CONFIG, cfg)
    assert cfg["accounts"]["FNO"]["flat_by"] == "15:15" and cfg["accounts"]["USFNO"]["flat_by"] == "15:50"

    monkeypatch.setattr(FS, "plan", lambda symbol, setup, *a, **kw: {
        "name": "NIFTY-20261126-25000-CE", "kind": "CE", "premium": 40.0, "stop": 25.0,
        "target": 85.0, "lot": 25, "iv": 0.18, "delta": 0.52, "expiry": "2026-11-26", "strike": 25000})
    monkeypatch.setattr(UO, "plan", lambda symbol, setup, *a, **kw: {
        "name": "QQQ261127C00500000", "kind": "CE", "premium": 1.0, "stop": 0.80,
        "target": 1.60, "lot": 100, "iv": 0.22, "delta": 0.50, "expiry": "2026-11-27", "strike": 500})
    monkeypatch.setattr(P, "v4_timemachine", lambda *a, **kw: "mock_tm")
    # session() is NOT mocked: both frozen instants are inside real NSE / US hours on a weekday.

    details = {"sweep_low": 97.90, "sweep_high": 99.50, "tick": "0.05", "sl_buffer_ticks": 2, "tp_offset_ticks": 1,
               "pools_snapshot": _v6_pools_for_long()}
    setup = {"setup": "v6_smc_long", "name": "v6 SMC long", "side": "long", "price": 100.0, "stop": 98.0,
             "target": 104.0, "bar_end": "2026-11-26T15:15:00+05:30", "_exec_price": 101.0}

    def _assert_flat_by_block(rec, flat_by):
        assert rec["result"] == "blocked", rec["why"]
        assert "past your flat-by time (%s): no new intraday entries" % flat_by in rec["why"]
        tr = {t["agent_id"]: t for t in rec["trace"]}
        for aid in (1, 2, 3, 4, 5):
            assert tr[aid]["status"] == "PASS"
        assert tr[8]["status"] == "REJECT" and tr[9]["status"] == "NOT_EVALUATED"
        assert OPS._stopped_at(rec) == 8

    # 1. 15:20 IST: NSE is open but past the F&O flat_by -> blocked, nothing opened
    frozen = _freeze_paper_clock(monkeypatch, _AFTER_NSE_FLAT_BY_UTC)
    monkeypatch.setattr(P, "fetch_price", lambda m, t: (40.0 if "NIFTY-" in t else 1.0, frozen))
    assert P.session("NFO", frozen) == "open"
    assert P.past_flat_by("NFO", cfg["accounts"]["FNO"], frozen)
    rec_fno = P.setup_decision("NSE", "NIFTY", dict(setup, details={**details, "v6_setup_id": "v6-late-fno"}), news=[])
    _assert_flat_by_block(rec_fno, "15:15")
    assert not any(p["key"].startswith("NFO:") for p in P.load_ledger(cfg)["open"])

    # 2. Wed 25 Nov 2026 15:56 ET: US is open but past the US options flat_by -> blocked, nothing opened
    frozen = _freeze_paper_clock(monkeypatch, _AFTER_US_FLAT_BY_UTC)
    monkeypatch.setattr(P, "fetch_price", lambda m, t: (40.0 if "NIFTY-" in t else 1.0, frozen))
    assert P.session("USOPT", frozen) == "open"
    assert P.past_flat_by("USOPT", cfg["accounts"]["USFNO"], frozen)
    rec_us = P.setup_decision("US", "QQQ", dict(setup, details={**details, "v6_setup_id": "v6-late-us"}), news=[])
    _assert_flat_by_block(rec_us, "15:50")
    assert not any(p["key"].startswith("USOPT:") for p in P.load_ledger(cfg)["open"])

    # 3. Control: one minute before the F&O cutoff (15:14 IST) the identical setup is traded
    frozen = _freeze_paper_clock(monkeypatch, datetime(2026, 11, 26, 9, 44, tzinfo=timezone.utc))
    monkeypatch.setattr(P, "fetch_price", lambda m, t: (40.0 if "NIFTY-" in t else 1.0, frozen))
    assert not P.past_flat_by("NFO", cfg["accounts"]["FNO"], frozen)
    rec_ok = P.setup_decision("NSE", "NIFTY", dict(setup, details={**details, "v6_setup_id": "v6-ontime-fno"}), news=[])
    assert rec_ok["result"] == "PAPER BUY", rec_ok["why"]

    # 4. Control: Wed 25 Nov 2026 15:45 ET, before the US options cutoff -> the identical QQQ setup is traded
    frozen = _freeze_paper_clock(monkeypatch, _BEFORE_US_FLAT_BY_UTC)
    monkeypatch.setattr(P, "fetch_price", lambda m, t: (40.0 if "NIFTY-" in t else 1.0, frozen))
    assert P.session("USOPT", frozen) == "open"
    assert not P.past_flat_by("USOPT", cfg["accounts"]["USFNO"], frozen)
    rec_us_ok = P.setup_decision("US", "QQQ", dict(setup, details={**details, "v6_setup_id": "v6-ontime-us"}), news=[])
    assert rec_us_ok["result"] == "PAPER BUY", rec_us_ok["why"]
    assert any(p["key"] == "USOPT:QQQ261127C00500000" for p in P.load_ledger(cfg)["open"])


def test_bug02_crypto_time_stops_and_naive_datetime_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """12h time stop applies only to rules/v2/v3 crypto (not v4/v5/v6/FIXED_SL_TP) and handles naive ISO safely."""
    monkeypatch.chdir(tmp_path)
    cfg = P.load_config()
    led = P.load_ledger(cfg)
    led["open"], led["closed"] = [], []
    now = datetime.now(timezone.utc)
    old_aware = (now - timedelta(hours=20)).isoformat()
    old_naive = (now - timedelta(hours=20)).replace(tzinfo=None).isoformat()

    monkeypatch.setattr(P, "fetch_price", lambda m, t: (100.0, now))

    specs = [
        ("RULESOLD", {"scanner": "rules", "entry_time": old_aware}),
        ("V3NAIVE", {"scanner": "v3", "entry_time": old_naive}),
        ("V4HOLD", {"scanner": "v4", "entry_time": old_aware}),
        ("V5HOLD", {"scanner": "v5", "entry_time": old_aware}),
        ("V5NAIVE", {"scanner": "v5", "entry_time": old_naive}),
        ("V6FIXED", {"scanner": "v6", "exit_policy": "FIXED_SL_TP", "entry_time": old_aware}),
        ("V6NAIVE", {"scanner": "v6", "exit_policy": "TRAILING", "entry_time": old_naive}),
        ("BADTIME", {"scanner": "rules", "entry_time": "not-an-iso-timestamp"}),
    ]
    for sym, extra in specs:
        P.cmd_buy(
            type("A", (), {"symbol": "CRYPTO:" + sym, "stop": "99", "target": "102", "qty": "1",
                             "price": "100", "note": "t", "force": True, "side": "long"})(),
            cfg, led,
        )
        led["open"][-1].update(extra)
    P.save_json(P.LEDGER, led)

    # Must not raise TypeError on naive or malformed entry_time
    logs = []
    AC.time_stops({"max_hold_hours": 12}, logs.append)

    remaining = {p["key"] for p in P.load_ledger(cfg)["open"]}
    assert "CRYPTO:RULESOLD" not in remaining
    assert "CRYPTO:V3NAIVE" not in remaining
    assert {"CRYPTO:V4HOLD", "CRYPTO:V5HOLD", "CRYPTO:V5NAIVE", "CRYPTO:V6FIXED", "CRYPTO:V6NAIVE", "CRYPTO:BADTIME"}.issubset(remaining)
    assert any("invalid or missing entry_time" in line for line in logs)

    # paper.rulebook_guards must also handle naive exit_time cleanly without TypeError
    naive_exit = (now - timedelta(minutes=2)).replace(tzinfo=None).isoformat()
    led_cd = {
        "open": [],
        "closed": [
            {"market": "CRYPTO", "pnl": -5.0, "exit_time": naive_exit},
            {"market": "CRYPTO", "pnl": -5.0, "exit_time": naive_exit},
        ],
    }
    acc_cd = dict(cfg["accounts"]["CRYPTO"], cooldown_losses=2, cooldown_minutes=15)
    with pytest.raises(P.PaperError, match="cooldown"):
        P.rulebook_guards(led_cd, "CRYPTO", acc_cd, now, False)


def test_bug03_candlesticks_raises_helpers_enforced() -> None:
    """Every raises(...) call in test_candlesticks.py is asserted and raises() fails cleanly when no error occurs."""
    assert TC.raises(ValueError, lambda: None) is False
    assert TC.raises(ValueError, lambda: (_ for _ in ()).throw(ValueError("ok"))) is True

    src_path = Path(ROOT) / "tests" / "scanner_v6" / "test_candlesticks.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    bare_raises = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "raises"
    ]
    assert bare_raises == []
