"""Offline tests for the ML shadow v2 ledger: closed bars only, session-open behaviour, experiment archiving,
paper-policy controls and the internal paper simulator (entries, exits, limits, flatten, baselines)."""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml_shadow import paper_sim  # noqa: E402
from ml_shadow.config import (  # noqa: E402
    DEFAULT_PAPER,
    ShadowLockViolation,
    apply_control_update,
    load_control,
    read_json,
    read_jsonl,
)
from ml_shadow.features_lite import LiteUSCalendar, bars_to_lite_bars  # noqa: E402
from ml_shadow.registry import available_model_ids  # noqa: E402
from ml_shadow.service import MlShadowService, experiment_id_for  # noqa: E402

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
DAY = date(2026, 12, 7)  # Monday, regular session 09:30-16:00 ET
OPEN_NY = datetime(2026, 12, 7, 9, 30, tzinfo=NY)


def _bars(start_ny: datetime, n: int, *, base: float = 100.0, step: float = 0.1) -> List[Dict]:
    out, px = [], base
    for i in range(n):
        t = (start_ny + timedelta(minutes=5 * i)).astimezone(UTC)
        o = round(px, 4)
        c = round(px + step * (1 if i % 3 != 0 else -0.5), 4)
        out.append({"t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "o": o, "h": round(max(o, c) + 0.1, 4),
                    "l": round(min(o, c) - 0.1, 4), "c": c, "v": 10000 + 100 * i})
        px = c
    return out


def _prev_day_bars() -> List[Dict]:
    return _bars(datetime(2026, 12, 4, 9, 30, tzinfo=NY), 78)  # Friday full session


# ------------------------------------------------------------------------------------------ service: closed bars
def test_forming_bar_is_never_scored_and_lag_is_not_clamped(tmp_path: Path) -> None:
    models = available_model_ids()
    apply_control_update(tmp_path, {"enabled_symbols": ["AAPL"]}, available_models=models)
    now = (OPEN_NY + timedelta(minutes=5 * 60 + 3)).astimezone(UTC)        # 14:33 ET: 60 closed bars + 1 forming
    day = _bars(OPEN_NY, 61)                                                # bar 60 (14:30-14:35) is still forming

    svc = MlShadowService(ml_dir=tmp_path, bars_fetcher=lambda s, a, b: {"AAPL": _prev_day_bars() + day},
                          alert_sender=lambda k, t: True)
    st = svc.run_once(now_utc=now)
    row = st["latest_by_symbol"]["AAPL"]
    assert row["status"] == "SCORED"
    assert row["bar_ts"] == "2026-12-07T19:25:00Z"                          # 14:25 ET, the last closed bar
    gaps = st["gaps_by_symbol"]["AAPL"]
    assert gaps["received_bars_today"] == 60 and gaps["expected_bars_today"] == 60
    assert gaps["feed_lag_sec"] == 180                                      # real age of the last closed bar
    assert row["experiment_id"] == experiment_id_for("exploratory_v1_10bps", "custom")


def test_session_open_waits_for_first_bar_without_errors_or_stale_alarm(tmp_path: Path) -> None:
    models = available_model_ids()
    apply_control_update(tmp_path, {"enabled_symbols": ["AAPL", "MSFT"]}, available_models=models)
    now = (OPEN_NY + timedelta(minutes=2)).astimezone(UTC)                  # 09:32 ET, first bar still forming
    svc = MlShadowService(ml_dir=tmp_path, bars_fetcher=lambda s, a, b: {x: _prev_day_bars() for x in s},
                          alert_sender=lambda k, t: True)
    st = svc.run_once(now_utc=now)
    assert st["cycle_error_count"] == 0
    assert st["rejected_rows"] == []
    assert st["feed_stale"] is False
    assert st["max_feed_lag_sec"] is None
    assert not (tmp_path / "ml_predictions.jsonl").exists()


