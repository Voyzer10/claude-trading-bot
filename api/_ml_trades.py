"""Trade views for the two ML paper bots (display only, owner dashboard): planned exit and live mark for open
positions, and one trade's day chart with the model's reasons.

Prices are Alpaca SIP 5-minute bars read 16 minutes late (the same delayed feed the bots trade on), market-data
GETs only, through the shared account gate. Nothing here can open, close or change a position.
"""
from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

UTC = timezone.utc
BAR_MIN = 5
DATA_DELAY_MIN = 16
MARK_TTL_SEC = 60
_LOCK = threading.Lock()
_CACHE: Dict[Any, Tuple[float, Any]] = {}
_CACHE_MAX = 300

# (symbols, start_utc, end_utc) -> {symbol: [alpaca 5m bar dicts]}; tests replace it
BarsFetcher = Callable[[Sequence[str], datetime, datetime], Dict[str, List[Dict[str, Any]]]]
_FETCHER: Optional[BarsFetcher] = None


def set_fetcher(f: Optional[BarsFetcher]) -> None:
    global _FETCHER
    _FETCHER = f
    with _LOCK:
        _CACHE.clear()


def _fetch(symbols: Sequence[str], start: datetime, end: datetime) -> Dict[str, List[Dict[str, Any]]]:
    if _FETCHER is not None:
        return _FETCHER(symbols, start, end)
    from ml_shadow.event_h60 import alpaca_fetcher       # SIP, raw, market-data GETs only, account gate
    return alpaca_fetcher(symbols, start, end, "5Min", "raw")


