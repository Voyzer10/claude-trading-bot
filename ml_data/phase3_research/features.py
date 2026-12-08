"""Decision-time research features computed ONLY from the scanner_v6 input window of each candidate.

``compute_features(window, cand)`` is a pure function of the window bars (oldest .. decision bar) and the candidate
record (side, proposed levels, sweep levels, active pools). Undefined values are NaN (UNAVAILABLE); nothing is filled,
interpolated or synthesised. ``build_windows`` reconstructs each window from the Phase 1 canonical bars and accepts it
only when its row count and ``rows_sha256`` equal the scanner's recorded input snapshot.
"""
from __future__ import annotations

import bisect
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from . import spec as S

NY = ZoneInfo("America/New_York")
NAN = float("nan")


@dataclass(frozen=True)
class WBar:
    start: datetime
    end: datetime
    o: float
    h: float
    l: float  # noqa: E741
    c: float
    v: float
    trading_date: date

    @property
    def slot(self) -> int:
        """5-minute slot index from 09:30 ET of the bar's trading date (0 = 09:30-09:35)."""
        et = self.start.astimezone(NY)
        return (et.hour * 60 + et.minute - 570) // 5


def _true_ranges(w: Sequence[WBar]) -> List[float]:
    tr = []
    for i, b in enumerate(w):
        if i > 0 and w[i - 1].trading_date == b.trading_date:
            p = w[i - 1].c
            tr.append(max(b.h, p) - min(b.l, p))
        else:
            tr.append(b.h - b.l)
    return tr


def _atr_at(tr: Sequence[float], j: int, n: int = S.ATR_N) -> float:
    if j + 1 < n:
        return NAN
    return sum(tr[j - n + 1:j + 1]) / n


def _div(a: float, b: float) -> float:
    return a / b if (b != 0 and not math.isnan(a) and not math.isnan(b)) else NAN


