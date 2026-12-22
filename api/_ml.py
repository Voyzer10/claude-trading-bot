"""Read/control FastAPI router for the ML dashboard (/api/py/ml/*): shadow predictions, internal paper simulator
(no broker, no orders) and controls."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request

try:                                   # loaded as api._ml (repo root on sys.path) or _ml (api/ on sys.path)
    from . import _ml_trades as _trades
    from . import _ml_compare as _compare
except ImportError:                    # pragma: no cover
    import _ml_trades as _trades  # type: ignore[no-redef]
    import _ml_compare as _compare  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parent.parent
HEARTBEAT_STALE_SEC = 600
router = APIRouter(prefix="/api/py/ml")

_DEFAULT_MODELS = ["exploratory_v1_10bps", "exploratory_v1_15bps"]
_FORBIDDEN_KEYS = frozenset({
    "trade", "auto_trade", "auto_buy", "paper_trade", "live_trade", "allow_trade",
    "enable_trading", "order_execution",
})


def _ml_dir() -> Path:
    env = os.environ.get("ML_SHADOW_DIR", "").strip()
    if env:
        return Path(env)
    # Match api/_ops.py convention: cwd trader/live/ml when running from repo or smoke test workdir
    cwd_ml = Path.cwd() / "trader" / "live" / "ml"
    if (Path.cwd() / "trader").exists():
        return cwd_ml
    return ROOT / "trader" / "live" / "ml"


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _read_jsonl(path: Path, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    with open(path, encoding="utf-8") as fh:
        for ln in fh:
            s = ln.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    if limit is not None and limit > 0 and len(rows) > limit:
        return rows[-limit:]
    return rows


def _import_ml_shadow():
    try:
        import ml_shadow.config as ml_cfg
        import ml_shadow.metrics as ml_met
        import ml_shadow.registry as ml_reg
        import ml_shadow.service as ml_svc
        return ml_cfg, ml_met, ml_reg, ml_svc
    except Exception:
        return None, None, None, None


def _parse_iso(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _registry_info(selected_model_id: str) -> tuple[List[Dict[str, Any]], Dict[str, Any], List[str]]:
    _, _, ml_reg, _ = _import_ml_shadow()
    if ml_reg is not None:
        try:
            cards = ml_reg.list_registry_models()
            ids = ml_reg.available_model_ids()
            active_card = next((c for c in cards if c.get("model_id") == selected_model_id), cards[0] if cards else {})
            return cards, active_card, ids or _DEFAULT_MODELS
        except Exception:
            pass
    return [], {}, list(_DEFAULT_MODELS)


@router.get("/status")
def ml_status() -> Dict[str, Any]:
    """Complete dashboard snapshot for Bot -> ML Model tab (health, predictions, scorecard, drift, control, model card)."""
    ml_dir = _ml_dir()
    ml_cfg, ml_met, ml_reg, _ = _import_ml_shadow()

    state = _read_json(ml_dir / "ml_state.json") or {}
    raw_ctl = _read_json(ml_dir / "ml_control.json") or {}
    available_cards, active_card, model_ids = _registry_info(str(raw_ctl.get("model_id") or state.get("model", {}).get("model_id") or "exploratory_v1_10bps"))

    if ml_cfg is not None:
        control = ml_cfg.load_control(ml_dir, available_models=model_ids)
    else:
        control = {
            "paused": bool(raw_ctl.get("paused", False)),
            "kill_switch": bool(raw_ctl.get("kill_switch", False)),
            "model_id": raw_ctl.get("model_id") or "exploratory_v1_10bps",
            "enabled_symbols": raw_ctl.get("enabled_symbols") or [],
            "score_now": bool(raw_ctl.get("score_now", False)),
            "flatten_now": bool(raw_ctl.get("flatten_now", False)),
            "paper": raw_ctl.get("paper") or {},
            "shadow_only": True,
            "updated_at": raw_ctl.get("updated_at"),
            "updated_by": raw_ctl.get("updated_by") or "default",
        }

    # Re-resolve card cleanly against effective model_id
    eff_mid = str(control.get("model_id") or "exploratory_v1_10bps")
    active_card = next((c for c in available_cards if c.get("model_id") == eff_mid), active_card)

    preds = _read_jsonl(ml_dir / "ml_predictions.jsonl", limit=1000)
    outcomes = _read_jsonl(ml_dir / "ml_outcomes.jsonl", limit=1000)
    audit = list(reversed(_read_jsonl(ml_dir / "ml_audit.jsonl", limit=60)))
    alerts = list(reversed(_read_jsonl(ml_dir / "ml_alerts.jsonl", limit=50)))

    now = datetime.now(timezone.utc)
    hb_dt = _parse_iso(state.get("heartbeat_utc"))
    hb_age_sec = max(0, int((now - hb_dt).total_seconds())) if hb_dt is not None else None
    market_open = bool(state.get("market_open", False))
    hb_stale = bool(market_open and (hb_age_sec is None or hb_age_sec > HEARTBEAT_STALE_SEC))

    scorecard = state.get("scorecard_summary")
    if scorecard is None and ml_met is not None:
        scorecard = ml_met.compute_scorecard(preds, outcomes, model_card=active_card, now_utc=now)
    elif scorecard is None:
        scorecard = {"windows": {}, "total_predictions": 0, "pending_outcomes": 0, "settled_outcomes": 0, "expired_outcomes": 0}

    drift = state.get("drift_summary")
    if drift is None and ml_met is not None and ml_reg is not None:
        try:
            model = ml_reg.load_deployed_model(eff_mid)
            drift = ml_met.compute_feature_drift_psi(preds, model)
        except Exception:
            drift = None

    outcome_by_pid = {str(o.get("prediction_id")): o for o in outcomes if o.get("prediction_id")}

    # Latest prediction row per symbol (merging live state + outcome resolution if settled)
    latest_map = dict(state.get("latest_by_symbol") or {})
    for row in latest_map.values():
        pid = str(row.get("prediction_id") or "")
        if pid and pid in outcome_by_pid:
            row["outcome"] = outcome_by_pid[pid]

    recent_predictions: List[Dict[str, Any]] = []
    for p in reversed(preds[-60:]):
        rec = dict(p)
        pid = str(rec.get("prediction_id") or "")
        if pid and pid in outcome_by_pid:
            rec["outcome"] = outcome_by_pid[pid]
        recent_predictions.append(rec)

    paper = state.get("paper_summary")
    if paper is None:
        try:
            import ml_shadow.paper_sim as ml_paper
            paper = ml_paper.summarize(ml_dir)
        except Exception:
            paper = None

    health = {
        "experiment_id": state.get("experiment_id"),
        "feed_mode": state.get("feed_mode"),
        "data_delay_minutes": state.get("data_delay_minutes"),
        "data_asof_utc": state.get("data_asof_utc"),
        "status": state.get("status") or ("STOPPED" if control.get("kill_switch") else "PAUSED" if control.get("paused") else "OFFLINE"),
        "session": state.get("session"),
        "market_open": market_open,
        "next_regular_open_utc": state.get("next_regular_open_utc"),
        "heartbeat_utc": state.get("heartbeat_utc"),
        "heartbeat_age_sec": hb_age_sec,
        "heartbeat_stale": hb_stale,
        "last_prediction_utc": state.get("last_prediction_utc"),
        "next_expected_utc": state.get("next_expected_utc"),
        "max_feed_lag_sec": state.get("max_feed_lag_sec"),
        "feed_stale": bool(state.get("feed_stale", False)),
        "model": state.get("model") or {
            "model_id": eff_mid,
            "display_name": active_card.get("display_name") or eff_mid,
            "run_tag": active_card.get("run_tag"),
            "git_commit": active_card.get("git_commit"),
            "training_date_utc": active_card.get("training_date_utc"),
            "neutral_threshold_bps": (active_card.get("target") or {}).get("neutral_threshold_bps"),
            "registered_as_production_model": False,
        },
        "error_count": int(state.get("error_count") or 0),
        "cycle_error_count": int(state.get("cycle_error_count") or 0),
        "consecutive_failures": int(state.get("consecutive_failures") or 0),
        "recent_errors": state.get("recent_errors") or [],
        "log_lines": state.get("log_lines") or [],
        "confirmed_control": state.get("confirmed_control") or control,
    }

    return {
        "shadow_only_locked": True,
        "health": health,
        "control": control,
        "available_models": [
            {
                "model_id": c.get("model_id"),
                "display_name": c.get("display_name"),
                "neutral_threshold_bps": (c.get("target") or {}).get("neutral_threshold_bps"),
                "run_tag": c.get("run_tag"),
                "git_commit": c.get("git_commit"),
            }
            for c in available_cards
        ],
        "latest_by_symbol": latest_map,
        "rejected_rows": state.get("rejected_rows") or [],
        "recent_predictions": recent_predictions,
        "gaps_by_symbol": state.get("gaps_by_symbol") or {},
        "scorecard": scorecard,
        "drift": drift or {"sample_size": 0, "summary": {"red": 0, "non_iex_red": 0, "amber": 0, "green": 0}, "features": []},
        "model_card": active_card,
        "audit": audit,
        "alerts": alerts,
        "paper": paper,
    }


@router.get("/paper")
def ml_paper(limit: int = 200) -> Dict[str, Any]:
    """Internal paper simulator: summary, open positions, recent closed trades and recent policy decisions."""
    ml_dir = _ml_dir()
    lim = max(1, min(int(limit), 1000))
    try:
        import ml_shadow.paper_sim as ml_paper
        summary = ml_paper.summarize(ml_dir)
        trades = _read_jsonl(ml_dir / ml_paper.PAPER_TRADES_FILE, limit=lim)
        decisions = _read_jsonl(ml_dir / ml_paper.PAPER_DECISIONS_FILE, limit=lim)
    except Exception as exc:
        raise HTTPException(503, f"ml_shadow paper simulator unavailable: {type(exc).__name__}")
    opens = summary.get("open_positions") or []
    marks = _trades.latest_marks([p.get("symbol") for p in opens]) if opens else {}
    for p in opens:
        p.update(_trades.paper_plan(p))
        p.update(_trades.mark_position(p, entry_px=p.get("entry_price"), side=int(p.get("side") or 0),
                                       cost_bps=float((p.get("policy") or {}).get("cost_bps_round_trip") or 0),
                                       marks=marks))
        for k in ("z_scores", "features", "policy"):      # large; the trade view loads them on demand
            p.pop(k, None)
    return {
        "summary": summary,
        "trades": list(reversed(trades)),
        "decisions": list(reversed(decisions)),
        "broker_orders": False,
        "shadow_only_locked": True,
    }


@router.get("/event")
def ml_event(limit: int = 100) -> Dict[str, Any]:
    """Event-days h60 forward paper test (intraday v1.2, frozen): summary, today's state, recent trades and rounds."""
    lim = max(1, min(int(limit), 500))
    d = _ml_dir() / "event_h60"
    summary = _read_json(d / "summary.json", {}) or {}
    trades = _read_jsonl(d / "trades.jsonl", limit=lim)
    decisions = _read_jsonl(d / "decisions.jsonl", limit=lim)
    errors: List[str] = []
    try:
        errors = [x for x in (d / "errors.log").read_text(encoding="utf-8").splitlines() if x.strip()][-10:]
    except OSError:
        pass
    summary.pop("recent", None)
    hb = _read_json(d / "heartbeat.json", {}) or {}
    hb_ts = _parse_iso(hb.get("utc"))
    hb["age_sec"] = int((datetime.now(timezone.utc) - hb_ts).total_seconds()) if hb_ts else None
    st = _read_json(d / "state.json", {}) or {}
    opens = [{**p, "status": "OPEN"} for p in st.get("open") or []] + \
            [{**p, "status": "PENDING_ENTRY"} for p in st.get("pending") or []]
    marks = _trades.latest_marks([p.get("symbol") for p in opens]) if opens else {}
    positions = []
    for p in opens:
        row = {k: v for k, v in p.items() if k not in ("features", "why")}
        row.update(_trades.event_plan(p))
        row.update(_trades.mark_position(row, entry_px=p.get("entry_px"), side=int(p.get("side") or 0),
                                         cost_bps=float(p.get("cost_side") or 0) * 2e4, marks=marks))
        positions.append(row)
    trades = [{k: v for k, v in t.items() if k not in ("features", "why")} for t in trades]
    if isinstance(summary.get("state"), dict):
        for k in ("open", "pending"):
            summary["state"][k] = [{"trade_id": x.get("trade_id"), "symbol": x.get("symbol")}
                                   for x in summary["state"].get(k) or []]
    return {"available": bool(summary), "summary": summary, "trades": trades, "decisions": decisions,
            "positions": positions, "errors": errors, "heartbeat": hb, "simulated": True, "broker_orders": False}


