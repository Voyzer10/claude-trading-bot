"""ML shadow alerting built cleanly on top of alerts.py with cooldown deduplication and UI history."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from .config import append_jsonl, iso_utc, read_json, write_json_atomic

ALERT_COOLDOWN_SECONDS = 3600
MAX_ALERT_HISTORY = 100


def _default_send(kind: str, text: str) -> bool:
    import alerts  # root repo module; gracefully swallows network/config issues
    return bool(alerts.send(kind, text))


def evaluate_and_dispatch_alerts(
    ml_dir: Path,
    *,
    state: Mapping[str, Any],
    scorecard: Mapping[str, Any],
    drift: Mapping[str, Any],
    now_epoch: Optional[float] = None,
    sender: Optional[Callable[[str, str], bool]] = None,
) -> List[Dict[str, Any]]:
    """Evaluate ML health/drift/AUC conditions, deduplicate by cooldown, log to ml_alerts.jsonl, and send Telegram alerts."""
    import time

    now = float(now_epoch if now_epoch is not None else time.time())
    dispatch = sender or _default_send
    cooldown_path = ml_dir / "alerts_cooldown.json"
    cooldowns: Dict[str, float] = read_json(cooldown_path, {}) or {}
    if not isinstance(cooldowns, dict):
        cooldowns = {}

    candidates: List[Dict[str, str]] = []
    status = str(state.get("status") or "")
    market_open = bool(state.get("market_open"))

    if status == "STOPPED":
        candidates.append({
            "key": "SERVICE_DOWN",
            "kind": "runner",
            "severity": "warn",
            "message": "ML Shadow stopped via kill switch.",
        })

    if market_open and state.get("feed_stale"):
        lag = state.get("max_feed_lag_sec")
        candidates.append({
            "key": "FEED_STALE",
            "kind": "errors",
            "severity": "bad",
            "message": f"ML Shadow data feed stale during market hours (max lag={lag}s > 600s).",
        })

    err_spike = int(state.get("cycle_error_count") or 0)
    consec_fail = int(state.get("consecutive_failures") or 0)
    if err_spike >= 3 or consec_fail >= 2:
        last_err = (state.get("recent_errors") or [""])[-1]
        candidates.append({
            "key": "ERROR_SPIKE",
            "kind": "errors",
            "severity": "bad",
            "message": f"ML Shadow error spike (cycle_errors={err_spike}, consecutive_failures={consec_fail}): {last_err}",
        })

    drift_sum = (drift.get("summary") or {})
    non_iex_red = int(drift_sum.get("non_iex_red") or 0)
    if non_iex_red > 0:
        red_names = [
            str(f["feature"])
            for f in (drift.get("features") or [])
            if f.get("status") == "red" and not f.get("iex_vs_sip_mismatch")
        ]
        candidates.append({
            "key": "DRIFT_RED",
            "kind": "errors",
            "severity": "warn",
            "message": f"ML Shadow PSI drift RED on {non_iex_red} price/structure feature(s): {', '.join(red_names[:6])}",
        })

    w_all = ((scorecard.get("windows") or {}).get("all") or {})
    if w_all.get("volatility_warning") or w_all.get("direction_warning"):
        candidates.append({
            "key": "AUC_COLLAPSE",
            "kind": "errors",
            "severity": "bad",
            "message": f"ML Shadow live AUC degradation vs backtest: {w_all.get('warning_reason')}",
        })

    emitted: List[Dict[str, Any]] = []
    for item in candidates:
        key = item["key"]
        prev = float(cooldowns.get(key) or 0.0)
        if now - prev < ALERT_COOLDOWN_SECONDS:
            continue
        sent_ok = False
        try:
            sent_ok = bool(dispatch(item["kind"], f"[ML Shadow] {item['message']}"))
        except Exception:
            sent_ok = False
        cooldowns[key] = now
        emitted.append({
            "ts": iso_utc(),
            "key": key,
            "severity": item["severity"],
            "message": item["message"],
            "telegram_sent": sent_ok,
        })

    # Prune old cooldown keys (> 24h) and persist
    cooldowns = {k: float(v) for k, v in cooldowns.items() if now - float(v) < 86400}
    write_json_atomic(cooldown_path, cooldowns)
    if emitted:
        append_jsonl(ml_dir / "ml_alerts.jsonl", emitted, max_rows=MAX_ALERT_HISTORY)
    return emitted

