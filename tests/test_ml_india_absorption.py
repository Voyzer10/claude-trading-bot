"""Tests for ml_shadow.india_absorption (pure-Python absorption detector on heatmap minutes)."""
from __future__ import annotations

import json

from ml_shadow import india_absorption as A


def _day(n=40, spike_at=30, after_high=None, wall_after=500, sell_side=False):
    mins = {}
    for i in range(n):
        m = f"{9 + (16 + i) // 60:02d}:{(16 + i) % 60:02d}"
        px = 100.0
        c = {"bid": {"99.50": 300, "99.00": 300}, "ask": {"100.50": 300, "101.00": 300},
             "buy": {"100.00": 50}, "sell": {"99.50": 50}, "ltp": px}
        if i == spike_at:
            if sell_side:
                c["sell"] = {"99.00": 900, "99.50": 100}
                c["buy"] = {"100.00": 50}
                c["bid"] = {"99.00": 500, "98.50": 500}
            else:
                c["buy"] = {"101.00": 900, "100.50": 100}
                c["sell"] = {"100.00": 50}
                c["ask"] = {"101.00": 500, "101.50": 500}
        if spike_at < i <= spike_at + A.HOLD:
            if sell_side:
                c["bid"] = {"99.00": wall_after, "98.50": wall_after}
            else:
                c["ask"] = {"101.00": wall_after, "101.50": wall_after}
            if after_high is not None:
                c["buy"] = {f"{after_high:.2f}": 60}
        mins[m] = c
    return mins


def test_absorption_at_high_is_found():
    ev = A.detect(_day(), 0.5)
    assert len(ev) == 1
    e = ev[0]
    assert e["kind"] == "sell_absorption" and e["level"] == 101.0 and e["minute"] == "09:46"
    assert e["confirmed"] == "09:49" and e["vol_x"] >= A.VOL_X and e["share"] >= A.SHARE


def test_absorption_at_low_is_found():
    ev = A.detect(_day(sell_side=True), 0.5)
    assert [e["kind"] for e in ev] == ["buy_absorption"] and ev[0]["level"] == 99.0


def test_breakout_or_pulled_wall_is_not_absorption():
    assert A.detect(_day(after_high=102.0), 0.5) == []          # traded 2 bins through the level
    assert A.detect(_day(wall_after=100), 0.5) == []            # the asks were pulled
    assert A.detect(_day(spike_at=5), 0.5) == []                # not enough baseline yet
    assert A.detect(_day(spike_at=38), 0.5) == []               # not confirmable yet (needs 3 more minutes)
    assert A.detect({}, 0.5) == [] and A.detect(_day(), None) == []


def test_detect_all_and_api(tmp_path, monkeypatch):
    import pytest
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    body = A.detect_all({"NFO:NIFTY26DECFUT": {"bin": 0.5, "minutes": _day()}})
    assert body["params"]["v"] == A.VERSION and len(body["contracts"]["NFO:NIFTY26DECFUT"]) == 1
    monkeypatch.setenv("ML_SHADOW_DIR", str(tmp_path / "ml"))
    for k in ("VERCEL", "KV_REST_API_URL", "UPSTASH_REDIS_REST_URL", "DASHBOARD_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    d = tmp_path / "ml" / "india_ticks" / "2026-12-21"
    d.mkdir(parents=True)
    (d / "heat.json").write_text(json.dumps({"NFO:NIFTY26DECFUT": {"bin": 0.5, "minutes": _day()}}))
    import api.index as idx
    c = TestClient(idx.app)
    r = c.get("/api/py/ml/india/heatmap").json()            # no absorption.json yet: computed on the fly
    assert [e["kind"] for e in r["absorption"]] == ["sell_absorption"]
    (d / "absorption.json").write_text(json.dumps({"params": A.PARAMS, "contracts": {"NFO:NIFTY26DECFUT": []}}))
    assert c.get("/api/py/ml/india/heatmap").json()["absorption"] == []


def _after(mins, start_minute, prints):
    """Overwrite prints / ltp of the minutes after start_minute with the given sequence."""
    ks = sorted(k for k in mins if k > start_minute)
    for k, px in zip(ks, prints):
        mins[k]["buy"], mins[k]["sell"], mins[k]["ltp"] = {f"{px:.2f}": 10}, {}, px
    return mins


def test_paper_target_stop_time_and_open():
    e0 = A.detect(_day(), 0.5)[0]
    conf = e0["confirmed"]                                  # 09:49; entry 100.0, level 101, stop 102.5, risk 2.5
    win = _after(_day(n=90), conf, [99.0, 96.0])            # target 100 - 5 = 95? not yet, then ...
    win = _after(win, conf, [99.0, 97.0, 94.5])
    p = A.paper(dict(e0), win, 0.5, "NIFTY")
    assert p["exit_reason"] == "target" and p["exit"] == 95.0 and p["net_bps"] > 0
    lose = _after(_day(n=90), conf, [101.5, 103.0])
    p = A.paper(dict(e0), lose, 0.5, "NIFTY")
    assert p["exit_reason"] == "stop" and p["exit"] == 102.5 and p["net_bps"] < 0
    flat = A.paper(dict(e0), _day(n=90), 0.5, "NIFTY")
    assert flat["exit_reason"] == "time" and flat["exit_minute"] == "10:19"
    assert A.paper(dict(e0), _day(n=45), 0.5, "NIFTY") is None        # still open (data ends before any exit)


def test_hvn_flag_from_previous_session():
    prev = {"09:30": {"buy": {"101.00": 5000, "90.00": 1}, "sell": {"80.00": 1, "85.00": 1, "70.00": 1}}}
    body = A.detect_all({"NFO:NIFTY26DECFUT": {"bin": 0.5, "minutes": _day(n=90)}},
                        {"NFO:NIFTY26DECFUT": {"bin": 0.5, "minutes": prev}})
    e = body["contracts"]["NFO:NIFTY26DECFUT"][0]
    assert e["hvn"] is True and e["paper"]["status"] == "closed"
    far = {"09:30": {"buy": {"120.00": 5000, "90.00": 1}, "sell": {"80.00": 1, "85.00": 1}}}
    assert A.detect_all({"X:NIFTYF": {"bin": 0.5, "minutes": _day(n=90)}},
                        {"X:NIFTYF": {"bin": 0.5, "minutes": far}})["contracts"]["X:NIFTYF"][0]["hvn"] is False
    assert A.detect_all({"X:NIFTYF": {"bin": 0.5, "minutes": _day()}})["contracts"]["X:NIFTYF"][0]["hvn"] is None
