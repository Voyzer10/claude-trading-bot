"""Batch D2 regression tests: API and operational stability.

Issue 1  api/_timemachine.py   chart_timemachine: missing / malformed candle times and recorded bar counts
Issue 2  api/_ops.py           paper config normalisation, rules-file reset, typed specs, optional psutil
Issue 3  api/index.py          optional routers (chart_test, v6): fallback, isolation, logged failures
Issue 4  api/_chart_test.py    _analyze_smc_ctx for v5 / v4 / v3 / v2 / rules against each scanner's own contract
"""
from __future__ import annotations

import json
import logging
import math
import os
import random
import subprocess
import sys
import textwrap
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api import _chart as CH  # noqa: E402
from api import _chart_test as CT  # noqa: E402
from api import _ops as O  # noqa: E402
from api import _timemachine as TMA  # noqa: E402


# ===================================================================== Issue 1: api/_timemachine.py

def _tm_record(time_val, bar_end, bars=None):
    tm = {"replay": {"p_target": 0.5, "p_stop": 0.3, "p_neither": 0.2, "avg_r": 0.1, "paths": 1000}, "gate": "info only"}
    if bars is not None:
        tm["replay"]["bars"] = bars
    return {"time": time_val, "symbol": "US:AAPL", "result": "skipped", "why": "test",
            "steps": {"1_scanner": {"side": "long", "bar_end": bar_end, "price": 100.0, "setup_name": "t"},
                      "4_exit": {"stop": 98.0, "target": 104.0},
                      "5_timemachine": tm}}


def _hist(n=60, end=datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)):
    return [(end - timedelta(minutes=5 * (n - k)), 100.0 + 0.1 * k, 100.5 + 0.1 * k, 99.5 + 0.1 * k, 100.2 + 0.1 * k)
            for k in range(n)]


@pytest.fixture
def tm_env(monkeypatch: pytest.MonkeyPatch):
    """chart_timemachine with no network: decisions, candles and history are supplied; every fetch is recorded."""
    calls = {"history": [], "candles": []}
    state = {"rec": None, "hist": []}
    monkeypatch.setattr(CH, "_decisions", lambda: [state["rec"]] if state["rec"] else [])

    def _candles(m, s, since, *a, **k):
        calls["candles"].append(since)
        return []

    def _history(m, s, upto):
        calls["history"].append(upto)
        return list(state["hist"])

    monkeypatch.setattr(CH, "candles", _candles)
    monkeypatch.setattr(TMA, "_history_rows", _history)
    return state, calls


def test_d2_issue1_valid_bar_end_places_the_run_at_that_candle(tm_env) -> None:
    state, calls = tm_env
    state["rec"] = _tm_record("2026-11-25T20:00:00+05:30", "2026-11-25T14:30:00+00:00")
    out = TMA.chart_timemachine("2026-11-25T20:00:00+05:30", "US:AAPL")
    bar = int(datetime(2026, 11, 25, 14, 30, tzinfo=timezone.utc).timestamp())
    assert out["pos"]["entry_time"] == "2026-11-25T14:30:00+00:00"
    assert calls["history"] == [bar + 300]
    assert any(m["t"] == bar and m["text"] == "time machine ran" for m in out["markers"])
    # response contract preserved
    assert {"markers", "verdict", "pos", "replay", "note"} <= set(out)
    assert set(out["replay"]) == {"start", "step", "bars", "paths", "r_hist", "stats"}


def test_d2_issue1_missing_bar_end_falls_back_to_the_decision_time(tm_env) -> None:
    state, _ = tm_env
    state["rec"] = _tm_record("2026-11-25T20:00:00+05:30", None)
    out = TMA.chart_timemachine("2026-11-25T20:00:00+05:30", "US:AAPL")
    assert out["pos"]["entry_time"] == "2026-11-25T14:30:00+00:00"   # 20:00 IST, the decision's own (real) time


