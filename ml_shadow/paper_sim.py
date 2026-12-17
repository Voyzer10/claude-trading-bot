"""Internal ML paper-trading simulator: turns SCORED shadow predictions into simulated trades.

No broker, no orders, no network: every fill is computed from the same closed 5m bars the model scored, and the
results are written to local ledgers in ``trader/live/ml/``. The rules mirror the model's own label so paper
results are comparable with the backtest:

* signal on the close of bar t (a closed bar, never a forming one)
* entry at the open of bar t+1 of the same session
* exit at the close of bar t+horizon (default 12 bars = 60 minutes), or the session's last bar if the session ends
* a round-trip cost (``cost_bps_round_trip``, spread + slippage) is charged on every trade

Every trade is tagged with the experiment id, model id / run / commit, the policy snapshot and a hash of the exact
feature vector, and carries a matched random-direction baseline (same symbol, same entry and exit, direction from
a deterministic coin flip) so model skill can be separated from market drift. "No trade" is the 0 bps baseline.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .config import (
    DEFAULT_PAPER,
    PAPER_POLICY_VERSION,
    append_jsonl,
    iso_utc,
    read_json,
    read_jsonl,
    write_json_atomic,
)

PAPER_STATE_FILE = "ml_paper_state.json"
PAPER_TRADES_FILE = "ml_paper_trades.jsonl"
PAPER_DECISIONS_FILE = "ml_paper_decisions.jsonl"
MAX_PAPER_TRADES = 5000
MAX_PAPER_DECISIONS = 5000
MAX_SEEN_SIGNALS = 5000
BAR_MINUTES = 5


def _sha16(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def baseline_side(signal_id: str) -> int:
    """Deterministic fair coin flip per signal: +1 (long) or -1 (short)."""
    return 1 if int(hashlib.sha256(f"baseline|{signal_id}".encode()).hexdigest(), 16) % 2 == 0 else -1


def _side_bps(side: int, entry: float, exit_: float) -> float:
    return side * ((exit_ / entry) - 1.0) * 10000.0


def _load_state(ml_dir: Path) -> Dict[str, Any]:
    st = read_json(ml_dir / PAPER_STATE_FILE)
    if not isinstance(st, dict):
        st = {}
    st.setdefault("positions", [])
    st.setdefault("seen_signal_ids", [])
    return st


def _index(candles: Sequence[Any]) -> Dict[str, int]:
    return {iso_utc(c.timestamp_start_utc): i for i, c in enumerate(candles)}


def _close_position(pos: Dict[str, Any], *, exit_bar: Any, reason: str, now_utc: datetime) -> Dict[str, Any]:
    entry = float(pos["entry_price"])
    exit_px = float(exit_bar.close)
    cost = float(pos["policy"]["cost_bps_round_trip"])
    gross = _side_bps(int(pos["side"]), entry, exit_px)
    b_side = int(pos["baseline_side"])
    b_gross = _side_bps(b_side, entry, exit_px)
    notional = float(pos["policy"]["notional_usd"])
    trade = dict(pos)
    trade.update({
        "status": "CLOSED",
        "exit_bar_ts": iso_utc(exit_bar.timestamp_start_utc),
        "exit_bar_end_ts": iso_utc(exit_bar.timestamp_end_utc),
        "exit_price": round(exit_px, 6),
        "exit_reason": reason,
        "exit_trading_date": exit_bar.trading_date.isoformat(),
        "gross_bps": round(gross, 4),
        "cost_bps": round(cost, 4),
        "net_bps": round(gross - cost, 4),
        "pnl_usd": round(notional * (gross - cost) / 10000.0, 2),
        "baseline_gross_bps": round(b_gross, 4),
        "baseline_net_bps": round(b_gross - cost, 4),
        "closed_at": iso_utc(now_utc),
    })
    return trade


def _cancel(pos: Dict[str, Any], reason: str, now_utc: datetime) -> Dict[str, Any]:
    trade = dict(pos)
    trade.update({"status": "CANCELLED", "exit_reason": reason, "closed_at": iso_utc(now_utc)})
    return trade


def _advance_positions(
    positions: List[Dict[str, Any]],
    candles_by_symbol: Mapping[str, Sequence[Any]],
    *,
    now_utc: datetime,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Fill pending entries and close positions whose horizon or session has ended."""
    still_open: List[Dict[str, Any]] = []
    finished: List[Dict[str, Any]] = []
    for pos in positions:
        cs = list(candles_by_symbol.get(pos["symbol"]) or [])
        idx = _index(cs).get(pos["signal_bar_ts"])
        if idx is None:
            # Symbol not fetched this cycle (disabled) or bar out of the 5-day window: keep waiting.
            still_open.append(pos)
            continue
        sig_day = cs[idx].trading_date
        same_day = [c for c in cs[idx:] if c.trading_date == sig_day]
        session_over = any(c.trading_date > sig_day for c in cs[idx + 1:])
        horizon = int(pos.get("horizon_bars") or 12)

        if pos["status"] == "PENDING_ENTRY":
            if len(same_day) >= 2:
                entry_bar = same_day[1]
                pos = dict(pos)
                pos.update({
                    "status": "OPEN",
                    "entry_bar_ts": iso_utc(entry_bar.timestamp_start_utc),
                    "entry_price": round(float(entry_bar.open), 6),
                    "entry_filled_at": iso_utc(now_utc),
                })
            elif session_over:
                finished.append(_cancel(pos, "SESSION_ENDED_BEFORE_ENTRY", now_utc))
                continue
            else:
                still_open.append(pos)
                continue

        if len(same_day) > horizon:
            finished.append(_close_position(pos, exit_bar=same_day[horizon], reason="HORIZON", now_utc=now_utc))
        elif session_over:
            finished.append(_close_position(pos, exit_bar=same_day[-1], reason="SESSION_END", now_utc=now_utc))
        else:
            still_open.append(pos)
    return still_open, finished