def test_delayed_feed_uses_the_data_clock(tmp_path: Path) -> None:
    models = available_model_ids()
    apply_control_update(tmp_path, {"enabled_symbols": ["AAPL"]}, available_models=models)
    seen = {}

    def fetch(syms, start, end):
        seen["end"] = end
        return {"AAPL": _prev_day_bars() + _bars(OPEN_NY, 78)}

    now = (OPEN_NY + timedelta(minutes=5 * 60 + 16)).astimezone(UTC)       # 14:46 ET wall clock
    svc = MlShadowService(ml_dir=tmp_path, bars_fetcher=fetch, alert_sender=lambda k, t: True, data_delay_minutes=16)
    st = svc.run_once(now_utc=now)
    assert seen["end"] == now - timedelta(minutes=16)
    assert st["latest_by_symbol"]["AAPL"]["bar_ts"] == "2026-12-07T19:25:00Z"  # 14:25 bar, closed at 14:30 data time
    # 10 minutes after the close the data clock is still inside the session: keep scoring
    after_close = datetime(2026, 12, 7, 16, 10, tzinfo=NY).astimezone(UTC)
    st2 = svc.run_once(now_utc=after_close)
    assert st2["market_open"] is False and st2["status"] == "RUNNING"


def test_new_experiment_archives_previous_ledger(tmp_path: Path) -> None:
    (tmp_path / "ml_predictions.jsonl").write_text('{"prediction_id": "old"}\n', encoding="utf-8")
    (tmp_path / "ml_outcomes.jsonl").write_text('{"prediction_id": "old"}\n', encoding="utf-8")
    svc = MlShadowService(ml_dir=tmp_path, bars_fetcher=lambda *a: {}, alert_sender=lambda k, t: True)
    svc.run_once(now_utc=datetime(2026, 12, 5, 15, 0, tzinfo=UTC))           # Saturday: idle cycle
    assert not (tmp_path / "ml_predictions.jsonl").exists()
    archives = list((tmp_path / "archive").iterdir())
    assert len(archives) == 1 and (archives[0] / "ml_predictions.jsonl").exists()
    info = read_json(archives[0] / "archive_info.json")
    assert info["previous_experiment_id"] == "v1-unversioned"
    # same experiment again: no new archive
    svc.run_once(now_utc=datetime(2026, 12, 5, 15, 5, tzinfo=UTC))
    assert len(list((tmp_path / "archive").iterdir())) == 1


# ------------------------------------------------------------------------------------------------- controls
def test_paper_controls_are_validated_audited_and_broker_lock_stays(tmp_path: Path) -> None:
    models = available_model_ids()
    assert load_control(tmp_path)["paper"] == DEFAULT_PAPER
    ctl, audit = apply_control_update(tmp_path, {"paper": {"min_confidence": 0.45, "max_open_positions": 3}},
                                      available_models=models)
    assert ctl["paper"]["min_confidence"] == 0.45 and ctl["paper"]["max_open_positions"] == 3
    assert ctl["paper"]["notional_usd"] == DEFAULT_PAPER["notional_usd"]
    assert audit["action"] == "paper_policy:max_open_positions,min_confidence"
    with pytest.raises(ValueError):
        apply_control_update(tmp_path, {"paper": {"min_confidence": 1.5}}, available_models=models)
    with pytest.raises(ValueError):
        apply_control_update(tmp_path, {"paper": {"leverage": 10}}, available_models=models)
    with pytest.raises(ValueError):
        apply_control_update(tmp_path, {"paper": {"enabled": "yes"}}, available_models=models)
    with pytest.raises(ShadowLockViolation):
        apply_control_update(tmp_path, {"live_trade": True}, available_models=models)
    ctl2, audit2 = apply_control_update(tmp_path, {"flatten_now": True}, available_models=models)
    assert ctl2["flatten_now"] is True and audit2["action"] == "paper_flatten_all"


# ------------------------------------------------------------------------------------------------ simulator
def _candles(n: int, *, step: float = 0.1) -> list:
    return bars_to_lite_bars("AAPL", _bars(OPEN_NY, n, step=step), calendar=LiteUSCalendar())


