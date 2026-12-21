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
