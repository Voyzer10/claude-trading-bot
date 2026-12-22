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


def detect_all(heat: Dict[str, Any], prev_heat: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """heat.json body (+ the previous recorded session's, for HVNs) -> absorption.json body."""
    out = {}
    for lab, v in (heat or {}).items():
        mins, b = v.get("minutes") or {}, v.get("bin")
        prev = ((prev_heat or {}).get(lab) or {}).get("minutes")
        out[lab] = annotate(detect(mins, b), mins, b, lab, prev)
    return {"params": PARAMS, "paper_rules": PAPER, "contracts": out}


# --------------------------------------------------------------------------- HVN confluence + paper trades
# Frozen with the detector (21 Dec 2026, before any event was looked at). Paper simulation only: no orders.

HVN_PCT = 0.80         # high-volume node = a bin of the previous recorded session's profile >= its 80th percentile
HVN_NEAR = 2           # event level within 2 bins of an HVN -> "at HVN"
STOP_BINS = 3          # stop 3 bins beyond the absorption level
RR = 2.0               # target = 2x the entry-to-stop distance
MAX_HOLD = 30          # minutes; also flat by 15:20
FLAT = "15:20"

PAPER = {"hvn": [HVN_PCT, HVN_NEAR], "stop_bins": STOP_BINS, "rr": RR, "max_hold": MAX_HOLD, "flat": FLAT}
LOT = {"NIFTY": 65, "BANKNIFTY": 30}


def round_trip_cost(sym: str, price: float) -> float:
    """Today's NSE index-futures round trip as a fraction of notional (same model as ml_shadow.india_orb)."""
    notional = price * LOT[sym]
    brok = 40.0 / notional
    fees = 2 * 0.0000173 + 2 * 1e-6
    return 0.0005 + 0.00002 + brok + fees + 0.18 * (brok + fees) + 2 * 0.00005


def profile(minutes: Dict[str, Dict[str, Any]]) -> Dict[float, float]:
    out: Dict[float, float] = {}
    for c in minutes.values():
        for side in ("buy", "sell"):
            for k, v in (c.get(side) or {}).items():
                out[float(k)] = out.get(float(k), 0.0) + v
    return out


def hvns(prof: Dict[float, float]) -> List[float]:
    if not prof:
        return []
    vals = sorted(prof.values())
    cut = vals[min(len(vals) - 1, int(HVN_PCT * len(vals)))]
    return sorted(p for p, v in prof.items() if v >= cut)


def _range(c: Dict[str, Any]):
    pr = _prints(c)
    ltp = c.get("ltp")
    if ltp:
        pr.append(float(ltp))
    return (min(pr), max(pr)) if pr else (None, None)


def paper(e: Dict[str, Any], minutes: Dict[str, Dict[str, Any]], b: float, sym: str) -> Optional[Dict[str, Any]]:
    """Fade the aggression at the confirmation minute's last price; stop 3 bins beyond the level, target 2R, out
    after 30 minutes or at 15:20. A minute that reaches both stop and target counts as the stop. None while open."""
    entry = e.get("ltp_confirmed")
    if not entry or e["confirmed"] >= FLAT:
        return {"status": "skipped", "reason": "no price or too late"}
    short = e["kind"] == "sell_absorption"
    stop = e["level"] + STOP_BINS * b if short else e["level"] - STOP_BINS * b
    risk = (stop - entry) if short else (entry - stop)
    if risk <= 0:
        return {"status": "skipped", "reason": "price already beyond the stop"}
    target = entry - RR * risk if short else entry + RR * risk
    t0 = _mins(e["confirmed"])
    exit_px, why, at = None, None, None
    for m in sorted(k for k in minutes if k > e["confirmed"]):
        lo, hi = _range(minutes[m])
        if lo is None:
            continue
        if (hi >= stop) if short else (lo <= stop):
            exit_px, why, at = stop, "stop", m
        elif (lo <= target) if short else (hi >= target):
            exit_px, why, at = target, "target", m
        elif _mins(m) - t0 >= MAX_HOLD or m >= FLAT:
            exit_px, why, at = minutes[m].get("ltp") or (lo + hi) / 2, "time", m
        if why:
            break
    if why is None:
        return None
    gross = (entry - exit_px) / entry if short else (exit_px - entry) / entry
    cost = round_trip_cost(sym, entry)
    return {"status": "closed", "side": "short" if short else "long", "entry": entry, "stop": round(stop, 2),
            "target": round(target, 2), "exit": round(exit_px, 2), "exit_reason": why, "exit_minute": at,
            "gross_bps": round(gross * 1e4, 2), "cost_bps": round(cost * 1e4, 2),
            "net_bps": round((gross - cost) * 1e4, 2)}


def annotate(events: List[Dict[str, Any]], minutes: Dict[str, Dict[str, Any]], b: Optional[float], label: str,
             prev_minutes: Optional[Dict[str, Dict[str, Any]]]) -> List[Dict[str, Any]]:
    sym = "BANKNIFTY" if label.split(":")[-1].startswith("BANKNIFTY") else "NIFTY"
    nodes = hvns(profile(prev_minutes)) if prev_minutes else []
    for e in events:
        e["hvn"] = (any(abs(e["level"] - n) <= HVN_NEAR * b for n in nodes) if nodes else None) if b else None
        e["paper"] = paper(e, minutes, b, sym) if b else None
    return events
