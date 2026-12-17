"""Trade view for both ML paper bots: exact "why" contributions, planned exit, live mark and the trade chart API.
Display only: nothing here may change a prediction or a trading decision."""
from __future__ import annotations

import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml_shadow import event_h60 as E  # noqa: E402
from ml_shadow import explain as X  # noqa: E402
from ml_shadow import paper_sim  # noqa: E402
from ml_shadow.config import apply_control_update, read_json  # noqa: E402
from ml_shadow.registry import available_model_ids, load_deployed_model  # noqa: E402
from ml_shadow.service import MlShadowService  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))
import test_ml_event_h60 as EV  # noqa: E402
import test_ml_paper as PP  # noqa: E402

import api._ml_trades as T  # noqa: E402

UTC = timezone.utc


def test_linear_contributions_add_up_to_the_up_minus_down_logit():
    m = load_deployed_model("exploratory_v1_10bps")
    rnd = random.Random(3)
    for _ in range(50):
        z = {n: rnd.gauss(0, 1.5) for n in m.feature_names}
        w = X.linear_direction(m, z)
        lu = sum(m.weights[0][j] * z[n] for j, n in enumerate(m.feature_names)) + m.biases[0]
        ld = sum(m.weights[1][j] * z[n] for j, n in enumerate(m.feature_names)) + m.biases[1]
        assert w["total"] == pytest.approx(lu - ld, abs=1e-4)
        assert sum(i["contribution"] for i in w["items"]) + w["bias"] == pytest.approx(lu - ld, abs=1e-3)
        assert len(w["items"]) == 23 and all(i["label"] for i in w["items"])


