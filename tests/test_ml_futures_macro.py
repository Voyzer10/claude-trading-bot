"""Futures macro 08:30 forward paper test (ml_shadow/futures_macro.py): fake Databento, no network, no key."""
from __future__ import annotations

import json
import math
import random
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml_shadow import futures_macro as M  # noqa: E402

UTC = timezone.utc
DAY = date(2026, 12, 17)                       # a Thursday


class FakeDB:
    def __init__(self, big=None, roll_day=None, cost=0.01, avail=None):
        self.big = big or {}                   # {(date, root): move during 08:30-08:35}
        self.roll_day = roll_day
        self._cost = cost
        self.avail = avail
        self.calls = []

    def configured(self):
        return True

    def available_end(self):
        return self.avail or datetime(2099, 1, 1, tzinfo=UTC)

    def cost(self, sym, start, end):
        self.calls.append(("cost", sym, start, end))
        return self._cost

    def bars(self, sym, start, end):
        self.calls.append(("bars", sym, start, end))
        root = sym.split(".")[0]
        out = []
        t = start
        while t < end:
            ny = t.astimezone(M.NY_TZ)
            d = ny.date()
            if d.weekday() < 5 and ny.hour in (8, 9):
                rnd = random.Random(f"{root}{d}{ny.hour}{ny.minute}")
                base = {"ES": 6000.0, "NQ": 21000.0, "ZN": 112.0}[root]
                mins = ny.hour * 60 + ny.minute
                px = base * (1 + 0.0002 * math.sin(d.toordinal()))
                if mins >= 8 * 60 + 30:                                  # 08:30 bar and later carry the move
                    px *= 1 + self.big.get((d, root), rnd.choice([-1, 1]) * 0.0004)
                if mins >= 9 * 60 + 29 and (d, root) in self.big:
                    px *= 1 + self.big[(d, root)] / 4                      # continuation to 09:30
                iid = 2 if (d == self.roll_day and mins >= 9 * 60) else 1
                out.append({"t": t, "o": px, "c": px, "iid": iid})
            t += timedelta(minutes=1)
        return out


def _now(day, hh, mm):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=M.NY_TZ).astimezone(UTC)


def _eng(tmp_path, db):
    e = M.FuturesMacro(tmp_path / "ml", client=db, log=lambda s: None)
    st = e._state()
    st["started"] = DAY.isoformat()
    e._save(st)
    return e


def test_big_move_is_followed_with_cost_and_baseline(tmp_path):
    db = FakeDB(big={(DAY, "ES"): 0.01})                         # +1% in five minutes: |z| >> 8
    e = _eng(tmp_path, db)
    assert e.step(_now(DAY, 9, 0))["status"] == "WAITING"
    out = e.step(_now(DAY, 9, 40))
    assert out["actions"] == [f"{DAY}: 1 signals, 1 trades"]
    tr = [json.loads(x) for x in (e.dir / "trades.jsonl").read_text().splitlines()]
    assert len(tr) == 1 and tr[0]["root"] == "ES" and tr[0]["side"] == 1 and tr[0]["broker_orders"] is False
    assert tr[0]["gross_bps"] > 0 and tr[0]["net_bps"] == round(tr[0]["gross_bps"] - tr[0]["cost_bps"], 3)
    assert tr[0]["cost_bps"] == round(2 * M.cost_side("ES", tr[0]["entry_px"]) * 1e4, 3)
    dec = [json.loads(x) for x in (e.dir / "decisions.jsonl").read_text().splitlines()]
    assert {r["root"] for r in dec[-1]["rows"]} == set(M.ROOTS) and dec[-1]["k"] == 8.0
    s = json.loads((e.dir / "summary.json").read_text())
    assert s["trades"] == 1 and s["days_evaluated"] == 1 and s["spend_usd"]
    assert e.step(_now(DAY, 10, 0))["actions"] == []                  # the day is not evaluated twice


def test_normal_day_no_trade_and_roll_is_skipped(tmp_path):
    e = _eng(tmp_path, FakeDB())
    e.step(_now(DAY, 9, 40))
    assert not (e.dir / "trades.jsonl").exists()
    e2 = _eng(tmp_path / "b", FakeDB(big={(DAY, "NQ"): 0.01}, roll_day=DAY))
    e2.step(_now(DAY, 9, 40))
    rows = json.loads((e2.dir / "decisions.jsonl").read_text().splitlines()[-1])["rows"]
    assert all(r["reason"] == "CONTRACT_ROLL" for r in rows) and not (e2.dir / "trades.jsonl").exists()


def test_cost_guard_and_no_key_and_waiting_for_data(tmp_path):
    e = _eng(tmp_path, FakeDB(cost=0.9))
    assert e.step(_now(DAY, 9, 40))["status"] == "ERROR"
    assert "cost guard" in (e.dir / "errors.log").read_text()

    class NoKey(FakeDB):
        def configured(self):
            return False
    assert _eng(tmp_path / "k", NoKey()).step(_now(DAY, 9, 40))["status"] == "NO_API_KEY"
    late = FakeDB(avail=_now(DAY, 9, 0))
    assert _eng(tmp_path / "w", late).step(_now(DAY, 9, 40))["status"] == "WAITING_DATA"


def test_kill_switch_records_the_day_but_takes_no_trade(tmp_path):
    e = _eng(tmp_path, FakeDB(big={(DAY, "ES"): 0.01}))
    (e.ml_dir / "ml_control.json").write_text(json.dumps({"kill_switch": True}))
    e.step(_now(DAY, 9, 40))
    dec = json.loads((e.dir / "decisions.jsonl").read_text().splitlines()[-1])
    assert dec["blocked"] == "KILL_SWITCH" and dec["signals"] == 1 and dec["taken"] == []


def test_parse_record_pretty_and_fixed_point():
    r = {"hd": {"ts_event": "2026-12-17T13:30:00.000000000Z", "instrument_id": 42}, "open": "6000.25", "close": "6001.5"}
    b = M._parse_record(r)
    assert b["t"] == datetime(2026, 12, 17, 13, 30, tzinfo=UTC) and b["o"] == 6000.25 and b["iid"] == 42
    fp = M._parse_record({"hd": {"ts_event": 1797514200000000000, "instrument_id": 1}, "open": 6000250000000, "close": 6001500000000})
    assert fp["o"] == 6000.25 and fp["c"] == 6001.5