def _flatten(
    positions: List[Dict[str, Any]],
    candles_by_symbol: Mapping[str, Sequence[Any]],
    *,
    reason: str,
    now_utc: datetime,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Close every OPEN position at its latest closed bar; cancel pending entries."""
    kept: List[Dict[str, Any]] = []
    done: List[Dict[str, Any]] = []
    for pos in positions:
        if pos["status"] == "PENDING_ENTRY":
            done.append(_cancel(pos, reason, now_utc))
            continue
        cs = list(candles_by_symbol.get(pos["symbol"]) or [])
        if not cs:
            kept.append(pos)  # no price for this symbol now; it will be flattened on a later cycle
            continue
        done.append(_close_position(pos, exit_bar=cs[-1], reason=reason, now_utc=now_utc))
    return kept, done


def _today_trades(trades: Sequence[Mapping[str, Any]], day: date) -> List[Mapping[str, Any]]:
    return [t for t in trades if t.get("signal_trading_date") == day.isoformat()]


def _decide(
    sig: Mapping[str, Any],
    *,
    policy: Mapping[str, Any],
    positions: Sequence[Mapping[str, Any]],
    opened_today: int,
    closed_net_today: float,
    session_close_utc: Optional[datetime],
) -> Tuple[bool, str, int]:
    label = str(sig.get("pred_label") or "")
    side = 1 if label == "UP" else -1 if label == "DOWN" else 0
    if not policy.get("enabled"):
        return False, "PAPER_DISABLED", side
    if side == 0:
        return False, "NEUTRAL_PREDICTION", side
    if side == -1 and not policy.get("allow_short"):
        return False, "SHORT_DISABLED", side
    if float(sig.get("confidence") or 0.0) < float(policy["min_confidence"]):
        return False, "LOW_CONFIDENCE", side
    if any(p["symbol"] == sig.get("symbol") for p in positions):
        return False, "POSITION_ALREADY_OPEN", side
    if len(positions) >= int(policy["max_open_positions"]):
        return False, "MAX_OPEN_POSITIONS", side
    if opened_today >= int(policy["max_trades_per_day"]):
        return False, "MAX_TRADES_PER_DAY", side
    if closed_net_today <= -float(policy["daily_loss_cap_bps"]):
        return False, "DAILY_LOSS_CAP", side
    horizon = int(sig.get("horizon_bars") or 12)
    bar_end = sig.get("bar_end_dt")
    if session_close_utc is None or bar_end is None or bar_end + timedelta(minutes=BAR_MINUTES * horizon) > session_close_utc:
        return False, "NO_TIME_FOR_HORIZON", side
    return True, "OPEN", side


def process_cycle(
    ml_dir: Path,
    *,
    control: Mapping[str, Any],
    signals: Sequence[Mapping[str, Any]],
    candles_by_symbol: Mapping[str, Sequence[Any]],
    session_close_by_date: Mapping[date, Optional[datetime]],
    model_meta: Mapping[str, Any],
    experiment_id: str,
    now_utc: datetime,
    flatten_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Run one paper cycle. ``signals`` are this cycle's new SCORED predictions (closed bars only); each carries
    ``bar_end_dt`` (datetime) and ``trading_date`` (date). Returns the summary written into ml_state.json."""
    policy = dict(DEFAULT_PAPER)
    policy.update(control.get("paper") or {})
    policy["policy_version"] = PAPER_POLICY_VERSION

    st = _load_state(ml_dir)
    positions: List[Dict[str, Any]] = list(st["positions"])
    seen = list(st["seen_signal_ids"])
    seen_set = set(seen)

    positions, finished = _advance_positions(positions, candles_by_symbol, now_utc=now_utc)
    if flatten_reason:
        positions, flat_done = _flatten(positions, candles_by_symbol, reason=flatten_reason, now_utc=now_utc)
        finished.extend(flat_done)
    if finished:
        append_jsonl(ml_dir / PAPER_TRADES_FILE, finished, max_rows=MAX_PAPER_TRADES)

    trades = read_jsonl(ml_dir / PAPER_TRADES_FILE, limit=MAX_PAPER_TRADES)
    decisions: List[Dict[str, Any]] = []

    if not flatten_reason:
        ordered = sorted(signals, key=lambda s: float(s.get("confidence") or 0.0), reverse=True)
        for sig in ordered:
            sid = str(sig.get("prediction_id") or "")
            if not sid or sid in seen_set:
                continue
            seen.append(sid)
            seen_set.add(sid)
            day: date = sig["trading_date"]
            todays = _today_trades(trades, day)
            opened_today = len([t for t in todays if t.get("status") != "CANCELLED"]) + len(
                [p for p in positions if p.get("signal_trading_date") == day.isoformat()]
            )
            closed_net_today = sum(float(t.get("net_bps") or 0.0) for t in todays if t.get("status") == "CLOSED")
            ok, reason, side = _decide(
                sig,
                policy=policy,
                positions=positions,
                opened_today=opened_today,
                closed_net_today=closed_net_today,
                session_close_utc=session_close_by_date.get(day),
            )
            decisions.append({
                "signal_id": sid,
                "symbol": sig.get("symbol"),
                "signal_bar_ts": sig.get("bar_ts"),
                "pred_label": sig.get("pred_label"),
                "confidence": sig.get("confidence"),
                "decision": "OPEN" if ok else "SKIP",
                "reason": reason,
                "experiment_id": experiment_id,
                "policy_version": PAPER_POLICY_VERSION,
                "logged_at": iso_utc(now_utc),
            })
            if not ok:
                continue
            positions.append({
                "trade_id": hashlib.sha256(f"paper|{experiment_id}|{sid}".encode()).hexdigest()[:16],
                "signal_id": sid,
                "experiment_id": experiment_id,
                "model_id": model_meta.get("model_id"),
                "model_run_tag": model_meta.get("run_tag"),
                "model_git_commit": model_meta.get("git_commit"),
                "feature_schema_version": sig.get("feature_schema_version"),
                "feature_hash": _sha16(sig.get("features") or {}),
                "policy": {k: policy[k] for k in sorted(policy)},
                "symbol": sig.get("symbol"),
                "side": side,
                "side_label": "LONG" if side == 1 else "SHORT",
                "confidence": sig.get("confidence"),
                "p_up": sig.get("p_up"),
                "p_down": sig.get("p_down"),
                "p_neutral": sig.get("p_neutral"),
                "horizon_bars": int(sig.get("horizon_bars") or 12),
                "signal_bar_ts": sig.get("bar_ts"),
                "signal_trading_date": day.isoformat(),
                "signal_close": sig.get("bar_close"),
                "baseline_side": baseline_side(sid),
                # display only (dashboard "why"): the standardized and raw features the model scored
                "z_scores": dict(sig.get("z_scores") or {}),
                "features": {k: (round(float(v), 6) if isinstance(v, (int, float)) else v)
                             for k, v in (sig.get("features") or {}).items()},
                "status": "PENDING_ENTRY",
                "opened_at": iso_utc(now_utc),
            })
        if decisions:
            append_jsonl(ml_dir / PAPER_DECISIONS_FILE, decisions, max_rows=MAX_PAPER_DECISIONS)
        # A signal whose next bar is already available can be filled in the same cycle (e.g. after a restart).
        positions, more = _advance_positions(positions, candles_by_symbol, now_utc=now_utc)
        if more:
            append_jsonl(ml_dir / PAPER_TRADES_FILE, more, max_rows=MAX_PAPER_TRADES)
            trades = read_jsonl(ml_dir / PAPER_TRADES_FILE, limit=MAX_PAPER_TRADES)

    st.update({
        "positions": positions,
        "seen_signal_ids": seen[-MAX_SEEN_SIGNALS:],
        "experiment_id": experiment_id,
        "policy": policy,
        "updated_at": iso_utc(now_utc),
    })
    write_json_atomic(ml_dir / PAPER_STATE_FILE, st)
    return summarize(ml_dir, positions=positions, trades=trades, policy=policy, experiment_id=experiment_id, now_utc=now_utc)


def _stats(rows: Sequence[Mapping[str, Any]], key: str) -> Dict[str, Any]:
    vals = [float(r.get(key) or 0.0) for r in rows]
    n = len(vals)
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for v in vals:
        cum += v
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v <= 0]
    gross_win = sum(wins)
    gross_loss = -sum(losses)
    return {
        "trades": n,
        "total_bps": round(sum(vals), 2),
        "avg_bps": round(sum(vals) / n, 3) if n else None,
        "win_rate": round(len(wins) / n, 4) if n else None,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "max_drawdown_bps": round(max_dd, 2),
    }


