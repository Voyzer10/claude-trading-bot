"""ml_shadow.event_h60: pure-Python forward paper test of intraday v1.2 h60 (no network, no numpy)."""
from __future__ import annotations

import json
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ml_shadow import event_h60 as E

UTC = timezone.utc
TODAY = date(2026, 12, 16)                                   # a Wednesday, regular session 14:30-21:00 UTC
OPEN = datetime(2026, 12, 16, 14, 30, tzinfo=UTC)
SYMS = [f"S{i:02d}" for i in range(30)]
GAPPERS = {"S00", "S01", "S02"}


def _model_doc(margin=1.0):
    tree = {"feature": [1, 0, 0], "threshold": [0.01, 0.0, 0.0], "missing_left": [1, 0, 0], "left": [1, 0, 0],
            "right": [2, 0, 0], "leaf": [0, 1, 1], "value": [0.0, -0.0001, 0.01]}
    return {"model_id": E.MODEL_ID, "paper_only": True, "sha256": "test",
            "strategy": {"rounds_min_after_open": [30, 90, 150, 210, 270, 330], "horizon_min": 60, "k_per_side": 2,
                         "margin": margin, "label_clip": 0.1,
                         "event": {"gap_abs_min": 0.02, "relvol_x_median_min": 3.0, "decided_at_min_after_open": 30},
                         "cost": {"floor_bps": 1.5, "default_bps": 3.0, "slippage_bps": 1.0, "half_spread": True,
                                  "spread_cap": 0.005}},
            "universe": {"symbols": SYMS},
            "model": {"type": "hgb_regressor_trees", "baseline": 0.0, "features": ["tod_min", "gap"], "trees": [tree]}}


def _bar(t, px, v=1000):
    return {"t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "o": px, "h": px * 1.001, "l": px * 0.999, "c": px * 1.0005,
            "v": v, "n": 10, "vw": px}


class FakeAlpaca:
    def __init__(self):
        self.calls = []

    def __call__(self, symbols, start, end, tf, adj):
        self.calls.append((tf, len(symbols), start, end))
        out = {}
        for s in symbols:
            rows = []
            if tf == "1Day":
                d = start
                while d < end:
                    if d.weekday() < 5:
                        rows.append({"t": d.strftime("%Y-%m-%dT05:00:00Z"), "c": 100.0 * (1 + 0.001 * (d.day % 3)),
                                     "v": 1e6})
                    d += timedelta(days=1)
            else:
                d0 = start
                while d0 < end:
                    day_open = d0.replace(hour=14, minute=30, second=0)
                    base = 104.0 if (s in GAPPERS and day_open.date() == TODAY) else 100.2
                    for k in range(78):
                        t = day_open + timedelta(minutes=5 * k)
                        if start <= t < end and day_open.weekday() < 5:
                            rows.append(_bar(t, base * (1 + 0.0002 * k)))
                    d0 = (day_open + timedelta(days=1)).replace(hour=14, minute=30)
            out[s] = rows
        return out


@pytest.fixture
def eng(tmp_path):
    mp = tmp_path / "model.json"
    mp.write_text(json.dumps(_model_doc()))
    return E.EventH60(tmp_path / "ml", fetcher=FakeAlpaca(), model_path=mp, delay_min=16, log=lambda s: None)


def _at(minutes_after_open, delay=16):
    return OPEN + timedelta(minutes=minutes_after_open + delay, seconds=5)


def test_full_round_trip_and_summary(eng):
    assert eng.step(_at(-40))["status"] == "WAITING"
    assert eng.step(_at(20))["status"] == "IDLE"                  # context built, nothing due yet
    s = eng.step(_at(30))
    assert any(a.startswith("ROUND 30: 3 events, 2 trades") for a in s["actions"])
    st = json.loads((eng.dir / "state.json").read_text())
    assert {p["symbol"] for p in st["pending"]} <= GAPPERS and len(st["pending"]) == 2
    s = eng.step(_at(35))
    assert sum(a.startswith("ENTER") for a in s["actions"]) == 2
    s = eng.step(_at(90))
    assert sum(a.startswith("EXIT") for a in s["actions"]) == 2
    trades = [json.loads(x) for x in (eng.dir / "trades.jsonl").read_text().splitlines()]
    t = trades[0]
    assert t["exit_reason"] == "HORIZON" and t["entry_slot"] == 6 and t["exit_slot"] == 17
    assert t["net_bps"] == pytest.approx(t["gross_bps"] - 2 * t["cost_side"] * 1e4)
    summ = json.loads((eng.dir / "summary.json").read_text())
    assert summ["trades"] == 2 and summ["long_trades"] == 2 and TODAY.isoformat() in summ["by_day"]


def test_kill_switch_blocks_new_entries(eng):
    eng.step(_at(20))
    (eng.ml_dir / "ml_control.json").write_text(json.dumps({"kill_switch": True}))
    eng.step(_at(30))
    eng.step(_at(35))
    st = json.loads((eng.dir / "state.json").read_text())
    assert st["pending"] == [] and st["open"] == []
    rows = [json.loads(x) for x in (eng.dir / "decisions.jsonl").read_text().splitlines()]
    assert any(r.get("decision") == "BLOCKED" for r in rows)


def test_late_start_marks_rounds_missed_but_keeps_events(eng):
    s = eng.step(_at(100))                                       # service started at 11:40 data clock
    st = json.loads((eng.dir / "state.json").read_text())
    assert st["missed_rounds"] == [30, 90] and st["events"] and not st["pending"]
    assert not any(a.startswith("ROUND") for a in s["actions"])


