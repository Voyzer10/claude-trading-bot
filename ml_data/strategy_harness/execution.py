"""Declared execution model HARNESS_NEXT_OPEN_STOP_TARGET_TIMEOUT_FLAT_V2 (bar-level, conservative).

The existing ``ml_data.simulator`` assumes order books, tick sizes and registry specs that a generic bar-level
research harness does not have, so it is not reused; this model is declared in every spec and report instead.

Decision time (signal-bar close; only information available then, see ``decision_time_check``):
* signal on the first bar of a session (if the spec excludes it), no further bar in the session by the calendar,
  or an entry bar ending after session-flat -> refused;
* stop tick validation (F-06): tick from the frozen ``TickSizeSchedule``, unknown -> TICK_SIZE_UNKNOWN; an off-tick
  stop is refused (REJECT_OFF_TICK) or rounded away from the entry (ROUND_AWAY_FROM_ENTRY: long down, short up);
* the stop must be on the protective side of the signal close and at least the frozen minimum distance from it.

At the entry bar (open of the bar right after the signal bar, same session, contiguous):
* no entry bar / data end -> INCOMPLETE (entry unresolved); a zero-volume entry bar -> EXCLUDED NO_VOLUME_AT_ENTRY
  (F-04: no fill without evidence of trading; the order is cancelled, never carried forward);
* initial risk = |entry - stop| must be > 0 on the protective side and >= the minimum distance at the fill price;
  optional adverse-gap limit in planned-R (planned risk = |signal close - stop|);
* the target (if any) is rounded to the tick away from the entry (harder to reach).

Each bar from the entry bar on: stop first (gap through stop -> fill at open, STOP_GAP; touch -> fill at stop, STOP);
then target (gap through -> open; touch -> target). Same-bar stop and target -> STOP (conservative). Then TIMEOUT
after ``timeout_bars`` bars held (close of that bar), then SESSION_FLAT at the close of the first bar ending at or
after min(session_flat_local, regular close) (finding F-07, behaviour unchanged and documented as open).
A missing bar in a position, data ending before an exit, or an exit condition on a zero-volume bar (F-04) ->
INCOMPLETE: no exit price, no R, nothing is imputed.

Lifecycle (F-03): CLOSED (TRADE), CANCELLED_BEFORE_ENTRY (EXCLUDED), ENTRY_UNRESOLVED (INCOMPLETE before a fill is
known), UNRESOLVED_AFTER_ENTRY (INCOMPLETE after an evidenced fill).

Costs (COST_MODEL_VERSION, unchanged): commission + fees + half-spread + slippage, in bps of each fill price, plus
extra slippage on STOP/STOP_GAP exits. Fills stay at model prices: gross R excludes costs; net R = gross R - cost R.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Dict, Optional, Tuple

from ..us.config import NY_TZ
from .data import BarSeries, HarnessBar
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
    lifecycle: str = ""               # CLOSED | CANCELLED_BEFORE_ENTRY | ENTRY_UNRESOLVED | UNRESOLVED_AFTER_ENTRY
    slot_release_utc: Optional[datetime] = None   # set by the run: when this outcome's reservation was released

    def __post_init__(self) -> None:
        ok = {"TRADE": ("CLOSED",), "EXCLUDED": ("CANCELLED_BEFORE_ENTRY",),
              "INCOMPLETE": ("ENTRY_UNRESOLVED", "UNRESOLVED_AFTER_ENTRY")}
        if self.lifecycle not in ok.get(self.status, ()):
            raise ValueError(f"lifecycle {self.lifecycle!r} inconsistent with status {self.status!r}")
        if self.lifecycle != "CLOSED" and (self.exit_price is not None or self.gross_r is not None or self.net_r):
            raise ValueError("only CLOSED outcomes carry an exit price or R")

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


LIFECYCLES = ("CLOSED", "CANCELLED_BEFORE_ENTRY", "ENTRY_UNRESOLVED", "UNRESOLVED_AFTER_ENTRY")


def _flat_from_bounds(bounds: Tuple[datetime, datetime], spec: StrategySpec, session_date) -> datetime:
    local = datetime.combine(session_date, spec.exit.session_flat_local, tzinfo=NY_TZ).astimezone(UTC)
    return min(bounds[1], local)


def _flat_utc(series: BarSeries, spec: StrategySpec, session_date) -> datetime:
    return _flat_from_bounds(series.session_bounds(session_date), spec, session_date)


def latest_exit_bound_utc(bounds: Tuple[datetime, datetime], spec: StrategySpec, session_date, step) -> datetime:
    """Latest time any position of this session can still be open under this model: the end of the first bar ending
    at or after the flat time (bars aligned to the session open), capped at the regular close (no overnight)."""
    open_, close = bounds
    flat = _flat_from_bounds(bounds, spec, session_date)
    n = -((open_ - flat) // step)       # ceil((flat - open) / step)
    return min(close, open_ + n * step)


def _to_tick(price: Decimal, tick: Decimal, rounding: str) -> Decimal:
    return (price / tick).to_integral_value(rounding=rounding) * tick


def _on_tick(price: Decimal, tick: Decimal) -> bool:
    return price % tick == 0


def prepare_stop(symbol: str, session_date, direction: str, stop: Decimal, spec: StrategySpec) -> Tuple[Optional[str], Optional[Decimal]]:
    """Validate (and under ROUND_AWAY_FROM_ENTRY, round) a stop to the frozen tick grid. Returns (reason, None) or
    (None, stop). Rounding is away from the entry, so the rounded risk is never smaller than the requested one."""
    ex = spec.execution
    if isinstance(stop, bool) or not isinstance(stop, Decimal) or not stop.is_finite() or stop <= 0:
        return "STOP_INVALID_AFTER_ROUNDING", None
    tick = ex.tick_schedule.tick_for(symbol, session_date, stop)
    if tick is None:
        return "TICK_SIZE_UNKNOWN", None
    if _on_tick(stop, tick):
        return None, stop
    if ex.stop_rounding == "REJECT_OFF_TICK":
        return "STOP_NOT_ON_TICK", None
    r = _to_tick(stop, tick, ROUND_FLOOR if direction == "LONG" else ROUND_CEILING)
    t2 = ex.tick_schedule.tick_for(symbol, session_date, r) if r > 0 else None
    if r <= 0 or t2 is None or not _on_tick(r, t2):
        return "STOP_INVALID_AFTER_ROUNDING", None
    return None, r


def min_stop_distance(symbol: str, session_date, reference_price: Decimal, spec: StrategySpec) -> Optional[Decimal]:
    """max(min ticks * tick at the reference price, min price distance); None if the tick is unknown."""
    ex = spec.execution
    tick = ex.tick_schedule.tick_for(symbol, session_date, reference_price)
    if tick is None:
        return None
    d = ex.min_stop_distance_ticks * tick
    return d if ex.min_stop_distance_price is None else max(d, ex.min_stop_distance_price)


def _distance_check(symbol: str, session_date, ref: Decimal, stop: Decimal, d: Decimal, spec: StrategySpec, when: str) -> Optional[str]:
    risk = (ref - stop) * d
    if not risk.is_finite() or risk <= 0:
        return f"STOP_ON_WRONG_SIDE_AT_{when}"
    m = min_stop_distance(symbol, session_date, ref, spec)
    if m is None:
        return "TICK_SIZE_UNKNOWN"
    if risk < m:
        return f"STOP_DISTANCE_BELOW_MINIMUM_AT_{when}"
    return None


def decision_time_check(sig: HarnessBar, cand: Candidate, spec: StrategySpec,
                        bounds: Tuple[datetime, datetime]) -> Tuple[Optional[str], Optional[Decimal]]:
    """Checks that use only information available at the signal-bar close: the signal bar, the calendar's session
    bounds and the frozen spec. Returns (reason, None) to refuse, or (None, prepared stop)."""
    sd = sig.session_date
    if spec.entry.exclude_first_bar_of_session and sig.start_utc == bounds[0]:
        return "FIRST_BAR_OF_SESSION", None
    if sig.end_utc >= bounds[1]:
        return "NO_ENTRY_BAR_IN_SESSION", None
    step = sig.end_utc - sig.start_utc
    if sig.end_utc + step > _flat_from_bounds(bounds, spec, sd):
        return "ENTRY_AT_OR_AFTER_SESSION_FLAT", None
    reason, stop = prepare_stop(cand.symbol, sd, cand.direction, cand.stop_price, spec)
    if reason is not None:
        return reason, None
    d = Decimal(1) if cand.direction == "LONG" else Decimal(-1)
    reason = _distance_check(cand.symbol, sd, sig.close, stop, d, spec, "SIGNAL")  # type: ignore[arg-type]
    return (reason, None) if reason is not None else (None, stop)


def simulate_candidate(series: BarSeries, signal_index: int, cand: Candidate, spec: StrategySpec) -> TradeOutcome:
    bars = series.bars
    sig = bars[signal_index]
    base = dict(symbol=cand.symbol, direction=cand.direction, signal_bar_start_utc=cand.signal_bar_start_utc)

    def out(status: str, reason: str, **kw: object) -> TradeOutcome:
        if status == "TRADE":
            lc = "CLOSED"
        elif status == "EXCLUDED":
            lc = "CANCELLED_BEFORE_ENTRY"
        else:
            lc = "ENTRY_UNRESOLVED" if kw.get("entry_bar_index") is None else "UNRESOLVED_AFTER_ENTRY"
        return TradeOutcome(status=status, reason=reason, lifecycle=lc, **base, **kw)  # type: ignore[arg-type]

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
    if eb.volume <= 0:   # F-04: no evidence of trading, so no fill; the order is cancelled (no carry-forward)
        return out("EXCLUDED", "NO_VOLUME_AT_ENTRY")
    reason, stop = prepare_stop(cand.symbol, sd, cand.direction, cand.stop_price, spec)
    if reason is not None:
        return out("EXCLUDED", reason, entry_price=eb.open, stop_price=cand.stop_price)
    d = Decimal(1) if cand.direction == "LONG" else Decimal(-1)
    entry = eb.open
    risk = (entry - stop) * d  # type: ignore[operator]
    reason = _distance_check(cand.symbol, sd, entry, stop, d, spec, "ENTRY")  # type: ignore[arg-type]
    if reason is not None:
        return out("EXCLUDED", reason, entry_price=entry, stop_price=stop)
    if spec.entry.max_adverse_gap_r is not None:
        planned = abs(sig.close - stop)  # type: ignore[operator]
        if planned <= 0:
            return out("EXCLUDED", "ZERO_PLANNED_RISK", entry_price=entry, stop_price=stop)
        if (entry - sig.close) * d / planned > spec.entry.max_adverse_gap_r:
            return out("EXCLUDED", "ADVERSE_ENTRY_GAP", entry_price=entry, stop_price=stop)
    target: Optional[Decimal] = None
    if spec.exit.target_r is not None:
        raw = entry + d * spec.exit.target_r * risk
        tt = spec.execution.tick_schedule.tick_for(cand.symbol, sd, raw) if raw > 0 else None
        if tt is None:
            return out("EXCLUDED", "TICK_SIZE_UNKNOWN" if raw > 0 else "TARGET_INVALID_AFTER_ROUNDING",
                       entry_price=entry, stop_price=stop)
        target = _to_tick(raw, tt, ROUND_CEILING if d > 0 else ROUND_FLOOR)
        if target <= 0:
            return out("EXCLUDED", "TARGET_INVALID_AFTER_ROUNDING", entry_price=entry, stop_price=stop)

    exit_px: Optional[Decimal] = None
    reason = ""
    j, prev_end, held = ei, eb.start_utc, 0
    pos = dict(entry_bar_index=ei, entry_utc=eb.start_utc, entry_price=entry, stop_price=stop, target_price=target,
               initial_risk=risk)
    while True:
        if j >= len(bars):
            return out("INCOMPLETE", "DATA_END_BEFORE_EXIT", bars_held=held, **pos)
        b = bars[j]
        if b.start_utc != prev_end:
            return out("INCOMPLETE", "MISSING_BAR_IN_POSITION", bars_held=held, **pos)
        held += 1
        adverse_open = (b.open - stop) * d <= 0  # type: ignore[operator]
        touched_stop = ((b.low if d > 0 else b.high) - stop) * d <= 0  # type: ignore[operator]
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
            if b.volume <= 0:   # F-04: an exit cannot be evidenced on a zero-volume bar; nothing is imputed
                return out("INCOMPLETE", "EXIT_CONDITION_ON_ZERO_VOLUME_BAR", bars_held=held, **pos)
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
    return out("TRADE", reason, exit_bar_index=j, exit_utc=bars[j].end_utc, exit_price=exit_px, bars_held=held,
               gross_r=gross, net_r=tuple(nets), cost_r=tuple(costs), **pos)