@pytest.mark.parametrize("time_val,bar_end", [
    ("not-a-time", None),                 # malformed time, missing bar_end
    ("not-a-time", "also-not-a-time"),    # both malformed
    ("", ""),                             # both empty
])
def test_d2_issue1_no_valid_time_is_a_422_and_nothing_is_fetched_or_invented(tm_env, time_val, bar_end) -> None:
    state, calls = tm_env
    state["rec"] = _tm_record(time_val, bar_end)
    with pytest.raises(HTTPException) as ei:
        TMA.chart_timemachine(time_val, "US:AAPL")
    assert ei.value.status_code == 422
    assert "no valid candle time" in ei.value.detail
    assert calls == {"history": [], "candles": []}   # no candle request with an invented time


@pytest.mark.parametrize("recorded,expected", [(12, 12), ("12", 12), (12.0, 12), ("abc", None), (-5, None),
                                               (0, None), (float("nan"), None), (True, None), (None, None)])
def test_d2_issue1_recorded_bar_count_is_used_only_when_valid(tm_env, monkeypatch, recorded, expected) -> None:
    state, _ = tm_env
    import timemachine_v4 as TM
    seen = []
    monkeypatch.setattr(TM, "replay", lambda rows, side, e, s, t, bars, *a, **k: seen.append(bars) or None)
    state["hist"] = _hist()
    state["rec"] = _tm_record("2026-11-25T20:00:00+05:30", "2026-11-25T15:00:00+00:00", bars=recorded)
    out = TMA.chart_timemachine("2026-11-25T20:00:00+05:30", "US:AAPL")
    day_of, intraday = TMA._day_fn("US")
    want = expected if expected is not None else TM.bars_left(state["hist"], day_of, intraday)
    assert seen == [want] and out["replay"]["bars"] == want and isinstance(want, int)


def test_d2_issue1_pos_int() -> None:
    assert TMA._pos_int("7") == 7 and TMA._pos_int(7.9) == 7
    for bad in (None, "x", [], {}, -1, 0, 0.5, math.inf, math.nan, False):
        assert TMA._pos_int(bad) is None


# ===================================================================== Issue 2: api/_ops.py

