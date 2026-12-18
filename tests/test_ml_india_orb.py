"""India ORB forward paper test (ml_shadow/india_orb.py): fake Kite candles, no network, no keys."""
from __future__ import annotations

import json
import random
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml_shadow import india_orb as M  # noqa: E402

UTC = timezone.utc
DAY = date(2026, 12, 17)                       # a Thursday


def candles_for(key, day, breakout=None, n=75, seed=0):
    """75 5-minute IST bars; breakout = (slot, +1/-1) closes far outside the opening range at that slot."""
    rnd = random.Random(f"{key}{day}{seed}")
    px = 25000.0 if "NIFTY50" in key else 57000.0
    out = []
    for s in range(n):
        o = px
        px *= 1 + rnd.gauss(0, 0.0003)
        if breakout and s == breakout[0]:
            px = o * (1 + breakout[1] * 0.01)
        hi, lo = max(o, px) * 1.0001, min(o, px) * 0.9999
        out.append((M.slot_time(day, s), o, hi, lo, px))
    return out


class FakeKite:
    def __init__(self, plan=None, status="OK"):
        self.plan = plan or {}                 # {(key, date): breakout} ; "holiday" -> no candles
        self.status = status
        self.calls = []

    def fetch(self, key, start, end):
        d = start.astimezone(M.IST).date()
        self.calls.append((key, d))
        p = self.plan.get((key, d))
        if p == "holiday":
            return []
        return [c for c in candles_for(key, d, p) if start <= c[0] <= end]


def make(tmp_path, fk):
    eng = M.IndiaOrb(tmp_path, fetch=fk.fetch, kite_status=lambda: fk.status)
    (eng.dir / "state.json").write_text(json.dumps({"started": DAY.isoformat(), "done_days": []}))
    return eng


def test_cost_matches_research():
    np = pytest.importorskip("numpy")  # noqa: F841
    from ml_data.research import india_index_v1 as R
    for sym, px in (("NIFTY", 25000.0), ("BANKNIFTY", 57000.0)):
        assert M.round_trip_cost(sym, px) == pytest.approx(float(R.round_trip_cost(sym, px)), rel=1e-12)
    assert M.K == 0.25 and M.EXIT_SLOT == R.EXIT_SLOT and M.LAST_SIGNAL == R.ORB_LAST_SIGNAL


def test_signal_matches_research_orb_on_the_same_day():
    pd = pytest.importorskip("pandas")
    from ml_data.research import india_index_v1 as R
    d0 = date(2023, 6, 15)                     # research refuses 2026+ (holdout)
    for brk in ((10, 1), (20, -1), None):
        c = candles_for("NSE:NIFTY50", d0, brk)
        sig = M.orb_signal(M.day_grid(c, d0))
        df = pd.DataFrame({"ts": [t.astimezone(M.IST) for t, *_ in c], "open": [x[1] for x in c],
                           "high": [x[2] for x in c], "low": [x[3] for x in c], "close": [x[4] for x in c]})
        rows = R.orb_candidates({"NIFTY": R.to_grid(df)}, M.K)
        if sig["signal"] is None:
            assert rows == []
        else:
            assert len(rows) == 1
            r, s = rows[0], sig["signal"]
            assert r["side"] == s["side"] and r["entry_slot"] == s["entry_slot"]
            assert r["ret"] == pytest.approx(s["side"] * (s["exit_px"] / s["entry_px"] - 1))


def test_waits_until_after_close_then_trades_once(tmp_path):
    fk = FakeKite({("NSE:NIFTY50", DAY): (8, 1), ("NSE:BANKNIFTY", DAY): (12, -1)})
    eng = make(tmp_path, fk)
    assert eng.step(M.ist(DAY, 14, 0))["status"] == "WAITING" and fk.calls == []
    out = eng.step(M.ist(DAY, 15, 35))
    assert out["status"] == "IDLE" and len(out["actions"]) == 1
    trades = [json.loads(x) for x in (eng.dir / "trades.jsonl").read_text().splitlines()]
    assert {(t["sym"], t["side"]) for t in trades} == {("NIFTY", 1), ("BANKNIFTY", -1)}
    for t in trades:
        assert t["net_bps"] == pytest.approx(t["gross_bps"] - t["cost_bps"], abs=1e-3)
        assert t["simulated"] and not t["broker_orders"]
        assert t["exit_utc"] == M.slot_time(DAY, 73).strftime("%Y-%m-%dT%H:%M:%SZ")
    eng.step(M.ist(DAY, 16, 0))
    assert len((eng.dir / "trades.jsonl").read_text().splitlines()) == 2          # not evaluated twice
    s = json.loads((eng.dir / "summary.json").read_text())
    assert s["trades"] == 2 and s["days_evaluated"] == 1 and 6.5 < s["cost_bps_typical"] < 7.5


def test_no_session_waits_then_catches_up(tmp_path):
    fk = FakeKite({("NSE:NIFTY50", DAY): (8, 1)}, status="NO_SESSION")
    eng = make(tmp_path, fk)
    assert eng.step(M.ist(DAY, 16, 0))["status"] == "NO_SESSION"
    assert json.loads((eng.dir / "heartbeat.json").read_text())["status"] == "NO_SESSION"
    fk.status = "OK"
    nxt = DAY + timedelta(days=1)
    eng.step(M.ist(nxt, 10, 0))                      # next morning: catches up DAY, waits for today
    trades = [json.loads(x) for x in (eng.dir / "trades.jsonl").read_text().splitlines()]
    assert {t["date"] for t in trades} == {DAY.isoformat()}
    assert ("NIFTY", 1) in {(t["sym"], t["side"]) for t in trades}


def test_holiday_and_kill_switch(tmp_path):
    fk = FakeKite({("NSE:NIFTY50", DAY): "holiday", ("NSE:BANKNIFTY", DAY): "holiday"})
    eng = make(tmp_path, fk)
    eng.step(M.ist(DAY, 16, 0))
    dec = json.loads((eng.dir / "decisions.jsonl").read_text().splitlines()[-1])
    assert dec["session"] is False and {r["reason"] for r in dec["rows"]} == {"HOLIDAY"}
    assert not (eng.dir / "trades.jsonl").exists()

    tmp2 = tmp_path / "b"
    fk2 = FakeKite({("NSE:NIFTY50", DAY): (8, 1)})
    eng2 = make(tmp2, fk2)
    (tmp2 / "ml_control.json").write_text(json.dumps({"kill_switch": True}))
    eng2.step(M.ist(DAY, 16, 0))
    dec = json.loads((eng2.dir / "decisions.jsonl").read_text().splitlines()[-1])
    assert dec["blocked"] == "KILL_SWITCH" and not (eng2.dir / "trades.jsonl").exists()


def test_compare_includes_india(tmp_path):
    from api import _ml_compare as C
    fk = FakeKite({("NSE:NIFTY50", DAY): (8, 1)})
    eng = make(tmp_path, fk)
    eng.step(M.ist(DAY, 16, 0))
    out = C.compare(tmp_path)
    b = {x["key"]: x for x in out["bots"]}
    n = len((eng.dir / "trades.jsonl").read_text().splitlines())
    assert n >= 1 and b["india"]["trades"] == n and b["india"]["name"] == "India ORB"
