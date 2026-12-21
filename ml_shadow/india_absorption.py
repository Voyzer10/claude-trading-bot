"""Absorption detector for the NIFTY / BANKNIFTY futures order-book heatmap (data only, no trading).

Absorption = one side trades aggressively, heavy volume prints, but price does not get through the level and the
resting orders on the other side stay. Buyers absorbed at a high -> ``sell_absorption`` (bearish read); sellers
absorbed at a low -> ``buy_absorption`` (bullish read).

Works on the per-minute heatmap cells written by trader-india-ticks (``heat.json``): per price bin, average resting
bid / ask quantity (Kite 5-level depth) and traded buy / sell volume (tick rule). Pure Python. The parameters below
are frozen for the pre-registered test in docs/research/india_absorption_v1.md: do not tune them on recorded data.
"""
from __future__ import annotations

from statistics import median
from typing import Any, Dict, List, Optional

VERSION = "india-absorption-v1-1.0.0"
FIRST, LAST = "09:16", "15:20"
BASE_MIN = 30          # baseline = median minute volume of the previous 30 minutes
BASE_NEED = 10         # ... at least 10 of them
VOL_X = 2.0            # aggression: minute volume >= 2x baseline
SHARE = 0.60           # ... and >= 60% of it on one side
HOLD = 3               # the next 3 minutes may not trade more than 1 bin beyond the level
WALL_BINS = 2          # opposite resting depth in [level, level +- 2 bins] ...
WALL_KEEP = 0.70       # ... averages >= 70% of what it was in the aggression minute
DEDUP_MIN, DEDUP_BINS = 10, 2

PARAMS = {"v": VERSION, "base": [BASE_MIN, BASE_NEED], "vol_x": VOL_X, "share": SHARE, "hold": HOLD,
          "wall": [WALL_BINS, WALL_KEEP], "dedup": [DEDUP_MIN, DEDUP_BINS], "window": [FIRST, LAST]}


def _prints(c: Dict[str, Any]) -> List[float]:
    return [float(k) for side in ("buy", "sell") for k, v in (c.get(side) or {}).items() if v]


def _depth(c: Dict[str, Any], side: str, lo: float, hi: float) -> float:
    return sum(v for k, v in (c.get(side) or {}).items() if lo - 1e-9 <= float(k) <= hi + 1e-9)


def _mins(m: str) -> int:
    return int(m[:2]) * 60 + int(m[3:])


def detect(minutes: Dict[str, Dict[str, Any]], b: Optional[float]) -> List[Dict[str, Any]]:
    """Absorption events of one contract-day, in time order. An event at minute m is confirmed HOLD minutes later."""
    if not b or not minutes:
        return []
    ms = sorted(minutes)
    tot = [sum((minutes[m].get("buy") or {}).values()) + sum((minutes[m].get("sell") or {}).values()) for m in ms]
    out: List[Dict[str, Any]] = []
    for i, m in enumerate(ms):
        if not (FIRST <= m <= LAST) or i + HOLD >= len(ms):
            continue
        if _mins(ms[i + HOLD]) - _mins(m) != HOLD:          # need HOLD consecutive minutes after it
            continue
        hist = [tot[j] for j in range(max(0, i - BASE_MIN), i) if _mins(m) - _mins(ms[j]) <= BASE_MIN]
        if len(hist) < BASE_NEED:
            continue
        base = median(hist)
        c = minutes[m]
        if base <= 0 or tot[i] < VOL_X * base:
            continue
        buy = sum((c.get("buy") or {}).values())
        pr = _prints(c)
        if not pr:
            continue
        after = [minutes[ms[i + k]] for k in range(1, HOLD + 1)]
        for kind, share, level, wall_side, lo, hi, beyond in (
            ("sell_absorption", buy / tot[i], max(pr), "ask", 0.0, WALL_BINS * b, lambda p, L: p > L + b),
            ("buy_absorption", 1 - buy / tot[i], min(pr), "bid", -WALL_BINS * b, 0.0, lambda p, L: p < L - b),
        ):
            if share < SHARE:
                continue
            if any(beyond(p, level) for a in after for p in _prints(a)):
                continue
            w0 = _depth(c, wall_side, level + lo, level + hi)
            if w0 <= 0:
                continue
            w1 = sum(_depth(a, wall_side, level + lo, level + hi) for a in after) / HOLD
            if w1 < WALL_KEEP * w0:
                continue
            if any(e["kind"] == kind and _mins(m) - _mins(e["minute"]) <= DEDUP_MIN
                   and abs(e["level"] - level) <= DEDUP_BINS * b for e in out):
                continue
            conf = ms[i + HOLD]
            out.append({"minute": m, "confirmed": conf, "kind": kind, "level": round(level, 2),
                        "volume": tot[i], "vol_x": round(tot[i] / base, 2), "share": round(share, 3),
                        "wall_before": round(w0), "wall_after": round(w1),
                        "ltp_confirmed": minutes[conf].get("ltp")})
    return out


def detect_all(heat: Dict[str, Any]) -> Dict[str, Any]:
    """heat.json body -> absorption.json body ({contract: {events}, params})."""
    return {"params": PARAMS, "contracts": {lab: detect(v.get("minutes") or {}, v.get("bin"))
                                            for lab, v in (heat or {}).items()}}
