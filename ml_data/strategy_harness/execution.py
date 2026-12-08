"""Declared execution model HARNESS_NEXT_OPEN_STOP_TARGET_TIMEOUT_FLAT_V1 (bar-level, conservative).

The existing ``ml_data.simulator`` assumes order books, tick sizes and registry specs that a generic bar-level
research harness does not have, so it is not reused; this model is declared in every spec and report instead.

* Entry: open of the bar right after the signal bar, same session, contiguous. Signals on the first bar of a session
  may be excluded by the spec; no entry bar, a non-contiguous entry bar or an entry at/after session-flat -> EXCLUDED.
* Initial risk = |entry - stop|; a stop on the wrong side of the entry fill -> EXCLUDED. Optional adverse-gap limit
  in planned-R (planned risk = |signal close - stop|).
* Each bar from the entry bar on: stop first (gap through stop -> fill at open, STOP_GAP; touch -> fill at stop,
  STOP); then target (gap through -> open; touch -> target). Same-bar stop and target -> STOP (conservative).
* Then TIMEOUT after ``timeout_bars`` bars held (close of that bar), then SESSION_FLAT at the close of the last bar
  ending at/before min(session_flat_local, regular close).
* A missing bar while in a position or data ending before an exit -> INCOMPLETE (no outcome is imputed).
* Costs (COST_MODEL_VERSION): commission + fees + half-spread + slippage, in bps of each fill price, plus extra
  slippage on STOP/STOP_GAP exits. Fills stay at model prices: gross R excludes costs; net R = gross R - cost R.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Dict, Optional, Tuple

from ..us.config import NY_TZ
from .data import BarSeries
from .spec import StrategySpec
from .strategy import Candidate

UTC = timezone.utc
Q = Decimal("0.00000001")
BPS = Decimal(10000)


@dataclass(frozen=True)
class TradeOutcome:
    status: str                       # TRADE | EXCLUDED | INCOMPLETE
    reason: str                       # exit reason for TRADE; exclusion/incomplete reason otherwise
    symbol: str
    direction: str
    signal_bar_start_utc: datetime
    entry_bar_index: Optional[int] = None
    exit_bar_index: Optional[int] = None
    entry_utc: Optional[datetime] = None
    exit_utc: Optional[datetime] = None
    entry_price: Optional[Decimal] = None
    exit_price: Optional[Decimal] = None
    stop_price: Optional[Decimal] = None
    target_price: Optional[Decimal] = None
    initial_risk: Optional[Decimal] = None
    bars_held: int = 0
    gross_r: Optional[Decimal] = None
    net_r: Tuple[Tuple[str, Decimal], ...] = ()
    cost_r: Tuple[Tuple[str, Decimal], ...] = ()
    fold_id: Optional[str] = None

    def net(self, profile_id: str) -> Decimal:
        for k, v in self.net_r:
            if k == profile_id:
                return v
        raise KeyError(profile_id)

    def to_dict(self) -> Dict[str, object]:
        def s(v: object) -> object:
            return v.isoformat() if isinstance(v, datetime) else (str(v) if isinstance(v, Decimal) else v)
        d = {k: s(getattr(self, k)) for k in self.__dataclass_fields__ if k not in ("net_r", "cost_r")}
        d["net_r"] = {k: str(v) for k, v in self.net_r}
        d["cost_r"] = {k: str(v) for k, v in self.cost_r}
        return d


def _flat_utc(series: BarSeries, spec: StrategySpec, session_date) -> datetime:
    close = series.session_bounds(session_date)[1]
    local = datetime.combine(session_date, spec.exit.session_flat_local, tzinfo=NY_TZ).astimezone(UTC)
    return min(close, local)


def simulate_candidate(series: BarSeries, signal_index: int, cand: Candidate, spec: StrategySpec) -> TradeOutcome:
    bars = series.bars
    sig = bars[signal_index]
    base = dict(symbol=cand.symbol, direction=cand.direction, signal_bar_start_utc=cand.signal_bar_start_utc)

    def out(status: str, reason: str, **kw: object) -> TradeOutcome:
        return TradeOutcome(status=status, reason=reason, **base, **kw)  # type: ignore[arg-type]

    sd = sig.session_date
    if spec.entry.exclude_first_bar_of_session and sig.start_utc == series.session_bounds(sd)[0]:
        return out("EXCLUDED", "FIRST_BAR_OF_SESSION")
    ei = signal_index + 1
    if ei >= len(bars):
        return out("INCOMPLETE", "DATA_END_BEFORE_ENTRY")
    eb = bars[ei]
    if eb.session_date != sd:
        return out("EXCLUDED", "NO_ENTRY_BAR_IN_SESSION")
    if eb.start_utc != sig.end_utc:
        return out("INCOMPLETE", "MISSING_ENTRY_BAR")
    flat = _flat_utc(series, spec, sd)
    if eb.end_utc > flat:
        return out("EXCLUDED", "ENTRY_AT_OR_AFTER_SESSION_FLAT")
    d = Decimal(1) if cand.direction == "LONG" else Decimal(-1)
    entry, stop = eb.open, cand.stop_price
    risk = (entry - stop) * d
    if risk <= 0:
        return out("EXCLUDED", "STOP_ON_WRONG_SIDE_AT_ENTRY", entry_price=entry, stop_price=stop)
    if spec.entry.max_adverse_gap_r is not None:
        planned = abs(sig.close - stop)
        if planned <= 0:
            return out("EXCLUDED", "ZERO_PLANNED_RISK", entry_price=entry, stop_price=stop)
        if (entry - sig.close) * d / planned > spec.entry.max_adverse_gap_r:
            return out("EXCLUDED", "ADVERSE_ENTRY_GAP", entry_price=entry, stop_price=stop)
    target = None if spec.exit.target_r is None else entry + d * spec.exit.target_r * risk

    exit_px: Optional[Decimal] = None
    reason = ""
    j, prev_end, held = ei, eb.start_utc, 0
    while True:
        if j >= len(bars):
            return out("INCOMPLETE", "DATA_END_BEFORE_EXIT", entry_bar_index=ei, entry_utc=eb.start_utc, entry_price=entry,
                       stop_price=stop, target_price=target, initial_risk=risk, bars_held=held)
        b = bars[j]
        if b.start_utc != prev_end:
            return out("INCOMPLETE", "MISSING_BAR_IN_POSITION", entry_bar_index=ei, entry_utc=eb.start_utc, entry_price=entry,
                       stop_price=stop, target_price=target, initial_risk=risk, bars_held=held)
        held += 1
        adverse_open = (b.open - stop) * d <= 0
        touched_stop = ((b.low if d > 0 else b.high) - stop) * d <= 0
        if adverse_open and j != ei:
            exit_px, reason = b.open, "STOP_GAP"
        elif touched_stop:
            exit_px, reason = stop, "STOP"
        elif target is not None and j != ei and (b.open - target) * d >= 0:
            exit_px, reason = b.open, "TARGET_GAP"
        elif target is not None and ((b.high if d > 0 else b.low) - target) * d >= 0:
            exit_px, reason = target, "TARGET"
        elif spec.exit.timeout_bars is not None and held >= spec.exit.timeout_bars:
            exit_px, reason = b.close, "TIMEOUT"
        elif b.end_utc >= flat:
            exit_px, reason = b.close, "SESSION_FLAT"
        if exit_px is not None:
            break
        prev_end = b.end_utc
        j += 1

    gross = ((exit_px - entry) * d / risk).quantize(Q, rounding=ROUND_HALF_EVEN)
    nets, costs = [], []
    stop_exit = reason in ("STOP", "STOP_GAP")
    for c in spec.costs:
        cost_px = entry * c.entry_bps() / BPS + exit_px * c.exit_bps(stop_exit=stop_exit) / BPS
        cost_r = (cost_px / risk).quantize(Q, rounding=ROUND_HALF_EVEN)
        costs.append((c.profile_id, cost_r))
        nets.append((c.profile_id, gross - cost_r))
    return out("TRADE", reason, entry_bar_index=ei, exit_bar_index=j, entry_utc=eb.start_utc, exit_utc=bars[j].end_utc,
               entry_price=entry, exit_price=exit_px, stop_price=stop, target_price=target, initial_risk=risk,
               bars_held=held, gross_r=gross, net_r=tuple(nets), cost_r=tuple(costs))