def test_tree_contributions_are_exact_on_the_frozen_event_model():
    doc = json.loads((ROOT / "ml_shadow/registry/event_h60_v1/model.json").read_text())["model"]
    te = E.TreeEnsemble(doc)
    rnd = random.Random(7)
    for _ in range(100):
        row = {f: (None if rnd.random() < 0.1 else rnd.gauss(0, 0.03)) for f in doc["features"]}
        row.update(tod_min=float(rnd.choice([30, 90, 150, 270])), n_events_today=35.0, relvol_x_median=rnd.uniform(0, 8))
        bias, c = X.tree_contributions(doc["trees"], doc["features"], doc["baseline"], row)
        assert bias + sum(c.values()) == pytest.approx(te.predict(row), abs=1e-12)


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("ML_SHADOW_DIR", str(tmp_path / "ml"))
    for k in ("VERCEL", "KV_REST_API_URL", "UPSTASH_REDIS_REST_URL", "DASHBOARD_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    import api.index as idx
    yield TestClient(idx.app)
    T.set_fetcher(None)


def _event_ledger(tmp_path):
    mp = tmp_path / "model.json"
    mp.write_text(json.dumps(EV._model_doc()))
    eng = E.EventH60(tmp_path / "ml", fetcher=EV.FakeAlpaca(), model_path=mp, delay_min=16, log=lambda s: None)
    eng.step(EV._at(20))
    eng.step(EV._at(30))
    eng.step(EV._at(35))
    eng.step(EV._at(90))       # first two closed, round 90 decided
    eng.step(EV._at(95))       # round-90 trades entered and open
    return eng


def test_event_trades_carry_features_and_reasons_without_changing_decisions(tmp_path):
    eng = _event_ledger(tmp_path)
    trades = [json.loads(x) for x in (eng.dir / "trades.jsonl").read_text().splitlines()]
    assert len(trades) == 2
    for t in trades:
        w = t["why"]
        assert w and t["features"]["gap"] is not None
        assert w["bias_bps"] + sum(c for _, c in w["top"]) == pytest.approx(t["pred"] * 1e4, abs=0.01)
    rounds = [json.loads(x) for x in (eng.dir / "decisions.jsonl").read_text().splitlines() if '"ROUND"' in x]
    assert rounds[0]["taken"] and all(len(x) == 3 for x in rounds[0]["taken"])


def test_event_api_positions_and_trade_view(tmp_path, client, monkeypatch):
    eng = _event_ledger(tmp_path)
    fake = EV.FakeAlpaca()
    T.set_fetcher(lambda syms, a, b: fake(syms, a, b, "5Min", "raw"))
    monkeypatch.setattr(T, "data_clock", lambda now=None: EV.OPEN + timedelta(minutes=100))
    r = client.get("/api/py/ml/event").json()
    assert r["broker_orders"] is False and r["positions"]
    p = r["positions"][0]
    assert p["status"] == "OPEN" and p["planned_exit_utc"] == "2026-12-16T17:00:00Z"
    assert p["mark"] and p["mark"]["price"] > 0 and "features" not in p
    assert all("features" not in t for t in r["trades"])

    closed = [json.loads(x) for x in (eng.dir / "trades.jsonl").read_text().splitlines()][0]
    d = client.get("/api/py/ml/trade", params={"bot": "event", "trade_id": closed["trade_id"]}).json()
    assert d["status"] == "CLOSED" and d["symbol"] == closed["symbol"]
    assert d["entry_utc"] == "2026-12-16T15:00:00Z" and d["exit_utc"] == "2026-12-16T16:00:00Z"
    assert len(d["candles"]) == 20 and d["vwap"] and d["why"]["items"]
    assert d["why"]["bias"] + sum(i["contribution"] for i in d["why"]["items"]) + d["why"]["other"] == pytest.approx(
        d["why"]["total"], abs=0.01)
    assert client.get("/api/py/ml/trade", params={"bot": "event", "trade_id": "nope"}).status_code == 404
    assert client.get("/api/py/ml/trade", params={"bot": "live", "trade_id": "x"}).status_code == 400


def test_paper_api_planned_exit_mark_and_trade_view(tmp_path, client, monkeypatch):
    ml = tmp_path / "ml"
    ml.mkdir()
    apply_control_update(ml, {"enabled_symbols": ["AAPL"], "paper": {"min_confidence": 0.0}},
                         available_models=available_model_ids())
    day = PP._bars(PP.OPEN_NY, 78, step=0.25)
    bars = PP._prev_day_bars() + day
    svc = MlShadowService(ml_dir=ml, bars_fetcher=lambda s, a, b: {"AAPL": bars[: 78 + 30]},
                          alert_sender=lambda k, t: True)
    svc.run_once(now_utc=(PP.OPEN_NY + timedelta(minutes=5 * 30)).astimezone(UTC))
    st = read_json(ml / paper_sim.PAPER_STATE_FILE)
    pos = st["positions"][0]
    assert len(pos["z_scores"]) == 23 and len(pos["features"]) == 23

    T.set_fetcher(lambda syms, a, b: {"AAPL": [x for x in day if a.strftime("%Y-%m-%dT%H:%M:%SZ") <= x["t"]]})
    monkeypatch.setattr(T, "data_clock", lambda now=None: (PP.OPEN_NY + timedelta(minutes=5 * 33)).astimezone(UTC))
    r = client.get("/api/py/ml/paper").json()
    op = r["summary"]["open_positions"][0]
    sig = datetime.fromisoformat(pos["signal_bar_ts"].replace("Z", "+00:00"))
    assert op["planned_exit_utc"] == (sig + timedelta(minutes=65)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert "z_scores" not in op

    d = client.get("/api/py/ml/trade", params={"bot": "paper", "trade_id": pos["trade_id"]}).json()
    assert d["symbol"] == "AAPL" and d["date"] == "2026-12-07" and len(d["candles"]) == 33
    w = d["why"]
    assert w["kind"] == "linear" and len(w["items"]) == 23
    assert sum(i["contribution"] for i in w["items"]) + w["bias"] == pytest.approx(w["total"], abs=1e-3)
    assert d["prediction"]["label"] == ("UP" if pos["side"] > 0 else "DOWN")


def test_marks_never_raise_when_the_feed_fails(monkeypatch):
    def boom(*a):
        raise RuntimeError("down")
    T.set_fetcher(boom)
    monkeypatch.setattr(T, "data_clock", lambda now=None: EV.OPEN + timedelta(minutes=60))
    assert T.latest_marks(["AAPL"]) == {}
    T.set_fetcher(None)
