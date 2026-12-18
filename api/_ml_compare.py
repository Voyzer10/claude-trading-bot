"""Side-by-side view of the paper bots (display only): linear ML paper bot, Event h60, Futures 8:30 and India ORB.

Each bot's closed trades are reduced to (trading date (IST for India ORB), net bps, coin-flip baseline net bps, gross bps). Sizing
differs between the bots, so sums of trade bps are not portfolio returns; the fair comparison is each bot against
its own coin-flip baseline (same trades, random side) and the average net per trade.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BOTS = (
    ("paper", "Linear paper bot", "ml_paper_trades.jsonl", None),
    ("event", "Event h60", "event_h60/trades.jsonl", "event_h60/heartbeat.json"),
    ("futures", "Futures 8:30", "futures_macro/trades.jsonl", "futures_macro/heartbeat.json"),
    ("india", "India ORB", "india_orb/trades.jsonl", "india_orb/heartbeat.json"),
)


def _jsonl(path: Path) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if ln:
                    try:
                        o = json.loads(ln)
                    except ValueError:
                        continue
                    if isinstance(o, dict):
                        out.append(o)
    except OSError:
        pass
    return out


def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def rows_for(key: str, trades: List[Dict[str, Any]]) -> List[Tuple[str, float, float, float]]:
    """(date, net_bps, baseline_net_bps, gross_bps) per closed trade."""
    out = []
    for t in trades:
        if key == "paper":
            if t.get("status") != "CLOSED":
                continue
            d = t.get("exit_trading_date") or str(t.get("exit_bar_ts") or "")[:10]
            net, base, gross = _num(t.get("net_bps")), _num(t.get("baseline_net_bps")), _num(t.get("gross_bps"))
        else:
            d = t.get("date")
            net, base, gross = _num(t.get("net_bps")), _num(t.get("random_net_bps")), _num(t.get("gross_bps"))
        if d and net is not None:
            out.append((str(d)[:10], net, base if base is not None else 0.0, gross if gross is not None else net))
    return out


def _heartbeat(path: Optional[Path]) -> Dict[str, Any]:
    if path is None:
        return {}
    try:
        hb = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    ts = str(hb.get("utc") or "").replace("Z", "+00:00")
    try:
        age = int((datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds())
    except ValueError:
        age = None
    return {"status": hb.get("status"), "age_sec": age}


def compare(ml_dir: Path, days: int = 30) -> Dict[str, Any]:
    bots, all_days = [], set()
    per_day: Dict[str, Dict[str, Dict[str, float]]] = {}
    for key, name, rel, hb in BOTS:
        rows = rows_for(key, _jsonl(ml_dir / rel))
        n = len(rows)
        net = sum(r[1] for r in rows)
        base = sum(r[2] for r in rows)
        for d, nb, bb, _ in rows:
            all_days.add(d)
            cell = per_day.setdefault(d, {}).setdefault(key, {"net_bps": 0.0, "baseline_bps": 0.0, "trades": 0})
            cell["net_bps"] += nb
            cell["baseline_bps"] += bb
            cell["trades"] += 1
        bots.append({"key": key, "name": name, "trades": n, "net_bps_sum": round(net, 3),
                     "net_bps_avg": round(net / n, 3) if n else None,
                     "gross_bps_avg": round(sum(r[3] for r in rows) / n, 3) if n else None,
                     "baseline_bps_sum": round(base, 3), "edge_vs_coin_flip_bps": round(net - base, 3),
                     "win_rate": round(sum(1 for r in rows if r[1] > 0) / n, 4) if n else None,
                     "days_with_trades": len({r[0] for r in rows}),
                     "first_date": min((r[0] for r in rows), default=None),
                     "last_date": max((r[0] for r in rows), default=None),
                     "heartbeat": _heartbeat(ml_dir / hb if hb else None)})
    ordered = sorted(all_days)
    cum: Dict[str, List[List[Any]]] = {b["key"]: [] for b in bots}
    run = {b["key"]: 0.0 for b in bots}
    for d in ordered:
        for b in bots:
            c = per_day.get(d, {}).get(b["key"])
            if c:
                run[b["key"]] += c["net_bps"]
            cum[b["key"]].append([d, round(run[b["key"]], 3)])
    table = [{"date": d, **{k: {kk: round(vv, 3) if isinstance(vv, float) else vv for kk, vv in v.items()}
                             for k, v in per_day.get(d, {}).items()}} for d in reversed(ordered[-days:])]
    return {"bots": bots, "days": table, "cumulative": cum, "simulated": True, "broker_orders": False,
            "note": "Sizing differs between bots: compare each bot with its own coin-flip baseline and its net per trade."}