def _cached(key: Any, ttl: float, fn: Callable[[], Any]) -> Any:
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and (ttl <= 0 or now - hit[0] < ttl):
            return hit[1]
    val = fn()
    with _LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[: _CACHE_MAX // 3]:
                _CACHE.pop(k, None)
        _CACHE[key] = (now, val)
    return val


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _parse(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip().replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def _calendar():
    from ml_shadow.features_lite import LiteUSCalendar
    return LiteUSCalendar()


def session_bounds(day: date) -> Optional[Tuple[datetime, datetime]]:
    b = _calendar().regular_bounds(day)
    return (b[0].astimezone(UTC), b[1].astimezone(UTC)) if b else None


def data_clock(now: Optional[datetime] = None) -> datetime:
    return (now or datetime.now(UTC)) - timedelta(minutes=DATA_DELAY_MIN)


# ------------------------------------------------------------------------------------------- plans and marks

def paper_plan(pos: Mapping[str, Any]) -> Dict[str, Any]:
    """Linear bot: signal on bar t (start ts), entry at the open of t+1, exit at the close of t+horizon or the
    session's last bar (paper_sim._advance_positions)."""
    t0 = _parse(pos.get("signal_bar_ts"))
    if not t0:
        return {}
    h = int(pos.get("horizon_bars") or 12)
    entry = _parse(pos.get("entry_bar_ts")) or t0 + timedelta(minutes=BAR_MIN)
    exit_ = t0 + timedelta(minutes=BAR_MIN * (h + 1))
    from ml_shadow.features_lite import NY_TZ
    b = session_bounds(t0.astimezone(NY_TZ).date())
    if b and exit_ > b[1]:
        exit_ = b[1]
    return {"signal_utc": _iso(t0), "entry_utc": _iso(entry), "planned_exit_utc": _iso(exit_),
            "session_close_utc": _iso(b[1]) if b else None}


def event_plan(tr: Mapping[str, Any]) -> Dict[str, Any]:
    """Event h60: decided at tod_min on closed bars, entry at the open of entry_slot, exit at the close of exit_slot."""
    try:
        day = date.fromisoformat(str(tr.get("date")))
    except ValueError:
        return {}
    b = session_bounds(day)
    if not b:
        return {}
    o = b[0]
    es, xs = int(tr.get("entry_slot") or 0), int(tr.get("exit_slot") or 0)
    return {"signal_utc": _iso(o + timedelta(minutes=int(tr.get("tod_min") or 0))),
            "entry_utc": _iso(o + timedelta(minutes=BAR_MIN * es)),
            "planned_exit_utc": _iso(o + timedelta(minutes=BAR_MIN * (xs + 1))), "session_close_utc": _iso(b[1])}


def latest_marks(symbols: Sequence[str], now: Optional[datetime] = None) -> Dict[str, Dict[str, Any]]:
    """{symbol: {price, bar_end_utc}} from the latest closed delayed 5m bar of today's session. Never raises."""
    syms = sorted({str(s).upper() for s in symbols if s})
    if not syms:
        return {}
    clock = data_clock(now)
    from ml_shadow.features_lite import NY_TZ
    b = session_bounds(clock.astimezone(NY_TZ).date())
    if not b or clock <= b[0]:
        return {}
    end = min(clock, b[1])
    bucket = int(end.timestamp() // MARK_TTL_SEC)

    def get() -> Dict[str, Dict[str, Any]]:
        try:
            bars = _fetch(syms, b[0], end)
        except Exception:
            return {}
        out = {}
        for s in syms:
            rows = [r for r in bars.get(s, []) if _parse(r.get("t")) and _num(r.get("c"))]
            rows = [r for r in rows if _parse(r["t"]) + timedelta(minutes=BAR_MIN) <= end]
            if rows:
                last = rows[-1]
                out[s] = {"price": _num(last["c"]),
                          "bar_end_utc": _iso(_parse(last["t"]) + timedelta(minutes=BAR_MIN))}
        return out
    return _cached(("marks", tuple(syms), bucket), MARK_TTL_SEC, get)


def mark_position(row: Dict[str, Any], *, entry_px: Optional[float], side: int, cost_bps: float,
                  marks: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    m = marks.get(str(row.get("symbol") or "").upper())
    if not m or not entry_px:
        return {"mark": None}
    gross = side * (m["price"] / entry_px - 1) * 1e4
    return {"mark": {"price": m["price"], "bar_end_utc": m["bar_end_utc"], "gross_bps": round(gross, 2),
                     "net_bps": round(gross - cost_bps, 2)}}


# ------------------------------------------------------------------------------------------------ trade chart

def _vwap(candles: List[List[float]]) -> List[List[float]]:
    pv = v = 0.0
    out = []
    for t, o, h, l, c, vol in candles:
        if vol and vol > 0:
            pv += (h + l + c) / 3 * vol
            v += vol
        if v > 0:
            out.append([t, round(pv / v, 4)])
    return out


def day_candles(symbol: str, day: date, now: Optional[datetime] = None) -> Tuple[List[List[float]], Optional[str]]:
    """Regular-session 5m candles [[epoch, o, h, l, c, v]] of one symbol and day, up to the data clock."""
    b = session_bounds(day)
    if not b:
        return [], None
    clock = data_clock(now)
    end = min(b[1], clock)
    if end <= b[0]:
        return [], _iso(end)
    done = end >= b[1]
    key = ("day", symbol.upper(), day.isoformat(), None if done else int(end.timestamp() // MARK_TTL_SEC))

    def get() -> List[List[float]]:
        bars = _fetch([symbol.upper()], b[0], end).get(symbol.upper(), [])
        out = []
        for r in bars:
            t = _parse(r.get("t"))
            vals = [_num(r.get(k)) for k in ("o", "h", "l", "c")]
            if t is None or None in vals or t < b[0] or t + timedelta(minutes=BAR_MIN) > end:
                continue
            out.append([int(t.timestamp()), *vals, _num(r.get("v")) or 0.0])
        out.sort(key=lambda x: x[0])
        return out
    return _cached(key, 0 if done else MARK_TTL_SEC, get), _iso(end)


_MODEL_CACHE: Dict[str, Any] = {}


def _linear_model(model_id: str):
    if model_id not in _MODEL_CACHE:
        from ml_shadow.registry import load_deployed_model
        _MODEL_CACHE[model_id] = load_deployed_model(model_id)
    return _MODEL_CACHE[model_id]


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    import json
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                try:
                    obj = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except OSError:
        pass
    return out


def _paper_why(tr: Mapping[str, Any], ml_dir: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    from ml_shadow.explain import linear_direction
    z, feats = tr.get("z_scores"), tr.get("features")
    if not z:
        pred = next((p for p in reversed(_read_jsonl(ml_dir / "ml_predictions.jsonl"))
                     if p.get("prediction_id") == tr.get("signal_id")), None)
        if pred:
            z, feats = pred.get("z_scores"), pred.get("features")
    if not z:
        return None, "This trade was opened before the bot saved its features, so the reasons are not available."
    try:
        why = linear_direction(_linear_model(str(tr.get("model_id") or "exploratory_v1_10bps")), z, feats)
    except Exception as exc:
        return None, f"Could not compute the reasons: {type(exc).__name__}"
    why["probabilities"] = {"UP": tr.get("p_up"), "DOWN": tr.get("p_down"), "NEUTRAL": tr.get("p_neutral")}
    return why, None


def _event_why(tr: Mapping[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    from ml_shadow.explain import LABELS
    w = tr.get("why")
    if not w:
        return None, "This trade was opened before the bot saved its reasons."
    feats = tr.get("features") or {}
    items = [{"feature": f, "label": LABELS.get(f, f), "value": feats.get(f), "contribution": c} for f, c in w.get("top") or []]
    rest = round(float(tr.get("pred") or 0) * 1e4 - float(w.get("bias_bps") or 0) - sum(i["contribution"] for i in items), 3)
    return {"kind": "trees", "target": "predicted 60-min return (bps)", "bias": w.get("bias_bps"),
            "total": round(float(tr.get("pred") or 0) * 1e4, 3), "items": items, "other": rest}, None


def find_paper_trade(ml_dir: Path, trade_id: str) -> Optional[Dict[str, Any]]:
    from ml_shadow.paper_sim import PAPER_STATE_FILE, PAPER_TRADES_FILE
    from ml_shadow.config import read_json
    st = read_json(ml_dir / PAPER_STATE_FILE) or {}
    for p in st.get("positions") or []:
        if p.get("trade_id") == trade_id:
            return dict(p)
    for t in reversed(_read_jsonl(ml_dir / PAPER_TRADES_FILE)):
        if t.get("trade_id") == trade_id:
            return t
    return None


def find_event_trade(ev_dir: Path, trade_id: str) -> Optional[Dict[str, Any]]:
    from ml_shadow.config import read_json
    st = read_json(ev_dir / "state.json") or {}
    for key, status in (("open", "OPEN"), ("pending", "PENDING_ENTRY")):
        for p in st.get(key) or []:
            if p.get("trade_id") == trade_id:
                return {**p, "status": status}
    for t in reversed(_read_jsonl(ev_dir / "trades.jsonl")):
        if t.get("trade_id") == trade_id:
            return {**t, "status": "CLOSED"}
    return None


def trade_detail(bot: str, trade_id: str, ml_dir: Path, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    from ml_shadow.features_lite import NY_TZ
    if bot == "paper":
        tr = find_paper_trade(ml_dir, trade_id)
        if tr is None:
            return None
        plan = paper_plan(tr)
        sig = _parse(plan.get("signal_utc"))
        day = sig.astimezone(NY_TZ).date() if sig else None
        why, why_note = _paper_why(tr, ml_dir)
        side = int(tr.get("side") or 0)
        out = {"symbol": tr.get("symbol"), "side": side, "status": tr.get("status"),
               "entry_px": tr.get("entry_price"), "exit_px": tr.get("exit_price"),
               "exit_utc": _iso(_parse(tr.get("exit_bar_end_ts"))), "exit_reason": tr.get("exit_reason"),
               "gross_bps": tr.get("gross_bps"), "net_bps": tr.get("net_bps"),
               "cost_bps": (tr.get("policy") or {}).get("cost_bps_round_trip"),
               "prediction": {"label": "UP" if side > 0 else "DOWN", "confidence": tr.get("confidence"),
                              "p_up": tr.get("p_up"), "p_down": tr.get("p_down"), "p_neutral": tr.get("p_neutral")}}
    elif bot == "event":
        tr = find_event_trade(ml_dir / "event_h60", trade_id)
        if tr is None:
            return None
        plan = event_plan(tr)
        try:
            day = date.fromisoformat(str(tr.get("date")))
        except ValueError:
            day = None
        why, why_note = _event_why(tr)
        cost = float(tr.get("cost_side") or 0) * 2e4
        exit_utc = None
        if tr.get("status") == "CLOSED":
            exit_utc = plan.get("planned_exit_utc")
        out = {"symbol": tr.get("symbol"), "side": int(tr.get("side") or 0), "status": tr.get("status"),
               "entry_px": tr.get("entry_px"), "exit_px": tr.get("exit_px"), "exit_utc": exit_utc,
               "exit_reason": tr.get("exit_reason"), "gross_bps": tr.get("gross_bps"), "net_bps": tr.get("net_bps"),
               "cost_bps": round(cost, 2),
               "prediction": {"pred_bps": round(float(tr.get("pred") or 0) * 1e4, 2)}}
    else:
        raise ValueError("bot must be 'paper' or 'event'")
    candles, through, note = [], None, None
    if day:
        try:
            candles, through = day_candles(str(out["symbol"]), day, now)
        except Exception as exc:
            note = f"Price data unavailable: {type(exc).__name__}"
    out.update({"bot": bot, "trade_id": trade_id, "date": day.isoformat() if day else None, **plan,
                "candles": candles, "vwap": _vwap(candles), "data_through_utc": through,
                "why": why, "why_note": why_note, "note": note, "simulated": True, "broker_orders": False})
    return out
