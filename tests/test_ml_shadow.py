"""Offline unit & API tests for ml_shadow service, metrics, drift, controls, alerts, and /api/py/ml/* routes."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ml_shadow.alerts_ml import evaluate_and_dispatch_alerts  # noqa: E402
from ml_shadow.config import (  # noqa: E402
    COHORT1_SYMBOLS,
    CORE_23_FEATURES,
    ShadowLockViolation,
    apply_control_update,
    load_control,
    read_jsonl,
)
from ml_shadow.metrics import (  # noqa: E402
    binary_roc_auc,
    compute_feature_drift_psi,
    compute_scorecard,
)
from ml_shadow.registry import (  # noqa: E402
    available_model_ids,
    list_registry_models,
    load_deployed_model,
)
from ml_shadow.service import MlShadowService  # noqa: E402

NY_TZ = ZoneInfo("America/New_York")
UTC_TZ = timezone.utc


def _make_ny_5m_bars(
    start_ny: datetime,
    n_bars: int,
    *,
    base_price: float = 100.0,
    step: float = 0.05,
    skip_indices: set[int] | None = None,
) -> List[Dict]:
    bars: List[Dict] = []
    px = base_price
    for i in range(n_bars):
        if skip_indices and i in skip_indices:
            continue
        t_ny = start_ny + timedelta(minutes=5 * i)
        t_utc = t_ny.astimezone(UTC_TZ)
        o = round(px, 4)
        c = round(px + step * (1 if i % 3 != 0 else -0.5), 4)
        h = round(max(o, c) + 0.12, 4)
        l = round(min(o, c) - 0.10, 4)
        bars.append({
            "t": t_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "o": o,
            "h": h,
            "l": l,
            "c": c,
            "v": 10000 + i * 250,
        })
        px = c
    return bars


def test_registry_and_model_cards_are_valid_and_shadow_locked() -> None:
    ids = available_model_ids()
    assert "exploratory_v1_10bps" in ids
    assert "exploratory_v1_15bps" in ids

    cards = list_registry_models()
    assert len(cards) == 2
    for c in cards:
        assert c["registered_as_production_model"] is False
        assert c["shadow_only_locked"] is True
        assert tuple(c["features"]) == CORE_23_FEATURES
        assert c["iex_vs_sip_mismatch_features"] == ["rel_volume_20", "vol_delta_ratio"]
        assert "test_2025" in c["backtest"]
        assert "val_2024" in c["backtest"]

    m10 = load_deployed_model("exploratory_v1_10bps")
    m15 = load_deployed_model("exploratory_v1_15bps")
    assert m10.neutral_threshold_bps == 10.0
    assert m15.neutral_threshold_bps == 15.0

    # Zero-filled training mean features should yield balanced valid probabilities summing to 1.0
    mean_vec = {name: m10.means[i] for i, name in enumerate(CORE_23_FEATURES)}
    scored = m10.score_features(mean_vec)
    assert abs(scored["p_up"] + scored["p_down"] + scored["p_neutral"] - 1.0) < 1e-4
    assert scored["pred_class"] in (1, -1, 0)
    assert len(scored["top_drivers"]) == 5


def test_controls_enforce_shadow_lock_and_write_audit_log(tmp_path: Path) -> None:
    models = available_model_ids()
    with pytest.raises(ShadowLockViolation):
        apply_control_update(tmp_path, {"auto_buy": True}, available_models=models)
    with pytest.raises(ShadowLockViolation):
        apply_control_update(tmp_path, {"trade": True}, available_models=models)
    with pytest.raises(ShadowLockViolation):
        apply_control_update(tmp_path, {"shadow_only": False}, available_models=models)

    ctl, audit1 = apply_control_update(tmp_path, {"model_id": "exploratory_v1_15bps"}, available_models=models, actor="tester")
    assert ctl["model_id"] == "exploratory_v1_15bps"
    assert ctl["shadow_only"] is True
    assert audit1["action"] == "switch_model:exploratory_v1_15bps"

    ctl2, audit2 = apply_control_update(tmp_path, {"enabled_symbols": ["AAPL", "MSFT"], "paused": True}, available_models=models, actor="tester")
    assert ctl2["enabled_symbols"] == ["AAPL", "MSFT"]
    assert ctl2["paused"] is True

    ctl3, _ = apply_control_update(tmp_path, {"kill_switch": True}, available_models=models, actor="tester")
    assert ctl3["kill_switch"] is True
    assert ctl3["paused"] is True

    audit_rows = read_jsonl(tmp_path / "ml_audit.jsonl")
    assert len(audit_rows) == 3
    assert audit_rows[-1]["action"] == "kill_switch_on"


def test_shadow_service_scores_rejects_settles_outcomes_and_computes_psi(tmp_path: Path) -> None:
    models = available_model_ids()
    # Restrict to 3 symbols for fast test: AAPL (valid + settled), MSFT (short warmup rejected), NVDA (missing bars rejected)
    apply_control_update(tmp_path, {"enabled_symbols": ["AAPL", "MSFT", "NVDA"]}, available_models=models)

    # Regular trading session: Monday 2026-12-07 09:30 NY -> generate 60 bars (5h -> until 14:30 NY)
    day_open_ny = datetime(2026, 12, 7, 9, 30, tzinfo=NY_TZ)
    cycle1_now_utc = (day_open_ny + timedelta(minutes=5 * 60)).astimezone(UTC_TZ)  # 14:30 ET

    aapl_full = _make_ny_5m_bars(day_open_ny, 78, base_price=220.0, step=0.25)  # full day up to 16:00 ET
    # On cycle 1 we expose only first 60 bars (latest bar ends at 14:30 ET)
    state_feed = {"cutoff": 60}

    def fake_fetcher(symbols, start_utc, end_utc):
        n = state_feed["cutoff"]
        return {
            "AAPL": aapl_full[:n],
            "MSFT": _make_ny_5m_bars(day_open_ny, 15, base_price=410.0),  # < warmup (50 bars) -> REJECTED
            "NVDA": [],  # empty -> REJECTED
        }

    svc = MlShadowService(ml_dir=tmp_path, bars_fetcher=fake_fetcher, alert_sender=lambda k, t: True)
    st1 = svc.run_once(now_utc=cycle1_now_utc)
    assert st1["status"] == "RUNNING"
    assert st1["market_open"] is True
    assert st1["latest_by_symbol"]["AAPL"]["status"] == "SCORED"
    assert len(st1["latest_by_symbol"]["AAPL"]["features"]) == 23
    assert st1["latest_by_symbol"]["MSFT"]["status"] == "REJECTED"
    assert "WARMUP_INCOMPLETE" in st1["latest_by_symbol"]["MSFT"]["reason"]
    assert st1["latest_by_symbol"]["NVDA"]["status"] == "REJECTED"
    assert "MISSING_BAR" in st1["latest_by_symbol"]["NVDA"]["reason"]

    # Advance 65 minutes (13 bars later, bar index 73 = 15:35 ET): AAPL cycle-1 prediction now has t+12 settled!
    state_feed["cutoff"] = 74
    cycle2_now_utc = (day_open_ny + timedelta(minutes=5 * 74)).astimezone(UTC_TZ)
    st2 = svc.run_once(now_utc=cycle2_now_utc)
    assert st2["status"] == "RUNNING"

    outcomes = read_jsonl(tmp_path / "ml_outcomes.jsonl")
    assert len(outcomes) == 1
    assert outcomes[0]["symbol"] == "AAPL"
    assert outcomes[0]["status"] == "SETTLED"
    assert outcomes[0]["actual_class"] in (1, -1, 0)
    assert outcomes[0]["forward_return_bps"] != 0.0

    # Verify gaps calculation & state file keys
    assert "AAPL" in st2["gaps_by_symbol"]
    assert st2["gaps_by_symbol"]["AAPL"]["received_bars_today"] == 74
    assert st2["gaps_by_symbol"]["AAPL"]["missing_bars_today"] == 0

    # Test Pause and Kill Switch behavior
    apply_control_update(tmp_path, {"paused": True}, available_models=models)
    st_paused = svc.run_once(now_utc=cycle2_now_utc + timedelta(minutes=5))
    assert st_paused["status"] == "PAUSED"

    apply_control_update(tmp_path, {"kill_switch": True}, available_models=models)
    st_killed = svc.run_once(now_utc=cycle2_now_utc + timedelta(minutes=6))
    assert st_killed["status"] == "STOPPED"
    assert st_killed["stop_requested"] is True


def test_metrics_auc_scorecard_calibration_psi_and_alerts(tmp_path: Path) -> None:
    assert binary_roc_auc([1, 0, 1, 0], [0.9, 0.2, 0.8, 0.1]) == pytest.approx(1.0)
    assert binary_roc_auc([1, 1, 1], [0.5, 0.6, 0.7]) is None

    m10 = load_deployed_model("exploratory_v1_10bps")
    now = datetime(2026, 12, 10, 18, 0, tzinfo=UTC_TZ)

    # Build 25 synthetic scored predictions & settled outcomes across 2 days / 8 days
    preds = []
    outcomes = []
    for i in range(25):
        ts = (now - timedelta(hours=2 * i + 2)).isoformat().replace("+00:00", "Z")
        pid = f"p{i}"
        feats = {
            name: (
                m10.means[j] + 10.0 * m10.stds[j]
                if name == "ret_1"
                else (
                    1.0
                    if (name in ("smc_bos_choch", "smc_liq_sweep", "smc_fvg") and i % 10 == 0)
                    else (0.0 if name in ("smc_bos_choch", "smc_liq_sweep", "smc_fvg") else m10.means[j])
                )
            )
            for j, name in enumerate(CORE_23_FEATURES)
        }
        p_up = 0.55 if i % 2 == 0 else 0.25
        p_down = 0.20 if i % 2 == 0 else 0.55
        p_neu = 0.25 if i % 2 == 0 else 0.20
        preds.append({
            "prediction_id": pid,
            "symbol": COHORT1_SYMBOLS[i % 5],
            "model_id": "exploratory_v1_10bps",
            "bar_ts": ts,
            "p_up": p_up,
            "p_down": p_down,
            "p_neutral": p_neu,
            "move_prob": 1.0 - p_neu,
            "pred_class": 1 if p_up > p_down else -1,
            "confidence": max(p_up, p_down, p_neu),
            "features": feats,
            "status": "SCORED",
        })
        # Deliberately invert outcome labels so volatility / direction warnings can trigger when collapsed
        outcomes.append({
            "prediction_id": pid,
            "symbol": COHORT1_SYMBOLS[i % 5],
            "model_id": "exploratory_v1_10bps",
            "bar_ts": ts,
            "settled_at": (now - timedelta(hours=2 * i + 1)).isoformat().replace("+00:00", "Z"),
            "actual_class": -1 if i % 2 == 0 else 0,
            "forward_return_bps": -18.0 if i % 2 == 0 else 2.0,
            "status": "SETTLED",
        })

    sc = compute_scorecard(preds, outcomes, model_card=m10.card, now_utc=now)
    assert sc["settled_outcomes"] == 25
    assert sc["windows"]["1d"]["settled_count"] < 25
    assert sc["windows"]["all"]["settled_count"] == 25
    assert sc["windows"]["all"]["top5_gross_bps"] is not None
    assert sc["windows"]["all"]["cost_hurdle_bps"] == 4.0

    psi = compute_feature_drift_psi(preds, m10, min_samples=10)
    by_name = {f["feature"]: f for f in psi["features"]}
    assert by_name["ret_1"]["status"] == "red"
    assert by_name["smc_fvg"]["status"] in ("green", "amber")  # sparse zero-centered event doesn't false-alarm RED
    assert by_name["rel_volume_20"]["iex_vs_sip_mismatch"] is True
    assert by_name["vol_delta_ratio"]["iex_vs_sip_mismatch"] is True
    assert by_name["ret_1"]["iex_vs_sip_mismatch"] is False

    # Alerts dispatch with cooldown deduplication
    sent_msgs = []
    emitted1 = evaluate_and_dispatch_alerts(
        tmp_path,
        state={"status": "RUNNING", "market_open": True, "feed_stale": True, "max_feed_lag_sec": 750, "cycle_error_count": 3, "consecutive_failures": 2, "recent_errors": ["boom"]},
        scorecard=sc,
        drift=psi,
        now_epoch=10000.0,
        sender=lambda k, txt: sent_msgs.append((k, txt)) or True,
    )
    assert any(a["key"] == "FEED_STALE" for a in emitted1)
    assert any(a["key"] == "DRIFT_RED" for a in emitted1)
    assert any(a["key"] == "ERROR_SPIKE" for a in emitted1)

    # Repeating immediately inside cooldown window emits nothing
    emitted2 = evaluate_and_dispatch_alerts(
        tmp_path,
        state={"status": "RUNNING", "market_open": True, "feed_stale": True, "max_feed_lag_sec": 750, "cycle_error_count": 3, "consecutive_failures": 2},
        scorecard=sc,
        drift=psi,
        now_epoch=10100.0,
        sender=lambda k, txt: sent_msgs.append((k, txt)) or True,
    )
    assert emitted2 == []


def test_fastapi_ml_endpoints_and_shadow_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ml_dir = tmp_path / "ml_runtime"
    monkeypatch.setenv("ML_SHADOW_DIR", str(ml_dir))
    for k in ("VERCEL", "KV_REST_API_URL", "UPSTASH_REDIS_REST_URL", "DASHBOARD_PASSWORD"):
        monkeypatch.delenv(k, raising=False)

    import api.index as idx_mod

    assert "ml" in idx_mod.OPTIONAL_ROUTERS
    client = TestClient(idx_mod.app)

    r_status = client.get("/api/py/ml/status")
    assert r_status.status_code == 200
    body = r_status.json()
    assert body["shadow_only_locked"] is True
    assert len(body["available_models"]) == 2
    assert body["model_card"]["model_id"] == "exploratory_v1_10bps"

    # Reject trade activation attempt
    r_forbid = client.post("/api/py/ml/control", json={"trade": True})
    assert r_forbid.status_code == 403

    r_switch = client.post("/api/py/ml/control", json={"model_id": "exploratory_v1_15bps", "note": "test switch"})
    assert r_switch.status_code == 200
    assert r_switch.json()["control"]["model_id"] == "exploratory_v1_15bps"

    r_preds = client.get("/api/py/ml/predictions?limit=20")
    assert r_preds.status_code == 200
    assert r_preds.json()["shadow_only_locked"] is True


def test_session_status_distinguishes_premarket_postmarket_and_closed(tmp_path: Path) -> None:
    svc = MlShadowService(ml_dir=tmp_path, bars_fetcher=lambda *a, **kw: {}, alert_sender=lambda k, t: True)

    # Monday 07:15 ET (17:45 IST) -> PRE-MARKET, opens 09:30 ET (14:30 UTC)
    pre_utc = datetime(2026, 12, 14, 7, 15, tzinfo=NY_TZ).astimezone(UTC_TZ)
    st_pre = svc.run_once(now_utc=pre_utc)
    assert st_pre["status"] == "PRE-MARKET"
    assert st_pre["session"] == "PRE_MARKET"
    assert st_pre["next_regular_open_utc"] == "2026-12-14T14:30:00Z"

    # Monday 17:00 ET -> POST-MARKET
    post_utc = datetime(2026, 12, 14, 17, 0, tzinfo=NY_TZ).astimezone(UTC_TZ)
    st_post = svc.run_once(now_utc=post_utc)
    assert st_post["status"] == "POST-MARKET"
    assert st_post["session"] == "POST_MARKET"

    # Saturday -> MARKET CLOSED
    wknd_utc = datetime(2026, 12, 12, 12, 0, tzinfo=NY_TZ).astimezone(UTC_TZ)
    st_wknd = svc.run_once(now_utc=wknd_utc)
    assert st_wknd["status"] == "MARKET CLOSED"
    assert st_wknd["session"] == "CLOSED"


def test_features_lite_exact_parity_with_indicators_and_zero_heavy_deps() -> None:
    """Verify VPS-safe features_lite matches ml_data.features.indicators to 1e-7 on multi-day bars."""
    from ml_data.calendars.us_equity import USEquityCalendarAdapter
    from ml_data.features.indicators import compute_point_in_time_feature_rows
    from ml_data.storage.canonical_schema import CanonicalCandle
    from decimal import Decimal
    from ml_shadow.features_lite import bars_to_lite_bars, compute_latest_core_23_features

    cal = USEquityCalendarAdapter(calendar_id="XNYS")
    day1 = datetime(2026, 12, 7, 9, 30, tzinfo=NY_TZ)
    day2 = datetime(2026, 12, 8, 9, 30, tzinfo=NY_TZ)
    raw = _make_ny_5m_bars(day1, 40, base_price=150.0, step=0.18) + _make_ny_5m_bars(day2, 35, base_price=155.0, step=-0.12)

    lite = bars_to_lite_bars("AAPL", raw, calendar=cal)
    last_bar, lite_feats, ok, reasons = compute_latest_core_23_features(lite)
    assert ok is True
    assert reasons == ()
    assert last_bar is not None

    canonical = [
        CanonicalCandle(
            instrument_id="US:EQUITY:AAPL",
            market="US",
            asset_class="EQUITY",
            segment="US_EQUITIES",
            exchange="XNYS",
            provider="alpaca",
            provider_symbol="AAPL",
            provider_instrument_id="AAPL",
            timestamp_start_utc=b.timestamp_start_utc,
            timestamp_end_utc=b.timestamp_end_utc,
            event_time_utc=b.timestamp_end_utc,
            received_at_utc=b.timestamp_end_utc,
            timeframe="5m",
            trading_date=b.trading_date,
            trading_session="REGULAR",
            session_id=f"XNYS:{b.trading_date.isoformat()}:REGULAR",
            calendar_id="XNYS",
            calendar_version="2026.1",
            open=Decimal(str(b.open)),
            high=Decimal(str(b.high)),
            low=Decimal(str(b.low)),
            close=Decimal(str(b.close)),
            volume=Decimal(str(b.volume)),
            provider_feed="IEX",
            source_snapshot_id="test",
            source_record_id=f"AAPL:{b.timestamp_start_utc.isoformat()}",
            dataset_version="1.0.0",
            adjustment_mode="RAW",
            retrieval_run_id="test",
            quality_status="RAW_UNVERIFIED",
        )
        for b in lite
    ]
    ind_rows = compute_point_in_time_feature_rows(canonical, calendar=cal, verify_calendar=False, filter_regular_only=True)
    _, last_ind = ind_rows[-1]
    assert last_ind.warmup_valid is True
    for name in CORE_23_FEATURES:
        assert abs(lite_feats[name] - float(last_ind.values[name])) < 1e-7, f"mismatch on {name}"