def _signal(candles: list, idx: int, *, label: str = "UP", conf: float = 0.5, sym: str = "AAPL") -> Dict:
    c = candles[idx]
    return {"prediction_id": f"{sym}-{idx}-{label}", "symbol": sym, "pred_label": label, "confidence": conf,
            "p_up": 0.5, "p_down": 0.3, "p_neutral": 0.2, "horizon_bars": 12, "bar_ts": c.timestamp_start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "bar_close": c.close, "features": {"ret_1": 0.001}, "feature_schema_version": "1.0.0",
            "bar_end_dt": c.timestamp_end_utc, "trading_date": c.trading_date}


def _run(tmp_path: Path, candles: list, signals: list, *, paper: Dict | None = None, flatten: str | None = None, sym="AAPL"):
    close = datetime(2026, 12, 7, 16, 0, tzinfo=NY).astimezone(UTC)
    return paper_sim.process_cycle(
        tmp_path, control={"paper": {**DEFAULT_PAPER, **(paper or {})}}, signals=signals,
        candles_by_symbol={sym: candles}, session_close_by_date={DAY: close},
        model_meta={"model_id": "m", "run_tag": "r", "git_commit": "abc"}, experiment_id="exp-1",
        now_utc=candles[-1].timestamp_end_utc, flatten_reason=flatten,
    )


def test_paper_trade_enters_next_open_exits_at_horizon_and_charges_cost(tmp_path: Path) -> None:
    full = _candles(78)
    s = _run(tmp_path, full[:21], [_signal(full, 20)])                     # signal on bar 20 (11:10 ET)
    assert s["open_positions"][0]["status"] == "PENDING_ENTRY"              # bar 21 has not closed yet
    s = _run(tmp_path, full[:22], [])
    pos = s["open_positions"][0]
    assert pos["status"] == "OPEN" and pos["entry_price"] == full[21].open
    assert pos["policy"]["min_confidence"] == DEFAULT_PAPER["min_confidence"] and pos["feature_hash"]
    assert pos["model_git_commit"] == "abc" and pos["experiment_id"] == "exp-1"

    s2 = _run(tmp_path, full[:33], [])                                     # bar 32 = t+12 closed
    assert s2["open_positions"] == []
    t = read_jsonl(tmp_path / paper_sim.PAPER_TRADES_FILE)[0]
    assert t["exit_reason"] == "HORIZON" and t["exit_price"] == full[32].close
    gross = (full[32].close / full[21].open - 1) * 10000
    assert t["gross_bps"] == pytest.approx(gross, abs=1e-3)
    assert t["net_bps"] == pytest.approx(gross - 4.0, abs=1e-3)
    assert t["baseline_side"] in (1, -1)
    assert t["baseline_net_bps"] == pytest.approx(t["baseline_side"] * gross - 4.0, abs=1e-3)
    assert s2["model"]["trades"] == 1 and s2["baseline_random"]["trades"] == 1
    assert s2["edge_vs_random_bps"] == pytest.approx(t["net_bps"] - t["baseline_net_bps"], abs=0.02)


def test_policy_skips_with_reasons(tmp_path: Path) -> None:
    full = _candles(78)
    sigs = [
        _signal(full, 10, label="NEUTRAL"),
        _signal(full, 11, label="UP", conf=0.2),
        _signal(full, 12, label="DOWN", conf=0.6, sym="MSFT"),
        _signal(full, 70, label="UP", conf=0.9, sym="JPM"),                # 15:20 ET: no time for 60 minutes
    ]
    _run(tmp_path, full[:71], sigs, paper={"allow_short": False})
    reasons = {d["signal_id"]: d["reason"] for d in read_jsonl(tmp_path / paper_sim.PAPER_DECISIONS_FILE)}
    assert reasons["AAPL-10-NEUTRAL"] == "NEUTRAL_PREDICTION"
    assert reasons["AAPL-11-UP"] == "LOW_CONFIDENCE"
    assert reasons["MSFT-12-DOWN"] == "SHORT_DISABLED"
    assert reasons["JPM-70-UP"] == "NO_TIME_FOR_HORIZON"


