"""Layer B (`h5-candidate-schema-1.2.0`): strictly PRE-TICK structural gating and provenance.

Enforces all Gate 1 and HQ-07 Option D boundaries:
- Strictly pre-tick (`tick = None`, `initial_stop_price = None`, `stop_loss = None`, zero `to_grid`,
  zero `$0.01`/`$1.05` rule, zero `SIGNAL_CLOSE_BEYOND_PROTECTED_STOP` rounded stop check, zero outcomes).
- Computes Layer B calendar open check via verified `SessionBook` (`require_verified=True`) per HQ-22B E2,
  enforcing `HQ-15` (`is_calendar_open_bar or is_session_first_present_bar -> EXCLUDED: FIRST_BAR_OF_SESSION`).
- Computes session-aware `ATR14_pre` and directional body displacement ratio (`PT-08`).
- Enforces `RTX < 2020-04-03` CA cutoff (`CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03`),
  `UNSUPPORTED_CA_PERIOD`, `SAME_BAR_CHOCH_OR_OPPOSITE_BOS`, `NO_VALID_PROTECTED_SWING` (`PT-06`),
  missing-bar quality classification (`quality_restrictions.classify_input_window`), and
  diagnostic-only `htf1h_alignment_status` / `htf1h_alignment_value` (`HQ-16`).
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from ..phase2 import quality_restrictions as QR
from ..phase2.bars import Bar, FIVE_MIN, GapIndex, SessionBook, date_index
from ..phase2.scanner_replay import window_start_index
from . import (
    CANDIDATE_SCHEMA_VERSION,
    DEFAULT_RTX_CUTOFF_DATE,
    DEVELOPMENT_CUTOFF_UTC,
    EXTRACTOR_ID_VERSION,
    HISTORY_SESSIONS,
    MIN_ROWS_FOR_SCAN,
    PRE_TICK_BOUNDARY_STATUS,
    HoldoutBoundaryViolation,
    assert_pre_tick_only,
)
from .structure_extractor import H5StructureEvent, extract_structure_events

NY = ZoneInfo("America/New_York")
DX_ATR_N = 14
DX_MIN_RATIO = Decimal("1")
HTF_SLOTS = 12
SESSION_SLOTS = 78

STATUS_PRE_TICK_ELIGIBLE = "PRE_TICK_ELIGIBLE"
STATUS_EXCLUDED = "EXCLUDED"

EXCLUSION_BELOW_MIN_SCAN_ROWS = "BELOW_MIN_SCAN_ROWS"
EXCLUSION_RTX_PRE_CUTOFF = "CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03"
EXCLUSION_UNSUPPORTED_CA = "UNSUPPORTED_CA_PERIOD"
EXCLUSION_SAME_BAR_CONFLICT = "SAME_BAR_CHOCH_OR_OPPOSITE_BOS"
EXCLUSION_FIRST_BAR = "FIRST_BAR_OF_SESSION"
EXCLUSION_ATR_UNAVAILABLE = "DISPLACEMENT_ATR_UNAVAILABLE"
EXCLUSION_DISPLACEMENT = "DISPLACEMENT_BELOW_THRESHOLD"
EXCLUSION_NO_PROTECTED_SWING = "NO_VALID_PROTECTED_SWING"


def _sha256_json(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def make_candidate_id(
    *,
    instrument_id: str,
    decision_ts_utc: datetime,
    bos_id: str,
    direction: str,
) -> str:
    """HQ-22A Option B: deterministic candidate_id using `version="1.0.0"` independent of schema metadata."""
    payload = {
        "version": EXTRACTOR_ID_VERSION,
        "instrument_id": instrument_id,
        "decision_ts_utc": decision_ts_utc.isoformat(),
        "bos_id": bos_id,
        "direction": direction,
    }
    return _sha256_json(payload)[:32]


def resolve_min_clean_window_start_date(
    symbol: str,
    explicit_cutoff: Optional[date] = None,
) -> Optional[date]:
    """Enforce verified CA cutoff (`RTX < 2020-04-03`) inside Gate 1 Layer B without editing phase2/bars.py."""
    if explicit_cutoff is not None:
        return explicit_cutoff
    if symbol.upper() == "RTX":
        return DEFAULT_RTX_CUTOFF_DATE
    return None


def session_aware_atr14_pre(
    window: Sequence[Bar],
    decision_idx: int,
) -> Tuple[Optional[Decimal], Optional[Decimal]]:
    """Compute causal session-aware `ATR14_pre` and directional body displacement ratio (`PT-08`).

    Uses strictly bars `[decision_idx - 14 .. decision_idx - 1]` for ATR and `window[decision_idx]`
    for the directional body `(close - open) * side_sign`. Zero look-ahead (`> decision_idx` unread).
    Returns `(atr14_pre, signed_displacement_ratio)`.
    """
    if decision_idx < DX_ATR_N:
        return None, None

    trs: List[Decimal] = []
    for i in range(decision_idx - DX_ATR_N, decision_idx):
        b = window[i]
        if i > 0 and window[i - 1].trading_date == b.trading_date:
            prev_c = window[i - 1].close
            hi = b.high if b.high >= prev_c else prev_c
            lo = b.low if b.low <= prev_c else prev_c
            trs.append(hi - lo)
        else:
            trs.append(b.high - b.low)

    atr = sum(trs, Decimal("0")) / Decimal(DX_ATR_N)
    if atr <= Decimal("0"):
        return atr, None
    return atr, None


def compute_displacement(
    window: Sequence[Bar],
    decision_idx: int,
    side: str,
) -> Tuple[Optional[Decimal], Optional[Decimal], Optional[Decimal]]:
    """Return `(atr14_pre, signed_body, displacement_ratio)` strictly using `window[:decision_idx + 1]`."""
    atr, _ = session_aware_atr14_pre(window, decision_idx)
    if atr is None:
        return None, None, None
    b = window[decision_idx]
    signed_body = (b.close - b.open) if side == "long" else (b.open - b.close)
    if atr <= Decimal("0"):
        return atr, signed_body, None
    return atr, signed_body, signed_body / atr


def compute_htf1h_diagnostic(
    window: Sequence[Bar],
    decision_idx: int,
    side: str,
) -> Tuple[str, Optional[float], int]:
    """Diagnostic-only 1h alignment matching `phase4_strategy_research.gates.gate_htf` (`HQ-16`).

    Consumes ONLY `window[:decision_idx + 1]` and complete 1h buckets (09:30 NY-anchored).
    Never used for gating, filtering, or stop adjustments.
    """
    by_bucket: Dict[Tuple[date, int], Dict[int, Bar]] = {}
    for b in window[: decision_idx + 1]:
        et = b.start.astimezone(NY)
        k = (et.hour * 60 + et.minute - 570) // 5
        by_bucket.setdefault((b.trading_date, k // HTF_SLOTS), {})[k] = b

    closes: List[float] = []
    for d_key, q in sorted(by_bucket):
        lo = q * HTF_SLOTS
        hi = min(lo + HTF_SLOTS, SESSION_SLOTS)
        got = by_bucket[(d_key, q)]
        if all(slot_idx in got for slot_idx in range(lo, hi)):
            closes.append(float(got[hi - 1].close))

    if len(closes) < 4:
        return "GATE_UNAVAILABLE", None, len(closes)
    sign = 1.0 if side == "long" else -1.0
    val = sign * (closes[-1] - closes[-4])
    return ("PASS" if val > 0 else "GATE_REJECTED"), val, len(closes)


@dataclass(frozen=True, slots=True)
class H5PreTickCandidate:
    """Strictly pre-tick Layer B H5 structural candidate record (`h5-candidate-schema-1.2.0`)."""

    candidate_id: str
    event_id: str
    extractor_version: str
    candidate_schema_version: str
    pre_tick_boundary_status: str
    symbol: str
    instrument_id: str
    exchange: str
    trading_date: date
    decision_bar_start_utc: datetime
    decision_ts_utc: datetime
    direction: str
    side: str
    bos_id: str
    broken_swing_id: Optional[str]
    pre_state: str
    post_state: str
    protected_swing_id: Optional[str]
    protected_source: str
    proposed_entry: str                    # Exact unrounded Decimal bar[k].close
    raw_protected_price: Optional[str]     # Exact unrounded Decimal protected_price (pre-tick, pre-buffer)
    raw_protected_distance: Optional[str]  # Diagnostic unrounded abs(proposed_entry - raw_protected_price)
    raw_close_exact_equal_protected: bool
    initial_stop_price: None               # Explicitly None under unresolved HQ-07 Option D
    stop_loss: None                        # Explicitly None under unresolved HQ-07 Option D
    take_profit: None                      # Explicitly None (no exits/outcomes in Gate 1)
    actual_entry_price: None               # Explicitly None (entry-time, Gate 2+)
    r_initial_per_share: None              # Explicitly None (entry-time, Gate 2+)
    tick_policy_status: str
    is_calendar_open_bar: bool
    is_session_first_present_bar: bool
    is_first_bar_of_session: bool
    at_or_after_calendar_flat_cutoff: bool
    below_min_scan_rows: bool
    atr14_pre: Optional[str]
    displacement_ratio: Optional[str]
    htf1h_alignment_status: str            # Diagnostic only (HQ-16)
    htf1h_alignment_value: Optional[float] # Diagnostic only (HQ-16)
    htf1h_complete_hours: int
    quality_restriction_state: str
    input_window_missing_bars: Dict[str, int]
    unsupported_ca_in_window: Tuple[str, ...]
    window_start_date: date
    window_rows: int
    window_sessions: int
    split_reset: bool
    candidate_status: str                  # "PRE_TICK_ELIGIBLE" | "EXCLUDED"
    exclusion_reason: Optional[str]
    partition: str                         # "DEVELOPMENT"

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["trading_date"] = self.trading_date.isoformat()
        d["window_start_date"] = self.window_start_date.isoformat()
        d["decision_bar_start_utc"] = self.decision_bar_start_utc.isoformat()
        d["decision_ts_utc"] = self.decision_ts_utc.isoformat()
        d["unsupported_ca_in_window"] = list(self.unsupported_ca_in_window)
        return d


def _window_missing_counts(
    *,
    window_dates: Sequence[date],
    decision_date: date,
    decision_bar_start: datetime,
    missing_by_date: Mapping[date, Sequence[datetime]],
    gaps: GapIndex,
) -> Dict[str, int]:
    in_win: List[datetime] = []
    for dd in window_dates:
        if dd < decision_date:
            in_win.extend(missing_by_date.get(dd, ()))
        elif dd == decision_date:
            in_win.extend(m for m in missing_by_date.get(dd, ()) if m < decision_bar_start)
    counts: Counter = Counter()
    for m in in_win:
        for cls_name in gaps.classes_between(m, m + FIVE_MIN):
            counts[cls_name] += 1
    return dict(sorted(counts.items()))


def build_pre_tick_candidate(
    ev: H5StructureEvent,
    *,
    window_upto_k: Sequence[Bar],
    session_bounds: Tuple[datetime, datetime],
    unsupported_ca_dates: Sequence[date],
    min_clean_window_start_date: Optional[date],
    window_dates: Sequence[date],
    missing_by_date: Mapping[date, Sequence[datetime]],
    gaps: GapIndex,
    allow_holdout: bool = False,
) -> H5PreTickCandidate:
    """Evaluate strictly pre-tick Layer B gates for one Layer A `H5StructureEvent`.

    Requires `window_upto_k[-1].end == ev.decision_ts_utc` (strictly causal prefix `[0..k]`).
    """
    assert_pre_tick_only()

    if not window_upto_k:
        raise ValueError("window_upto_k must be non-empty")
    decision_bar = window_upto_k[-1]
    if decision_bar.end != ev.decision_ts_utc:
        raise ValueError(
            f"causal window mismatch: window end {decision_bar.end.isoformat()} != event {ev.decision_ts_utc.isoformat()}"
        )
    if not allow_holdout and (ev.decision_ts_utc >= DEVELOPMENT_CUTOFF_UTC or ev.trading_date >= date(2026, 1, 1)):
        raise HoldoutBoundaryViolation(
            f"{ev.symbol}: candidate ts {ev.decision_ts_utc.isoformat()} crosses sealed 2026+ boundary"
        )

    session_open_utc, session_close_utc = session_bounds
    is_cal_open = decision_bar.start == session_open_utc
    is_first = is_cal_open or ev.is_session_first_present_bar
    after_flat = decision_bar.end >= (session_close_utc - FIVE_MIN)

    decision_idx = len(window_upto_k) - 1
    atr14, signed_body, disp_ratio = compute_displacement(window_upto_k, decision_idx, ev.side)
    htf_status, htf_val, htf_hours = compute_htf1h_diagnostic(window_upto_k, decision_idx, ev.side)

    eff_cutoff = resolve_min_clean_window_start_date(ev.symbol, min_clean_window_start_date)
    ca_cut = tuple(
        u.isoformat()
        for u in unsupported_ca_dates
        if ev.window_start_date < u <= ev.trading_date
    )

    miss_counts = _window_missing_counts(
        window_dates=window_dates,
        decision_date=ev.trading_date,
        decision_bar_start=ev.decision_bar_start_utc,
        missing_by_date=missing_by_date,
        gaps=gaps,
    )
    q_state, _ = QR.classify_input_window(miss_counts)

    raw_prot_dec: Optional[Decimal] = Decimal(repr(ev.protected_price)) if ev.protected_price is not None else None
    raw_dist_dec: Optional[Decimal] = abs(decision_bar.close - raw_prot_dec) if raw_prot_dec is not None else None
    exact_eq_prot = bool(raw_prot_dec is not None and decision_bar.close == raw_prot_dec)

    excl: Optional[str] = None
    if ev.below_min_scan_rows:
        excl = EXCLUSION_BELOW_MIN_SCAN_ROWS
    elif eff_cutoff is not None and ev.window_start_date < eff_cutoff:
        excl = EXCLUSION_RTX_PRE_CUTOFF
    elif ca_cut:
        excl = EXCLUSION_UNSUPPORTED_CA
    elif ev.same_bar_choch or ev.same_bar_opposite_bos or ev.post_state != ev.pre_state:
        excl = EXCLUSION_SAME_BAR_CONFLICT
    elif is_first:
        excl = EXCLUSION_FIRST_BAR
    elif atr14 is None or disp_ratio is None:
        excl = EXCLUSION_ATR_UNAVAILABLE
    elif disp_ratio < DX_MIN_RATIO:
        excl = EXCLUSION_DISPLACEMENT
    elif ev.protected_price is None or ev.protected_source == "NONE":
        excl = EXCLUSION_NO_PROTECTED_SWING

    cid = make_candidate_id(
        instrument_id=ev.instrument_id,
        decision_ts_utc=ev.decision_ts_utc,
        bos_id=ev.bos_id,
        direction=ev.direction,
    )

    return H5PreTickCandidate(
        candidate_id=cid,
        event_id=ev.event_id,
        extractor_version=ev.extractor_version,
        candidate_schema_version=CANDIDATE_SCHEMA_VERSION,
        pre_tick_boundary_status=PRE_TICK_BOUNDARY_STATUS,
        symbol=ev.symbol,
        instrument_id=ev.instrument_id,
        exchange=ev.exchange,
        trading_date=ev.trading_date,
        decision_bar_start_utc=ev.decision_bar_start_utc,
        decision_ts_utc=ev.decision_ts_utc,
        direction=ev.direction,
        side=ev.side,
        bos_id=ev.bos_id,
        broken_swing_id=ev.broken_swing_id,
        pre_state=ev.pre_state,
        post_state=ev.post_state,
        protected_swing_id=ev.protected_swing_id,
        protected_source=ev.protected_source,
        proposed_entry=str(decision_bar.close),
        raw_protected_price=str(raw_prot_dec) if raw_prot_dec is not None else None,
        raw_protected_distance=str(raw_dist_dec) if raw_dist_dec is not None else None,
        raw_close_exact_equal_protected=exact_eq_prot,
        initial_stop_price=None,
        stop_loss=None,
        take_profit=None,
        actual_entry_price=None,
        r_initial_per_share=None,
        tick_policy_status="UNRESOLVED_HQ07_OPTION_D",
        is_calendar_open_bar=is_cal_open,
        is_session_first_present_bar=ev.is_session_first_present_bar,
        is_first_bar_of_session=is_first,
        at_or_after_calendar_flat_cutoff=after_flat,
        below_min_scan_rows=ev.below_min_scan_rows,
        atr14_pre=str(atr14) if atr14 is not None else None,
        displacement_ratio=str(disp_ratio) if disp_ratio is not None else None,
        htf1h_alignment_status=htf_status,
        htf1h_alignment_value=htf_val,
        htf1h_complete_hours=htf_hours,
        quality_restriction_state=q_state,
        input_window_missing_bars=miss_counts,
        unsupported_ca_in_window=ca_cut,
        window_start_date=ev.window_start_date,
        window_rows=ev.window_rows,
        window_sessions=ev.window_sessions,
        split_reset=ev.split_reset,
        candidate_status=STATUS_PRE_TICK_ELIGIBLE if excl is None else STATUS_EXCLUDED,
        exclusion_reason=excl,
        partition="DEVELOPMENT",
    )


def build_symbol_pre_tick_candidates(
    symbol: str,
    bars: Sequence[Bar],
    *,
    split_dates: Sequence[date],
    unsupported_ca_dates: Sequence[date],
    min_clean_window_start_date: Optional[date],
    sessions: SessionBook,
    gaps: GapIndex,
    bounds_cache: Optional[Dict[Tuple[str, date], Tuple[datetime, datetime]]] = None,
    allow_holdout: bool = False,
    compute_snapshot_sha256: bool = True,
) -> Tuple[List[H5PreTickCandidate], Dict[str, Any]]:
    """Run Layer A -> Layer B pre-tick candidate extraction for one symbol in strict D4 order."""
    assert_pre_tick_only()

    events, a_stats = extract_structure_events(
        symbol,
        bars,
        split_dates=split_dates,
        history_sessions=HISTORY_SESSIONS,
        min_rows_for_scan=MIN_ROWS_FOR_SCAN,
        allow_holdout=allow_holdout,
        compute_snapshot_sha256=compute_snapshot_sha256,
    )
    if not bars:
        return [], {"layer_a": a_stats, "candidates_total": 0}

    dates, rng = date_index(bars)
    date_to_di = {d: i for i, d in enumerate(dates)}

    cache = bounds_cache if bounds_cache is not None else {}

    def _bounds(exch: str, day: date) -> Tuple[datetime, datetime]:
        key = (exch, day)
        res = cache.get(key)
        if res is None:
            res = sessions.bounds(exch, day)
            cache[key] = res
        return res

    # Compute missing starts per date strictly on bars provided (all <= 2025-12-31 unless allow_holdout).
    present: Dict[date, set] = {}
    exch_by_date: Dict[date, str] = {}
    for b in bars:
        present.setdefault(b.trading_date, set()).add(b.start)
        exch_by_date[b.trading_date] = b.exchange
    missing_by_date: Dict[date, List[datetime]] = {}
    for d in dates:
        o_utc, c_utc = _bounds(exch_by_date[d], d)
        pres = present[d]
        miss_d: List[datetime] = []
        t = o_utc
        while t < c_utc:
            if t not in pres:
                miss_d.append(t)
            t += FIVE_MIN
        missing_by_date[d] = miss_d

    candidates: List[H5PreTickCandidate] = []
    seen_cids = set()
    for ev in events:
        di = date_to_di[ev.trading_date]
        ws, _ = window_start_index(dates, di, HISTORY_SESSIONS, split_dates)
        lo = rng[dates[ws]][0]
        k_abs = lo + ev.bar_index_in_window
        window_upto_k = bars[lo : k_abs + 1]
        cand = build_pre_tick_candidate(
            ev,
            window_upto_k=window_upto_k,
            session_bounds=_bounds(ev.exchange, ev.trading_date),
            unsupported_ca_dates=unsupported_ca_dates,
            min_clean_window_start_date=min_clean_window_start_date,
            window_dates=dates[ws : di + 1],
            missing_by_date=missing_by_date,
            gaps=gaps,
            allow_holdout=allow_holdout,
        )
        if cand.candidate_id in seen_cids:
            raise RuntimeError(f"duplicate H5 candidate_id {cand.candidate_id} ({symbol})")
        seen_cids.add(cand.candidate_id)
        candidates.append(cand)

    return candidates, {"layer_a": a_stats, "candidates_total": len(candidates)}