@pytest.fixture
def ops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The ops router on its own app, every file in tmp_path."""
    live = tmp_path / "live"
    live.mkdir()
    monkeypatch.setattr(O, "PAPER_CFG", str(tmp_path / "paper" / "config.json"))
    monkeypatch.setattr(O, "LIVE", str(live))
    monkeypatch.setattr(O, "LOG", str(live / "log.txt"))
    monkeypatch.setattr(O, "RULES", str(live / "auto_config.json"))
    monkeypatch.setattr(O, "ALERTS", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(O, "PREFS", str(tmp_path / "prefs.json"))
    monkeypatch.setattr(O, "UNIVERSE", str(tmp_path / "universe.txt"))
    monkeypatch.setattr(O, "LEDGER", str(tmp_path / "paper" / "ledger.json"))
    app = FastAPI()
    app.include_router(O.router)
    return TestClient(app), tmp_path


def _write(path: Path | str, doc) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")


def test_d2_issue2a_valid_config_keeps_settings_and_fills_defaults(ops) -> None:
    client, _ = ops
    _write(O.PAPER_CFG, {"accounts": {"US": {"capital": 1234.0, "custom": "kept"}, "EXTRA": {"capital": 5}}, "other": 1})
    cfg = O._paper_cfg()
    import paper
    assert cfg["accounts"]["US"]["capital"] == 1234.0 and cfg["accounts"]["US"]["custom"] == "kept"
    assert cfg["accounts"]["EXTRA"] == {"capital": 5} and cfg["other"] == 1
    for name, acc in paper.DEFAULT_CONFIG["accounts"].items():
        assert set(acc) <= set(cfg["accounts"][name])
    assert client.get("/api/py/ops/settings").status_code == 200


@pytest.mark.parametrize("doc", [{}, {"accounts": None}, {"accounts": {"US": None}}, {"accounts": {"EXTRA": None}}])
def test_d2_issue2a_missing_or_null_accounts_normalise(ops, doc) -> None:
    client, _ = ops
    _write(O.PAPER_CFG, doc)
    import paper
    cfg = O._paper_cfg()
    assert cfg["accounts"]["US"]["capital"] == paper.DEFAULT_CONFIG["accounts"]["US"]["capital"]
    assert all(isinstance(v, dict) for v in cfg["accounts"].values())
    r = client.get("/api/py/ops/settings")
    assert r.status_code == 200 and "US" in r.json()["risk"]
    r = client.post("/api/py/ops/settings/risk", json={"account": "US", "changes": {"capital": 2000}})
    assert r.status_code == 200 and r.json()["changed"]
    saved = json.loads(Path(O.PAPER_CFG).read_text(encoding="utf-8"))
    assert saved["accounts"]["US"]["capital"] == 2000.0


@pytest.mark.parametrize("doc,what", [
    ([1, 2], "is a JSON list, not an object"),
    ('"text"', "is a JSON str, not an object"),
    ({"accounts": []}, '"accounts" is a JSON list'),
    ({"accounts": "x"}, '"accounts" is a JSON str'),
    ({"accounts": {"US": "x"}}, "account US is a JSON str"),
    ({"accounts": {"US": [1]}}, "account US is a JSON list"),
])
def test_d2_issue2a_malformed_config_fails_safely_and_is_not_overwritten(ops, doc, what) -> None:
    client, _ = ops
    _write(O.PAPER_CFG, doc)
    before = Path(O.PAPER_CFG).read_bytes()
    with pytest.raises(HTTPException) as ei:
        O._paper_cfg()
    assert ei.value.status_code == 500 and what in ei.value.detail and "nothing was changed" in ei.value.detail
    for call in (lambda: client.get("/api/py/ops/settings"),
                 lambda: client.post("/api/py/ops/settings/risk", json={"account": "US", "changes": {"capital": 2000}})):
        r = call()
        assert r.status_code == 500 and what in r.json()["detail"]
    assert Path(O.PAPER_CFG).read_bytes() == before


def test_d2_issue2b_dict_keep_is_not_a_typeerror_with_json_keys() -> None:
    """The reported TypeError needs a non-str key; JSON object keys are always str, and a key in both dicts
    simply takes the kept value (no error). Verified before any change was made."""
    d = {"stop": "range-mid", "auto_buy": False}
    keep = json.loads('{"auto_buy": true, "1": 2}')
    assert dict(d, **keep) == {"stop": "range-mid", "auto_buy": True, "1": 2}
    non_str_keys: dict[Any, int] = {1: 2}   # only reachable with a non-str key, which _read_json never yields
    with pytest.raises(TypeError):
        dict(d, **non_str_keys)


def test_d2_issue2b_reset_keeps_switches_and_repairs_a_non_object_file(ops, monkeypatch) -> None:
    client, _ = ops
    monkeypatch.setattr(O, "_market_defaults", lambda m: {"stop": "range-mid", "target_r": 2.0, "auto_buy": False})
    path = Path(O.LIVE) / O.MARKET_RULES["NSE"]["file"]
    _write(path, {"target_r": 3.5, "auto_buy": True, "_note": "x"})
    assert client.post("/api/py/ops/settings/market-rules/reset", json={"market": "NSE"}).status_code == 200
    assert json.loads(path.read_text()) == {"stop": "range-mid", "target_r": 2.0, "auto_buy": True, "_note": "x"}
    for bad in ("[1, 2]", "null", '"s"'):
        path.write_text(bad, encoding="utf-8")
        r = client.post("/api/py/ops/settings/market-rules/reset", json={"market": "NSE"})
        assert r.status_code == 200
        assert json.loads(path.read_text()) == {"stop": "range-mid", "target_r": 2.0, "auto_buy": False}
    assert "repaired: trader/live/auto_nse_config.json is a JSON str" in Path(O.LOG).read_text(encoding="utf-8")


def test_d2_issue2b_settings_show_and_refuse_a_non_object_rules_file(ops, monkeypatch) -> None:
    client, _ = ops
    monkeypatch.setattr(O, "_market_defaults", lambda m: {"stop": "range-mid", "target_r": 2.0})
    path = Path(O.LIVE) / O.MARKET_RULES["NSE"]["file"]
    path.write_text("[1, 2]", encoding="utf-8")
    r = client.get("/api/py/ops/settings")
    assert r.status_code == 200
    nse, us = r.json()["markets"]["NSE"], r.json()["markets"]["US"]
    assert "is a JSON list" in nse["file_error"] and all(v is None for v in nse["rules"].values())
    assert nse["defaults"]["target_r"] == 2.0 and "file_error" not in us
    r = client.post("/api/py/ops/settings/market-rules", json={"market": "NSE", "changes": {"target_r": 3}})
    assert r.status_code == 500 and "reset this market's rules" in r.json()["detail"]
    assert path.read_text(encoding="utf-8") == "[1, 2]"


def test_d2_issue2c_typed_specs_keep_their_shape() -> None:
    for m, spec in O.MARKET_RULES.items():
        assert set(spec) == {"file", "module", "account", "fields"}
        assert all(isinstance(f, dict) and "type" in f for f in spec["fields"].values())
    assert all("type" in f for f in list(O.RISK_FIELDS.values()) + list(O.RULE_FIELDS.values()))


def test_d2_issue2c_performance_and_agg_keep_real_nones(ops) -> None:
    client, _ = ops
    _write(O.LEDGER, {"accounts": {"US": {"budget_reset": {"at": "2026-11-01"}}}, "open": [], "closed": []})
    acc = client.get("/api/py/ops/performance").json()["accounts"]["US"]
    assert acc["trades"] == 0 and acc["win_rate"] is None and acc["avg_r"] is None
    assert acc["best"] is None and acc["worst"] is None
    assert O._agg([]) == {"trades": 0, "wins": 0, "win_rate": None, "pnl": 0, "total_r": 0, "avg_r": None,
                          "best_r": None, "worst_r": None}


def _fake_psutil(fail=False):
    m = types.ModuleType("psutil")

    def boom(*a, **k):
        raise PermissionError("denied by sandbox")

    vars(m).update(
        pid_exists=boom if fail else (lambda pid: pid == 4242),
        virtual_memory=boom if fail else (lambda: types.SimpleNamespace(total=8e9, available=2e9, percent=75.0)),
        cpu_percent=boom if fail else (lambda interval=None: 12.5),
        cpu_count=lambda: 4,
        boot_time=boom if fail else (lambda: 1_700_000_000),
    )
    return m


def test_d2_issue2d_psutil_available(ops, monkeypatch) -> None:
    client, _ = ops
    monkeypatch.setitem(sys.modules, "psutil", _fake_psutil())
    out = client.get("/api/py/ops/system").json()
    assert out["cpu_pct"] == 12.5 and out["cpus"] == 4 and out["mem"]["pct"] == 75.0 and "note" not in out
    assert O._proc_alive(4242) is True and O._proc_alive("4242") is True and O._proc_alive(1) is False


def test_d2_issue2d_psutil_refusing_degrades_to_unknown(ops, monkeypatch) -> None:
    client, _ = ops
    monkeypatch.setitem(sys.modules, "psutil", _fake_psutil(fail=True))
    r = client.get("/api/py/ops/system")
    assert r.status_code == 200
    out = r.json()
    assert not {"cpu_pct", "cpus", "mem", "boot_time"} & set(out)   # all or nothing, never a partial reading
    assert out["note"].startswith("CPU and memory unavailable: denied by sandbox")
    assert {"host", "platform", "python", "disk", "runner", "files"} <= set(out)
    want = os.path.exists("/proc/123") if os.name == "posix" else None
    assert O._proc_alive(123) is want


def test_d2_issue2d_psutil_missing_and_malformed_pid(ops, monkeypatch) -> None:
    client, _ = ops
    monkeypatch.setitem(sys.modules, "psutil", None)   # import psutil -> ImportError
    out = client.get("/api/py/ops/system").json()
    assert out["note"].startswith("install psutil")
    for pid in (None, 0, "", "abc", [1], {"x": 1}):
        assert O._proc_alive(pid) is None


# ===================================================================== Issue 3: api/index.py

@pytest.fixture
def index_mod(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("VERCEL", raising=False)
    import api.index as index
    return index


def _fresh_app(index, monkeypatch):
    app = FastAPI()
    monkeypatch.setattr(index, "app", app)
    monkeypatch.setattr(index, "OPTIONAL_ROUTERS", {})
    return app


def _paths(app):
    return {getattr(r, "path", None) for r in app.routes}


def test_d2_issue3_optional_router_loads(index_mod, monkeypatch) -> None:
    app = _fresh_app(index_mod, monkeypatch)
    assert index_mod._include_optional_router("chart_test", "api._chart_test", "_chart_test") is True
    assert "/api/py/chart-test/analyze" in _paths(app) and index_mod.OPTIONAL_ROUTERS["chart_test"] == "loaded"


def test_d2_issue3_fallback_name_is_used_like_the_sibling_routers(index_mod, monkeypatch) -> None:
    app = _fresh_app(index_mod, monkeypatch)
    monkeypatch.syspath_prepend(os.path.join(ROOT, "api"))   # api/ itself on sys.path, as for the sibling fallbacks
    assert index_mod._include_optional_router("chart_test", "api._no_such_router", "_chart_test") is True
    assert "/api/py/chart-test/analyze" in _paths(app)


def test_d2_issue3_missing_router_is_logged_not_fatal(index_mod, monkeypatch, caplog) -> None:
    app = _fresh_app(index_mod, monkeypatch)
    with caplog.at_level(logging.WARNING, logger="trader.api"):
        assert index_mod._include_optional_router("ghost", "api._ghost_router", "_ghost_router") is False
    assert index_mod.OPTIONAL_ROUTERS["ghost"] == "missing: api._ghost_router, _ghost_router"
    assert "optional API router 'ghost' not available" in caplog.text
    assert _paths(app) == _paths(FastAPI())


def test_d2_issue3_router_that_fails_to_import_is_logged_with_traceback(index_mod, monkeypatch, tmp_path, caplog) -> None:
    _fresh_app(index_mod, monkeypatch)
    (tmp_path / "d2_broken_router.py").write_text("raise RuntimeError('boom at import')\n", encoding="utf-8")
    (tmp_path / "d2_dep_router.py").write_text("import d2_definitely_missing_dependency\n", encoding="utf-8")
    (tmp_path / "d2_norouter.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    with caplog.at_level(logging.ERROR, logger="trader.api"):
        assert index_mod._include_optional_router("broken", "d2_broken_router") is False
        assert index_mod._include_optional_router("dep", "d2_dep_router") is False
        assert index_mod._include_optional_router("norouter", "d2_norouter") is False
    st = index_mod.OPTIONAL_ROUTERS
    assert st["broken"] == "failed: RuntimeError: boom at import"
    assert st["dep"].startswith("failed: ModuleNotFoundError")   # a missing dependency is a failure, not "missing"
    assert st["norouter"].startswith("failed: AttributeError")
    assert caplog.text.count("Traceback") == 3


def _startup(block):
    """Import api.index in a clean interpreter in LOCAL mode, blocking modules named in `block`; report the routes."""
    code = textwrap.dedent("""
        import json, sys
        for name in %r:
            sys.modules[name] = None
        import api.index as index
        print(json.dumps({"paths": sorted({getattr(r, "path", "") for r in index.app.routes}),
                          "optional": index.OPTIONAL_ROUTERS, "local": index.LOCAL}))
    """ % (list(block),))
    env = {k: v for k, v in os.environ.items() if k not in ("VERCEL", "KV_REST_API_URL", "UPSTASH_REDIS_REST_URL")}
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1]), r.stderr


CORE_ROUTES = {"/api/py/health", "/api/py/snapshot", "/api/py/ops/system", "/api/py/ops/settings",
               "/api/py/timemachine", "/api/py/chart/timemachine"}


def test_d2_issue3_app_startup_with_every_router() -> None:
    out, _ = _startup([])
    assert out["local"] is True
    assert CORE_ROUTES | {"/api/py/chart-test/analyze"} <= set(out["paths"])
    assert out["optional"]["chart_test"] == "loaded"


def test_d2_issue3_app_startup_without_the_chart_test_router() -> None:
    out, err = _startup(["api._chart_test", "_chart_test"])
    assert CORE_ROUTES <= set(out["paths"]) and "/api/py/chart-test/analyze" not in out["paths"]
    assert out["optional"]["chart_test"].startswith("missing:")
    assert "optional API router 'chart_test' not available" in err


# ===================================================================== Issue 4: api/_chart_test.py

def _candles(seed=1, n=600):
    """A deterministic random walk with alternating 40-candle drifts: every scanner finds longs and shorts on it."""
    rnd = random.Random(seed)
    px, out = 100.0, []
    for i in range(n):
        drift = 0.6 * (1 if (i // 40) % 2 == 0 else -1)
        o = px
        c = max(1.0, o + rnd.gauss(drift * 0.1, 1.0))
        h = max(o, c) + abs(rnd.gauss(0, 0.5))
        lo = min(o, c) - abs(rnd.gauss(0, 0.5))
        out.append([1_700_000_000 + i * 900, round(o, 4), round(h, 4), round(lo, 4), round(c, 4), 1000 + rnd.randint(0, 500)])
        px = c
    return out


@pytest.fixture(scope="module")
def chart_client():
    app = FastAPI()
    app.include_router(CT.router)
    return TestClient(app)


def _analyze(client, version, **opts):
    r = client.post("/api/py/chart-test/analyze", json={"scanner_version": version, "candles": _candles(), "options": opts})
    assert r.status_code == 200, r.text
    return r.json()


def _key(t):
    return (t["entry_index"], t["side"], t["entry"])


def _scanner_rows():
    return CT._scanner_rows(CT._norm_candles(_candles()))


def _expected(version, min_rr=1.0):
    """Each scanner called the way its live caller calls it (smc_playbook / research), filtered like the helper."""
    rows, day = _scanner_rows(), CT._utc_day
    exp = set()
    if version == "v5":
        import scanner_v5 as V5
        for t in V5.sequence(rows, day, c=0.146, min_rr=min_rr):
            if V5.rr(t) >= min_rr:
                exp.add((t["i"], "SELL" if t["side"] == "short" else "BUY", CT._r(t["entry"])))
    elif version == "v4":
        import scanner_v4 as V4
        for t in V4.sequence(rows, day, intraday=False):
            if t.get("target") is not None and V4.rr(t) >= min_rr:
                exp.add((t["i"], "SELL" if t["side"] == "short" else "BUY", CT._r(t["entry"])))
    elif version == "v3":
        import sweep_reversal as V3
        for short in (False, True):
            for s in V3.signals(rows, day, short=short)[1]:
                st = V3.stop_for(s)
                if V3.rr(s, st, V3.target_for(s, "2R", st)) >= min_rr:
                    exp.add((s["i"], "SELL" if short else "BUY", CT._r(s["entry"])))
    elif version == "v2":
        import abcd as V2
        for short in (False, True):
            for s in V2.signals(rows, day, short=short)[1]:
                st = V2.stop_for(s, "c_low", 0.1)
                tp = V2.target_for(None, s, "2R", st)
                if abs(tp - s["entry"]) / abs(s["entry"] - st) >= min_rr:
                    exp.add((s["i"], "SELL" if short else "BUY", CT._r(s["entry"])))
    return exp


@pytest.mark.parametrize("version", ["v5", "v4", "v3", "v2"])
def test_d2_issue4_scanner_versions_match_their_scanner_on_both_sides(chart_client, version) -> None:
    res = _analyze(chart_client, version)
    trades = res["trades"]
    assert {t["side"] for t in trades} == {"BUY", "SELL"}
    assert {_key(t) for t in trades} == _expected(version)
    assert res["summary"]["setups_found"] == len(trades)
    assert {"scanner_version", "strategy_name", "strategy_summary", "candle_count", "calibration_available", "summary",
            "swings", "lines", "zones", "markers", "trades", "checklist"} <= set(res)
    for t in trades:
        assert t["rr"] >= 1.0
        if t["side"] == "BUY":
            assert t["sl"] < t["entry"] < t["tp"], t
        else:
            assert t["tp"] < t["entry"] < t["sl"], t   # a short is not double-mirrored into a long


@pytest.mark.parametrize("version", ["v5", "v4", "v3", "v2"])
@pytest.mark.parametrize("direction,side", [("long", "BUY"), ("short", "SELL")])
def test_d2_issue4_direction_filter(chart_client, version, direction, side) -> None:
    res = _analyze(chart_client, version, direction=direction)
    assert res["trades"] and {t["side"] for t in res["trades"]} == {side}
    assert {_key(t) for t in res["trades"]} == {k for k in _expected(version) if k[1] == side}


def test_d2_issue4_v2_stop_is_beyond_the_doji(chart_client) -> None:
    """stop_for mode "c_low" (the live v2 stop): below the doji for longs, above it for shorts (by 0.1 ATR)."""
    import abcd as V2
    rows = _scanner_rows()
    for short in (False, True):
        for s in V2.signals(rows, CT._utc_day, short=short)[1]:
            st = V2.stop_for(s, "c_low", 0.1)
            assert (st > s["c_low"]) if short else (st < s["c_low"])
    stops = {(t["entry_index"], t["side"]): t["sl"] for t in _analyze(chart_client, "v2")["trades"]}
    for short in (False, True):
        for s in V2.signals(rows, CT._utc_day, short=short)[1]:
            k = (s["i"], "SELL" if short else "BUY")
            if k in stops:
                assert stops[k] == CT._r(V2.stop_for(s, "c_low", 0.1))


def test_d2_issue4_rules_and_v6_still_answer(chart_client) -> None:
    res = _analyze(chart_client, "rules")
    assert [ln["kind"] for ln in res["lines"]] == ["RANGE", "RANGE"] and len(res["trades"]) == 1
    v6 = _analyze(chart_client, "v6")
    assert v6["scanner_version"] == "v6" and "validation" in v6


def test_d2_issue4_day_of_and_rows_contract() -> None:
    rows = CT._norm_candles(_candles()[:10])
    srows = CT._scanner_rows(rows)
    assert [r[1:] for r in srows] == [r[1:] for r in rows]
    assert all(s[0] == datetime.fromtimestamp(r[0], timezone.utc) for s, r in zip(srows, rows))
    assert CT._utc_day(srows[0][0]) == datetime.fromtimestamp(rows[0][0], timezone.utc).date()
    import smc_playbook as PB
    ctx = PB.Context(srows, CT._utc_day, k=2)
    assert ctx.day[0] == srows[0][0].date()
    with pytest.raises(ValueError, match="out of range"):
        CT._scanner_rows([(10 ** 15, 1.0, 1.0, 1.0, 1.0, 1.0)])
