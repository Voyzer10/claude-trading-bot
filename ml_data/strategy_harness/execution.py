"""Declared execution model HARNESS_NEXT_OPEN_STOP_TARGET_TIMEOUT_FLAT_V3 (bar-level, conservative).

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

Each bar from the entry bar on (V3 frozen policies, see ``ExecutionConstraints``):
* stop-market (STOP_MARKET_ADVERSE_GAP_AT_OPEN_ELSE_AT_STOP): an adverse opening gap through the stop fills at the
  open (STOP_GAP, fill time = bar open); an intrabar touch fills at the stop (STOP, fill time unknown within the bar);
* resting target limit (LIMIT_AT_TARGET_NO_PRICE_IMPROVEMENT): a gap through the target (TARGET_GAP) or a touch
  (TARGET) fills at the target limit price, never at a better gapped open (F-08);
* same-bar stop and target -> STOP (conservative); fills are all-or-none simplified (no partial fills modelled).
  Per-bar precedence (R1-12, disclosed in every report): STOP_GAP, STOP (intrabar touch), TARGET_GAP, TARGET, TIMEOUT,
  SESSION_FLAT. A bar that opens through the target and also trades through the stop is booked as STOP at the stop,
  although the open printed first (STOP_FIRST applied conservatively; it can understate results);
* TIMEOUT after ``timeout_bars`` bars held, at the close of that predetermined bar;
* SESSION_FLAT (FIRST_BAR_CLOSE_AT_OR_AFTER_CUTOFF, F-07): the requested cutoff is min(session_flat_local, regular
  close) in UTC; the exit is the close of the first bar whose end is at or after it (``latest_exit_bound_utc``, the
  same function that bounds unresolved reservations); the requested cutoff and the delay are recorded.
Every exit records the trigger bar, the fill-time basis (BAR_OPEN | INTRABAR_UNKNOWN_TIME | BAR_CLOSE), the fill
time when known, and ``exit_utc`` = close of the trigger bar (when the exit is known; used for slot release).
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
    candidate_id: Optional[str] = None            # set by the run (F-11)
    exit_trigger_bar_start_utc: Optional[datetime] = None   # bar on which the exit condition was observed
    exit_fill_time_basis: Optional[str] = None    # BAR_OPEN | INTRABAR_UNKNOWN_TIME | BAR_CLOSE
    exit_fill_utc: Optional[datetime] = None      # known fill time (None when only "within the bar" is known)
    flat_requested_utc: Optional[datetime] = None # F-07: requested cutoff min(session_flat_local, close)
    flat_exit_delay_seconds: Optional[int] = None # F-07: SESSION_FLAT exit time minus requested cutoff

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


def round_to_grid(schedule, symbol: str, session_date, price: Decimal, rounding: str, venue: Optional[str] = None,
                  max_iter: Optional[int] = None) -> Tuple[Optional[str], Optional[Decimal]]:
    """Round ``price`` in one direction (ROUND_FLOOR or ROUND_CEILING) onto the tick grid that applies to the
    *result* (M-01). After each rounding the tick of the rounded price is resolved again; if it differs (a band
    boundary was crossed and the grids are not commensurate) the price is rounded again on the new grid, always in
    the same direction. Because rounding is monotone, each non-final step moves into a different band, so the loop
    ends within len(bands) + 1 steps; the bound is enforced anyway. Returns (reason, None) or (None, price):
    PRICE_NOT_A_FINITE_DECIMAL (input is not a finite Decimal), PRICE_NOT_POSITIVE (input <= 0), TICK_SIZE_UNKNOWN
    (no tick for a price on the path), PRICE_NOT_POSITIVE_AFTER_ROUNDING, TICK_GRID_NONCONVERGENT."""
    if isinstance(price, bool) or not isinstance(price, Decimal) or not price.is_finite():
        return "PRICE_NOT_A_FINITE_DECIMAL", None   # R1-13: distinct from a rounding result
    if price <= 0:
        return "PRICE_NOT_POSITIVE", None
    rule = schedule.rule_for(symbol, session_date, venue)
    limit = max_iter if max_iter is not None else (len(rule.bands) + 1 if rule is not None else 1)
    p = price
    for _ in range(limit):
        tick = schedule.tick_for(symbol, session_date, p, venue)
        if tick is None:
            return "TICK_SIZE_UNKNOWN", None
        if _on_tick(p, tick):
            return None, p
        p = _to_tick(p, tick, rounding)
        if p <= 0:
            return "PRICE_NOT_POSITIVE_AFTER_ROUNDING", None
    tick = schedule.tick_for(symbol, session_date, p, venue)
    if tick is None:
        return "TICK_SIZE_UNKNOWN", None
    return (None, p) if _on_tick(p, tick) else ("TICK_GRID_NONCONVERGENT", None)


def prepare_stop(symbol: str, session_date, direction: str, stop: Decimal, spec: StrategySpec,
                 venue: Optional[str] = None) -> Tuple[Optional[str], Optional[Decimal]]:
    """Validate (and under ROUND_AWAY_FROM_ENTRY, round) a stop to the frozen tick grid. Returns (reason, None) or
    (None, stop). Rounding is away from the entry, so the rounded risk is never smaller than the requested one; the
    result is revalidated on the grid of its own price band (``round_to_grid``)."""
    ex = spec.execution
    if isinstance(stop, bool) or not isinstance(stop, Decimal) or not stop.is_finite() or stop <= 0:
        return "STOP_INVALID_AFTER_ROUNDING", None
    tick = ex.tick_schedule.tick_for(symbol, session_date, stop, venue)
    if tick is None:
        return "TICK_SIZE_UNKNOWN", None
    if _on_tick(stop, tick):
        return None, stop
    if ex.stop_rounding == "REJECT_OFF_TICK":
        return "STOP_NOT_ON_TICK", None
    reason, r = round_to_grid(ex.tick_schedule, symbol, session_date, stop,
                              ROUND_FLOOR if direction == "LONG" else ROUND_CEILING, venue)
    if reason is not None:
        return ("TICK_SIZE_UNKNOWN" if reason == "TICK_SIZE_UNKNOWN" else "STOP_INVALID_AFTER_ROUNDING"), None
    return None, r


def min_stop_distance(symbol: str, session_date, reference_price: Decimal, spec: StrategySpec,
                      venue: Optional[str] = None) -> Optional[Decimal]:
    """max(min ticks * tick at the reference price, min price distance); None if the tick is unknown."""
    ex = spec.execution
    tick = ex.tick_schedule.tick_for(symbol, session_date, reference_price, venue)
    if tick is None:
        return None
    d = ex.min_stop_distance_ticks * tick
    return d if ex.min_stop_distance_price is None else max(d, ex.min_stop_distance_price)


def _distance_check(symbol: str, session_date, ref: Decimal, stop: Decimal, d: Decimal, spec: StrategySpec, when: str,
                    venue: Optional[str] = None) -> Optional[str]:
    risk = (ref - stop) * d
    if not risk.is_finite() or risk <= 0:
        return f"STOP_ON_WRONG_SIDE_AT_{when}"
    m = min_stop_distance(symbol, session_date, ref, spec, venue)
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
    reason, stop = prepare_stop(cand.symbol, sd, cand.direction, cand.stop_price, spec, sig.exchange)
    if reason is not None:
        return reason, None
    d = Decimal(1) if cand.direction == "LONG" else Decimal(-1)
    reason = _distance_check(cand.symbol, sd, sig.close, stop, d, spec, "SIGNAL", sig.exchange)  # type: ignore[arg-type]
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
    venue = sig.exchange
    reason, stop = prepare_stop(cand.symbol, sd, cand.direction, cand.stop_price, spec, venue)
    if reason is not None:
        return out("EXCLUDED", reason, entry_price=eb.open, stop_price=cand.stop_price)
    d = Decimal(1) if cand.direction == "LONG" else Decimal(-1)
    entry = eb.open
    risk = (entry - stop) * d  # type: ignore[operator]
    reason = _distance_check(cand.symbol, sd, entry, stop, d, spec, "ENTRY", venue)  # type: ignore[arg-type]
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
        treason, target = round_to_grid(spec.execution.tick_schedule, cand.symbol, sd, raw,
                                        ROUND_CEILING if d > 0 else ROUND_FLOOR, venue)  # M-01: away from the entry
        if treason is not None:
            return out("EXCLUDED", "TICK_SIZE_UNKNOWN" if treason == "TICK_SIZE_UNKNOWN" else "TARGET_INVALID_AFTER_ROUNDING",
                       entry_price=entry, stop_price=stop)
    step = eb.end_utc - eb.start_utc
    flat_bound = latest_exit_bound_utc(series.session_bounds(sd), spec, sd, step)   # F-07: one shared definition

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
        basis = "BAR_CLOSE"
        if adverse_open and j != ei:
            exit_px, reason, basis = b.open, "STOP_GAP", "BAR_OPEN"          # stop-market: adverse gap at the open
        elif touched_stop:
            exit_px, reason, basis = stop, "STOP", "INTRABAR_UNKNOWN_TIME"
        elif target is not None and j != ei and (b.open - target) * d >= 0:
            exit_px, reason, basis = target, "TARGET_GAP", "BAR_OPEN"        # limit: no price improvement (F-08)
        elif target is not None and ((b.high if d > 0 else b.low) - target) * d >= 0:
            exit_px, reason, basis = target, "TARGET", "INTRABAR_UNKNOWN_TIME"
        elif spec.exit.timeout_bars is not None and held >= spec.exit.timeout_bars:
            exit_px, reason = b.close, "TIMEOUT"
        elif b.end_utc >= flat_bound:
            exit_px, reason = b.close, "SESSION_FLAT"
        if exit_px is not None:
            if b.volume <= 0:   # F-04: an exit cannot be evidenced on a zero-volume bar; nothing is imputed
                return out("INCOMPLETE", "EXIT_CONDITION_ON_ZERO_VOLUME_BAR", bars_held=held,
                           exit_trigger_bar_start_utc=b.start_utc, **pos)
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
    xb = bars[j]
    flat_kw: Dict[str, object] = {}
    if reason == "SESSION_FLAT":
        flat_kw = dict(flat_requested_utc=flat, flat_exit_delay_seconds=int((xb.end_utc - flat).total_seconds()))
    return out("TRADE", reason, exit_bar_index=j, exit_utc=xb.end_utc, exit_price=exit_px, bars_held=held,
               gross_r=gross, net_r=tuple(nets), cost_r=tuple(costs), exit_trigger_bar_start_utc=xb.start_utc,
               exit_fill_time_basis=basis,
               exit_fill_utc={"BAR_OPEN": xb.start_utc, "BAR_CLOSE": xb.end_utc}.get(basis), **flat_kw, **pos)