@router.get("/futures")
def ml_futures(limit: int = 100) -> Dict[str, Any]:
    """US futures macro 08:30 forward paper test (futures_v2 macro_830, frozen, k = 8): summary, trades, daily rows."""
    lim = max(1, min(int(limit), 500))
    d = _ml_dir() / "futures_macro"
    summary = _read_json(d / "summary.json", {}) or {}
    trades = _read_jsonl(d / "trades.jsonl", limit=lim)
    decisions = _read_jsonl(d / "decisions.jsonl", limit=lim)
    errors: List[str] = []
    try:
        errors = [x for x in (d / "errors.log").read_text(encoding="utf-8").splitlines() if x.strip()][-10:]
    except OSError:
        pass
    hb = _read_json(d / "heartbeat.json", {}) or {}
    hb_ts = _parse_iso(hb.get("utc"))
    hb["age_sec"] = int((datetime.now(timezone.utc) - hb_ts).total_seconds()) if hb_ts else None
    return {"available": bool(summary), "summary": summary, "trades": trades, "decisions": decisions,
            "errors": errors, "heartbeat": hb, "simulated": True, "broker_orders": False}


@router.get("/india")
def ml_india(limit: int = 100) -> Dict[str, Any]:
    """Nifty / Bank Nifty ORB forward paper test (india_index_v1 orb, frozen, k = 0.25): summary, trades, days."""
    lim = max(1, min(int(limit), 500))
    d = _ml_dir() / "india_orb"
    summary = _read_json(d / "summary.json", {}) or {}
    errors: List[str] = []
    try:
        errors = [x for x in (d / "errors.log").read_text(encoding="utf-8").splitlines() if x.strip()][-10:]
    except OSError:
        pass
    hb = _read_json(d / "heartbeat.json", {}) or {}
    hb_ts = _parse_iso(hb.get("utc"))
    hb["age_sec"] = int((datetime.now(timezone.utc) - hb_ts).total_seconds()) if hb_ts else None
    rd = _ml_dir() / "india_rec"
    rec_hb = _read_json(rd / "heartbeat.json", {}) or {}
    rts = _parse_iso(rec_hb.get("utc"))
    rec_hb["age_sec"] = int((datetime.now(timezone.utc) - rts).total_seconds()) if rts else None
    recorder = {"heartbeat": rec_hb, "summary": _read_json(rd / "summary.json", {}) or {}}
    td = _ml_dir() / "india_ticks"
    tick_hb = _read_json(td / "heartbeat.json", {}) or {}
    tts = _parse_iso(tick_hb.get("utc"))
    tick_hb["age_sec"] = int((datetime.now(timezone.utc) - tts).total_seconds()) if tts else None
    recorder["ticks"] = {"heartbeat": tick_hb, "summary": _read_json(td / "summary.json", {}) or {}}
    return {"available": bool(summary), "summary": summary, "trades": _read_jsonl(d / "trades.jsonl", limit=lim),
            "decisions": _read_jsonl(d / "decisions.jsonl", limit=lim), "errors": errors, "heartbeat": hb,
            "recorder": recorder, "simulated": True, "broker_orders": False}


