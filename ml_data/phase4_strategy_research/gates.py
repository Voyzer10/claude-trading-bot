"""Decision-time research conditions of the three Phase 4 variants (pure functions; frozen by the pre-registration).

Input bars are the candidate's VERIFIED scanner window: oldest .. decision bar, every bar ending at or before the
decision time. Each bar needs: start (UTC datetime), o, h, l, c, trading_date. Nothing after the decision bar exists
here, so no condition can see the entry or the outcome.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
COST_RATE_PER_FILL = 0.0002
CA_MAX_COST_R = 0.10
DX_ATR_N = 14
DX_MIN_RATIO = 1.0
HTF_SLOTS = 12
SESSION_SLOTS = 78
PASS, REJECT, UNAVAILABLE = "PASS", "GATE_REJECTED", "GATE_UNAVAILABLE"


def _side(cand: Mapping[str, Any]) -> float:
    return 1.0 if cand["side"] == "long" else -1.0


def ex_ante_cost_r(entry: float, stop: float) -> float:
    """Approved cost model with both fills at the proposed entry, in units of the planned risk."""
    return 2 * entry * COST_RATE_PER_FILL / abs(entry - stop)


def gate_ca(cand: Mapping[str, Any]) -> Dict[str, Any]:
    e, sl = float(cand["proposed_entry"]), float(cand["stop_loss"])
    if e == sl:
        return {"status": UNAVAILABLE, "value": None, "reason": "zero risk"}
    v = ex_ante_cost_r(e, sl)
    return {"status": PASS if v <= CA_MAX_COST_R else REJECT, "value": v}


def true_ranges(w: Sequence[Any]) -> List[float]:
    out = []
    for i, b in enumerate(w):
        if i and w[i - 1].trading_date == b.trading_date:
            p = w[i - 1].c
            out.append(max(b.h, p) - min(b.l, p))
        else:
            out.append(b.h - b.l)
    return out


def sweep_index(w: Sequence[Any], sweep_at: str) -> Optional[int]:
    t = datetime.fromisoformat(sweep_at)
    for i in range(len(w) - 1, -1, -1):
        if w[i].start == t:
            return i
    return None


def gate_dx(w: Sequence[Any], cand: Mapping[str, Any]) -> Dict[str, Any]:
    s = sweep_index(w, cand["feature_snapshot"]["sweep_at"])
    if s is None:
        return {"status": UNAVAILABLE, "value": None, "reason": "sweep bar not in window"}
    if s < DX_ATR_N:
        return {"status": UNAVAILABLE, "value": None, "reason": "fewer than 14 bars before the sweep bar"}
    tr = true_ranges(w)
    atr = sum(tr[s - DX_ATR_N:s]) / DX_ATR_N
    if atr <= 0:
        return {"status": UNAVAILABLE, "value": None, "reason": "atr_pre == 0"}
    sd = _side(cand)
    after = w[s + 1:]
    if not after:
        return {"status": UNAVAILABLE, "value": None, "reason": "no bar after the sweep bar"}
    ratio = max(sd * (b.c - b.o) for b in after) / atr
    return {"status": PASS if ratio >= DX_MIN_RATIO else REJECT, "value": ratio, "sweep_index": s,
            "atr_pre": atr, "bars_after_sweep": len(after)}


def slot(b: Any) -> int:
    et = b.start.astimezone(NY)
    return (et.hour * 60 + et.minute - 570) // 5


def complete_hour_closes(w: Sequence[Any]) -> List[float]:
    by: Dict[Any, Dict[int, Any]] = defaultdict(dict)
    for b in w:
        k = slot(b)
        by[(b.trading_date, k // HTF_SLOTS)][k] = b
    out = []
    for (d, q) in sorted(by):
        lo, hi = q * HTF_SLOTS, min(q * HTF_SLOTS + HTF_SLOTS, SESSION_SLOTS)
        got = by[(d, q)]
        if all(k in got for k in range(lo, hi)):
            out.append(got[hi - 1].c)
    return out


def gate_htf(w: Sequence[Any], cand: Mapping[str, Any]) -> Dict[str, Any]:
    closes = complete_hour_closes(w)
    if len(closes) < 4:
        return {"status": UNAVAILABLE, "value": None, "reason": "fewer than 4 complete 1h buckets"}
    v = _side(cand) * (closes[-1] - closes[-4])
    return {"status": PASS if v > 0 else REJECT, "value": v, "complete_hours": len(closes)}


GATES = {"P4-H6-CA": lambda w, c: gate_ca(c), "P4-H2-DX": gate_dx, "P4-H3-HTF": gate_htf}