def _buckets(w: Sequence[WBar], slots_per: int, session_slots: int = S.SESSION_BARS) -> List[float]:
    """Closes of COMPLETE higher-timeframe buckets (anchored at 09:30 ET), chronological. All bars in W ended at or
    before decision_ts, so a bucket whose expected slots are all present in W is complete at decision time."""
    by: Dict[Tuple[date, int], Dict[int, WBar]] = defaultdict(dict)
    for b in w:
        by[(b.trading_date, b.slot // slots_per)][b.slot] = b
    out = []
    for (d, q) in sorted(by):
        lo = q * slots_per
        hi = min(lo + slots_per, session_slots)
        expected = range(lo, hi)
        got = by[(d, q)]
        if all(s in got for s in expected):
            out.append(got[hi - 1].c)
    return out


def compute_features(w: Sequence[WBar], cand: Mapping[str, Any]) -> Dict[str, float]:
    n = len(w)
    k = n - 1
    s = 1.0 if cand["side"] == "long" else -1.0
    E, SL, TP = float(cand["proposed_entry"]), float(cand["stop_loss"]), float(cand["take_profit"])
    fs = cand["feature_snapshot"]
    sw_hi, sw_lo = float(fs["sweep_high"]), float(fs["sweep_low"])
    tr = _true_ranges(w)
    atr = _atr_at(tr, k) if n >= 15 else NAN
    ck = w[k].c
    out: Dict[str, float] = {}
    # A. regime
    out["atr14_bps"] = _div(atr, ck) * 1e4
    if n >= 64:
        series = [_atr_at(tr, j) for j in range(14, n)]
        out["atr_pct_rank_window"] = sum(1 for a in series if a <= atr) / len(series)
    else:
        out["atr_pct_rank_window"] = NAN
    out["vol_ratio_6_78"] = _div(sum(tr[-6:]) / 6, sum(tr[-78:]) / 78) if n >= 78 else NAN
    if n >= 25:
        path = sum(abs(w[i].c - w[i - 1].c) for i in range(k - 23, k + 1))
        out["efficiency_ratio_24"] = _div(abs(ck - w[k - 24].c), path)
    else:
        out["efficiency_ratio_24"] = NAN
    if n >= 78 and atr == atr:
        ys = [b.c for b in w[-78:]]
        xm = 38.5
        ym = sum(ys) / 78
        slope = sum((x - xm) * (y - ym) for x, y in enumerate(ys)) / sum((x - xm) ** 2 for x in range(78))
        out["trend_slope_atr_78_signed"] = s * _div(slope * 78, atr)
    else:
        out["trend_slope_atr_78_signed"] = NAN
    # B. completed higher-timeframe buckets
    c15 = _buckets(w, 3)
    out["htf15_ret_atr_signed"] = s * _div(c15[-1] - c15[-5], atr) if len(c15) >= 5 else NAN
    c60 = _buckets(w, 12)
    out["htf1h_ret_atr_signed"] = s * _div(c60[-1] - c60[-4], atr) if len(c60) >= 4 else NAN
    # C. structure quality
    out["displacement_atr_6"] = _div(max(abs(b.c - b.o) for b in w[-6:]), atr) if n >= 15 else NAN
    out["decision_body_frac"] = _div(abs(w[k].c - w[k].o), w[k].h - w[k].l)
    out["compression_12_atr"] = _div(max(b.h for b in w[-12:]) - min(b.l for b in w[-12:]), atr) if n >= 15 else NAN
    # D. liquidity / sweep
    out["sweep_range_atr"] = _div(sw_hi - sw_lo, atr)
    out["reclaim_atr"] = _div((ck - sw_lo) if s > 0 else (sw_hi - ck), atr)
    sess = [b for b in w if b.trading_date == w[k].trading_date]
    if len(sess) >= 2:
        hi, lo = max(b.h for b in sess), min(b.l for b in sess)
        p = _div(ck - lo, hi - lo)
        out["session_range_pos_signed"] = p if s > 0 else (1 - p if p == p else NAN)
        out["session_range_over_risk"] = _div(hi - lo, abs(E - SL))
    else:
        out["session_range_pos_signed"] = out["session_range_over_risk"] = NAN
    stop_side = [float(p["price"]) for p in cand.get("pools_snapshot_active") or []
                 if p.get("status") == "ACTIVE" and ((s > 0 and p["side"] == "SSL" and float(p["price"]) < E) or
                                                    (s < 0 and p["side"] == "BSL" and float(p["price"]) > E))]
    out["stop_side_pool_dist_atr"] = _div(min(abs(E - p) for p in stop_side), atr) if stop_side else NAN
    # E. geometry
    out["stop_atr"] = _div(abs(E - SL), atr)
    out["target_atr"] = _div(abs(TP - E), atr)
    # F. session
    orb = {b.slot: b for b in sess if 0 <= b.slot < 6}
    if len(orb) == 6 and w[k].slot >= 6:
        oh, ol = max(b.h for b in orb.values()), min(b.l for b in orb.values())
        p = _div(ck - ol, oh - ol)
        out["opening_range_pos_signed"] = p if s > 0 else (1 - p if p == p else NAN)
    else:
        out["opening_range_pos_signed"] = NAN
    out["intraday_ret_atr_signed"] = s * _div(ck - sess[0].o, atr) if (sess and sess[0].slot == 0) else NAN
    # G. volume (same-slot history from the PRIOR sessions inside W only)
    prior: Dict[date, Dict[int, float]] = defaultdict(dict)
    for b in w:
        if b.trading_date != w[k].trading_date:
            prior[b.trading_date][b.slot] = b.v
    same = [d[w[k].slot] for d in prior.values() if w[k].slot in d]
    med = median(same) if len(same) >= 2 else NAN
    out["rel_volume_decision_bar"] = _div(w[k].v, med)
    last6 = sess[-6:]
    if len(last6) == 6:
        slots = [b.slot for b in last6]
        sums = [sum(d[x] for x in slots) for d in prior.values() if all(x in d for x in slots)]
        out["rel_volume_6"] = _div(sum(b.v for b in last6), sum(sums) / len(sums)) if len(sums) >= 2 else NAN
    else:
        out["rel_volume_6"] = NAN
    if n >= 12:
        a, b_ = sum(b.v for b in w[-6:]), sum(b.v for b in w[-12:-6])
        out["volume_trend_log_6"] = math.log(a / b_) if (a > 0 and b_ > 0) else NAN
        tv = sum(b.v for b in w[-12:])
        out["directional_volume_12_signed"] = s * _div(sum(b.v * ((b.c > b.o) - (b.c < b.o)) for b in w[-12:]), tv)
    else:
        out["volume_trend_log_6"] = out["directional_volume_12_signed"] = NAN
    return {name: float(out[name]) for name in S.NEW_FEATURE_NAMES}


# ============================================================================================== window reconstruction
def window_from_bars(bars: Sequence[Any], starts: Sequence[datetime], cand: Mapping[str, Any]) -> List[Any]:
    s5 = cand["source_5m"]
    first = datetime.fromisoformat(s5["window_first"].split(":", 2)[2])
    dec = datetime.fromisoformat(cand["decision_bar_start_utc"])
    return list(bars[bisect.bisect_left(starts, first):bisect.bisect_right(starts, dec)])


def verify_window(bars: Sequence[Any], cand: Mapping[str, Any]) -> List[str]:
    from ..phase2.scanner_replay import rows_sha256

    probs = []
    s5 = cand["source_5m"]
    if len(bars) != s5["window_rows"]:
        probs.append(f"window rows {len(bars)} != {s5['window_rows']}")
    elif rows_sha256([b.scanner_row() for b in bars]) != cand["input_snapshot_sha256"]:
        probs.append("window rows_sha256 != input_snapshot_sha256")
    if bars and (bars[-1].end.isoformat() != cand["decision_ts_utc"] or
                 bars[-1].source_record_id != s5["decision_bar"]):
        probs.append("last window bar is not the decision bar")
    if len(bars) > S.MAX_VISIBLE_BARS or len({b.trading_date for b in bars}) > S.HISTORY_SESSIONS + 1:
        probs.append("window exceeds the 5-session scanner contract")
    return probs


def to_wbars(bars: Sequence[Any]) -> List[WBar]:
    return [WBar(b.start, b.end, float(b.open), float(b.high), float(b.low), float(b.close), float(b.volume),
                 b.trading_date) for b in bars]


def segments_for(segments: Sequence[Mapping[str, Any]], lo: datetime, hi: datetime) -> List[Mapping[str, Any]]:
    """Only the canonical segments overlapping [lo, hi] (a pure I/O reduction; window bars are re-verified by hash)."""
    out = []
    for s in segments:
        a, b = datetime.fromisoformat(s["actual_start_utc"]), datetime.fromisoformat(s["actual_end_utc"])
        if a <= hi + timedelta(days=1) and b >= lo - timedelta(days=1):
            out.append(s)
    return out