@router.get("/india/heatmap")
def ml_india_heatmap(date: Optional[str] = None, inst: Optional[str] = None) -> Dict[str, Any]:
    """Order-book heatmap of a NIFTY / BANKNIFTY future for one day: per minute, the average resting bid / ask quantity
    per price bin (Kite 5-level depth) and traded volume split by the tick rule. Written by trader-india-ticks."""
    base = _ml_dir() / "india_ticks"
    dates = sorted((p.name for p in base.iterdir() if p.is_dir() and (p / "heat.json").exists()), reverse=True) \
        if base.exists() else []
    if date and date not in dates:
        return {"available": False, "dates": dates, "error": "no heatmap for that date"}
    day = date or (dates[0] if dates else None)
    if not day:
        return {"available": False, "dates": [], "instruments": []}
    heat = _read_json(base / day / "heat.json", {}) or {}
    insts = sorted(heat)
    pick = inst if inst in heat else (insts[0] if insts else None)
    body = heat.get(pick, {}) if pick else {}
    from ml_shadow import india_absorption as _abs
    ab = _read_json(base / day / "absorption.json", None)
    events = ((ab or {}).get("contracts") or {}).get(pick) if ab else None
    if events is None and body:                       # days recorded before the detector existed
        prev = [d for d in dates if d < day]
        ph = (_read_json(base / prev[0] / "heat.json", {}) or {}) if prev else {}
        events = _abs.detect_all({pick: body}, ph)["contracts"][pick]
    return {"available": bool(body), "date": day, "dates": dates, "instruments": insts, "inst": pick,
            "bin": body.get("bin"), "minutes": body.get("minutes", {}), "absorption": events or [],
            "absorption_params": _abs.PARAMS, "paper_rules": _abs.PAPER, "simulated": True, "broker_orders": False}


