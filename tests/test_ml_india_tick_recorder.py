"""India futures tick recorder (ml_shadow/india_tick_recorder.py): binary parsing, instrument pick, buffering."""
from __future__ import annotations

import gzip
import json
import struct
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml_shadow import india_tick_recorder as T  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))


def full_packet(tok=13238786, ltp=2560050):
    head = struct.pack(">IiiiIIIiiiiI", tok, ltp, 75, 2559900, 123456, 9000, 8000, 2550000, 2565000, 2548000,
                       2549000, 1766200000)
    oi = struct.pack(">IIII", 5000000, 5100000, 4900000, 1766200001)
    depth = b"".join(struct.pack(">IiHH", 75 * (k + 1), ltp - 5 * (k + 1), k + 1, 0) for k in range(5))
    depth += b"".join(struct.pack(">IiHH", 50 * (k + 1), ltp + 5 * (k + 1), k + 2, 0) for k in range(5))
    p = head + oi + depth
    assert len(p) == 184
    return p


def message(*packets):
    return struct.pack(">H", len(packets)) + b"".join(struct.pack(">H", len(p)) + p for p in packets)


def test_parse_full_mode_with_depth_and_index():
    idx = struct.pack(">Iiiiiii", 256265, 2500000, 2510000, 2490000, 2495000, 2490000, 5000)
    ticks = T.parse_full(message(full_packet(), idx))
    f, i = ticks
    assert f["ltp"] == 25600.5 and f["ltq"] == 75 and f["vol"] == 123456 and f["bq"] == 9000 and f["sq"] == 8000
    assert f["oi"] == 5000000 and f["xt"] == 1766200001 and f["ltt"] == 1766200000
    assert f["bid"][0] == [25600.45, 75, 1] and f["ask"][4] == [25600.75, 250, 6] and len(f["bid"]) == 5
    assert i["ltp"] == 25000.0 and "bid" not in i
    assert T.parse_full(b"\x00") == []


def test_pick_current_and_next_futures_and_indices():
    nfo = [{"name": "NIFTY", "instrument_type": "FUT", "expiry": e, "tradingsymbol": f"NIFTY{e}FUT",
            "instrument_token": str(i)} for i, e in enumerate(["2026-11-25", "2026-12-29", "2027-01-27", "2027-02-24"])]
    nfo += [{"name": "NIFTY", "instrument_type": "CE", "expiry": "2026-12-29", "tradingsymbol": "X",
             "instrument_token": "99"}]
    nse = [{"tradingsymbol": "NIFTY 50", "instrument_token": "256265"},
           {"tradingsymbol": "INDIA VIX", "instrument_token": "264969"},
           {"tradingsymbol": "RELIANCE", "instrument_token": "1"}]
    lab = T.pick(nfo, nse, date(2026, 12, 21))
    assert set(lab.values()) == {"NFO:NIFTY2026-12-29FUT", "NFO:NIFTY2027-01-27FUT", "NSE:NIFTY 50", "NSE:INDIA VIX"}


def test_buffer_flush_window_and_summary(tmp_path):
    box = {"t": datetime(2026, 12, 21, 9, 20, tzinfo=IST).timestamp()}
    rec = T.TickRecorder(tmp_path, now_fn=lambda: box["t"])
    rec.new_day_if_needed(lambda: [], lambda: [{"tradingsymbol": "NIFTY 50", "instrument_token": "13238786"}])
    ticks = T.parse_full(message(full_packet(), full_packet()))
    rec.on_ticks(ticks)
    rec.on_ticks([{"tok": 1, "ltp": 1.0}])                       # unknown token: dropped
    assert rec.flush() == 0                                       # not 10 s yet
    box["t"] += 11
    assert rec.flush() == 2
    rec.on_ticks(T.parse_full(message(full_packet())))
    assert rec.flush(force=True) == 1
    with gzip.open(tmp_path / "india_ticks" / "2026-12-21" / "ticks.jsonl.gz", "rt") as fh:
        rows = [json.loads(x) for x in fh]
    assert len(rows) == 3 and rows[0]["k"] == "NSE:NIFTY 50" and "rt" in rows[0] and len(rows[0]["bid"]) == 5
    box["t"] = datetime(2026, 12, 21, 15, 40, tzinfo=IST).timestamp()
    rec.on_ticks(T.parse_full(message(full_packet())))           # after 15:35: not recorded
    assert rec.flush(force=True) == 0
    rec.beat()
    s = json.loads((tmp_path / "india_ticks" / "summary.json").read_text())
    assert s["ticks_today"] == 3 and s["days_recorded"] == 1 and s["data_only"] and not s["broker_orders"]
    box["t"] = datetime(2026, 12, 19, 10, 0, tzinfo=IST).timestamp()   # Saturday
    assert not rec.in_window()