def test_requests_are_gated(eng):
    f = eng.fetcher
    eng.step(_at(20))
    n = len(f.calls)
    eng.step(_at(21))
    eng.step(_at(25))
    assert len(f.calls) == n                                      # nothing due -> no 5m fetch


def test_coin_flip_is_deterministic():
    assert E.coin_flip("x") == E.coin_flip("x") and {E.coin_flip(str(i)) for i in range(50)} == {1, -1}


def test_refuses_non_paper_model(tmp_path):
    d = _model_doc()
    d["paper_only"] = False
    mp = tmp_path / "m.json"
    mp.write_text(json.dumps(d))
    with pytest.raises(ValueError):
        E.EventH60(tmp_path, fetcher=FakeAlpaca(), model_path=mp)


def test_heartbeat_is_written_every_step(eng):
    eng.step(_at(-200))
    hb = json.loads((eng.dir / "heartbeat.json").read_text())
    assert hb["status"] == "WAITING" and hb["utc"].endswith("Z")


def test_context_is_built_in_batches_with_regular_session_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(E, "SYMBOLS_PER_REQUEST", 10)
    mp = tmp_path / "model.json"
    mp.write_text(json.dumps(_model_doc()))
    f = FakeAlpaca()
    eng = E.EventH60(tmp_path / "ml", fetcher=f, model_path=mp, delay_min=16, log=lambda s: None)
    eng.step(_at(-20))
    five = [c for c in f.calls if c[0] == "5Min"]
    assert len(five) == 3 * 5 and max(c[1] for c in f.calls) == 10           # 3 batches x 5 sessions
    assert all((c[3] - c[2]) <= timedelta(hours=6, minutes=30) for c in five)  # one regular session per request
    ctx = json.loads((eng.dir / f"context_{TODAY.isoformat()}.json").read_text())["symbols"]
    assert len(ctx) == 30 and ctx["S00"]["spread_est"] is not None and ctx["S00"]["prev_close_adj"]


def test_context_failure_is_throttled_and_visible(tmp_path):
    mp = tmp_path / "model.json"
    mp.write_text(json.dumps(_model_doc()))

    def broken(*a):
        raise RuntimeError("alpaca down")
    eng = E.EventH60(tmp_path / "ml", fetcher=broken, model_path=mp, delay_min=16, log=lambda s: None)
    with pytest.raises(RuntimeError):
        eng.step(_at(-20))
    assert json.loads((eng.dir / "heartbeat.json").read_text())["status"] == "ERROR"
    assert eng.step(_at(-15))["status"] == "CONTEXT_RETRY_WAIT"                # no new requests for 10 minutes


def test_negative_adjusted_prices_do_not_break_the_context(tmp_path):
    """Alpaca 'all' adjustment can give negative prices (IP, JTAI): 17 Dec 2026 the whole build failed on one name."""
    mp = tmp_path / "model.json"
    mp.write_text(json.dumps(_model_doc()))
    base = FakeAlpaca()

    def fetch(symbols, start, end, tf, adj):
        out = base(symbols, start, end, tf, adj)
        if tf == "1Day" and adj == "all" and "S05" in out:
            out["S05"] = [{**r, "c": -0.75 if k % 2 else 1.2} for k, r in enumerate(out["S05"])]
        return out
    eng = E.EventH60(tmp_path / "ml", fetcher=fetch, model_path=mp, delay_min=16, log=lambda s: None)
    assert eng.step(_at(-20))["status"] in ("WAITING", "IDLE")
    ctx = json.loads((eng.dir / f"context_{TODAY.isoformat()}.json").read_text())["symbols"]
    assert ctx["S05"]["prev_close_adj"] is None and ctx["S05"]["d_vol20"] is None
    assert ctx["S05"]["spread_est"] is not None and ctx["S06"]["prev_close_adj"]


def test_one_bad_symbol_is_logged_and_skipped(tmp_path, monkeypatch):
    mp = tmp_path / "model.json"
    mp.write_text(json.dumps(_model_doc()))
    real = E.daily_context

    def flaky(adj, raw, today):
        if adj and adj[0].get("_sym") == "S07":
            raise ValueError("boom")
        return real(adj, raw, today)
    base = FakeAlpaca()

    def fetch(symbols, start, end, tf, adj):
        out = base(symbols, start, end, tf, adj)
        if tf == "1Day" and "S07" in out:
            out["S07"] = [{**r, "_sym": "S07"} for r in out["S07"]]
        return out
    monkeypatch.setattr(E, "daily_context", flaky)
    eng = E.EventH60(tmp_path / "ml", fetcher=fetch, model_path=mp, delay_min=16, log=lambda s: None)
    eng.step(_at(-20))
    ctx = json.loads((eng.dir / f"context_{TODAY.isoformat()}.json").read_text())["symbols"]
    assert len(ctx) == 30 and ctx["S07"]["prev_close_adj"] is None and ctx["S08"]["prev_close_adj"]
    assert "context S07: ValueError: boom" in (eng.dir / "errors.log").read_text()


def test_no_context_build_after_the_close_when_flat(tmp_path):
    mp = tmp_path / "model.json"
    mp.write_text(json.dumps(_model_doc()))
    f = FakeAlpaca()
    eng = E.EventH60(tmp_path / "ml", fetcher=f, model_path=mp, delay_min=16, log=lambda s: None)
    assert eng.step(_at(400))["status"] == "SESSION_CLOSED" and f.calls == []