def summarize(
    ml_dir: Path,
    *,
    positions: Optional[Sequence[Mapping[str, Any]]] = None,
    trades: Optional[Sequence[Mapping[str, Any]]] = None,
    policy: Optional[Mapping[str, Any]] = None,
    experiment_id: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Paper summary for the dashboard (also usable read-only from the API)."""
    st = _load_state(ml_dir)
    if positions is None:
        positions = st["positions"]
    if trades is None:
        trades = read_jsonl(ml_dir / PAPER_TRADES_FILE, limit=MAX_PAPER_TRADES)
    exp = experiment_id or st.get("experiment_id")
    closed = [t for t in trades if t.get("status") == "CLOSED" and (exp is None or t.get("experiment_id") == exp)]
    closed.sort(key=lambda t: str(t.get("exit_bar_ts") or ""))
    model_net = _stats(closed, "net_bps")
    model_gross = _stats(closed, "gross_bps")
    base_net = _stats(closed, "baseline_net_bps")
    pnl = round(sum(float(t.get("pnl_usd") or 0.0) for t in closed), 2)

    days = sorted({str(t.get("exit_trading_date")) for t in closed if t.get("exit_trading_date")})
    last_day = days[-1] if days else None
    today_rows = [t for t in closed if t.get("exit_trading_date") == last_day] if last_day else []

    equity = []
    cum = 0.0
    cum_b = 0.0
    for t in closed[-500:]:
        cum += float(t.get("net_bps") or 0.0)
        cum_b += float(t.get("baseline_net_bps") or 0.0)
        equity.append({"ts": t.get("exit_bar_ts"), "model_cum_net_bps": round(cum, 2), "baseline_cum_net_bps": round(cum_b, 2)})

    decisions = read_jsonl(ml_dir / PAPER_DECISIONS_FILE, limit=MAX_PAPER_DECISIONS)
    reason_counts: Dict[str, int] = {}
    for d in decisions:
        if exp is None or d.get("experiment_id") == exp:
            reason_counts[str(d.get("reason"))] = reason_counts.get(str(d.get("reason")), 0) + 1

    exits: Dict[str, int] = {}
    for t in closed:
        exits[str(t.get("exit_reason"))] = exits.get(str(t.get("exit_reason")), 0) + 1

    return {
        "experiment_id": exp,
        "policy": dict(policy or st.get("policy") or DEFAULT_PAPER),
        "open_positions": [dict(p) for p in positions],
        "model": {**model_net, "gross_total_bps": model_gross["total_bps"], "gross_avg_bps": model_gross["avg_bps"],
                  "total_cost_bps": round(sum(float(t.get("cost_bps") or 0.0) for t in closed), 2), "pnl_usd": pnl},
        "baseline_random": base_net,
        "baseline_no_trade": {"trades": 0, "total_bps": 0.0},
        "edge_vs_random_bps": round(model_net["total_bps"] - base_net["total_bps"], 2) if closed else None,
        "last_session": {"date": last_day, **_stats(today_rows, "net_bps")},
        "exit_reasons": exits,
        "decision_reasons": reason_counts,
        "equity_curve": equity,
        "updated_at": iso_utc(now_utc) if now_utc else st.get("updated_at"),
    }
