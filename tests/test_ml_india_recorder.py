"""India F&O recorder (ml_shadow/india_recorder.py): fake Kite client, no network, no keys."""
from __future__ import annotations

import gzip
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml_shadow import india_recorder as R  # noqa: E402

DAY = date(2026, 12, 21)                     # Monday


def nfo_rows():
    rows = []
    tok = 1000
    for name, spot, step in (("NIFTY", 25000, 50), ("BANKNIFTY", 57000, 100)):
        for exp in ("2026-12-22", "2026-12-29", "2027-01-27"):
            for k in range(int(spot * 0.85), int(spot * 1.15), step):
                for t in ("CE", "PE"):
                    tok += 1
                    rows.append({"name": name, "expiry": exp, "instrument_type": t, "strike": str(k),
                                 "tradingsymbol": f"{name}{exp}{k}{t}", "instrument_token": str(tok)})
        for exp in ("2026-12-29", "2027-01-27", "2027-02-24"):
            tok += 1
            rows.append({"name": name, "expiry": exp, "instrument_type": "FUT", "strike": "0",
                         "tradingsymbol": f"{name}{exp}FUT", "instrument_token": str(tok)})
    rows.append({"name": "NIFTY", "expiry": "2026-12-15", "instrument_type": "FUT", "strike": "0",
                 "tradingsymbol": "OLDFUT", "instrument_token": "9"})          # expired: never picked
    return rows


class FakeClient:
    def __init__(self, status="OK"):
        self.st = status
        self.quotes = []
        self.minutes = []

    def status(self):
        return self.st

    def nfo(self):
        return nfo_rows()

    def nse(self):
        return [{"tradingsymbol": "NIFTY 50", "instrument_token": "256265"},
                {"tradingsymbol": "NIFTY BANK", "instrument_token": "260105"}]

    def quote(self, names):
        self.quotes.append(list(names))
        out = {}
        for n in names:
            px = 25000.0 if n == "NSE:NIFTY 50" else 57000.0 if n == "NSE:NIFTY BANK" else 100.0
            out[n] = {"last_price": px, "volume": 10, "oi": 5, "buy_quantity": 7, "sell_quantity": 8,
                      "depth": {"buy": [{"price": px - 1, "quantity": 3, "orders": 1}] * 5,
                                "sell": [{"price": px + 1, "quantity": 4, "orders": 2}] * 5}}
        return out

    def minute(self, token, start, end, oi):
        self.minutes.append((token, start, oi))
        return [["2026-12-21T09:15:00+0530", 1, 2, 0.5, 1.5, 100] + ([50] if oi else [])]


def at(hh, mm, d=DAY):
    return R.ist(d, hh, mm)


def make(tmp_path, client, when):
    box = {"t": when}
    rec = R.Recorder(tmp_path, client=client, now_fn=lambda: box["t"])
    return rec, box


def test_universe_band_expiries_and_futures():
    uni = R.pick_universe(nfo_rows(), FakeClient().nse(), {"NIFTY": 25000.0, "BANKNIFTY": 57000.0}, DAY)
    opt = uni["options"]
    assert opt and all(abs(o["strike"] / (25000 if o["name"] == "NIFTY" else 57000) - 1) <= R.STRIKE_BAND for o in opt)
    assert {o["expiry"] for o in opt} == {"2026-12-22", "2026-12-29"}            # two nearest expiries
    assert [f["expiry"] for f in uni["futures"] if f["name"] == "NIFTY"] == ["2026-12-29", "2027-01-27"]
    assert len(uni["indices"]) == 2
    assert len(opt) + 6 <= 2 * R.MAX_PER_QUOTE                                      # at most 2 quote calls


def test_snapshots_every_five_minutes_in_session(tmp_path):
    fc = FakeClient()
    rec, box = make(tmp_path, fc, at(9, 15))
    assert rec.step()["status"] == "RECORDING"
    box["t"] = at(9, 17)
    rec.step()                                   # same 5-minute slot: no second snapshot
    box["t"] = at(9, 20, ) + timedelta(seconds=5)
    rec.step()
    with gzip.open(tmp_path / "india_rec" / DAY.isoformat() / "chain.jsonl.gz", "rt") as fh:
        lines = [json.loads(x) for x in fh]
    assert len(lines) == 2
    row = lines[0]["rows"][0]
    assert set(row) >= {"k", "ltp", "vol", "oi", "bq", "sq", "bid", "ask"} and len(row["bid"]) == 5
    assert all(len(q) <= 2 * R.MAX_PER_QUOTE for q in fc.quotes)          # KiteClient splits into <= 2 requests


def test_eod_after_1540_once_with_oi_for_futures(tmp_path):
    fc = FakeClient()
    rec, box = make(tmp_path, fc, at(15, 35))
    rec.step()
    assert not (tmp_path / "india_rec" / DAY.isoformat() / "fut_1m.json.gz").exists()
    box["t"] = at(15, 41)
    out = rec.step()
    assert any(a.startswith("eod") for a in out["actions"])
    with gzip.open(tmp_path / "india_rec" / DAY.isoformat() / "fut_1m.json.gz", "rt") as fh:
        fut = json.load(fh)
    assert len(fut) == 4 and all(len(v[0]) == 7 for v in fut.values())           # candle + OI
    n = len(fc.minutes)
    box["t"] = at(16, 0)
    rec.step()
    assert len(fc.minutes) == n                                                    # not fetched twice
    s = json.loads((tmp_path / "india_rec" / "summary.json").read_text())
    assert s["days_recorded"] == 1 and s["data_only"] and not s["broker_orders"]


def test_no_session_waits_and_catches_up_eod(tmp_path):
    fc = FakeClient(status="NO_SESSION")
    rec, box = make(tmp_path, fc, at(10, 0))
    assert rec.step()["status"] == "NO_SESSION" and fc.quotes == []
    fc.st = "OK"
    box["t"] = at(10, 0, DAY + timedelta(days=1)) - timedelta(minutes=50)        # next day 09:10 IST
    out = rec.step()
    assert any(a.startswith(f"eod {DAY}") for a in out["actions"])


def test_weekend_idle(tmp_path):
    fc = FakeClient()
    rec, _ = make(tmp_path, fc, at(11, 0, date(2026, 12, 19)))                   # Saturday
    assert rec.step()["status"] == "IDLE" and fc.quotes == []