def test_heat_aggregation_depth_and_tick_rule():
    h = T.HeatAgg()
    base = datetime(2026, 12, 21, 9, 30, 5, tzinfo=IST).timestamp()
    lab = "NFO:NIFTY26DECFUT"
    h.add({"k": lab, "rt": base, "ltp": 25600.0, "vol": 100, "bid": [[25599.9, 75, 1]], "ask": [[25600.2, 50, 1]]})
    h.add({"k": lab, "rt": base + 1, "ltp": 25600.4, "vol": 175, "bid": [[25599.9, 25, 1]], "ask": [[25600.6, 50, 1]]})
    h.add({"k": lab, "rt": base + 2, "ltp": 25599.6, "vol": 200})
    h.add({"k": "NSE:NIFTY 50", "rt": base, "ltp": 25590.0})                  # index: not in the heatmap
    snap = h.snapshot()
    assert list(snap) == [lab] and snap[lab]["bin"] == 0.5
    m = snap[lab]["minutes"]["09:30"]
    assert m["bid"] == {"25600.00": 50}                                        # (75 + 25) / 2 depth ticks
    assert m["ask"] == {"25600.00": 25, "25600.50": 25}
    assert m["buy"] == {"25600.50": 75} and m["sell"] == {"25599.50": 25} and m["ltp"] == 25599.6


def test_heat_file_written_on_flush_and_rebuilt(tmp_path):
    box = {"t": datetime(2026, 12, 21, 9, 20, tzinfo=IST).timestamp()}
    rec = T.TickRecorder(tmp_path, now_fn=lambda: box["t"])
    rec.labels = {13238786: "NFO:NIFTY26DECFUT"}
    rec.day = date(2026, 12, 21)
    rec.on_ticks(T.parse_full(message(full_packet())))
    rec.flush(force=True)
    heat = json.loads((tmp_path / "india_ticks" / "2026-12-21" / "heat.json").read_text())
    ab = json.loads((tmp_path / "india_ticks" / "2026-12-21" / "absorption.json").read_text())
    assert "params" in ab and set(ab["contracts"]) == set(heat)
    assert "NFO:NIFTY26DECFUT" in heat and heat["NFO:NIFTY26DECFUT"]["minutes"]["09:20"]["bid"]
    rec2 = T.TickRecorder(tmp_path, now_fn=lambda: box["t"])
    assert rec2.rebuild_heat(date(2026, 12, 21)) == 1
    assert rec2.heat.snapshot()["NFO:NIFTY26DECFUT"]["minutes"]["09:20"]["bid"]


def test_heatmap_api(tmp_path, monkeypatch):
    pytest = __import__("pytest")
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    monkeypatch.setenv("ML_SHADOW_DIR", str(tmp_path / "ml"))
    for k in ("VERCEL", "KV_REST_API_URL", "UPSTASH_REDIS_REST_URL", "DASHBOARD_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    import api.index as idx
    c = TestClient(idx.app)
    assert c.get("/api/py/ml/india/heatmap").json()["available"] is False
    d = tmp_path / "ml" / "india_ticks" / "2026-12-21"
    d.mkdir(parents=True)
    (d / "heat.json").write_text(json.dumps({"NFO:NIFTY26DECFUT": {"bin": 0.5, "minutes": {"09:30": {
        "bid": {"25600.00": 50}, "ask": {}, "buy": {}, "sell": {}, "ltp": 25600.1}}}}))
    r = c.get("/api/py/ml/india/heatmap").json()
    assert r["available"] and r["date"] == "2026-12-21" and r["inst"] == "NFO:NIFTY26DECFUT" and r["bin"] == 0.5
    assert c.get("/api/py/ml/india/heatmap?date=2020-01-01").json()["available"] is False