@router.get("/compare")
def ml_compare(days: int = 30) -> Dict[str, Any]:
    """Linear paper bot vs Event h60 vs Futures 8:30 vs India ORB: totals, edge vs each bot's coin flip, per-day table, cumulative."""
    return _compare.compare(_ml_dir(), days=max(1, min(int(days), 365)))


@router.get("/trade")
def ml_trade(bot: str, trade_id: str) -> Dict[str, Any]:
    """One paper trade of either bot: the day's 5m candles (delayed SIP), signal / entry / exit times and prices,
    and the model's reasons (exact feature contributions). Display only."""
    if bot not in ("paper", "event"):
        raise HTTPException(400, "bot must be 'paper' or 'event'")
    if not trade_id or len(trade_id) > 120:
        raise HTTPException(400, "trade_id required")
    out = _trades.trade_detail(bot, trade_id, _ml_dir())
    if out is None:
        raise HTTPException(404, "trade not found")
    return out


@router.get("/predictions")
def ml_predictions(limit: int = 100, symbol: Optional[str] = None) -> Dict[str, Any]:
    """Recent shadow predictions paired with settled t+12 outcomes."""
    ml_dir = _ml_dir()
    lim = max(1, min(int(limit), 500))
    preds = _read_jsonl(ml_dir / "ml_predictions.jsonl", limit=1000)
    outcomes = _read_jsonl(ml_dir / "ml_outcomes.jsonl", limit=1000)
    out_map = {str(o.get("prediction_id")): o for o in outcomes if o.get("prediction_id")}

    sym_filter = symbol.strip().upper() if symbol else None
    items: List[Dict[str, Any]] = []
    for p in reversed(preds):
        if sym_filter and str(p.get("symbol", "")).upper() != sym_filter:
            continue
        rec = dict(p)
        pid = str(rec.get("prediction_id") or "")
        if pid and pid in out_map:
            rec["outcome"] = out_map[pid]
        items.append(rec)
        if len(items) >= lim:
            break
    return {"items": items, "count": len(items), "shadow_only_locked": True}