def test_position_limits_one_per_symbol_and_disabled(tmp_path: Path) -> None:
    full = _candles(78)
    _run(tmp_path, full[:21], [_signal(full, 20), _signal(full, 20, label="DOWN")], paper={"max_open_positions": 1})
    reasons = [d["reason"] for d in read_jsonl(tmp_path / paper_sim.PAPER_DECISIONS_FILE)]
    assert sorted(reasons) == ["OPEN", "POSITION_ALREADY_OPEN"]
    other = tmp_path / "b"
    other.mkdir()
    _run(other, full[:21], [_signal(full, 20)], paper={"enabled": False})
    assert read_jsonl(other / paper_sim.PAPER_DECISIONS_FILE)[0]["reason"] == "PAPER_DISABLED"
    third = tmp_path / "c"
    third.mkdir()
    _run(third, full[:21], [_signal(full, 20)], paper={"max_trades_per_day": 0})
    assert read_jsonl(third / paper_sim.PAPER_DECISIONS_FILE)[0]["reason"] == "MAX_TRADES_PER_DAY"


def test_daily_loss_cap_blocks_new_entries(tmp_path: Path) -> None:
    falling = _candles(78, step=-0.3)                                      # long trades lose
    _run(tmp_path, falling[:6], [_signal(falling, 5)], paper={"daily_loss_cap_bps": 1.0})
    _run(tmp_path, falling[:18], [], paper={"daily_loss_cap_bps": 1.0})    # closes at bar 17 with a loss
    assert read_jsonl(tmp_path / paper_sim.PAPER_TRADES_FILE)[0]["net_bps"] < -1.0
    _run(tmp_path, falling[:19], [_signal(falling, 18)], paper={"daily_loss_cap_bps": 1.0})
    assert read_jsonl(tmp_path / paper_sim.PAPER_DECISIONS_FILE)[-1]["reason"] == "DAILY_LOSS_CAP"


def test_flatten_closes_open_and_cancels_pending(tmp_path: Path) -> None:
    full = _candles(78)
    _run(tmp_path, full[:21], [_signal(full, 20)])
    _run(tmp_path, full[:22], [])                                          # OPEN (entry on bar 21)
    s = _run(tmp_path, full[:25], [], flatten="FLATTEN_REQUESTED")
    assert s["open_positions"] == []
    t = read_jsonl(tmp_path / paper_sim.PAPER_TRADES_FILE)[-1]
    assert t["exit_reason"] == "FLATTEN_REQUESTED" and t["exit_price"] == full[24].close
    # a signal whose entry bar has not arrived yet is cancelled, not filled
    p2 = tmp_path / "p2"
    p2.mkdir()
    _run(p2, full[:21], [_signal(full, 20)])                               # PENDING_ENTRY
    _run(p2, full[:21], [], flatten="KILL_SWITCH")
    assert read_jsonl(p2 / paper_sim.PAPER_TRADES_FILE)[-1]["status"] == "CANCELLED"


def test_session_end_closes_at_last_bar(tmp_path: Path) -> None:
    full = _candles(78)
    _run(tmp_path, full[:61], [_signal(full, 60)])                         # 14:30 bar: 15:35 exit fits
    nxt = bars_to_lite_bars("AAPL", _bars(datetime(2026, 12, 8, 9, 30, tzinfo=NY), 3), calendar=LiteUSCalendar())
    # data jumps to the next session after only 5 bars of the position: closes at the last bar of the signal day
    _run(tmp_path, full[:66] + nxt, [])
    t = read_jsonl(tmp_path / paper_sim.PAPER_TRADES_FILE)[-1]
    assert t["exit_reason"] == "SESSION_END" and t["exit_price"] == full[65].close


