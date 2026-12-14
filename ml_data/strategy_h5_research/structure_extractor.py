"""Layer A (`h5-structure-extractor-1.0.0`): causal H5 CONTINUATION BOS extraction.

Reuses `scanner_v6` strictly read-only with the baseline approved swing config
`SwingConfig(left=2, right=2, equal_levels="unresolved")`, and follows the Phase 2
D4 windowing rule (`history_sessions=4`, split-ex-date reset, warmup discard for `j < n_warm`).

Layer A produces pure bar-level structural state (`is_session_first_present_bar` only,
zero `SessionBook` dependency per HQ-22B E2) and exposes a `ContinuationBOSStream` /
`detect_continuation_bos` pair directly testable by `scanner_v6.engine.no_lookahead_violations`
and `scanner_v6.engine.replay_audit`.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from scanner_v6.data.candle_models import Candle, CandleSeries
from scanner_v6.models import BOSEvent, Direction, Event
from scanner_v6.structure.choch import (
    CHoCHBreak,
    CONTINUATION,
    ComplexStructureBreak,
    State,
    StructureStream,
)
from scanner_v6.structure.swings import SwingConfig

from ..phase2.bars import Bar, date_index
from ..phase2.scanner_replay import window_start_index
from . import (
    DEVELOPMENT_CUTOFF_UTC,
    EXTRACTOR_ID_VERSION,
    EXTRACTOR_VERSION,
    HISTORY_SESSIONS,
    MIN_ROWS_FOR_SCAN,
    HoldoutBoundaryViolation,
)

H5_SWING_CONFIG = SwingConfig(left=2, right=2, equal_levels="unresolved")


def _sha256_json(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def make_event_id(
    *,
    instrument_id: str,
    decision_ts_utc: datetime,
    bos_id: str,
    broken_swing_id: Optional[str],
    direction: str,
) -> str:
    payload = {
        "version": EXTRACTOR_ID_VERSION,
        "extractor": EXTRACTOR_VERSION,
        "instrument_id": instrument_id,
        "decision_ts_utc": decision_ts_utc.isoformat(),
        "bos_id": bos_id,
        "broken_swing_id": broken_swing_id,
        "direction": direction,
    }
    return _sha256_json(payload)[:32]


def _row_line_bytes(row: tuple) -> bytes:
    return ("%s|%r|%r|%r|%r|%r\n" % (row[0].isoformat(), row[1], row[2], row[3], row[4], row[5])).encode("utf-8")


@dataclass(frozen=True, slots=True)
class H5StructureEvent:
    """Single causal CONTINUATION BOS structure observation produced by Layer A."""

    event_id: str
    extractor_version: str
    symbol: str
    instrument_id: str
    exchange: str
    trading_date: date
    decision_bar_start_utc: datetime
    decision_ts_utc: datetime
    direction: str                  # "BULLISH" | "BEARISH"
    side: str                       # "long" | "short"
    bos_id: str
    bos_role: str                   # Always "CONTINUATION"
    broken_swing_id: Optional[str]
    broken_swing_price: float
    pre_state: str                  # "BULLISH" | "BEARISH"
    post_state: str
    same_bar_choch: bool
    same_bar_opposite_bos: bool
    protected_swing_id: Optional[str]
    protected_price: Optional[float]
    protected_source: str           # "PB_ORIGIN" | "SR2_FALLBACK" | "NONE"
    is_session_first_present_bar: bool
    below_min_scan_rows: bool
    window_start_date: date
    window_rows: int
    window_sessions: int
    split_reset: bool
    n_warm: int
    bar_index_in_window: int
    bar_index_in_day: int
    decision_bar_source_record_id: str
    window_first_source_record_id: str
    input_snapshot_sha256: str

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["trading_date"] = self.trading_date.isoformat()
        d["window_start_date"] = self.window_start_date.isoformat()
        d["decision_bar_start_utc"] = self.decision_bar_start_utc.isoformat()
        d["decision_ts_utc"] = self.decision_ts_utc.isoformat()
        return d


class ContinuationBOSStream:
    """Streaming detector emitting only H5 CONTINUATION BOSEvents for `replay_audit` parity tests.

    Wraps `scanner_v6.structure.choch.StructureStream` cleanly with D5 signal-time semantics.
    """

    def __init__(self, config: Optional[SwingConfig] = None) -> None:
        self.config = config or H5_SWING_CONFIG
        self.structure = StructureStream(self.config)
        self._seen_bos = 0
        self.last_step_events: List[Event] = []
        self.last_step_bos: List[BOSEvent] = []
        self.last_pre_state: State = State.UNKNOWN

    def on_candle(self, candle: Candle) -> List[BOSEvent]:
        self.last_pre_state = self.structure.state
        self.last_step_events = self.structure.on_candle(candle)
        step_bos = self.structure.bos_events[self._seen_bos:]
        self._seen_bos = len(self.structure.bos_events)
        self.last_step_bos = step_bos
        if self.last_pre_state not in (State.BULLISH, State.BEARISH):
            return []
        return [b for b in step_bos if self.structure.bos_roles.get(b.id) == CONTINUATION]


def detect_continuation_bos(series: CandleSeries, config: Optional[SwingConfig] = None) -> List[BOSEvent]:
    """Batch detector counterpart for `ContinuationBOSStream` (verified via `replay_audit`)."""
    stream = ContinuationBOSStream(config)
    out: List[BOSEvent] = []
    for c in series:
        out.extend(stream.on_candle(c))
    return out


def _protected_state_at_close(
    st: StructureStream,
    pre_state: State,
    direction: Direction,
) -> Tuple[Optional[str], Optional[float], str]:
    """Read signal-time protected level & source (PB_ORIGIN | SR2_FALLBACK | NONE) matching timeline[-1]."""
    if st.state is not pre_state:
        return None, None, "NONE"
    pb = st.tracker.protected(direction, st.min_bos_index[direction], st.consumed)
    if pb is not None:
        return pb.id, pb.price, "PB_ORIGIN"
    if st.fallback is not None and st.fallback[0] is direction and st.fallback[1].id not in st.consumed:
        fb = st.fallback[1]
        return fb.id, fb.price, "SR2_FALLBACK"
    return None, None, "NONE"


def extract_structure_events(
    symbol: str,
    bars: Sequence[Bar],
    *,
    split_dates: Sequence[date],
    history_sessions: int = HISTORY_SESSIONS,
    min_rows_for_scan: int = MIN_ROWS_FOR_SCAN,
    allow_holdout: bool = False,
    compute_snapshot_sha256: bool = True,
) -> Tuple[List[H5StructureEvent], Dict[str, int]]:
    """Run causal Layer A CONTINUATION BOS extraction across one symbol's REGULAR bars.

    Enforces:
    - Holdout boundary guard (`bar.end <= 2026-01-01T00:00:00Z` unless explicitly disabled in synthetic tests)
    - D4 split-reset 5-session windows (`history_sessions=4` + target session)
    - Warmup discard (`j < n_warm`: `StructureStream` advances, zero events emitted)
    - Single decision pass per bar (`PT-10A` zero boundary duplication)
    """
    if not bars:
        return [], {
            "trading_dates": 0,
            "split_reset_days": 0,
            "decision_bars": 0,
            "continuation_events": 0,
            "below_min_scan_rows_events": 0,
        }

    if not allow_holdout:
        for b in bars:
            if b.end >= DEVELOPMENT_CUTOFF_UTC or b.trading_date >= date(2026, 1, 1):
                raise HoldoutBoundaryViolation(
                    f"{symbol}: bar ending {b.end.isoformat()} crosses into sealed 2026+ partition"
                )

    dates, rng = date_index(bars)
    float_rows = [b.scanner_row() for b in bars]
    seen_event_ids = set()
    events: List[H5StructureEvent] = []
    stats = {
        "trading_dates": len(dates),
        "split_reset_days": 0,
        "decision_bars": 0,
        "continuation_events": 0,
        "below_min_scan_rows_events": 0,
    }

    for di, d in enumerate(dates):
        ws, reset = window_start_index(dates, di, history_sessions, split_dates)
        stats["split_reset_days"] += int(reset)
        lo, hi = rng[dates[ws]][0], rng[d][1]
        day_lo = rng[d][0]
        window = bars[lo:hi]
        win_rows = float_rows[lo:hi]
        n_warm = day_lo - lo

        c_stream = ContinuationBOSStream(H5_SWING_CONFIG)
        running_sha = hashlib.sha256() if compute_snapshot_sha256 else None

        for j, b in enumerate(window):
            row = win_rows[j]
            if running_sha is not None:
                running_sha.update(_row_line_bytes(row))
            candle = Candle(j, row[0], row[1], row[2], row[3], row[4], row[5])
            cont_bos = c_stream.on_candle(candle)

            if j < n_warm:
                # Warmup sessions are strictly consumed for causal state, zero emissions allowed (PT-10A).
                continue

            stats["decision_bars"] += 1
            if not cont_bos:
                continue

            st = c_stream.structure
            pre_state = c_stream.last_pre_state
            step_ev = c_stream.last_step_events
            step_bos = c_stream.last_step_bos
            same_choch = any(isinstance(e, (CHoCHBreak, ComplexStructureBreak)) for e in step_ev)
            prefix = j + 1
            below_min = prefix < min_rows_for_scan
            snap_sha = running_sha.hexdigest() if running_sha is not None else ""
            is_first_present = (j == 0) or (b.trading_date != window[j - 1].trading_date)

            for bos in cont_bos:
                dir_str = "BULLISH" if bos.direction is Direction.BULLISH else "BEARISH"
                side_str = "long" if bos.direction is Direction.BULLISH else "short"
                same_opp = any(other.direction is not bos.direction for other in step_bos)
                prot_id, prot_px, prot_src = _protected_state_at_close(st, pre_state, bos.direction)
                eid = make_event_id(
                    instrument_id=b.instrument_id,
                    decision_ts_utc=b.end,
                    bos_id=bos.id,
                    broken_swing_id=bos.broken_swing_id,
                    direction=dir_str,
                )
                if eid in seen_event_ids:
                    raise RuntimeError(f"duplicate H5 structure event_id {eid} ({symbol} {b.end.isoformat()})")
                seen_event_ids.add(eid)
                stats["continuation_events"] += 1
                if below_min:
                    stats["below_min_scan_rows_events"] += 1

                events.append(
                    H5StructureEvent(
                        event_id=eid,
                        extractor_version=EXTRACTOR_VERSION,
                        symbol=symbol,
                        instrument_id=b.instrument_id,
                        exchange=b.exchange,
                        trading_date=d,
                        decision_bar_start_utc=b.start,
                        decision_ts_utc=b.end,
                        direction=dir_str,
                        side=side_str,
                        bos_id=bos.id,
                        bos_role=CONTINUATION,
                        broken_swing_id=bos.broken_swing_id,
                        broken_swing_price=bos.level,
                        pre_state=pre_state.value,
                        post_state=st.state.value,
                        same_bar_choch=same_choch,
                        same_bar_opposite_bos=same_opp,
                        protected_swing_id=prot_id,
                        protected_price=prot_px,
                        protected_source=prot_src,
                        is_session_first_present_bar=is_first_present,
                        below_min_scan_rows=below_min,
                        window_start_date=dates[ws],
                        window_rows=prefix,
                        window_sessions=di - ws + 1,
                        split_reset=reset,
                        n_warm=n_warm,
                        bar_index_in_window=j,
                        bar_index_in_day=j - n_warm,
                        decision_bar_source_record_id=b.source_record_id,
                        window_first_source_record_id=window[0].source_record_id,
                        input_snapshot_sha256=snap_sha,
                    )
                )

    return events, stats