@router.post("/control")
async def ml_control_update(request: Request) -> Dict[str, Any]:
    """Update ML shadow controls cleanly (pause/resume, kill_switch, model rollback, symbol subset) with audit log."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "body must be valid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")

    for k in body:
        if str(k).lower() in _FORBIDDEN_KEYS:
            raise HTTPException(403, f"Shadow-only lock active: {k!r} cannot be enabled from the dashboard.")
    if "shadow_only" in body and body["shadow_only"] is not True:
        raise HTTPException(403, "Shadow-only lock active: shadow_only cannot be set to false.")

    ml_cfg, _, ml_reg, _ = _import_ml_shadow()
    if ml_cfg is None or ml_reg is None:
        raise HTTPException(503, "ml_shadow package is unavailable in this environment")

    ml_dir = _ml_dir()
    note = str(body.pop("note", "") or "")
    actor = str(body.pop("actor", "dashboard") or "dashboard")[:64]

    try:
        updated, audit_entry = ml_cfg.apply_control_update(
            ml_dir,
            body,
            available_models=ml_reg.available_model_ids(),
            actor=actor,
            note=note,
        )
    except ml_cfg.ShadowLockViolation as exc:
        raise HTTPException(403, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    return {"ok": True, "control": updated, "audit_entry": audit_entry, "shadow_only_locked": True}


@router.post("/run-once")
async def ml_run_once() -> Dict[str, Any]:
    """Trigger one immediate shadow dry-run scoring cycle (useful when market is closed or testing wiring)."""
    _, _, _, ml_svc = _import_ml_shadow()
    if ml_svc is None:
        raise HTTPException(503, "ml_shadow service unavailable")
    # run_paper=False: the long-running service is the only writer of the paper ledger.
    svc = ml_svc.MlShadowService(ml_dir=_ml_dir(), run_paper=False)
    st = svc.run_once(force_score=True)
    return {
        "ok": True,
        "status": st.get("status"),
        "heartbeat_utc": st.get("heartbeat_utc"),
        "error_count": st.get("error_count"),
        "shadow_only_locked": True,
    }