def test_service_paper_run_and_dry_run_isolation(tmp_path: Path) -> None:
    models = available_model_ids()
    apply_control_update(tmp_path, {"enabled_symbols": ["AAPL"], "paper": {"min_confidence": 0.0}}, available_models=models)
    day = _bars(OPEN_NY, 78, step=0.25)
    cut = {"n": 30}
    svc = MlShadowService(ml_dir=tmp_path, bars_fetcher=lambda s, a, b: {"AAPL": _prev_day_bars() + day[:cut["n"]]},
                          alert_sender=lambda k, t: True)
    st = svc.run_once(now_utc=(OPEN_NY + timedelta(minutes=5 * 30)).astimezone(UTC))
    assert st["paper_summary"] is not None
    decisions = read_jsonl(tmp_path / paper_sim.PAPER_DECISIONS_FILE)
    assert len(decisions) == 1 and decisions[0]["experiment_id"] == st["experiment_id"]

    dry = tmp_path / "dry"
    dry.mkdir()
    apply_control_update(dry, {"enabled_symbols": ["AAPL"]}, available_models=models)
    svc2 = MlShadowService(ml_dir=dry, bars_fetcher=lambda s, a, b: {"AAPL": _prev_day_bars() + day[:30]},
                           alert_sender=lambda k, t: True, run_paper=False)
    svc2.run_once(now_utc=(OPEN_NY + timedelta(minutes=5 * 30)).astimezone(UTC), force_score=True)
    assert not (dry / paper_sim.PAPER_DECISIONS_FILE).exists()


# ------------------------------------------------------------------------------------------------------- API
def test_api_paper_endpoint_and_paper_controls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("ML_SHADOW_DIR", str(tmp_path / "ml_runtime"))
    for k in ("VERCEL", "KV_REST_API_URL", "UPSTASH_REDIS_REST_URL", "DASHBOARD_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    import api.index as idx_mod

    client = TestClient(idx_mod.app)
    r = client.get("/api/py/ml/paper")
    assert r.status_code == 200 and r.json()["broker_orders"] is False
    assert r.json()["summary"]["model"]["trades"] == 0
    assert client.get("/api/py/ml/status").json()["paper"] is not None

    ok = client.post("/api/py/ml/control", json={"paper": {"min_confidence": 0.42, "enabled": False}})
    assert ok.status_code == 200 and ok.json()["control"]["paper"]["enabled"] is False
    assert client.post("/api/py/ml/control", json={"paper": {"min_confidence": 7}}).status_code == 400
    assert client.post("/api/py/ml/control", json={"paper_trade": True}).status_code == 403
    assert client.post("/api/py/ml/control", json={"flatten_now": True}).json()["control"]["flatten_now"] is True


def test_session_warmup_is_not_an_error(tmp_path: Path) -> None:
    models = available_model_ids()
    apply_control_update(tmp_path, {"enabled_symbols": ["AAPL"]}, available_models=models)
    now = (OPEN_NY + timedelta(minutes=5 * 5)).astimezone(UTC)              # 09:55 ET: 5 bars today
    svc = MlShadowService(ml_dir=tmp_path, bars_fetcher=lambda s, a, b: {"AAPL": _prev_day_bars() + _bars(OPEN_NY, 5)},
                          alert_sender=lambda k, t: True)
    st = svc.run_once(now_utc=now)
    assert st["cycle_error_count"] == 0 and st["rejected_rows"] == []
    assert st["latest_by_symbol"]["AAPL"]["status"] == "WARMUP"
    later = (OPEN_NY + timedelta(minutes=5 * 14)).astimezone(UTC)           # 10:40 ET: 14 bars today, scored
    svc2 = MlShadowService(ml_dir=tmp_path, bars_fetcher=lambda s, a, b: {"AAPL": _prev_day_bars() + _bars(OPEN_NY, 14)},
                           alert_sender=lambda k, t: True)
    assert svc2.run_once(now_utc=later)["latest_by_symbol"]["AAPL"]["status"] == "SCORED"
